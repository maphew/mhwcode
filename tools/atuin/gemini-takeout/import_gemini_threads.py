#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
# License: MIT - Copyright (c) 2026 matt wilkie
"""Idempotent Google Takeout My Activity (Gemini Apps & AI Mode) -> Atuin threads ingestor.

Scans a synced Google Takeout folder for `takeout-*.zip` archives (or ingests a
single `.zip` / raw `MyActivity.json` via `--file`), converts Gemini Apps and
Google AI Mode activity entries into Atuin `PushedMessage` NDJSON payloads,
deduplicates locally in SQLite, and pushes new turns via `atuin threads push`.

Uses only the Python 3.11+ standard library. No third-party packages required.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import zipfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from logging.handlers import RotatingFileHandler
from pathlib import Path

SCHEMA_VERSION = 1
DEFAULT_HARNESS = "antigravity"
DEFAULT_GROUPING = "auto"
DEFAULT_SOURCES = "all"
MAX_SUMMARY_THREADS = 200
SOURCE_METADATA: dict[str, dict[str, str]] = {
    "gemini-apps": {
        "prefix": "gemini-app",
        "day_label": "Gemini Apps",
        "model": "gemini-app",
        "provider": "google-gemini-app",
    },
    "ai-mode": {
        "prefix": "gemini-ai-mode",
        "day_label": "Google AI Mode",
        "model": "google-ai-mode",
        "provider": "google-ai-mode",
    },
}
HASH_CHUNK_BYTES = 1024 * 1024
LOG_MAX_BYTES = 2 * 1024 * 1024
LOG_BACKUP_COUNT = 5
MAX_TITLE_LEN = 96

PROMPTED_PREFIX_RE = re.compile(r"^(?:Prompted|Branched|Live Prompt)\s+", re.IGNORECASE)
AI_MODE_PREFIX_RE = re.compile(r"^(?:Prompted|Searched for|Asked)\s+", re.IGNORECASE)
HOUSEKEEPING_TITLE_RE = re.compile(
    r"^(?:Gave feedback|Cleared previous feedback|Deleted|Saved|Shared|Exported|"
    r"Used Gemini Apps|Used an Assistant feature|Used AI Mode|"
    r"Attached Unknown name|Created Gemini Canvas\b|"
    r"Searched with Google Lens$)",
    re.IGNORECASE,
)
CANVAS_PREFIX_RE = re.compile(r"^Created Gemini Canvas titled\s+(.+)$", re.IGNORECASE)
AUTOMATED_NOOP_TITLE_RE = re.compile(
    r"(?:<automated\b|\bautomated\s+background\s+setup\b)",
    re.IGNORECASE,
)
GENERATED_OUTPUT_SUBTITLE_RE = re.compile(r"^\d+\s+generated\s+", re.IGNORECASE)
NOOP_RESPONSE_RE = re.compile(r"^CONDITION_NOT_MET$", re.IGNORECASE)
AI_MODE_TURN_MARKER_RE = re.compile(
    r"<p>\s*<strong>\s*(Your prompt:|Search(?:&#39;|'|’|&apos;)s response:)\s*</strong>\s*(?:<br\s*/?>|</p>)\s*",
    re.IGNORECASE,
)
CONV_URL_RE = re.compile(
    r"https?://gemini\.google\.com/(?:u/\d+/)?(?:app|gem/[^/?#]+|c)/([A-Za-z0-9_-]{6,})"
)
HTML_LIKE_RE = re.compile(r"<[a-zA-Z!/][^>]*>|&(?:#\d+|#x[0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]*);")
CODE_LANG_RE = re.compile(r"(?:^|\s)(?:language|lang)-([a-zA-Z0-9_+#.-]+)")
FILENAME_LIKE_RE = re.compile(r"^[^\\/:*?\"<>|\r\n]+\.[a-zA-Z0-9]{1,8}$")
METADATA_SUBTITLE_RE = re.compile(
    r"^(?:gemini apps?|google gemini|google ai mode|ai mode|bard|"
    r"audio included\.?|attached\s+\d+\s+(?:files?|maps?|places?|products?)\b.*|"
    r"https?://\S+)$",
    re.IGNORECASE,
)
BACKTICK_RUN_RE = re.compile(r"`+")
TRIPLE_NEWLINE_RE = re.compile(r"\n{3,}")
TRAILING_SPACE_RE = re.compile(r"[ \t]+\n")

LOGGER = logging.getLogger("atuin_gemini_ingestor")


@dataclass(frozen=True)
class ActivityEntry:
    entry_hash: str
    timestamp_dt: datetime
    timestamp_rfc3339: str
    prompt: str
    response: str
    conversation_id: str | None
    thread_id: str
    title: str
    title_mode: str  # "conv", "day", or "turn"
    source: str
    model: str
    provider: str
    turns: tuple[tuple[str, str], ...] = ()
    source_key: str = ""


@dataclass
class ParseStats:
    total_raw: int = 0
    accepted: int = 0
    non_gemini: int = 0
    skipped_non_prompt: int = 0
    malformed: int = 0
    duplicate_in_archive: int = 0


@dataclass
class RunSummary:
    archives_seen: int = 0
    archives_skipped: int = 0
    archives_processed: int = 0
    archives_no_gemini: int = 0
    archives_partial: int = 0
    archives_failed: int = 0
    archives_limited: int = 0
    entries_parsed: int = 0
    entries_skipped_existing: int = 0
    entries_would_push: int = 0
    entries_marked_seen: int = 0
    entries_pushed: int = 0
    entries_failed: int = 0
    threads_pushed: int = 0
    threads_failed: int = 0
    non_gemini: int = 0
    skipped_non_prompt: int = 0
    malformed: int = 0
    threads: list[dict[str, object]] = field(default_factory=list)
    threads_truncated: bool = False
    errors: list[str] = field(default_factory=list)

    def record_thread(
        self,
        *,
        thread_id: str,
        harness: str,
        entries: int,
        messages: int,
        title: str,
        status: str,
    ) -> None:
        if len(self.threads) >= MAX_SUMMARY_THREADS:
            self.threads_truncated = True
            return
        self.threads.append(
            {
                "thread_id": thread_id,
                "harness": harness,
                "entries": entries,
                "messages": messages,
                "title": title,
                "status": status,
            }
        )


class _HtmlToMarkdownParser(HTMLParser):
    """Minimal stdlib HTML -> Markdown converter preserving fenced code blocks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        # Segments are (is_pre_block, text) so newline collapsing never alters code blocks.
        self._segments: list[tuple[bool, str]] = []
        self._text_buf: list[str] = []

        self._ignore_depth = 0
        self._in_pre = False
        self._pre_lang = ""
        self._pre_buf: list[str] = []

        self._in_inline_code = False
        self._inline_code_buf: list[str] = []

        self._list_stack: list[list[object]] = []  # [kind, index]
        self._li_start = False
        self._quote_depth = 0
        self._at_line_start = True

        self._link_stack: list[tuple[str | None, list[str]]] = []

        self._in_table = False
        self._in_row = False
        self._in_cell = False
        self._row_cells: list[str] = []
        self._cell_buf: list[str] = []

        self._heading_level: int | None = None

    def _flush_text(self) -> None:
        if self._text_buf:
            self._segments.append((False, "".join(self._text_buf)))
            self._text_buf.clear()

    def _emit(self, text: str) -> None:
        if not text:
            return
        if self._in_cell:
            self._cell_buf.append(text)
            return
        if self._link_stack:
            self._link_stack[-1][1].append(text)
            return
        self._write_output(text)

    def _write_output(self, text: str) -> None:
        if not text:
            return
        if self._quote_depth > 0:
            prefix = "> " * self._quote_depth
            out: list[str] = []
            for ch in text:
                if self._at_line_start and ch != "\n":
                    out.append(prefix)
                    self._at_line_start = False
                out.append(ch)
                if ch == "\n":
                    self._at_line_start = True
            self._text_buf.append("".join(out))
        else:
            self._text_buf.append(text)
            self._at_line_start = text.endswith("\n")

    def _format_inline_code(self, text: str) -> str:
        text = text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
        runs = [len(m.group(0)) for m in BACKTICK_RUN_RE.finditer(text)]
        fence = "`" * (max(runs, default=0) + 1)
        if text.startswith("`") or text.endswith("`") or (text.startswith(" ") and text.endswith(" ") and text.strip()):
            return f"{fence} {text} {fence}"
        return f"{fence}{text}{fence}"

    def _format_pre_block(self, code: str, lang: str) -> str:
        normalized = code.replace("\r\n", "\n").replace("\r", "\n")
        if normalized.endswith("\n"):
            normalized = normalized[:-1]
        runs = [len(m.group(0)) for m in BACKTICK_RUN_RE.finditer(normalized)]
        fence = "`" * max(3, max(runs, default=0) + 1)
        header = f"{fence}{lang}" if lang else fence
        if self._quote_depth > 0:
            prefix = "> " * self._quote_depth
            lines = [f"{prefix}{line}" for line in normalized.split("\n")]
            body = "\n".join(lines)
            return f"\n\n{prefix}{header}\n{body}\n{prefix}{fence}\n\n"
        return f"\n\n{header}\n{normalized}\n{fence}\n\n"

    def _extract_lang(self, attrs: list[tuple[str, str | None]]) -> str:
        for key, value in attrs:
            if key in ("class", "data-lang", "data-language") and value:
                if key == "class":
                    match = CODE_LANG_RE.search(value)
                    if match:
                        return match.group(1)
                else:
                    return value.strip().split()[0]
        return ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in ("script", "style"):
            self._ignore_depth += 1
            return
        if self._ignore_depth > 0:
            return

        if tag == "pre":
            if not self._in_pre:
                self._li_start = False
                self._flush_text()
                self._in_pre = True
                self._pre_lang = self._extract_lang(attrs)
                self._pre_buf.clear()
            return

        if self._in_pre:
            if tag == "code" and not self._pre_lang:
                self._pre_lang = self._extract_lang(attrs)
            elif tag == "br":
                self._pre_buf.append("\n")
            return

        if tag == "code":
            if not self._in_inline_code:
                self._li_start = False
                self._in_inline_code = True
                self._inline_code_buf.clear()
            return

        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._li_start = False
            level = int(tag[1])
            self._heading_level = level
            self._emit(f"\n\n{'#' * level} ")
        elif tag in ("p", "div", "section", "article"):
            if self._li_start:
                return
            if self._list_stack:
                if not self._at_line_start:
                    self._emit("\n")
            else:
                self._emit("\n\n")
        elif tag == "br":
            self._li_start = False
            self._emit("\n")
        elif tag == "hr":
            self._li_start = False
            self._emit("\n\n---\n\n")
        elif tag == "ul":
            self._li_start = False
            if self._list_stack:
                if not self._at_line_start:
                    self._emit("\n")
            else:
                self._emit("\n\n")
            self._list_stack.append(["ul", 0])
        elif tag == "ol":
            self._li_start = False
            if self._list_stack:
                if not self._at_line_start:
                    self._emit("\n")
            else:
                self._emit("\n\n")
            self._list_stack.append(["ol", 0])
        elif tag == "li":
            if not self._list_stack:
                self._list_stack.append(["ul", 0])
            top = self._list_stack[-1]
            depth = len(self._list_stack) - 1
            indent = "  " * depth
            if top[0] == "ol":
                idx = int(top[1]) + 1
                top[1] = idx
                marker = f"{idx}. "
            else:
                marker = "- "
            prefix = "" if self._at_line_start else "\n"
            self._emit(f"{prefix}{indent}{marker}")
            self._li_start = True
        elif tag == "blockquote":
            self._li_start = False
            self._emit("\n\n")
            self._quote_depth += 1
        elif tag == "a":
            self._li_start = False
            href = None
            for key, value in attrs:
                if key == "href" and value:
                    href = value.strip()
                    break
            self._link_stack.append((href, []))
        elif tag in ("strong", "b"):
            self._li_start = False
            self._emit("**")
        elif tag in ("em", "i"):
            self._li_start = False
            self._emit("*")
        elif tag == "table":
            self._li_start = False
            self._in_table = True
            self._emit("\n\n")
        elif tag == "tr" and self._in_table:
            self._in_row = True
            self._row_cells.clear()
        elif tag in ("th", "td") and self._in_row:
            self._in_cell = True
            self._cell_buf.clear()

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in ("script", "style"):
            if self._ignore_depth > 0:
                self._ignore_depth -= 1
            return
        if self._ignore_depth > 0:
            return

        if tag == "pre" and self._in_pre:
            block = self._format_pre_block("".join(self._pre_buf), self._pre_lang)
            self._segments.append((True, block))
            self._in_pre = False
            self._pre_lang = ""
            self._pre_buf.clear()
            self._at_line_start = True
            return

        if self._in_pre:
            if tag in ("p", "div", "li"):
                self._pre_buf.append("\n")
            return

        if tag == "code" and self._in_inline_code:
            code_text = "".join(self._inline_code_buf)
            self._in_inline_code = False
            self._inline_code_buf.clear()
            if code_text:
                self._emit(self._format_inline_code(code_text))
            return

        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._heading_level = None
            self._emit("\n\n")
        elif tag in ("p", "div", "section", "article"):
            if self._list_stack:
                if not self._at_line_start:
                    self._emit("\n")
            else:
                self._emit("\n\n")
        elif tag == "li":
            self._li_start = False
        elif tag in ("ul", "ol"):
            self._li_start = False
            if self._list_stack:
                self._list_stack.pop()
            if self._list_stack:
                if not self._at_line_start:
                    self._emit("\n")
            else:
                self._emit("\n\n")
        elif tag == "blockquote":
            if self._quote_depth > 0:
                self._quote_depth -= 1
            self._emit("\n\n")
        elif tag == "a" and self._link_stack:
            href, label_parts = self._link_stack.pop()
            label = "".join(label_parts).strip()
            if href and href.lower().startswith(("http://", "https://")):
                if label and label != href:
                    self._emit(f"[{label}]({href})")
                else:
                    self._emit(label or href)
            elif label:
                self._emit(label)
        elif tag in ("strong", "b"):
            self._emit("**")
        elif tag in ("em", "i"):
            self._emit("*")
        elif tag in ("th", "td") and self._in_cell:
            cell = " ".join("".join(self._cell_buf).split())
            self._row_cells.append(cell)
            self._cell_buf.clear()
            self._in_cell = False
        elif tag == "tr" and self._in_row:
            if any(self._row_cells):
                self._emit(" | ".join(self._row_cells) + "\n")
            self._row_cells.clear()
            self._in_row = False
        elif tag == "table" and self._in_table:
            self._in_table = False
            self._emit("\n\n")

    def handle_data(self, data: str) -> None:
        if self._ignore_depth > 0:
            return
        if self._in_pre:
            self._pre_buf.append(data)
            return
        if self._in_inline_code:
            self._inline_code_buf.append(data)
            return
        if not self._link_stack and not self._in_cell:
            if self._li_start:
                if not data.strip():
                    return
                data = data.lstrip()
                self._li_start = False
            elif self._list_stack and self._at_line_start and not data.strip():
                return
        self._emit(data)

    def get_markdown(self) -> str:
        if self._in_inline_code and self._inline_code_buf:
            code_text = "".join(self._inline_code_buf)
            self._in_inline_code = False
            self._inline_code_buf.clear()
            self._emit(self._format_inline_code(code_text))
        while self._link_stack:
            href, label_parts = self._link_stack.pop()
            label = "".join(label_parts).strip()
            if label:
                self._emit(label)
            elif href and href.lower().startswith(("http://", "https://")):
                self._emit(href)
        if self._in_pre and self._pre_buf:
            self._segments.append((True, self._format_pre_block("".join(self._pre_buf), self._pre_lang)))
            self._in_pre = False
            self._pre_buf.clear()
        self._flush_text()

        cleaned_parts: list[str] = []
        for is_pre, text in self._segments:
            if is_pre:
                cleaned_parts.append(text)
            else:
                norm = text.replace("\r\n", "\n").replace("\r", "\n")
                norm = norm.replace("\xa0", " ")
                norm = TRAILING_SPACE_RE.sub("\n", norm)
                norm = TRIPLE_NEWLINE_RE.sub("\n\n", norm)
                cleaned_parts.append(norm)

        joined = "".join(cleaned_parts)
        return joined.strip()


def html_to_markdown(raw_html: str) -> str:
    """Convert Takeout HTML snippets to readable Markdown while preserving code blocks."""
    if not raw_html:
        return ""
    parser = _HtmlToMarkdownParser()
    parser.feed(raw_html)
    parser.close()
    return parser.get_markdown()


def default_watch_dir() -> Path:
    env = os.environ.get("ATUIN_GEMINI_WATCH_DIR")
    if env:
        return Path(env)
    return Path.home() / "Takeout"


def default_state_db() -> Path:
    env = os.environ.get("ATUIN_GEMINI_STATE_DB")
    if env:
        return Path(env)
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "atuin-gemini-ingestor" / "state.db"
    return Path.home() / ".local" / "share" / "atuin-gemini-ingestor" / "state.db"


def default_log_dir(state_db: Path) -> Path:
    env = os.environ.get("ATUIN_GEMINI_LOG_DIR")
    if env:
        return Path(env)
    return state_db.parent / "logs"


def configure_logging(log_dir: Path, *, verbose: bool, dry_run: bool, no_log_file: bool) -> None:
    LOGGER.handlers.clear()
    LOGGER.setLevel(logging.DEBUG)

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%dT%H:%M:%S%z"
    )

    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setLevel(logging.INFO if (verbose or dry_run) else logging.WARNING)
    stream_handler.setFormatter(formatter)
    LOGGER.addHandler(stream_handler)

    if not dry_run and not no_log_file:
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "ingest.log"
        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        file_handler.setLevel(logging.INFO)
        file_handler.setFormatter(formatter)
        LOGGER.addHandler(file_handler)


def utc_now_rfc3339() -> str:
    return format_rfc3339(datetime.now(timezone.utc))


def format_rfc3339(dt: datetime) -> str:
    utc_dt = dt.astimezone(timezone.utc)
    if utc_dt.microsecond == 0:
        return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    frac = f"{utc_dt.microsecond:06d}".rstrip("0")
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S") + f".{frac}Z"


def parse_iso_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compute_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(HASH_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def normalize_for_hash(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def compute_entry_hash(
    ts_rfc3339: str,
    prompt: str,
    response: str,
    *,
    source: str = "gemini-apps",
) -> str:
    if source == "gemini-apps":
        payload = f"v{SCHEMA_VERSION}\0{ts_rfc3339}\0{normalize_for_hash(prompt)}\0{normalize_for_hash(response)}"
    else:
        payload = (
            f"v{SCHEMA_VERSION}\0{source}\0{ts_rfc3339}\0"
            f"{normalize_for_hash(prompt)}\0{normalize_for_hash(response)}"
        )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_source_key(
    ts_rfc3339: str,
    raw_title: str,
    *,
    source: str = "gemini-apps",
    turn_count: int = 1,
) -> str:
    payload = (
        f"src-v{SCHEMA_VERSION}\0{source}\0{ts_rfc3339}\0"
        f"{normalize_for_hash(raw_title)}\0{turn_count}"
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_ai_mode_conv_id(ts_rfc3339: str, first_prompt: str) -> str:
    payload = (
        f"v{SCHEMA_VERSION}\0ai-mode-conv\0{ts_rfc3339}\0"
        f"{normalize_for_hash(first_prompt)}"
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def make_title(text: str, fallback_date: str, *, day_label: str = "Gemini Apps") -> str:
    collapsed = " ".join(text.split())
    if not collapsed:
        return f"{day_label} {fallback_date}"
    if len(collapsed) > MAX_TITLE_LEN:
        return collapsed[: MAX_TITLE_LEN - 3].rstrip() + "..."
    return collapsed


def is_source_item(item: dict[str, object], source: str) -> bool:
    header = item.get("header")
    products = item.get("products")
    has_header = isinstance(header, str) and bool(header.strip())
    has_products = isinstance(products, list) and any(
        isinstance(p, str) and p.strip() for p in products
    )

    if source == "ai-mode":
        tokens = ("ai mode", "gemini", "search", "google")
        if has_header and any(tok in header.lower() for tok in tokens):
            return True
        if isinstance(products, list):
            for prod in products:
                if isinstance(prod, str) and any(tok in prod.lower() for tok in tokens):
                    return True
        return not has_header and not has_products

    if has_header and ("gemini" in header.lower() or "bard" in header.lower()):
        return True

    if isinstance(products, list):
        for prod in products:
            if isinstance(prod, str) and ("gemini" in prod.lower() or "bard" in prod.lower()):
                return True

    if not has_header and not has_products:
        title = item.get("title")
        if isinstance(title, str) and PROMPTED_PREFIX_RE.match(title.strip()):
            return True

    return False


def is_gemini_item(item: dict[str, object]) -> bool:
    return is_source_item(item, "gemini-apps")


def extract_conversation_id(item: dict[str, object]) -> str | None:
    urls: list[str] = []
    title_url = item.get("titleUrl")
    if isinstance(title_url, str):
        urls.append(title_url)
    details = item.get("details")
    if isinstance(details, list):
        for detail in details:
            if isinstance(detail, dict):
                for key in ("url", "name"):
                    val = detail.get(key)
                    if isinstance(val, str):
                        urls.append(val)
    subtitles = item.get("subtitles")
    if isinstance(subtitles, list):
        for sub in subtitles:
            if isinstance(sub, dict) and isinstance(sub.get("url"), str):
                urls.append(sub["url"])
    for url in urls:
        match = CONV_URL_RE.search(url)
        if match:
            return match.group(1)
    return None


def _collect_named_entries(value: object) -> list[str]:
    items: list[str] = []
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned:
            items.append(cleaned)
    elif isinstance(value, list):
        for entry in value:
            if isinstance(entry, str):
                cleaned = entry.strip()
                if cleaned:
                    items.append(cleaned)
            elif isinstance(entry, dict):
                raw = entry.get("name") or entry.get("fileName")
                if isinstance(raw, str) and raw.strip():
                    items.append(raw.strip())
    return items


def _extract_attachments_and_outputs(
    item: dict[str, object],
    *,
    source: str,
    has_primary_response: bool,
) -> tuple[list[str], list[str], list[str]]:
    """Separate user-attached files from Gemini-generated output files and notes."""
    user_attachments: list[str] = []
    seen_user: set[str] = set()
    generated_files: list[str] = []
    seen_gen: set[str] = set()
    generated_notes: list[str] = []
    seen_notes: set[str] = set()

    def add_user(name: str) -> None:
        if name and name not in seen_user:
            seen_user.add(name)
            user_attachments.append(name)

    def add_gen(name: str) -> None:
        if name and name not in seen_gen:
            seen_gen.add(name)
            generated_files.append(name)

    def add_note(name: str) -> None:
        if name and name not in seen_notes:
            seen_notes.add(name)
            generated_notes.append(name)

    subtitles = item.get("subtitles")
    has_subtitles = isinstance(subtitles, list) and len(subtitles) > 0
    subtitle_urls: set[str] = set()
    if isinstance(subtitles, list):
        for sub in subtitles:
            if isinstance(sub, dict) and isinstance(sub.get("url"), str):
                url_s = sub["url"].strip()
                if url_s:
                    subtitle_urls.add(url_s)

    image_entries = _collect_named_entries(item.get("imageFile"))
    image_files = set(image_entries)
    attached_entries = _collect_named_entries(item.get("attachedFiles"))

    if source == "gemini-apps" and (has_subtitles or not has_primary_response):
        for name in attached_entries:
            if name in subtitle_urls or name in image_files:
                add_user(name)
            else:
                add_gen(name)
    else:
        for name in attached_entries:
            add_user(name)

    for name in image_entries:
        add_user(name)

    if isinstance(subtitles, list):
        for sub in subtitles:
            if not isinstance(sub, dict):
                continue
            name = sub.get("name")
            url = sub.get("url")
            if not isinstance(name, str):
                continue
            name_s = name.strip()
            if not name_s or METADATA_SUBTITLE_RE.match(name_s):
                continue
            if isinstance(url, str) and url.strip() in seen_user:
                continue
            is_http = isinstance(url, str) and url.strip().lower().startswith(("http://", "https://"))
            cleaned_name = re.sub(r"^-\s+", "", name_s)
            if not is_http and (
                FILENAME_LIKE_RE.match(cleaned_name)
                or name_s.lower().startswith("attached ")
            ):
                add_user(cleaned_name)
            elif (
                source == "gemini-apps"
                and not (isinstance(url, str) and url.strip())
                and not name_s.lower().startswith(("prompted ", "created ", "attached "))
                and (generated_files or GENERATED_OUTPUT_SUBTITLE_RE.match(name_s))
            ):
                add_note(name_s)

    return user_attachments, generated_files, generated_notes


def _extract_attachment_names(item: dict[str, object]) -> list[str]:
    user_attachments, _, _ = _extract_attachments_and_outputs(
        item, source="gemini-apps", has_primary_response=True
    )
    return user_attachments


def extract_primary_response_text(item: dict[str, object]) -> str:
    safe_items = item.get("safeHtmlItem")
    if isinstance(safe_items, list):
        fragments: list[str] = []
        for elem in safe_items:
            if isinstance(elem, dict) and isinstance(elem.get("html"), str):
                md = html_to_markdown(elem["html"])
                if md:
                    fragments.append(md)
        if fragments:
            return "\n\n".join(fragments)

    description = item.get("description")
    if isinstance(description, str) and description.strip():
        if HTML_LIKE_RE.search(description):
            md = html_to_markdown(description)
            if md:
                return md
        else:
            return html.unescape(description).strip()

    return ""


def extract_response_text(
    item: dict[str, object],
    attachment_names: set[str],
    *,
    primary_response: str | None = None,
) -> str:
    primary = (
        extract_primary_response_text(item)
        if primary_response is None
        else primary_response
    )
    if primary:
        return primary

    subtitles = item.get("subtitles")
    if isinstance(subtitles, list):
        sub_texts: list[str] = []
        for sub in subtitles:
            if not isinstance(sub, dict):
                continue
            name = sub.get("name")
            if not isinstance(name, str):
                continue
            text = name.strip()
            if not text or text in attachment_names:
                continue
            if METADATA_SUBTITLE_RE.match(text):
                continue
            if text.lower().startswith(("prompted ", "created ", "attached ")):
                continue
            sub_texts.append(text)
        if sub_texts:
            return "\n\n".join(sub_texts)

    return ""


def parse_ai_mode_turns(item: dict[str, object]) -> list[tuple[str, str]] | None:
    """Split AI Mode safeHtmlItem prompt/response markers into alternating turns."""
    safe_items = item.get("safeHtmlItem")
    if not isinstance(safe_items, list):
        return None
    html_parts = [
        elem["html"]
        for elem in safe_items
        if isinstance(elem, dict) and isinstance(elem.get("html"), str) and elem["html"]
    ]
    if not html_parts:
        return None
    combined_html = "\n".join(html_parts)
    matches = list(AI_MODE_TURN_MARKER_RE.finditer(combined_html))
    if not matches:
        return None

    turns: list[list[str]] = []
    for idx, match in enumerate(matches):
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(combined_html)
        frag = html_to_markdown(combined_html[match.end() : end])
        role = "user" if match.group(1).lower().startswith("your") else "assistant"
        if role == "user":
            turns.append([frag, ""])
        else:
            if not turns:
                turns.append(["", frag])
            elif not turns[-1][1]:
                turns[-1][1] = frag
            elif frag:
                turns[-1][1] = f"{turns[-1][1]}\n\n{frag}"

    pairs = [(u, a) for u, a in turns if u or a]
    return pairs or None


def resolve_thread_info(
    *,
    grouping: str,
    entry_hash: str,
    ts_dt: datetime,
    prompt: str,
    conv_id: str | None,
    source: str = "gemini-apps",
    ts_rfc3339: str | None = None,
) -> tuple[str, str, str]:
    meta = SOURCE_METADATA[source]
    prefix = meta["prefix"]
    day_label = meta["day_label"]
    date_str = ts_dt.strftime("%Y-%m-%d")
    if grouping == "turn":
        return f"{prefix}-turn-{entry_hash[:12]}", make_title(prompt, date_str, day_label=day_label), "turn"
    if grouping == "day":
        return f"{prefix}-day-{date_str}", f"{day_label} {date_str}", "day"
    # grouping == "auto"
    if conv_id:
        return f"{prefix}-{conv_id}", make_title(prompt, date_str, day_label=day_label), "conv"
    if source == "ai-mode":
        conv_hash = compute_ai_mode_conv_id(ts_rfc3339 or format_rfc3339(ts_dt), prompt)
        return f"{prefix}-{conv_hash}", make_title(prompt, date_str, day_label=day_label), "conv"
    return f"{prefix}-day-{date_str}", f"{day_label} {date_str}", "day"


def parse_activity_entries(
    raw_data: object,
    *,
    grouping: str,
    source: str = "gemini-apps",
) -> tuple[list[ActivityEntry], ParseStats]:
    stats = ParseStats()
    if not isinstance(raw_data, list):
        raise ValueError("MyActivity.json root must be a JSON array")

    meta = SOURCE_METADATA[source]
    prefix_re = AI_MODE_PREFIX_RE if source == "ai-mode" else PROMPTED_PREFIX_RE

    stats.total_raw = len(raw_data)
    intermediate: list[
        tuple[
            datetime,
            bool,
            str,
            str,
            str,
            str,
            str,
            str | None,
            str,
            tuple[tuple[str, str], ...],
            str,
        ]
    ] = []

    for item in raw_data:
        if not isinstance(item, dict):
            stats.malformed += 1
            continue

        if not is_source_item(item, source):
            stats.non_gemini += 1
            continue

        ts_dt = parse_iso_timestamp(item.get("time"))
        if ts_dt is None:
            stats.malformed += 1
            continue
        ts_rfc3339 = format_rfc3339(ts_dt)

        raw_title = item.get("title") if isinstance(item.get("title"), str) else ""
        prompt = prefix_re.sub("", raw_title.strip(), count=1).strip()

        ai_turns = parse_ai_mode_turns(item) if source == "ai-mode" else None
        is_canvas = False
        canvas_title = ""

        if ai_turns:
            attachments, _, _ = _extract_attachments_and_outputs(
                item, source=source, has_primary_response=True
            )
            turn0_prompt, turn0_response = ai_turns[0]
            if not turn0_prompt:
                turn0_prompt = prompt
            if attachments:
                all_prompts_text = "\n".join(u for u, _ in ai_turns)
                missing_lines = [
                    f"[Attachment: {name}]"
                    for name in attachments
                    if name not in all_prompts_text
                ]
                if missing_lines:
                    turn0_prompt = (
                        f"{turn0_prompt}\n\n" + "\n".join(missing_lines)
                        if turn0_prompt
                        else "\n".join(missing_lines)
                    )
            ai_turns[0] = (turn0_prompt, turn0_response)
            turns = tuple(ai_turns)
            prompt, response = turns[0]
        else:
            primary_response = extract_primary_response_text(item)
            attachments, generated_files, generated_notes = _extract_attachments_and_outputs(
                item, source=source, has_primary_response=bool(primary_response)
            )
            response = extract_response_text(
                item, set(attachments), primary_response=primary_response
            )

            out_lines = [
                note for note in generated_notes if note not in response
            ] + [
                f"[Generated: {fname}]"
                for fname in generated_files
                if f"[Generated: {fname}]" not in response
            ]
            if out_lines:
                if response:
                    sep = "\n\n" if primary_response else "\n"
                    response = f"{response}{sep}" + "\n".join(out_lines)
                else:
                    response = "\n".join(out_lines)

            if not response and raw_title and HOUSEKEEPING_TITLE_RE.match(raw_title.strip()):
                stats.skipped_non_prompt += 1
                continue

            if response and NOOP_RESPONSE_RE.match(response.strip()) and AUTOMATED_NOOP_TITLE_RE.search(raw_title):
                stats.skipped_non_prompt += 1
                continue

            canvas_match = (
                CANVAS_PREFIX_RE.match(raw_title.strip())
                if source == "gemini-apps" and response
                else None
            )
            if canvas_match:
                is_canvas = True
                canvas_title = canvas_match.group(1).strip()
                prompt = ""
                response = f"[Canvas: {canvas_title}]\n\n{response}"
                turns = (("", response),)
            else:
                if attachments:
                    missing_lines = [f"[Attachment: {name}]" for name in attachments if name not in prompt]
                    if missing_lines:
                        prompt = f"{prompt}\n\n" + "\n".join(missing_lines) if prompt else "\n".join(missing_lines)
                turns = ((prompt, response),)

        if not prompt and not response and not any(u or a for u, a in turns):
            stats.malformed += 1
            continue

        conv_id = extract_conversation_id(item)
        hash_response = (
            response
            if len(turns) == 1
            else "\0".join(f"{normalize_for_hash(u)}\0{normalize_for_hash(a)}" for u, a in turns)
        )
        entry_hash = compute_entry_hash(ts_rfc3339, prompt, hash_response, source=source)
        source_key = compute_source_key(
            ts_rfc3339,
            raw_title,
            source=source,
            turn_count=len(turns),
        )
        intermediate.append(
            (
                ts_dt,
                is_canvas,
                source,
                entry_hash,
                ts_rfc3339,
                prompt,
                response,
                conv_id,
                canvas_title,
                turns,
                source_key,
            )
        )

    intermediate.sort(key=lambda rec: (rec[0], 1 if rec[1] else 0, rec[2], rec[3]))

    parsed: list[ActivityEntry] = []
    latest_conv_id: str | None = None
    for (
        ts_dt,
        is_canvas,
        src,
        entry_hash,
        ts_rfc3339,
        prompt,
        response,
        conv_id,
        canvas_title,
        turns,
        source_key,
    ) in intermediate:
        if not is_canvas and conv_id:
            latest_conv_id = conv_id

        effective_conv_id = conv_id
        if is_canvas and not effective_conv_id and grouping == "auto":
            if latest_conv_id is not None:
                effective_conv_id = latest_conv_id
                thread_id, title, title_mode = resolve_thread_info(
                    grouping=grouping,
                    entry_hash=entry_hash,
                    ts_dt=ts_dt,
                    prompt=canvas_title,
                    conv_id=effective_conv_id,
                    source=src,
                    ts_rfc3339=ts_rfc3339,
                )
            else:
                date_str = ts_dt.strftime("%Y-%m-%d")
                thread_id = f"{meta['prefix']}-canvas-{entry_hash[:12]}"
                title = make_title(canvas_title, date_str, day_label=meta["day_label"])
                title_mode = "conv"
        else:
            title_prompt = canvas_title if is_canvas else prompt
            thread_id, title, title_mode = resolve_thread_info(
                grouping=grouping,
                entry_hash=entry_hash,
                ts_dt=ts_dt,
                prompt=title_prompt,
                conv_id=effective_conv_id,
                source=src,
                ts_rfc3339=ts_rfc3339,
            )

        parsed.append(
            ActivityEntry(
                entry_hash=entry_hash,
                timestamp_dt=ts_dt,
                timestamp_rfc3339=ts_rfc3339,
                prompt=prompt,
                response=response,
                conversation_id=effective_conv_id,
                thread_id=thread_id,
                title=title,
                title_mode=title_mode,
                source=src,
                model=meta["model"],
                provider=meta["provider"],
                turns=turns,
                source_key=source_key,
            )
        )

    deduped: list[ActivityEntry] = []
    seen_hashes: set[str] = set()
    for entry in parsed:
        if entry.entry_hash in seen_hashes:
            stats.duplicate_in_archive += 1
            continue
        seen_hashes.add(entry.entry_hash)
        deduped.append(entry)

    stats.accepted = len(deduped)
    return deduped, stats


def discover_archives(watch_dir: Path) -> list[Path]:
    if not watch_dir.exists():
        LOGGER.info("watch directory does not exist yet: %s", watch_dir)
        return []
    if not watch_dir.is_dir():
        raise NotADirectoryError(f"watch path is not a directory: {watch_dir}")

    candidates: list[tuple[str, int, Path]] = []
    for child in watch_dir.iterdir():
        if not child.is_file():
            continue
        lower_name = child.name.lower()
        if lower_name.startswith("takeout-") and lower_name.endswith(".zip"):
            candidates.append((lower_name, child.stat().st_mtime_ns, child))

    candidates.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in candidates]


def find_activity_members(
    zf: zipfile.ZipFile,
    *,
    enabled_sources: set[str],
) -> list[tuple[str, str]]:
    """Return matched (source_kind, member_name) pairs in deterministic order."""
    gemini_exact = "takeout/my activity/gemini apps/myactivity.json"
    gemini_suffix = "/gemini apps/myactivity.json"
    gemini_rel = "gemini apps/myactivity.json"
    bard_suffix = "/bard/myactivity.json"
    bard_rel = "bard/myactivity.json"

    ai_mode_exact = "takeout/my activity/ai mode/myactivity.json"
    ai_mode_suffix = "/ai mode/myactivity.json"
    ai_mode_rel = "ai mode/myactivity.json"

    exact_match: dict[str, str] = {}
    fallback_gemini: str | None = None
    fallback_bard: str | None = None
    fallback_ai_mode: str | None = None

    for info in zf.infolist():
        if info.is_dir():
            continue
        norm = info.filename.replace("\\", "/").lstrip("/").lower()
        if "gemini-apps" in enabled_sources:
            if norm == gemini_exact and "gemini-apps" not in exact_match:
                exact_match["gemini-apps"] = info.filename
            elif fallback_gemini is None and (norm.endswith(gemini_suffix) or norm == gemini_rel):
                fallback_gemini = info.filename
            elif fallback_bard is None and (norm.endswith(bard_suffix) or norm == bard_rel):
                fallback_bard = info.filename
        if "ai-mode" in enabled_sources:
            if norm == ai_mode_exact and "ai-mode" not in exact_match:
                exact_match["ai-mode"] = info.filename
            elif fallback_ai_mode is None and (norm.endswith(ai_mode_suffix) or norm == ai_mode_rel):
                fallback_ai_mode = info.filename

    matches: list[tuple[str, str]] = []
    if "gemini-apps" in enabled_sources:
        chosen = exact_match.get("gemini-apps") or fallback_gemini or fallback_bard
        if chosen is not None:
            matches.append(("gemini-apps", chosen))
    if "ai-mode" in enabled_sources:
        chosen = exact_match.get("ai-mode") or fallback_ai_mode
        if chosen is not None:
            matches.append(("ai-mode", chosen))
    return matches


def load_activity_sources(
    path: Path,
    *,
    enabled_sources: set[str],
) -> list[tuple[str, str, object]]:
    """Load matching MyActivity.json documents from a .zip in memory or direct .json file.

    Returns list of (source_kind, member_label, parsed_json).
    """
    if path.suffix.lower() == ".zip":
        loaded: list[tuple[str, str, object]] = []
        with zipfile.ZipFile(path, "r") as zf:
            members = find_activity_members(zf, enabled_sources=enabled_sources)
            for source_kind, member in members:
                with zf.open(member, "r") as fh:
                    raw_bytes = fh.read()
                loaded.append((source_kind, member, json.loads(raw_bytes.decode("utf-8-sig"))))
        return loaded

    parts_lower = {part.lower() for part in path.parts}
    if "ai mode" in parts_lower or "ai-mode" in parts_lower:
        inferred = "ai-mode"
    elif enabled_sources == {"ai-mode"}:
        inferred = "ai-mode"
    else:
        inferred = "gemini-apps"
    if inferred not in enabled_sources:
        return []
    raw_bytes = path.read_bytes()
    return [(inferred, path.name, json.loads(raw_bytes.decode("utf-8-sig")))]


def build_session_messages(
    entries: Sequence[ActivityEntry],
    *,
    include_title: bool,
    initial_parent: str | None = None,
    initial_last_dt: datetime | None = None,
) -> list[dict[str, object]]:
    """Build strict Atuin PushedMessage dicts for a single session batch."""
    messages: list[dict[str, object]] = []
    prev_id: str | None = initial_parent
    prev_dt: datetime | None = initial_last_dt

    def next_ts(desired_dt: datetime) -> datetime:
        if prev_dt is not None and desired_dt <= prev_dt:
            return prev_dt + timedelta(milliseconds=1)
        return desired_dt

    for entry in entries:
        turns = entry.turns or ((entry.prompt, entry.response),)
        is_single = len(turns) == 1
        for idx, (turn_prompt, turn_response) in enumerate(turns):
            if is_single:
                msg_hash = entry.entry_hash
                desired_user_dt = entry.timestamp_dt
                desired_asst_dt = entry.timestamp_dt + timedelta(milliseconds=1)
            else:
                msg_hash = compute_entry_hash(
                    entry.timestamp_rfc3339,
                    f"{idx}\0{turn_prompt}",
                    turn_response,
                    source=entry.source,
                )
                desired_user_dt = entry.timestamp_dt + timedelta(milliseconds=2 * idx)
                desired_asst_dt = entry.timestamp_dt + timedelta(milliseconds=2 * idx + 1)

            user_id = f"{msg_hash[:16]}:u"
            assistant_id = f"{msg_hash[:16]}:a"
            if turn_prompt:
                user_dt = next_ts(desired_user_dt)
                user_msg: dict[str, object] = {
                    "v": 1,
                    "id": user_id,
                    "role": "user",
                    "time": format_rfc3339(user_dt),
                    "content": [{"type": "text", "text": turn_prompt}],
                    "model": entry.model,
                    "provider": entry.provider,
                }
                if prev_id is not None:
                    user_msg["parent"] = prev_id
                messages.append(user_msg)
                prev_id = user_id
                prev_dt = user_dt
            if turn_response:
                asst_dt = next_ts(desired_asst_dt)
                asst_msg: dict[str, object] = {
                    "v": 1,
                    "id": assistant_id,
                    "role": "assistant",
                    "time": format_rfc3339(asst_dt),
                    "content": [{"type": "text", "text": turn_response}],
                    "model": entry.model,
                    "provider": entry.provider,
                }
                if prev_id is not None:
                    asst_msg["parent"] = prev_id
                messages.append(asst_msg)
                prev_id = assistant_id
                prev_dt = asst_dt

    if messages and include_title:
        messages[0]["title"] = {
            "text": entries[0].title,
            "source": "summary",
        }
    return messages


class StateStore:
    """SQLite state tracker supporting read-only inspection in --dry-run mode."""

    def __init__(self, path: Path, *, read_only: bool) -> None:
        self.path = path
        self.read_only = read_only
        self.conn: sqlite3.Connection | None = None

    def __enter__(self) -> StateStore:
        if self.read_only:
            if self.path.exists():
                uri = f"{self.path.resolve().as_uri()}?mode=ro"
                self.conn = sqlite3.connect(uri, uri=True)
                self.conn.row_factory = sqlite3.Row
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(self.path)
            self.conn.row_factory = sqlite3.Row
            self._init_schema()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def _init_schema(self) -> None:
        assert self.conn is not None
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS processed_archives (
                archive_path TEXT PRIMARY KEY,
                sha256 TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                processed_at TEXT NOT NULL,
                entry_count INTEGER NOT NULL,
                pushed_count INTEGER NOT NULL DEFAULT 0,
                failed_count INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'complete'
            );

            CREATE TABLE IF NOT EXISTS pushed_entries (
                entry_hash TEXT PRIMARY KEY,
                archive_path TEXT NOT NULL,
                entry_time TEXT NOT NULL,
                thread_id TEXT NOT NULL,
                pushed_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_pushed_entries_thread_id
                ON pushed_entries (thread_id);

            CREATE TABLE IF NOT EXISTS thread_heads (
                thread_id TEXT PRIMARY KEY,
                last_msg_id TEXT NOT NULL,
                last_msg_time TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS pushed_sources (
                source_key TEXT PRIMARY KEY,
                entry_hash TEXT NOT NULL,
                archive_path TEXT NOT NULL,
                entry_time TEXT NOT NULL,
                thread_id TEXT NOT NULL,
                pushed_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_pushed_sources_thread_id
                ON pushed_sources (thread_id);
            """
        )
        self.conn.commit()

    def _has_table(self, table_name: str) -> bool:
        if self.conn is None:
            return False
        row = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table_name,),
        ).fetchone()
        return row is not None

    def get_archive_record(self, archive_key: str) -> sqlite3.Row | None:
        if not self._has_table("processed_archives"):
            return None
        assert self.conn is not None
        return self.conn.execute(
            "SELECT * FROM processed_archives WHERE archive_path = ?",
            (archive_key,),
        ).fetchone()

    def update_archive_mtime(self, archive_key: str, mtime_ns: int) -> None:
        if self.read_only or self.conn is None:
            return
        self.conn.execute(
            "UPDATE processed_archives SET mtime_ns = ? WHERE archive_path = ?",
            (mtime_ns, archive_key),
        )
        self.conn.commit()

    def mark_archive(
        self,
        *,
        archive_key: str,
        sha256: str,
        size_bytes: int,
        mtime_ns: int,
        entry_count: int,
        pushed_count: int,
        failed_count: int,
        status: str,
    ) -> None:
        if self.read_only or self.conn is None:
            return
        self.conn.execute(
            """
            INSERT INTO processed_archives (
                archive_path, sha256, size_bytes, mtime_ns, processed_at,
                entry_count, pushed_count, failed_count, status
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(archive_path) DO UPDATE SET
                sha256 = excluded.sha256,
                size_bytes = excluded.size_bytes,
                mtime_ns = excluded.mtime_ns,
                processed_at = excluded.processed_at,
                entry_count = excluded.entry_count,
                pushed_count = excluded.pushed_count,
                failed_count = excluded.failed_count,
                status = excluded.status
            """,
            (
                archive_key,
                sha256,
                size_bytes,
                mtime_ns,
                utc_now_rfc3339(),
                entry_count,
                pushed_count,
                failed_count,
                status,
            ),
        )
        self.conn.commit()

    def get_existing_entry_hashes(self, hashes: Iterable[str]) -> set[str]:
        if not self._has_table("pushed_entries"):
            return set()
        assert self.conn is not None
        hash_list = list(hashes)
        found: set[str] = set()
        for i in range(0, len(hash_list), 500):
            chunk = hash_list[i : i + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows = self.conn.execute(
                f"SELECT entry_hash FROM pushed_entries WHERE entry_hash IN ({placeholders})",
                chunk,
            ).fetchall()
            found.update(str(row[0]) for row in rows)
        return found

    def get_existing_source_keys(self, keys: Iterable[str]) -> set[str]:
        if not self._has_table("pushed_sources"):
            return set()
        assert self.conn is not None
        key_list = [k for k in keys if k]
        found: set[str] = set()
        for i in range(0, len(key_list), 500):
            chunk = key_list[i : i + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows = self.conn.execute(
                f"SELECT source_key FROM pushed_sources WHERE source_key IN ({placeholders})",
                chunk,
            ).fetchall()
            found.update(str(row[0]) for row in rows)
        return found

    def record_source_keys(self, archive_key: str, entries: Sequence[ActivityEntry]) -> None:
        if self.read_only or self.conn is None or not entries:
            return
        rows = [e for e in entries if e.source_key]
        if not rows:
            return
        now = utc_now_rfc3339()
        self.conn.executemany(
            """
            INSERT INTO pushed_sources (
                source_key, entry_hash, archive_path, entry_time, thread_id, pushed_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_key) DO UPDATE SET
                entry_hash = excluded.entry_hash,
                archive_path = excluded.archive_path,
                entry_time = excluded.entry_time,
                thread_id = excluded.thread_id,
                pushed_at = excluded.pushed_at
            """,
            [
                (e.source_key, e.entry_hash, archive_key, e.timestamp_rfc3339, e.thread_id, now)
                for e in rows
            ],
        )
        self.conn.commit()

    def thread_exists(self, thread_id: str) -> bool:
        if self.conn is None:
            return False
        for table in ("pushed_entries", "pushed_sources", "thread_heads"):
            if not self._has_table(table):
                continue
            row = self.conn.execute(
                f"SELECT 1 FROM {table} WHERE thread_id = ? LIMIT 1",
                (thread_id,),
            ).fetchone()
            if row is not None:
                return True
        return False

    def get_thread_head(self, thread_id: str) -> tuple[str | None, datetime | None]:
        if not self._has_table("thread_heads"):
            return None, None
        assert self.conn is not None
        row = self.conn.execute(
            "SELECT last_msg_id, last_msg_time FROM thread_heads WHERE thread_id = ?",
            (thread_id,),
        ).fetchone()
        if row is None:
            return None, None
        return str(row[0]), parse_iso_timestamp(row[1])

    def get_status_counts(self) -> dict[str, object]:
        archives_complete = 0
        archives_partial = 0
        total_pushed_from_archives = 0
        last_processed_at: str | None = None
        if self.conn is not None and self._has_table("processed_archives"):
            rows = self.conn.execute(
                "SELECT status, COUNT(*), COALESCE(SUM(pushed_count), 0) FROM processed_archives GROUP BY status"
            ).fetchall()
            for status, count, pushed_sum in rows:
                total_pushed_from_archives += int(pushed_sum)
                if status == "complete":
                    archives_complete += int(count)
                elif status == "partial":
                    archives_partial += int(count)
            latest_row = self.conn.execute(
                "SELECT MAX(processed_at) FROM processed_archives"
            ).fetchone()
            if latest_row is not None and latest_row[0] is not None:
                last_processed_at = str(latest_row[0])

        pushed_entries = 0
        if self.conn is not None and self._has_table("pushed_entries"):
            row = self.conn.execute("SELECT COUNT(*) FROM pushed_entries").fetchone()
            pushed_entries = int(row[0]) if row is not None else 0

        pushed_sources = 0
        if self.conn is not None and self._has_table("pushed_sources"):
            row = self.conn.execute("SELECT COUNT(*) FROM pushed_sources").fetchone()
            pushed_sources = int(row[0]) if row is not None else 0

        tracked_threads = 0
        if self.conn is not None and self._has_table("thread_heads"):
            row = self.conn.execute("SELECT COUNT(*) FROM thread_heads").fetchone()
            tracked_threads = int(row[0]) if row is not None else 0

        return {
            "archives_complete": archives_complete,
            "archives_partial": archives_partial,
            "total_pushed_from_archives": total_pushed_from_archives,
            "pushed_entries": pushed_entries,
            "pushed_sources": pushed_sources,
            "tracked_threads": tracked_threads,
            "last_processed_at": last_processed_at,
        }

    def mark_entries_pushed(
        self,
        archive_key: str,
        entries: Sequence[ActivityEntry],
        *,
        thread_id: str | None = None,
        head: tuple[str, str] | None = None,
    ) -> None:
        if self.read_only or self.conn is None or not entries:
            return
        now = utc_now_rfc3339()
        self.conn.executemany(
            """
            INSERT INTO pushed_entries (entry_hash, archive_path, entry_time, thread_id, pushed_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(entry_hash) DO NOTHING
            """,
            [(e.entry_hash, archive_key, e.timestamp_rfc3339, e.thread_id, now) for e in entries],
        )
        source_rows = [e for e in entries if e.source_key]
        if source_rows:
            self.conn.executemany(
                """
                INSERT INTO pushed_sources (
                    source_key, entry_hash, archive_path, entry_time, thread_id, pushed_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_key) DO UPDATE SET
                    entry_hash = excluded.entry_hash,
                    archive_path = excluded.archive_path,
                    entry_time = excluded.entry_time,
                    thread_id = excluded.thread_id,
                    pushed_at = excluded.pushed_at
                """,
                [
                    (e.source_key, e.entry_hash, archive_key, e.timestamp_rfc3339, e.thread_id, now)
                    for e in source_rows
                ],
            )
        if thread_id is not None and head is not None:
            last_msg_id, last_msg_time = head
            _, existing_dt = self.get_thread_head(thread_id)
            new_dt = parse_iso_timestamp(last_msg_time)
            if existing_dt is None or new_dt is None or new_dt >= existing_dt:
                self.conn.execute(
                    """
                    INSERT INTO thread_heads (thread_id, last_msg_id, last_msg_time)
                    VALUES (?, ?, ?)
                    ON CONFLICT(thread_id) DO UPDATE SET
                        last_msg_id = excluded.last_msg_id,
                        last_msg_time = excluded.last_msg_time
                    """,
                    (thread_id, last_msg_id, last_msg_time),
                )
        self.conn.commit()


def resolve_atuin_bin(atuin_bin: str) -> str:
    return shutil.which(atuin_bin) or atuin_bin


def check_atuin_daemon(atuin_bin: str) -> tuple[bool, str]:
    resolved = resolve_atuin_bin(atuin_bin)
    try:
        proc = subprocess.run(
            [resolved, "daemon", "status"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"failed to run '{atuin_bin} daemon status': {exc}"

    output = (proc.stdout + "\n" + proc.stderr).strip()
    if proc.returncode != 0:
        return False, f"atuin daemon status exited {proc.returncode}: {output}"
    if "healthy:" in output.lower() and "false" in output.lower():
        return False, f"atuin daemon reports unhealthy: {output}"
    return True, output


def push_thread_batch(
    atuin_bin: str,
    harness: str,
    thread_id: str,
    messages: Sequence[dict[str, object]],
) -> tuple[bool, str]:
    resolved = resolve_atuin_bin(atuin_bin)
    payload = "".join(json.dumps(m, ensure_ascii=False, separators=(",", ":")) + "\n" for m in messages)
    try:
        proc = subprocess.run(
            [resolved, "threads", "push", "--harness", harness, "--session", thread_id],
            input=payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"subprocess error: {exc}"

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        return False, f"exit {proc.returncode}: {detail[:500]}"
    return True, proc.stdout.strip()


def should_skip_archive(
    store: StateStore,
    archive_path: Path,
    archive_key: str,
    *,
    force: bool,
) -> tuple[bool, int, int, str | None]:
    """Return (skip, size_bytes, mtime_ns, precomputed_sha256)."""
    stat = archive_path.stat()
    size_bytes = stat.st_size
    mtime_ns = stat.st_mtime_ns
    if force:
        return False, size_bytes, mtime_ns, None

    rec = store.get_archive_record(archive_key)
    if rec is None or rec["status"] != "complete":
        return False, size_bytes, mtime_ns, None

    if rec["size_bytes"] == size_bytes and rec["mtime_ns"] == mtime_ns:
        return True, size_bytes, mtime_ns, rec["sha256"]

    if rec["size_bytes"] == size_bytes:
        digest = compute_sha256(archive_path)
        if rec["sha256"] == digest:
            store.update_archive_mtime(archive_key, mtime_ns)
            return True, size_bytes, mtime_ns, digest
        return False, size_bytes, mtime_ns, digest

    return False, size_bytes, mtime_ns, None


def group_entries_by_thread(entries: Sequence[ActivityEntry]) -> list[tuple[str, list[ActivityEntry]]]:
    grouped: dict[str, list[ActivityEntry]] = {}
    for entry in entries:
        grouped.setdefault(entry.thread_id, []).append(entry)
    return sorted(grouped.items(), key=lambda item: (item[1][0].timestamp_dt, item[0]))


def process_archive(
    archive_path: Path,
    *,
    store: StateStore,
    args: argparse.Namespace,
    summary: RunSummary,
    is_direct_file: bool,
    remaining_limit: int | None,
    daemon_checked: list[bool],
) -> int | None:
    """Process one archive and return the updated remaining_limit."""
    summary.archives_seen += 1
    archive_key = str(archive_path.resolve())

    try:
        skip, size_bytes, mtime_ns, pre_sha = should_skip_archive(
            store, archive_path, archive_key, force=args.force
        )
    except OSError as exc:
        msg = f"cannot stat archive {archive_path}: {exc}"
        if is_direct_file:
            LOGGER.error("%s", msg)
            summary.archives_failed += 1
            summary.errors.append(msg)
        else:
            LOGGER.warning("%s (leaving unmarked for retry)", msg)
        return remaining_limit

    if skip:
        summary.archives_skipped += 1
        LOGGER.info("skip already processed archive: %s", archive_path.name)
        return remaining_limit

    enabled_sources = (
        {"gemini-apps", "ai-mode"} if args.sources == "all" else {args.sources}
    )

    try:
        sources_loaded = load_activity_sources(archive_path, enabled_sources=enabled_sources)
    except (zipfile.BadZipFile, EOFError, PermissionError, OSError) as exc:
        msg = f"failed to read archive {archive_path}: {exc}"
        if is_direct_file:
            LOGGER.error("%s", msg)
            summary.archives_failed += 1
            summary.errors.append(msg)
        else:
            LOGGER.warning("%s (leaving unmarked for retry)", msg)
        return remaining_limit
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        msg = f"invalid JSON in {archive_path}: {exc}"
        LOGGER.error("%s", msg)
        summary.archives_failed += 1
        summary.errors.append(msg)
        return remaining_limit

    if not sources_loaded:
        LOGGER.info(
            "no matching MyActivity.json (sources=%s) in %s; marking complete (0 entries)",
            args.sources,
            archive_path.name,
        )
        summary.archives_no_gemini += 1
        summary.archives_processed += 1
        if not args.dry_run:
            sha = pre_sha or compute_sha256(archive_path)
            store.mark_archive(
                archive_key=archive_key,
                sha256=sha,
                size_bytes=size_bytes,
                mtime_ns=mtime_ns,
                entry_count=0,
                pushed_count=0,
                failed_count=0,
                status="complete",
            )
        return remaining_limit

    all_entries: list[ActivityEntry] = []
    for source_kind, member_label, raw_data in sources_loaded:
        try:
            member_entries, stats = parse_activity_entries(
                raw_data, grouping=args.grouping, source=source_kind
            )
        except ValueError as exc:
            msg = f"invalid activity schema in {archive_path} ({member_label}): {exc}"
            LOGGER.error("%s", msg)
            summary.archives_failed += 1
            summary.errors.append(msg)
            return remaining_limit

        summary.non_gemini += stats.non_gemini
        summary.skipped_non_prompt += stats.skipped_non_prompt
        summary.malformed += stats.malformed

        LOGGER.info(
            "parsed %s (%s, source=%s): raw=%d accepted=%d non_gemini=%d non_prompt=%d malformed=%d dup_in_archive=%d",
            archive_path.name,
            member_label,
            source_kind,
            stats.total_raw,
            stats.accepted,
            stats.non_gemini,
            stats.skipped_non_prompt,
            stats.malformed,
            stats.duplicate_in_archive,
        )
        all_entries.extend(member_entries)

    all_entries.sort(
        key=lambda e: (
            e.timestamp_dt,
            1 if (not e.prompt and e.response.startswith("[Canvas: ")) else 0,
            e.source,
            e.entry_hash,
        )
    )
    entries: list[ActivityEntry] = []
    seen_hashes: set[str] = set()
    for entry in all_entries:
        if entry.entry_hash in seen_hashes:
            continue
        seen_hashes.add(entry.entry_hash)
        entries.append(entry)

    summary.entries_parsed += len(entries)

    if args.repush:
        pending = entries
        skipped_existing = 0
    else:
        existing_hashes = store.get_existing_entry_hashes(e.entry_hash for e in entries)
        existing_source_keys = store.get_existing_source_keys(
            e.source_key for e in entries if e.source_key
        )
        if not args.dry_run:
            missing_sources = [
                e
                for e in entries
                if e.entry_hash in existing_hashes
                and e.source_key
                and e.source_key not in existing_source_keys
            ]
            if missing_sources:
                store.record_source_keys(archive_key, missing_sources)
        pending = [
            e
            for e in entries
            if e.entry_hash not in existing_hashes
            and (not e.source_key or e.source_key not in existing_source_keys)
        ]
        skipped_existing = len(entries) - len(pending)

    summary.entries_skipped_existing += skipped_existing

    truncated_by_limit = False
    if remaining_limit is not None and len(pending) > remaining_limit:
        pending = pending[:remaining_limit]
        truncated_by_limit = True

    batches = group_entries_by_thread(pending)

    if args.dry_run:
        summary.archives_processed += 1
        for thread_id, thread_entries in batches:
            include_title = (
                thread_entries[0].title_mode == "day"
                or not store.thread_exists(thread_id)
            )
            initial_parent: str | None = None
            initial_last_dt: datetime | None = None
            if not args.repush:
                head_id, head_dt = store.get_thread_head(thread_id)
                if head_id is not None and head_dt is not None and thread_entries[0].timestamp_dt > head_dt:
                    initial_parent, initial_last_dt = head_id, head_dt
            messages = build_session_messages(
                thread_entries,
                include_title=include_title,
                initial_parent=initial_parent,
                initial_last_dt=initial_last_dt,
            )
            summary.entries_would_push += len(thread_entries)
            summary.record_thread(
                thread_id=thread_id,
                harness=args.harness,
                entries=len(thread_entries),
                messages=len(messages),
                title=thread_entries[0].title,
                status="dry_run",
            )
            if not args.json:
                print(
                    f"[dry-run] thread={thread_id} harness={args.harness} "
                    f"entries={len(thread_entries)} msgs={len(messages)} "
                    f"title={thread_entries[0].title!r}"
                )
        if remaining_limit is not None:
            remaining_limit = max(0, remaining_limit - len(pending))
        if truncated_by_limit:
            summary.archives_limited += 1
        return remaining_limit

    if args.mark_seen:
        for thread_id, thread_entries in batches:
            store.mark_entries_pushed(archive_key, thread_entries)
            summary.entries_marked_seen += len(thread_entries)
            summary.record_thread(
                thread_id=thread_id,
                harness=args.harness,
                entries=len(thread_entries),
                messages=0,
                title=thread_entries[0].title,
                status="marked_seen",
            )
            LOGGER.info(
                "marked seen thread=%s entries=%d (no atuin push)",
                thread_id,
                len(thread_entries),
            )
        if remaining_limit is not None:
            remaining_limit = max(0, remaining_limit - len(pending))
        summary.archives_processed += 1
        if truncated_by_limit:
            summary.archives_limited += 1
            LOGGER.info(
                "reached --limit mid-archive for %s; leaving archive unmarked so next run resumes",
                archive_path.name,
            )
        else:
            sha = pre_sha or compute_sha256(archive_path)
            store.mark_archive(
                archive_key=archive_key,
                sha256=sha,
                size_bytes=size_bytes,
                mtime_ns=mtime_ns,
                entry_count=len(entries),
                pushed_count=0,
                failed_count=0,
                status="complete",
            )
        return remaining_limit

    if pending and not daemon_checked[0]:
        ok, detail = check_atuin_daemon(args.atuin_bin)
        if not ok:
            LOGGER.error("Atuin daemon preflight failed: %s", detail)
            summary.errors.append(detail)
            summary.archives_failed += 1
            return 0 if remaining_limit is not None else None
        daemon_checked[0] = True

    archive_pushed = 0
    archive_failed = 0
    for thread_id, thread_entries in batches:
        include_title = (
            thread_entries[0].title_mode == "day"
            or not store.thread_exists(thread_id)
        )
        initial_parent = None
        initial_last_dt = None
        if not args.repush:
            head_id, head_dt = store.get_thread_head(thread_id)
            if head_id is not None and head_dt is not None and thread_entries[0].timestamp_dt > head_dt:
                initial_parent, initial_last_dt = head_id, head_dt
        messages = build_session_messages(
            thread_entries,
            include_title=include_title,
            initial_parent=initial_parent,
            initial_last_dt=initial_last_dt,
        )
        ok, detail = push_thread_batch(args.atuin_bin, args.harness, thread_id, messages)
        if ok:
            head = (
                (str(messages[-1]["id"]), str(messages[-1]["time"]))
                if messages
                else None
            )
            store.mark_entries_pushed(
                archive_key,
                thread_entries,
                thread_id=thread_id,
                head=head,
            )
            archive_pushed += len(thread_entries)
            summary.entries_pushed += len(thread_entries)
            summary.threads_pushed += 1
            summary.record_thread(
                thread_id=thread_id,
                harness=args.harness,
                entries=len(thread_entries),
                messages=len(messages),
                title=thread_entries[0].title,
                status="pushed",
            )
            LOGGER.info(
                "pushed thread=%s harness=%s entries=%d msgs=%d (%s)",
                thread_id,
                args.harness,
                len(thread_entries),
                len(messages),
                detail,
            )
        else:
            archive_failed += len(thread_entries)
            summary.entries_failed += len(thread_entries)
            summary.threads_failed += 1
            summary.record_thread(
                thread_id=thread_id,
                harness=args.harness,
                entries=len(thread_entries),
                messages=len(messages),
                title=thread_entries[0].title,
                status="failed",
            )
            msg = f"failed to push thread={thread_id} from {archive_path.name}: {detail}"
            LOGGER.error("%s", msg)
            summary.errors.append(msg)

    if remaining_limit is not None:
        remaining_limit = max(0, remaining_limit - len(pending))

    summary.archives_processed += 1
    if archive_failed > 0:
        summary.archives_partial += 1
        sha = pre_sha or compute_sha256(archive_path)
        store.mark_archive(
            archive_key=archive_key,
            sha256=sha,
            size_bytes=size_bytes,
            mtime_ns=mtime_ns,
            entry_count=len(entries),
            pushed_count=archive_pushed,
            failed_count=archive_failed,
            status="partial",
        )
    elif truncated_by_limit:
        summary.archives_limited += 1
        LOGGER.info(
            "reached --limit mid-archive for %s; leaving archive unmarked so next run resumes",
            archive_path.name,
        )
    else:
        sha = pre_sha or compute_sha256(archive_path)
        store.mark_archive(
            archive_key=archive_key,
            sha256=sha,
            size_bytes=size_bytes,
            mtime_ns=mtime_ns,
            entry_count=len(entries),
            pushed_count=archive_pushed,
            failed_count=0,
            status="complete",
        )

    return remaining_limit


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Ingest Google Takeout My Activity (Gemini Apps & AI Mode) into Atuin threads."
    )
    parser.add_argument(
        "--watch-dir",
        type=Path,
        default=default_watch_dir(),
        help="Directory containing takeout-*.zip archives (default: %(default)s)",
    )
    parser.add_argument(
        "--file",
        type=Path,
        default=None,
        help="Ingest a single .zip or MyActivity.json file directly (overrides --watch-dir)",
    )
    parser.add_argument(
        "--state-db",
        type=Path,
        default=default_state_db(),
        help="Path to SQLite state database (default: %(default)s)",
    )
    parser.add_argument(
        "--log-dir",
        type=Path,
        default=None,
        help="Directory for rotating ingest.log (default: <state-db-dir>/logs)",
    )
    parser.add_argument(
        "--no-log-file",
        action="store_true",
        help="Disable writing rotating log file",
    )
    parser.add_argument(
        "--harness",
        default=os.environ.get("ATUIN_GEMINI_HARNESS", DEFAULT_HARNESS),
        help="Atuin --harness value for pushes (default: %(default)s)",
    )
    parser.add_argument(
        "--grouping",
        choices=("auto", "day", "turn"),
        default=os.environ.get("ATUIN_GEMINI_GROUPING", DEFAULT_GROUPING),
        help="Thread grouping strategy (default: %(default)s)",
    )
    parser.add_argument(
        "--sources",
        choices=("all", "gemini-apps", "ai-mode"),
        default=os.environ.get("ATUIN_GEMINI_SOURCES", DEFAULT_SOURCES),
        help="My Activity sources to ingest (default: %(default)s)",
    )
    parser.add_argument(
        "--atuin-bin",
        default=os.environ.get("ATUIN_BIN", "atuin"),
        help="Path or command name for atuin CLI (default: %(default)s)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Parse and deduplicate without mutating state.db, writing logs, or calling atuin",
    )
    parser.add_argument(
        "--limit",
        type=_positive_int,
        default=None,
        help="Maximum number of unpushed entries to process in this run",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-inspect archives already marked complete in processed_archives",
    )
    parser.add_argument(
        "--repush",
        action="store_true",
        help="Ignore pushed_entries deduplication and rely on Atuin's message id dedup",
    )
    parser.add_argument(
        "--mark-seen",
        action="store_true",
        help="Record entries as seen in state.db (pushed_entries and pushed_sources) without calling atuin",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Inspect watch directory and state.db read-only without modifying state or calling atuin",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit one structured JSON object to stdout (logs remain on stderr)",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Emit INFO progress logs to stderr",
    )
    return parser


def _build_run_payload(
    *,
    mode: str,
    ok: bool,
    target: str,
    state_db: Path,
    args: argparse.Namespace,
    summary: RunSummary,
) -> dict[str, object]:
    return {
        "mode": mode,
        "ok": ok,
        "target": target,
        "state_db": str(state_db),
        "harness": args.harness,
        "grouping": args.grouping,
        "sources": args.sources,
        "archives_seen": summary.archives_seen,
        "archives_skipped": summary.archives_skipped,
        "archives_processed": summary.archives_processed,
        "archives_no_gemini": summary.archives_no_gemini,
        "archives_partial": summary.archives_partial,
        "archives_failed": summary.archives_failed,
        "archives_limited": summary.archives_limited,
        "entries_parsed": summary.entries_parsed,
        "entries_skipped_existing": summary.entries_skipped_existing,
        "entries_would_push": summary.entries_would_push,
        "entries_marked_seen": summary.entries_marked_seen,
        "entries_pushed": summary.entries_pushed,
        "entries_failed": summary.entries_failed,
        "threads_pushed": summary.threads_pushed,
        "threads_failed": summary.threads_failed,
        "non_gemini": summary.non_gemini,
        "skipped_non_prompt": summary.skipped_non_prompt,
        "malformed": summary.malformed,
        "threads": summary.threads,
        "threads_truncated": summary.threads_truncated,
        "errors": summary.errors,
    }


def _emit_json(payload: dict[str, object]) -> None:
    print(json.dumps(payload, ensure_ascii=False))


def _run_status(args: argparse.Namespace) -> int:
    errors: list[str] = []
    watch_dir = args.watch_dir
    watch_dir_exists = watch_dir.exists() and watch_dir.is_dir()
    archives_in_watch_dir = 0
    if watch_dir.exists():
        try:
            archives_in_watch_dir = len(discover_archives(watch_dir))
        except OSError as exc:
            msg = f"failed to scan watch dir {watch_dir}: {exc}"
            LOGGER.error("%s", msg)
            errors.append(msg)

    state_db = args.state_db
    state_db_exists = state_db.exists()
    counts: dict[str, object] = {
        "archives_complete": 0,
        "archives_partial": 0,
        "total_pushed_from_archives": 0,
        "pushed_entries": 0,
        "pushed_sources": 0,
        "tracked_threads": 0,
        "last_processed_at": None,
    }
    try:
        with StateStore(state_db, read_only=True) as store:
            counts = store.get_status_counts()
    except sqlite3.Error as exc:
        msg = f"failed to read state db {state_db}: {exc}"
        LOGGER.error("%s", msg)
        errors.append(msg)

    ok = len(errors) == 0
    payload: dict[str, object] = {
        "mode": "status",
        "ok": ok,
        "watch_dir": str(watch_dir),
        "watch_dir_exists": watch_dir_exists,
        "archives_in_watch_dir": archives_in_watch_dir,
        "state_db": str(state_db),
        "state_db_exists": state_db_exists,
        **counts,
        "errors": errors,
    }
    if args.json:
        _emit_json(payload)
    else:
        print(
            f"watch_dir={watch_dir} exists={watch_dir_exists} archives={archives_in_watch_dir}"
        )
        print(
            f"state_db={state_db} exists={state_db_exists} "
            f"complete={counts['archives_complete']} partial={counts['archives_partial']} "
            f"pushed_from_archives={counts['total_pushed_from_archives']} "
            f"pushed_entries={counts['pushed_entries']} "
            f"pushed_sources={counts['pushed_sources']} "
            f"tracked_threads={counts['tracked_threads']} "
            f"last_processed_at={counts['last_processed_at']}"
        )
        for err in errors:
            print(f"error: {err}")
    return 0 if ok else 1


def run(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    log_dir = args.log_dir if args.log_dir is not None else default_log_dir(args.state_db)
    configure_logging(
        log_dir,
        verbose=args.verbose,
        dry_run=(args.dry_run or args.status),
        no_log_file=(args.no_log_file or args.status),
    )

    is_direct_file = args.file is not None
    target = str(args.file if is_direct_file else args.watch_dir)
    mode = "status" if args.status else ("dry_run" if args.dry_run else ("mark_seen" if args.mark_seen else "ingest"))
    summary = RunSummary()

    if args.status and (args.mark_seen or args.repush):
        msg = "--status cannot be combined with --mark-seen or --repush"
        LOGGER.error("%s", msg)
        summary.errors.append(msg)
        if args.json:
            _emit_json(
                {
                    "mode": "status",
                    "ok": False,
                    "watch_dir": str(args.watch_dir),
                    "watch_dir_exists": False,
                    "archives_in_watch_dir": 0,
                    "state_db": str(args.state_db),
                    "state_db_exists": args.state_db.exists(),
                    "archives_complete": 0,
                    "archives_partial": 0,
                    "total_pushed_from_archives": 0,
                    "pushed_entries": 0,
                    "pushed_sources": 0,
                    "tracked_threads": 0,
                    "last_processed_at": None,
                    "errors": summary.errors,
                }
            )
        return 2

    if args.mark_seen and (args.dry_run or args.repush):
        msg = "--mark-seen cannot be combined with --dry-run or --repush"
        LOGGER.error("%s", msg)
        summary.errors.append(msg)
        if args.json:
            _emit_json(
                _build_run_payload(
                    mode=mode,
                    ok=False,
                    target=target,
                    state_db=args.state_db,
                    args=args,
                    summary=summary,
                )
            )
        return 2

    if args.status:
        return _run_status(args)

    if is_direct_file:
        if not args.file.exists():
            msg = f"file not found: {args.file}"
            LOGGER.error("%s", msg)
            summary.errors.append(msg)
            summary.archives_failed += 1
            if args.json:
                _emit_json(
                    _build_run_payload(
                        mode=mode,
                        ok=False,
                        target=target,
                        state_db=args.state_db,
                        args=args,
                        summary=summary,
                    )
                )
            return 1
        archives = [args.file]
    else:
        try:
            archives = discover_archives(args.watch_dir)
        except OSError as exc:
            msg = f"failed to scan watch dir {args.watch_dir}: {exc}"
            LOGGER.error("%s", msg)
            summary.errors.append(msg)
            summary.archives_failed += 1
            if args.json:
                _emit_json(
                    _build_run_payload(
                        mode=mode,
                        ok=False,
                        target=target,
                        state_db=args.state_db,
                        args=args,
                        summary=summary,
                    )
                )
            return 1

    if not archives:
        LOGGER.info("no archives found; nothing to do")
        if args.json:
            _emit_json(
                _build_run_payload(
                    mode=mode,
                    ok=True,
                    target=target,
                    state_db=args.state_db,
                    args=args,
                    summary=summary,
                )
            )
        return 0

    remaining_limit: int | None = args.limit
    daemon_checked = [False]

    with StateStore(args.state_db, read_only=args.dry_run) as store:
        for archive_path in archives:
            if remaining_limit is not None and remaining_limit <= 0:
                break
            remaining_limit = process_archive(
                archive_path,
                store=store,
                args=args,
                summary=summary,
                is_direct_file=is_direct_file,
                remaining_limit=remaining_limit,
                daemon_checked=daemon_checked,
            )
            if daemon_checked[0] is False and summary.archives_failed > 0 and summary.errors:
                # Stop early if daemon preflight failed.
                if "daemon" in summary.errors[-1].lower():
                    break

    ok = not (
        summary.archives_failed > 0
        or summary.archives_partial > 0
        or summary.entries_failed > 0
    )

    if args.json:
        _emit_json(
            _build_run_payload(
                mode=mode,
                ok=ok,
                target=target,
                state_db=args.state_db,
                args=args,
                summary=summary,
            )
        )
    elif args.dry_run:
        print(
            f"[dry-run] archives_seen={summary.archives_seen} "
            f"skipped={summary.archives_skipped} parsed={summary.entries_parsed} "
            f"already_pushed={summary.entries_skipped_existing} "
            f"would_push={summary.entries_would_push} "
            f"non_gemini={summary.non_gemini} non_prompt={summary.skipped_non_prompt} "
            f"malformed={summary.malformed}"
        )
    else:
        LOGGER.info(
            "done archives_seen=%d skipped=%d processed=%d no_gemini=%d partial=%d "
            "failed=%d pushed=%d marked_seen=%d entry_failures=%d threads_pushed=%d threads_failed=%d "
            "already_pushed=%d non_gemini=%d non_prompt=%d malformed=%d",
            summary.archives_seen,
            summary.archives_skipped,
            summary.archives_processed,
            summary.archives_no_gemini,
            summary.archives_partial,
            summary.archives_failed,
            summary.entries_pushed,
            summary.entries_marked_seen,
            summary.entries_failed,
            summary.threads_pushed,
            summary.threads_failed,
            summary.entries_skipped_existing,
            summary.non_gemini,
            summary.skipped_non_prompt,
            summary.malformed,
        )

    return 0 if ok else 1


def main() -> int:
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
