#!/usr/bin/env python3
"""Unit tests for import_gemini_threads.py."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import stat
import sys
import tempfile
import textwrap
import unittest
from unittest import mock
import zipfile
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import import_gemini_threads as ing  # noqa: E402

ALLOWED_TOP_LEVEL_KEYS = {
    "v",
    "id",
    "parent",
    "role",
    "time",
    "content",
    "cwd",
    "branch",
    "model",
    "provider",
    "turn",
    "usage",
    "stop",
    "title",
    "parent_session",
    "parent_kind",
}
ALLOWED_ROLES = {"user", "assistant", "system", "tool"}
ALLOWED_TITLE_SOURCES = {"summary", "generated", "named", "agent"}


def assert_valid_pushed_message(tc: unittest.TestCase, msg: dict) -> None:
    tc.assertIsInstance(msg, dict)
    tc.assertEqual(msg.get("v"), 1)
    tc.assertIn(msg.get("role"), ALLOWED_ROLES)
    extra = set(msg.keys()) - ALLOWED_TOP_LEVEL_KEYS
    tc.assertEqual(extra, set(), f"unexpected top-level keys: {extra}")
    for k, v in msg.items():
        tc.assertIsNotNone(v, f"key {k!r} must not be None")

    if "time" in msg:
        ts = msg["time"]
        tc.assertIsInstance(ts, str)
        tc.assertTrue(ts.endswith("Z"), f"expected UTC RFC 3339 timestamp: {ts!r}")
        datetime.fromisoformat(ts[:-1] + "+00:00")

    content = msg.get("content", [])
    tc.assertIsInstance(content, list)
    for block in content:
        tc.assertIsInstance(block, dict)
        btype = block.get("type")
        tc.assertEqual(btype, "text")
        tc.assertEqual(set(block.keys()), {"type", "text"})
        tc.assertIsInstance(block["text"], str)

    if "title" in msg:
        title = msg["title"]
        tc.assertIsInstance(title, dict)
        tc.assertEqual(set(title.keys()), {"text", "source"})
        tc.assertIsInstance(title["text"], str)
        tc.assertIn(title["source"], ALLOWED_TITLE_SOURCES)


def make_takeout_zip(
    path: Path,
    items: list | dict | str,
    *,
    member: str = "Takeout/My Activity/Gemini Apps/MyActivity.json",
) -> Path:
    payload = items if isinstance(items, str) else json.dumps(items, ensure_ascii=False)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(member, payload.encode("utf-8"))
    return path


class FakeAtuin:
    """Cross-platform fake `atuin` binary recording calls and NDJSON payloads."""

    def __init__(self, tmp: Path) -> None:
        self.trace_path = tmp / "atuin-trace.jsonl"
        self.config_path = tmp / "atuin-config.json"
        self.recorder = tmp / "fake_atuin.py"
        self.config_path.write_text(
            json.dumps({"daemon_ok": True, "fail_sessions": [], "fail_calls": []}),
            encoding="utf-8",
        )
        self.recorder.write_text(
            textwrap.dedent(
                """\
                import json, os, sys
                from pathlib import Path

                trace = Path(os.environ["FAKE_ATUIN_TRACE"])
                cfg = json.loads(Path(os.environ["FAKE_ATUIN_CONFIG"]).read_text(encoding="utf-8"))
                args = sys.argv[1:]

                if args[:2] == ["daemon", "status"]:
                    ok = cfg.get("daemon_ok", True)
                    with trace.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({"cmd": "daemon_status", "args": args, "ok": ok}) + "\\n")
                    if ok:
                        print("Daemon running\\n  Healthy:  true")
                        raise SystemExit(0)
                    print("Daemon not running", file=sys.stderr)
                    raise SystemExit(1)

                if args[:2] == ["threads", "push"]:
                    harness = args[args.index("--harness") + 1] if "--harness" in args else None
                    session = args[args.index("--session") + 1] if "--session" in args else None
                    raw = sys.stdin.read()
                    lines = [json.loads(line) for line in raw.splitlines() if line.strip()]
                    call_num = 1
                    if trace.exists():
                        prior = [json.loads(l) for l in trace.read_text(encoding="utf-8").splitlines() if l.strip()]
                        call_num = sum(1 for r in prior if r.get("cmd") == "push") + 1
                    fail = (session in cfg.get("fail_sessions", [])) or (call_num in cfg.get("fail_calls", []))
                    with trace.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({
                            "cmd": "push",
                            "harness": harness,
                            "session": session,
                            "messages": lines,
                            "failed": fail,
                        }) + "\\n")
                    if fail:
                        print(f"simulated failure for {session}", file=sys.stderr)
                        raise SystemExit(1)
                    print(f"pushed {len(lines)}, already had 0")
                    raise SystemExit(0)

                print(f"unexpected args: {args}", file=sys.stderr)
                raise SystemExit(2)
                """
            ),
            encoding="utf-8",
        )

        if os.name == "nt":
            self.bin_path = tmp / "fake_atuin.cmd"
            self.bin_path.write_text(
                f'@echo off\r\n"{sys.executable}" "{self.recorder}" %*\r\n',
                encoding="utf-8",
            )
        else:
            self.bin_path = tmp / "fake_atuin"
            self.bin_path.write_text(
                f'#!/usr/bin/env bash\nexec "{sys.executable}" "{self.recorder}" "$@"\n',
                encoding="utf-8",
            )
            self.bin_path.chmod(self.bin_path.stat().st_mode | stat.S_IEXEC)

        self._prev_env = {
            "FAKE_ATUIN_TRACE": os.environ.get("FAKE_ATUIN_TRACE"),
            "FAKE_ATUIN_CONFIG": os.environ.get("FAKE_ATUIN_CONFIG"),
        }
        os.environ["FAKE_ATUIN_TRACE"] = str(self.trace_path)
        os.environ["FAKE_ATUIN_CONFIG"] = str(self.config_path)

    def configure(
        self,
        *,
        daemon_ok: bool = True,
        fail_sessions: list[str] | None = None,
        fail_calls: list[int] | None = None,
    ) -> None:
        self.config_path.write_text(
            json.dumps(
                {
                    "daemon_ok": daemon_ok,
                    "fail_sessions": fail_sessions or [],
                    "fail_calls": fail_calls or [],
                }
            ),
            encoding="utf-8",
        )

    def read_trace(self) -> list[dict]:
        if not self.trace_path.exists():
            return []
        return [
            json.loads(line)
            for line in self.trace_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def reset_trace(self) -> None:
        if self.trace_path.exists():
            self.trace_path.unlink()

    def close(self) -> None:
        for key, prev in self._prev_env.items():
            if prev is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev


class TestGeminiThreadsIngestor(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.watch_dir = self.tmp / "Takeout"
        self.watch_dir.mkdir()
        self.state_db = self.tmp / "state" / "state.db"
        self.log_dir = self.tmp / "logs"
        self.atuin = FakeAtuin(self.tmp)

    def tearDown(self) -> None:
        self.atuin.close()
        self._tmp.cleanup()

    def _run_cli(self, *extra: str) -> int:
        argv = [
            "--state-db",
            str(self.state_db),
            "--log-dir",
            str(self.log_dir),
            "--atuin-bin",
            str(self.atuin.bin_path),
            "--no-log-file",
            *extra,
        ]
        return ing.run(argv)

    def _query_db(self, sql: str, params: tuple = ()) -> list[tuple]:
        con = sqlite3.connect(self.state_db)
        try:
            return con.execute(sql, params).fetchall()
        finally:
            con.close()

    def test_synthetic_zip_parsing_html_code_filtering_and_schema(self) -> None:
        items = [
            # Newer entry first (Takeout is newest-first)
            {
                "header": "Gemini Apps",
                "title": "Prompted Explain list & dict comprehensions",
                "titleUrl": "https://gemini.google.com/app/abc123def456",
                "time": "2026-12-10T15:05:00Z",
                "safeHtmlItem": [
                    {
                        "html": (
                            "<h3>Examples</h3>"
                            "<p>Use <code>x &lt; 5 &amp; y &gt; 0</code> and see "
                            '<a href="https://example.com/docs">Docs</a>.</p>'
                            '<pre><code class="language-python">'
                            "def squares(n):\n    return [i * i for i in range(n)]\n\n    # indented\n"
                            "</code></pre>"
                            "<ul><li>First</li><li>Second</li></ul>"
                        )
                    }
                ],
                "attachedFiles": ["notes.txt"],
            },
            # Earlier entry with no URL -> day bucket fallback, missing safeHtmlItem -> description fallback
            {
                "products": ["Gemini Apps"],
                "title": "Prompted Quick question\nwith two lines",
                "time": "2026-12-10T14:00:00Z",
                "description": "Plain &amp; simple answer.",
            },
            # Non-Gemini entry should be ignored
            {
                "header": "Search",
                "title": "Searched for python zipfile",
                "time": "2026-12-10T13:00:00Z",
            },
            # Housekeeping non-prompt entry without response should be ignored
            {
                "header": "Gemini Apps",
                "title": "Gave feedback on a response",
                "time": "2026-12-10T13:30:00Z",
            },
            # Malformed: invalid timestamp
            {
                "header": "Gemini Apps",
                "title": "Prompted Broken time",
                "time": "not-a-timestamp",
            },
            # Malformed: non-dict entry
            "oops-not-a-dict",
        ]
        zip_path = make_takeout_zip(self.watch_dir / "takeout-20261210T160000Z-001.zip", items)

        rc = self._run_cli("--watch-dir", str(self.watch_dir))
        self.assertEqual(rc, 0)

        trace = self.atuin.read_trace()
        pushes = [r for r in trace if r["cmd"] == "push"]
        self.assertEqual(len(pushes), 2)

        # Ordered chronologically: day-bucketed 14:00 entry first, URL-grouped 15:05 entry second
        self.assertEqual(pushes[0]["harness"], "antigravity")
        self.assertEqual(pushes[0]["session"], "gemini-app-day-2026-12-10")
        self.assertEqual(pushes[1]["session"], "gemini-app-abc123def456")

        for push in pushes:
            for msg in push["messages"]:
                assert_valid_pushed_message(self, msg)

        # Day bucket messages
        day_msgs = pushes[0]["messages"]
        self.assertEqual(len(day_msgs), 2)
        self.assertEqual(day_msgs[0]["role"], "user")
        self.assertEqual(day_msgs[0]["content"][0]["text"], "Quick question\nwith two lines")
        self.assertEqual(day_msgs[0]["title"], {"text": "Gemini Apps 2026-12-10", "source": "summary"})
        self.assertEqual(day_msgs[1]["role"], "assistant")
        self.assertEqual(day_msgs[1]["parent"], day_msgs[0]["id"])
        self.assertEqual(day_msgs[1]["time"], "2026-12-10T14:00:00.001Z")
        self.assertEqual(day_msgs[1]["content"][0]["text"], "Plain & simple answer.")

        # URL-grouped messages: check HTML entity decoding, code block preservation, attachment
        conv_msgs = pushes[1]["messages"]
        self.assertEqual(len(conv_msgs), 2)
        self.assertIn("[Attachment: notes.txt]", conv_msgs[0]["content"][0]["text"])
        asst_text = conv_msgs[1]["content"][0]["text"]
        self.assertIn("### Examples", asst_text)
        self.assertIn("`x < 5 & y > 0`", asst_text)
        self.assertIn("[Docs](https://example.com/docs)", asst_text)
        self.assertIn("```python\ndef squares(n):\n    return [i * i for i in range(n)]\n\n    # indented\n```", asst_text)
        self.assertIn("- First\n- Second", asst_text)

        self.assertEqual(len(self._query_db("SELECT entry_hash FROM pushed_entries")), 2)
        arch_rows = self._query_db(
            "SELECT status, entry_count, pushed_count, failed_count FROM processed_archives WHERE archive_path = ?",
            (str(zip_path.resolve()),),
        )
        self.assertEqual(arch_rows, [("complete", 2, 2, 0)])

    def test_idempotent_rerun_pushes_zero_and_skips_atuin(self) -> None:
        items = [
            {
                "header": "Gemini Apps",
                "title": "Prompted Hello world",
                "titleUrl": "https://gemini.google.com/app/thread001",
                "time": "2026-12-11T10:00:00Z",
                "safeHtmlItem": [{"html": "<p>Hi there!</p>"}],
            }
        ]
        make_takeout_zip(self.watch_dir / "takeout-20261211T100000Z-001.zip", items)

        self.assertEqual(self._run_cli("--watch-dir", str(self.watch_dir)), 0)
        self.assertEqual(len([r for r in self.atuin.read_trace() if r["cmd"] == "push"]), 1)

        self.atuin.reset_trace()
        self.assertEqual(self._run_cli("--watch-dir", str(self.watch_dir)), 0)
        self.assertEqual(self.atuin.read_trace(), [])

    def test_overlapping_snapshots_push_only_new_entries(self) -> None:
        shared_url = {
            "header": "Gemini Apps",
            "title": "Prompted Shared URL turn",
            "titleUrl": "https://gemini.google.com/app/sharedconv1",
            "time": "2026-12-01T10:00:00Z",
            "safeHtmlItem": [{"html": "<p>Shared response 1</p>"}],
        }
        shared_day = {
            "header": "Gemini Apps",
            "title": "Prompted Shared day turn",
            "time": "2026-12-01T11:00:00Z",
            "safeHtmlItem": [{"html": "<p>Shared response 2</p>"}],
        }
        new_url = {
            "header": "Gemini Apps",
            "title": "Prompted Follow up URL turn",
            "titleUrl": "https://gemini.google.com/app/sharedconv1",
            "time": "2026-12-01T12:00:00Z",
            "safeHtmlItem": [{"html": "<p>New response 3</p>"}],
        }
        new_day = {
            "header": "Gemini Apps",
            "title": "Prompted New day turn",
            "time": "2026-12-01T13:00:00Z",
            "safeHtmlItem": [{"html": "<p>New response 4</p>"}],
        }

        make_takeout_zip(
            self.watch_dir / "takeout-20261201T115900Z-001.zip",
            [shared_day, shared_url],
        )
        self.assertEqual(self._run_cli("--watch-dir", str(self.watch_dir)), 0)
        self.assertEqual(len(self._query_db("SELECT entry_hash FROM pushed_entries")), 2)
        s1_pushes = [r for r in self.atuin.read_trace() if r["cmd"] == "push"]
        s1_by_session = {p["session"]: p["messages"] for p in s1_pushes}
        conv1_last_asst_id = s1_by_session["gemini-app-sharedconv1"][-1]["id"]

        self.atuin.reset_trace()
        make_takeout_zip(
            self.watch_dir / "takeout-20261202T120000Z-001.zip",
            [new_day, new_url, shared_day, shared_url],
        )
        self.assertEqual(self._run_cli("--watch-dir", str(self.watch_dir)), 0)

        pushes = [r for r in self.atuin.read_trace() if r["cmd"] == "push"]
        self.assertEqual(len(pushes), 2)
        by_session = {p["session"]: p["messages"] for p in pushes}
        self.assertEqual(set(by_session.keys()), {"gemini-app-sharedconv1", "gemini-app-day-2026-12-01"})

        # Only 2 msgs (1 new entry) per session
        self.assertEqual(len(by_session["gemini-app-sharedconv1"]), 2)
        # Incremental append chains onto the previous snapshot's last assistant message
        self.assertEqual(by_session["gemini-app-sharedconv1"][0].get("parent"), conv1_last_asst_id)
        # Existing conversation thread should NOT overwrite its title on incremental append
        self.assertNotIn("title", by_session["gemini-app-sharedconv1"][0])
        # Day-bucketed thread keeps its stable date title
        self.assertEqual(len(by_session["gemini-app-day-2026-12-01"]), 2)
        self.assertEqual(
            by_session["gemini-app-day-2026-12-01"][0]["title"],
            {"text": "Gemini Apps 2026-12-01", "source": "summary"},
        )
        self.assertEqual(len(self._query_db("SELECT entry_hash FROM pushed_entries")), 4)

    def test_dry_run_leaves_state_and_logs_untouched_and_skips_subprocess(self) -> None:
        item1 = {
            "header": "Gemini Apps",
            "title": "Prompted First",
            "titleUrl": "https://gemini.google.com/app/dryrun001",
            "time": "2026-12-05T08:00:00Z",
            "safeHtmlItem": [{"html": "<p>Answer 1</p>"}],
        }
        item2 = {
            "header": "Gemini Apps",
            "title": "Prompted Second",
            "titleUrl": "https://gemini.google.com/app/dryrun002",
            "time": "2026-12-05T09:00:00Z",
            "safeHtmlItem": [{"html": "<p>Answer 2</p>"}],
        }
        make_takeout_zip(self.watch_dir / "takeout-20261205T090000Z-001.zip", [item1])

        # Dry run when state.db does not exist
        rc = ing.run(
            [
                "--watch-dir",
                str(self.watch_dir),
                "--state-db",
                str(self.state_db),
                "--log-dir",
                str(self.log_dir),
                "--atuin-bin",
                str(self.atuin.bin_path),
                "--dry-run",
            ]
        )
        self.assertEqual(rc, 0)
        self.assertFalse(self.state_db.exists())
        self.assertFalse(self.log_dir.exists())
        self.assertEqual(self.atuin.read_trace(), [])

        # Real run with item1, then add item2 and dry-run again
        self.assertEqual(self._run_cli("--watch-dir", str(self.watch_dir)), 0)
        before_bytes = self.state_db.read_bytes()
        self.atuin.reset_trace()
        make_takeout_zip(self.watch_dir / "takeout-20261205T100000Z-001.zip", [item1, item2])

        rc = self._run_cli("--watch-dir", str(self.watch_dir), "--dry-run")
        self.assertEqual(rc, 0)
        self.assertEqual(self.atuin.read_trace(), [])
        self.assertEqual(self.state_db.read_bytes(), before_bytes)

    def test_failed_push_leaves_entry_unmarked_and_retries_only_failed_session(self) -> None:
        items = [
            {
                "header": "Gemini Apps",
                "title": "Prompted Ok thread",
                "titleUrl": "https://gemini.google.com/app/okthread01",
                "time": "2026-12-06T10:00:00Z",
                "safeHtmlItem": [{"html": "<p>Good</p>"}],
            },
            {
                "header": "Gemini Apps",
                "title": "Prompted Fail thread",
                "titleUrl": "https://gemini.google.com/app/failthread2",
                "time": "2026-12-06T11:00:00Z",
                "safeHtmlItem": [{"html": "<p>Retry me</p>"}],
            },
        ]
        zip_path = make_takeout_zip(self.watch_dir / "takeout-20261206T120000Z-001.zip", items)
        self.atuin.configure(fail_sessions=["gemini-app-failthread2"])

        rc = self._run_cli("--watch-dir", str(self.watch_dir))
        self.assertEqual(rc, 1)

        pushed = self._query_db("SELECT thread_id FROM pushed_entries")
        self.assertEqual(pushed, [("gemini-app-okthread01",)])
        status = self._query_db(
            "SELECT status, pushed_count, failed_count FROM processed_archives WHERE archive_path = ?",
            (str(zip_path.resolve()),),
        )
        self.assertEqual(status, [("partial", 1, 1)])

        # Retry succeeds and pushes ONLY the failed session
        self.atuin.reset_trace()
        self.atuin.configure(fail_sessions=[])
        rc = self._run_cli("--watch-dir", str(self.watch_dir))
        self.assertEqual(rc, 0)

        pushes = [r for r in self.atuin.read_trace() if r["cmd"] == "push"]
        self.assertEqual([p["session"] for p in pushes], ["gemini-app-failthread2"])
        status = self._query_db(
            "SELECT status FROM processed_archives WHERE archive_path = ?",
            (str(zip_path.resolve()),),
        )
        self.assertEqual(status, [("complete",)])

    def test_limit_leaves_archive_unmarked_until_all_entries_pushed(self) -> None:
        items = [
            {
                "header": "Gemini Apps",
                "title": "Prompted Turn 1",
                "titleUrl": "https://gemini.google.com/app/limthread1",
                "time": "2026-12-07T08:00:00Z",
                "safeHtmlItem": [{"html": "<p>One</p>"}],
            },
            {
                "header": "Gemini Apps",
                "title": "Prompted Turn 2",
                "titleUrl": "https://gemini.google.com/app/limthread2",
                "time": "2026-12-07T09:00:00Z",
                "safeHtmlItem": [{"html": "<p>Two</p>"}],
            },
        ]
        zip_path = make_takeout_zip(self.watch_dir / "takeout-20261207T100000Z-001.zip", items)

        self.assertEqual(self._run_cli("--watch-dir", str(self.watch_dir), "--limit", "1"), 0)
        self.assertEqual(len(self._query_db("SELECT entry_hash FROM pushed_entries")), 1)
        self.assertEqual(
            self._query_db(
                "SELECT status FROM processed_archives WHERE archive_path = ?",
                (str(zip_path.resolve()),),
            ),
            [],
        )

        self.assertEqual(self._run_cli("--watch-dir", str(self.watch_dir)), 0)
        self.assertEqual(len(self._query_db("SELECT entry_hash FROM pushed_entries")), 2)
        self.assertEqual(
            self._query_db(
                "SELECT status FROM processed_archives WHERE archive_path = ?",
                (str(zip_path.resolve()),),
            ),
            [("complete",)],
        )

    def test_grouping_modes_day_and_turn(self) -> None:
        items = [
            {
                "header": "Gemini Apps",
                "title": "Prompted Alpha",
                "titleUrl": "https://gemini.google.com/app/urlconv123",
                "time": "2026-12-08T10:00:00Z",
                "safeHtmlItem": [{"html": "<p>A</p>"}],
            },
            {
                "header": "Gemini Apps",
                "title": "Prompted Beta",
                "titleUrl": "https://gemini.google.com/app/urlconv456",
                "time": "2026-12-08T11:00:00Z",
                "safeHtmlItem": [{"html": "<p>B</p>"}],
            },
        ]
        raw_json = self.tmp / "MyActivity.json"
        raw_json.write_text(json.dumps(items), encoding="utf-8")

        self.assertEqual(self._run_cli("--file", str(raw_json), "--grouping", "day"), 0)
        pushes = [r for r in self.atuin.read_trace() if r["cmd"] == "push"]
        self.assertEqual([p["session"] for p in pushes], ["gemini-app-day-2026-12-08"])

        # Turn mode on fresh db
        self.atuin.reset_trace()
        self.state_db = self.tmp / "state2" / "state.db"
        self.assertEqual(self._run_cli("--file", str(raw_json), "--grouping", "turn"), 0)
        pushes = [r for r in self.atuin.read_trace() if r["cmd"] == "push"]
        self.assertEqual(len(pushes), 2)
        for p in pushes:
            self.assertTrue(p["session"].startswith("gemini-app-turn-"))

    def test_resilience_edge_cases(self) -> None:
        # 1. Missing watch dir exits 0 quietly
        missing = self.tmp / "does-not-exist"
        self.assertEqual(self._run_cli("--watch-dir", str(missing)), 0)
        self.assertEqual(self.atuin.read_trace(), [])

        # 2. Multi-part zip without MyActivity.json is marked complete with 0 entries
        other_zip = make_takeout_zip(
            self.watch_dir / "takeout-20261209T100000Z-002.zip",
            {"hello": "world"},
            member="Takeout/Drive/notes.json",
        )
        # 3. Corrupt zip in watch dir logs warning, stays unmarked, does not crash
        corrupt_zip = self.watch_dir / "takeout-20261209T100000Z-003.zip"
        corrupt_zip.write_bytes(b"not a real zip")

        self.assertEqual(self._run_cli("--watch-dir", str(self.watch_dir)), 0)
        rows = self._query_db(
            "SELECT archive_path, status, entry_count FROM processed_archives"
        )
        self.assertEqual(rows, [(str(other_zip.resolve()), "complete", 0)])

        # 4. Daemon-down preflight fails fast leaving pushed_entries empty
        self.atuin.configure(daemon_ok=False)
        good_zip = make_takeout_zip(
            self.watch_dir / "takeout-20261209T110000Z-001.zip",
            [
                {
                    "header": "Gemini Apps",
                    "title": "Prompted Daemon check",
                    "titleUrl": "https://gemini.google.com/app/daemonchk1",
                    "time": "2026-12-09T11:00:00Z",
                    "safeHtmlItem": [{"html": "<p>Answer</p>"}],
                }
            ],
        )
        self.assertEqual(self._run_cli("--file", str(good_zip)), 1)
        self.assertEqual(self._query_db("SELECT entry_hash FROM pushed_entries"), [])
        self.assertEqual(
            self._query_db(
                "SELECT status FROM processed_archives WHERE archive_path = ?",
                (str(good_zip.resolve()),),
            ),
            [],
        )

        # 5. Bring daemon up, ingest, then --force re-inspects archive without duplicate push
        self.atuin.configure(daemon_ok=True)
        self.atuin.reset_trace()
        self.assertEqual(self._run_cli("--file", str(good_zip)), 0)
        self.assertEqual(len([r for r in self.atuin.read_trace() if r["cmd"] == "push"]), 1)

        self.atuin.reset_trace()
        self.assertEqual(self._run_cli("--file", str(good_zip), "--force"), 0)
        self.assertEqual([r for r in self.atuin.read_trace() if r["cmd"] == "push"], [])

    def test_raw_zip_corrupt_in_file_mode_returns_error(self) -> None:
        bad = self.tmp / "bad.zip"
        bad.write_bytes(b"corrupt")
        self.assertEqual(self._run_cli("--file", str(bad)), 1)

    def test_multi_source_takeout_ingests_gemini_apps_and_ai_mode(self) -> None:
        gemini_items = [
            {
                "header": "Gemini Apps",
                "title": "Prompted Explain uv PEP 723",
                "titleUrl": "https://gemini.google.com/app/gemconv001",
                "time": "2026-12-22T10:00:00Z",
                "safeHtmlItem": [{"html": "<p>Inline script metadata.</p>"}],
            }
        ]
        ai_mode_items = [
            {
                "header": "AI Mode",
                "title": "Searched for python 3.15 release",
                "time": "2026-12-22T11:00:00Z",
                "safeHtmlItem": [{"html": "<p>AI Mode summary answer.</p>"}],
            },
            {
                "header": "Search",
                "title": "Prompted Compare uv and pip",
                "time": "2026-12-22T12:00:00Z",
                "description": "uv is faster.",
            },
            {
                "header": "YouTube",
                "title": "Watched unrelated video",
                "time": "2026-12-22T12:30:00Z",
            },
        ]
        zip_path = self.watch_dir / "takeout-20261222T130000Z-001.zip"
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "Takeout/My Activity/Gemini Apps/MyActivity.json",
                json.dumps(gemini_items).encode("utf-8"),
            )
            zf.writestr(
                "Takeout/My Activity/AI Mode/MyActivity.json",
                json.dumps(ai_mode_items).encode("utf-8"),
            )
            zf.writestr(
                "Takeout/Gemini/gemini_gems_data.html",
                b"<html><body>Gems metadata</body></html>",
            )
            zf.writestr(
                "Takeout/Gemini in Workspace/summary.json",
                b'{"note": "ignored workspace artifact"}',
            )

        rc = self._run_cli("--watch-dir", str(self.watch_dir))
        self.assertEqual(rc, 0)

        pushes = [r for r in self.atuin.read_trace() if r["cmd"] == "push"]
        self.assertEqual(len(pushes), 3)
        by_session = {p["session"]: p["messages"] for p in pushes}
        ai_sessions = sorted(s for s in by_session if s.startswith("gemini-ai-mode-"))
        self.assertEqual(len(ai_sessions), 2)
        self.assertIn("gemini-app-gemconv001", by_session)
        for s in ai_sessions:
            self.assertFalse(s.startswith("gemini-ai-mode-day-"))
        for msgs in by_session.values():
            for msg in msgs:
                assert_valid_pushed_message(self, msg)

        gem_msgs = by_session["gemini-app-gemconv001"]
        self.assertEqual(gem_msgs[0]["model"], "gemini-app")
        self.assertEqual(gem_msgs[0]["provider"], "google-gemini-app")

        ai_msgs_1 = by_session[ai_sessions[0]]
        self.assertEqual(len(ai_msgs_1), 2)
        self.assertEqual(ai_msgs_1[0]["model"], "google-ai-mode")
        self.assertEqual(ai_msgs_1[0]["provider"], "google-ai-mode")
        self.assertEqual(ai_msgs_1[0]["content"][0]["text"], "python 3.15 release")
        self.assertEqual(
            ai_msgs_1[0]["title"],
            {"text": "python 3.15 release", "source": "summary"},
        )
        self.assertEqual(ai_msgs_1[1]["content"][0]["text"], "AI Mode summary answer.")

        ai_msgs_2 = by_session[ai_sessions[1]]
        self.assertEqual(len(ai_msgs_2), 2)
        self.assertEqual(ai_msgs_2[0]["content"][0]["text"], "Compare uv and pip")
        self.assertEqual(ai_msgs_2[1]["content"][0]["text"], "uv is faster.")

        # Re-run is idempotent
        self.atuin.reset_trace()
        self.assertEqual(self._run_cli("--watch-dir", str(self.watch_dir)), 0)
        self.assertEqual(self.atuin.read_trace(), [])

        # --sources filters work independently on fresh DB
        self.state_db = self.tmp / "state_gem_only" / "state.db"
        self.atuin.reset_trace()
        self.assertEqual(self._run_cli("--file", str(zip_path), "--sources", "gemini-apps"), 0)
        pushes = [r for r in self.atuin.read_trace() if r["cmd"] == "push"]
        self.assertEqual([p["session"] for p in pushes], ["gemini-app-gemconv001"])

        self.state_db = self.tmp / "state_ai_only" / "state.db"
        self.atuin.reset_trace()
        self.assertEqual(self._run_cli("--file", str(zip_path), "--sources", "ai-mode"), 0)
        pushes = [r for r in self.atuin.read_trace() if r["cmd"] == "push"]
        self.assertEqual([p["session"] for p in pushes], ai_sessions)

        # --grouping day keeps AI Mode under UTC day bucket
        self.state_db = self.tmp / "state_ai_day" / "state.db"
        self.atuin.reset_trace()
        self.assertEqual(
            self._run_cli("--file", str(zip_path), "--sources", "ai-mode", "--grouping", "day"), 0
        )
        pushes = [r for r in self.atuin.read_trace() if r["cmd"] == "push"]
        self.assertEqual([p["session"] for p in pushes], ["gemini-ai-mode-day-2026-12-22"])
        self.assertEqual(
            pushes[0]["messages"][0]["title"],
            {"text": "Google AI Mode 2026-12-22", "source": "summary"},
        )

    def test_real_gemini_apps_schema_details_branched_attachments_canvas_and_noops(self) -> None:
        items = [
            # details[].url/name conversation URL (no titleUrl) + attachment dedup across subtitles/attachedFiles/imageFile
            {
                "header": "Gemini Apps",
                "title": "Prompted Explain this screenshot",
                "subtitles": [
                    {"name": "Attached 1 file."},
                    {"name": "-  1000004349.png", "url": "1000004349-80b75bc1a643ccfb.png"},
                ],
                "time": "2026-12-20T07:50:19.885Z",
                "imageFile": "1000004349-80b75bc1a643ccfb.png",
                "products": ["Gemini Apps"],
                "details": [
                    {
                        "name": "https://gemini.google.com/app/a72c93f59b864b71",
                        "url": "https://gemini.google.com/app/a72c93f59b864b71?target=agent",
                    }
                ],
                "safeHtmlItem": [{"html": "<p>Here is what it shows.</p>"}],
                "attachedFiles": ["1000004349-80b75bc1a643ccfb.png"],
            },
            # Branched turn grouped into same conversation via details[].name only
            {
                "header": "Gemini Apps",
                "title": "Branched turn this into a map",
                "time": "2026-12-20T07:52:00Z",
                "products": ["Gemini Apps"],
                "details": [{"name": "https://gemini.google.com/app/a72c93f59b864b71"}],
                "safeHtmlItem": [{"html": "<p>Sure, building a map.</p>"}],
            },
            # Substantive Live Prompt automated run (no details -> day bucket)
            {
                "header": "Gemini Apps",
                "title": 'Live Prompt <Automated scheduled action execution: "Heartbeat">\nCheck inbox',
                "time": "2026-12-20T10:24:02Z",
                "products": ["Gemini Apps"],
                "safeHtmlItem": [{"html": "<p>Morning! Your calendar is clear.</p>"}],
            },
            # CONDITION_NOT_MET automated no-op -> skipped
            {
                "header": "Gemini Apps",
                "title": 'Live Prompt <Automated scheduled action execution: "Heartbeat">\nCheck inbox',
                "time": "2026-12-20T11:00:00Z",
                "products": ["Gemini Apps"],
                "safeHtmlItem": [{"html": "<p>CONDITION_NOT_MET</p>\n"}],
            },
            # Housekeeping -> skipped
            {
                "header": "Gemini Apps",
                "title": "Cleared previous feedback",
                "time": "2026-12-20T12:00:00Z",
                "products": ["Gemini Apps"],
            },
            {
                "header": "Gemini Apps",
                "title": "Used Gemini Apps",
                "time": "2026-12-20T12:01:00Z",
                "products": ["Gemini Apps"],
            },
            {
                "header": "Gemini Apps",
                "title": "Used an Assistant feature",
                "time": "2026-12-20T12:02:00Z",
                "products": ["Gemini Apps"],
                "details": [{"name": "https://gemini.google.com/app/047e8449407f5d60"}],
            },
            # Canvas stubs -> skipped
            {
                "header": "Gemini Apps",
                "title": "Created Gemini Canvas titled http://googleusercontent.com/map_content/0",
                "time": "2026-12-20T13:00:00Z",
                "products": ["Gemini Apps"],
            },
            {
                "header": "Gemini Apps",
                "title": "Created Gemini Canvas titled Some YouTube Video",
                "subtitles": [{"name": "http://googleusercontent.com/youtube_content/0"}],
                "time": "2026-12-20T13:01:00Z",
                "products": ["Gemini Apps"],
            },
            # Real Canvas document in subtitles -> kept in day bucket
            {
                "header": "Gemini Apps",
                "title": "Created Gemini Canvas titled Engineering Handoff",
                "subtitles": [{"name": "# Engineering Handoff\n\nFix map rendering."}],
                "time": "2026-12-20T13:05:00Z",
                "products": ["Gemini Apps"],
            },
            # Audio included metadata subtitle with no html should not become response text
            {
                "header": "Gemini Apps",
                "title": "Prompted Voice note check",
                "subtitles": [
                    {
                        "name": "Audio included.",
                        "url": "voice-abc.wav",
                    }
                ],
                "attachedFiles": ["voice-abc.wav"],
                "time": "2026-12-20T14:00:00Z",
                "products": ["Gemini Apps"],
            },
        ]
        zip_path = make_takeout_zip(
            self.watch_dir / "takeout-20261220T150000Z-001.zip", items
        )

        self.assertEqual(self._run_cli("--file", str(zip_path)), 0)
        pushes = [r for r in self.atuin.read_trace() if r["cmd"] == "push"]
        by_session = {p["session"]: p["messages"] for p in pushes}
        self.assertEqual(
            set(by_session.keys()),
            {"gemini-app-a72c93f59b864b71", "gemini-app-day-2026-12-20"},
        )

        conv_msgs = by_session["gemini-app-a72c93f59b864b71"]
        self.assertEqual(len(conv_msgs), 5)
        for msg in conv_msgs:
            assert_valid_pushed_message(self, msg)
        user0 = conv_msgs[0]["content"][0]["text"]
        self.assertEqual(user0.count("[Attachment:"), 1)
        self.assertIn("[Attachment: 1000004349-80b75bc1a643ccfb.png]", user0)
        self.assertNotIn("Attached 1 file.", user0)
        self.assertNotIn("1000004349.png]", user0)
        self.assertEqual(conv_msgs[2]["parent"], conv_msgs[1]["id"])
        self.assertEqual(conv_msgs[2]["content"][0]["text"], "turn this into a map")
        self.assertEqual(conv_msgs[4]["role"], "assistant")
        self.assertEqual(conv_msgs[4]["parent"], conv_msgs[3]["id"])
        self.assertTrue(
            conv_msgs[4]["content"][0]["text"].startswith(
                "[Canvas: Engineering Handoff]\n\n# Engineering Handoff"
            )
        )

        day_msgs = by_session["gemini-app-day-2026-12-20"]
        for msg in day_msgs:
            assert_valid_pushed_message(self, msg)
        all_day_text = "\n".join(m["content"][0]["text"] for m in day_msgs)
        self.assertIn('<Automated scheduled action execution: "Heartbeat">', all_day_text)
        self.assertNotIn("Live Prompt <Automated", all_day_text)
        self.assertNotIn("CONDITION_NOT_MET", all_day_text)
        self.assertNotIn("Cleared previous feedback", all_day_text)
        self.assertNotIn("Used Gemini Apps", all_day_text)
        self.assertNotIn("Used an Assistant feature", all_day_text)
        self.assertNotIn("youtube_content/0", all_day_text)
        self.assertNotIn("map_content/0", all_day_text)
        self.assertNotIn("# Engineering Handoff", all_day_text)
        self.assertNotIn("Audio included.", all_day_text)
        self.assertIn("[Attachment: voice-abc.wav]", all_day_text)

    def test_real_ai_mode_multiturn_parsing_dedup_and_housekeeping(self) -> None:
        multi_turn_v1 = {
            "header": "AI Mode",
            "title": "Searched for how to uninstall npm package",
            "time": "2026-12-22T06:13:40.251Z",
            "products": ["AI Mode"],
            "safeHtmlItem": [
                {
                    "html": (
                        "<p><strong>Your prompt:</strong><br>\n"
                        "how to uninstall npm package</p>\n"
                        "<p><strong>Search&#39;s response:</strong><br>\n"
                        "Use <code>npm uninstall &lt;pkg&gt;</code>.</p>\n"
                        "<p><strong>Your prompt:</strong></p>\n"
                        "<p><em>Uploaded files:</em></p>\n"
                        '<ul><li><a href="2026-12-22_06_14_42_746_UTC.png">Image 1</a></li></ul>\n'
                        "<p><strong>Search&#39;s response:</strong><br>\n"
                        "First explanation.</p>\n"
                        "<p><strong>Search&#39;s response:</strong><br>\n"
                        "Second follow-up block.</p>\n"
                    )
                }
            ],
            "attachedFiles": ["2026-12-22_06_14_42_746_UTC.png"],
        }
        multi_turn_v2 = {
            **multi_turn_v1,
            "safeHtmlItem": [
                {
                    "html": multi_turn_v1["safeHtmlItem"][0]["html"]
                    + "<p><strong>Your prompt:</strong><br>\nwhat about global?</p>\n"
                    "<p><strong>Search&#39;s response:</strong><br>\nAdd <code>-g</code>.</p>\n"
                }
            ],
        }
        items_v1 = [
            multi_turn_v1,
            # Google Lens with prompt/response HTML + imageFile -> kept
            {
                "header": "AI Mode",
                "title": 'Searched with Google Lens + "source"',
                "time": "2026-11-20T04:09:01.105Z",
                "imageFile": "2026-11-20_04_08_55_137_UTC.jpg",
                "products": ["AI Mode"],
                "safeHtmlItem": [
                    {
                        "html": (
                            "<p><strong>Your prompt:</strong><br>\nsource</p>\n"
                            "<p><strong>Search&#39;s response:</strong><br>\nPlate 23 from 1881.</p>\n"
                        )
                    }
                ],
            },
            # Searched for without HTML -> user-only turn
            {
                "header": "AI Mode",
                "title": "Searched for FLOSS alternative to minio",
                "time": "2026-10-05T18:04:41.061Z",
                "products": ["AI Mode"],
            },
            # Housekeeping -> skipped
            {
                "header": "AI Mode",
                "title": "Used AI Mode",
                "time": "2026-12-20T09:31:53.834Z",
                "products": ["AI Mode"],
            },
            {
                "header": "AI Mode",
                "title": "Attached Unknown name",
                "time": "2026-12-20T09:31:53.211Z",
                "products": ["AI Mode"],
                "attachedFiles": ["Unknown name"],
            },
            {
                "header": "AI Mode",
                "title": "Searched with Google Lens",
                "time": "2026-12-22T06:14:42.746Z",
                "imageFile": "2026-12-22_06_14_42_746_UTC.png",
                "attachedFiles": ["2026-12-22_06_14_42_746_UTC.png"],
                "products": ["AI Mode"],
            },
        ]
        zip_v1 = make_takeout_zip(
            self.watch_dir / "takeout-20261222T070000Z-001.zip",
            items_v1,
            member="Takeout/My Activity/AI Mode/MyActivity.json",
        )
        self.assertEqual(self._run_cli("--watch-dir", str(self.watch_dir)), 0)
        pushes = [r for r in self.atuin.read_trace() if r["cmd"] == "push"]
        self.assertEqual(len(pushes), 3)
        by_session = {p["session"]: p["messages"] for p in pushes}
        for msgs in by_session.values():
            for msg in msgs:
                assert_valid_pushed_message(self, msg)

        expected_conv_id = "gemini-ai-mode-" + ing.compute_ai_mode_conv_id(
            "2026-12-22T06:13:40.251Z",
            "how to uninstall npm package\n\n[Attachment: 2026-12-22_06_14_42_746_UTC.png]",
        )
        self.assertIn(expected_conv_id, by_session)
        mt_msgs = by_session[expected_conv_id]
        self.assertEqual([m["role"] for m in mt_msgs], ["user", "assistant", "user", "assistant"])
        # Timestamps strictly increasing
        times = [m["time"] for m in mt_msgs]
        self.assertEqual(times, sorted(times))
        self.assertEqual(len(set(times)), len(times))
        # No duplicated prompt inside assistant text
        self.assertNotIn("Your prompt:", mt_msgs[1]["content"][0]["text"])
        self.assertNotIn("how to uninstall npm package", mt_msgs[1]["content"][0]["text"])
        # Consecutive assistant blocks merged
        self.assertIn("First explanation.", mt_msgs[3]["content"][0]["text"])
        self.assertIn("Second follow-up block.", mt_msgs[3]["content"][0]["text"])
        # Uploaded files turn preserved
        self.assertIn("Uploaded files:", mt_msgs[2]["content"][0]["text"])
        self.assertIn("[Attachment: 2026-12-22_06_14_42_746_UTC.png]", mt_msgs[0]["content"][0]["text"])

        # Lens with HTML kept with attachment
        lens_sessions = [
            s for s, msgs in by_session.items() if "Plate 23 from 1881." in msgs[-1]["content"][0]["text"]
        ]
        self.assertEqual(len(lens_sessions), 1)
        self.assertIn(
            "[Attachment: 2026-11-20_04_08_55_137_UTC.jpg]",
            by_session[lens_sessions[0]][0]["content"][0]["text"],
        )

        # User-only Searched for without HTML kept
        user_only_sessions = [
            s
            for s, msgs in by_session.items()
            if msgs[0]["content"][0]["text"] == "FLOSS alternative to minio"
        ]
        self.assertEqual(len(user_only_sessions), 1)
        self.assertEqual(len(by_session[user_only_sessions[0]]), 1)

        # Later snapshot with follow-up turn lands in the SAME conversation thread ID
        self.atuin.reset_trace()
        make_takeout_zip(
            self.watch_dir / "takeout-20261223T070000Z-001.zip",
            [multi_turn_v2],
            member="Takeout/My Activity/AI Mode/MyActivity.json",
        )
        self.assertEqual(self._run_cli("--watch-dir", str(self.watch_dir)), 0)
        pushes_v2 = [r for r in self.atuin.read_trace() if r["cmd"] == "push"]
        self.assertEqual(len(pushes_v2), 1)
        self.assertEqual(pushes_v2[0]["session"], expected_conv_id)
        self.assertEqual(len(pushes_v2[0]["messages"]), 6)
        self.assertEqual(pushes_v2[0]["messages"][4]["content"][0]["text"], "what about global?")
        self.assertEqual(pushes_v2[0]["messages"][5]["content"][0]["text"], "Add `-g`.")
        self.assertTrue(zip_v1.exists())

    def test_default_watch_dir_uses_home_takeout(self) -> None:
        prev = os.environ.pop("ATUIN_GEMINI_WATCH_DIR", None)
        try:
            self.assertEqual(ing.default_watch_dir(), Path.home() / "Takeout")
        finally:
            if prev is not None:
                os.environ["ATUIN_GEMINI_WATCH_DIR"] = prev

    def test_generated_images_attributed_to_assistant_and_user_attachments_kept(self) -> None:
        items = [
            {
                "header": "Gemini Apps",
                "title": "Prompted Draw an octopus",
                "time": "2026-12-15T10:00:00Z",
                "products": ["Gemini Apps"],
                "details": [{"url": "https://gemini.google.com/app/genimg001"}],
                "subtitles": [{"name": "1 generated image."}],
                "attachedFiles": ["watermarked_img_1.jpg"],
                "safeHtmlItem": [{"html": "<p></p>"}],
            },
            {
                "header": "Gemini Apps",
                "title": "Prompted Edit this octopus",
                "time": "2026-12-15T10:01:00Z",
                "products": ["Gemini Apps"],
                "details": [{"url": "https://gemini.google.com/app/genimg002"}],
                "imageFile": "in.jpg",
                "subtitles": [
                    {"name": "1 generated image."},
                    {"name": "Attached 1 file."},
                    {"name": "-  in.jpg", "url": "in.jpg"},
                ],
                "attachedFiles": ["watermarked_img_2.jpg", "in.jpg"],
                "safeHtmlItem": [{"html": "<p>Here is the edit.</p>"}],
            },
            {
                "header": "Gemini Apps",
                "title": "Prompted Generate badge",
                "time": "2026-12-15T10:02:00Z",
                "products": ["Gemini Apps"],
                "details": [{"url": "https://gemini.google.com/app/genimg003"}],
                "attachedFiles": ["img.jpg"],
                "safeHtmlItem": [{"html": ""}],
            },
            {
                "header": "Gemini Apps",
                "title": "Prompted Voice note check",
                "time": "2026-12-15T10:03:00Z",
                "products": ["Gemini Apps"],
                "details": [{"url": "https://gemini.google.com/app/wavprompt1"}],
                "subtitles": [{"name": "Audio included.", "url": "clip.wav"}],
                "attachedFiles": ["clip.wav"],
                "safeHtmlItem": [{"html": "<p>Got it.</p>"}],
            },
        ]
        zip_path = make_takeout_zip(self.watch_dir / "takeout-20261215T110000Z-001.zip", items)
        self.assertEqual(self._run_cli("--file", str(zip_path)), 0)
        by_session = {
            p["session"]: p["messages"]
            for p in self.atuin.read_trace()
            if p["cmd"] == "push"
        }

        m1 = by_session["gemini-app-genimg001"]
        self.assertNotIn("[Attachment:", m1[0]["content"][0]["text"])
        self.assertEqual(
            m1[1]["content"][0]["text"],
            "1 generated image.\n[Generated: watermarked_img_1.jpg]",
        )

        m2 = by_session["gemini-app-genimg002"]
        self.assertIn("[Attachment: in.jpg]", m2[0]["content"][0]["text"])
        self.assertNotIn("watermarked_img_2.jpg", m2[0]["content"][0]["text"])
        self.assertEqual(
            m2[1]["content"][0]["text"],
            "Here is the edit.\n\n1 generated image.\n[Generated: watermarked_img_2.jpg]",
        )

        m3 = by_session["gemini-app-genimg003"]
        self.assertNotIn("[Attachment:", m3[0]["content"][0]["text"])
        self.assertEqual(m3[1]["content"][0]["text"], "[Generated: img.jpg]")

        m4 = by_session["gemini-app-wavprompt1"]
        self.assertIn("[Attachment: clip.wav]", m4[0]["content"][0]["text"])
        self.assertNotIn("Audio included.", m4[0]["content"][0]["text"])

    def test_canvas_equal_timestamp_attaches_after_prompt_and_standalone_fallback(self) -> None:
        items = [
            # Newest first: Canvas appears BEFORE equal-timestamp Branched prompt in archive
            {
                "header": "Gemini Apps",
                "title": "Created Gemini Canvas titled Itinerary Map",
                "time": "2026-12-16T20:03:02.508Z",
                "products": ["Gemini Apps"],
                "subtitles": [{"name": "```html\n<div>Map</div>\n```"}],
            },
            {
                "header": "Gemini Apps",
                "title": "Branched turn this into a map viz",
                "time": "2026-12-16T20:03:02.508Z",
                "products": ["Gemini Apps"],
                "details": [{"url": "https://gemini.google.com/app/convmap001"}],
                "safeHtmlItem": [{"html": "<p>Building your map.</p>"}],
            },
            # Stubs stay skipped
            {
                "header": "Gemini Apps",
                "title": "Created Gemini Canvas titled http://googleusercontent.com/map_content/0",
                "time": "2026-12-16T20:04:00Z",
                "products": ["Gemini Apps"],
            },
            {
                "header": "Gemini Apps",
                "title": "Created Gemini Canvas titled Video Stub",
                "time": "2026-12-16T20:04:01Z",
                "products": ["Gemini Apps"],
                "subtitles": [{"name": "http://googleusercontent.com/youtube_content/0"}],
            },
            # Real Canvas before ANY conversation with details -> standalone titled assistant thread
            {
                "header": "Gemini Apps",
                "title": "Created Gemini Canvas titled Heat Pumps",
                "time": "2026-12-01T09:00:00Z",
                "products": ["Gemini Apps"],
                "subtitles": [{"name": "# Heat Pumps\n\nThey move heat."}],
            },
        ]
        zip_path = make_takeout_zip(self.watch_dir / "takeout-20261216T210000Z-001.zip", items)
        self.assertEqual(self._run_cli("--file", str(zip_path)), 0)
        by_session = {
            p["session"]: p["messages"]
            for p in self.atuin.read_trace()
            if p["cmd"] == "push"
        }

        standalone_ids = [s for s in by_session if s.startswith("gemini-app-canvas-")]
        self.assertEqual(len(standalone_ids), 1)
        standalone_msgs = by_session[standalone_ids[0]]
        self.assertEqual(len(standalone_msgs), 1)
        self.assertEqual(standalone_msgs[0]["role"], "assistant")
        self.assertEqual(
            standalone_msgs[0]["title"],
            {"text": "Heat Pumps", "source": "summary"},
        )
        self.assertIn("[Canvas: Heat Pumps]", standalone_msgs[0]["content"][0]["text"])

        map_msgs = by_session["gemini-app-convmap001"]
        self.assertEqual([m["role"] for m in map_msgs], ["user", "assistant", "assistant"])
        self.assertEqual(map_msgs[2]["parent"], map_msgs[1]["id"])
        self.assertIn("[Canvas: Itinerary Map]", map_msgs[2]["content"][0]["text"])
        self.assertGreater(map_msgs[2]["time"], map_msgs[1]["time"])
        self.assertEqual(set(by_session.keys()), {standalone_ids[0], "gemini-app-convmap001"})

    def test_parent_chain_monotonic_equal_timestamps_and_ai_mode_non_cycle(self) -> None:
        same_ts = "2026-12-18T12:00:00Z"
        items = [
            {
                "header": "Gemini Apps",
                "title": "Prompted Second at same ts",
                "time": same_ts,
                "products": ["Gemini Apps"],
                "details": [{"url": "https://gemini.google.com/app/samets001"}],
                "safeHtmlItem": [{"html": "<p>Answer two.</p>"}],
            },
            {
                "header": "Gemini Apps",
                "title": "Prompted First at same ts",
                "time": same_ts,
                "products": ["Gemini Apps"],
                "details": [{"url": "https://gemini.google.com/app/samets001"}],
                "safeHtmlItem": [{"html": "<p>Answer one.</p>"}],
            },
        ]
        zip_path = make_takeout_zip(self.watch_dir / "takeout-20261218T130000Z-001.zip", items)
        self.assertEqual(self._run_cli("--file", str(zip_path)), 0)
        by_session = {
            p["session"]: p["messages"]
            for p in self.atuin.read_trace()
            if p["cmd"] == "push"
        }
        msgs = by_session["gemini-app-samets001"]
        self.assertEqual(len(msgs), 4)
        self.assertNotIn("parent", msgs[0])
        self.assertEqual(msgs[1]["parent"], msgs[0]["id"])
        self.assertEqual(msgs[2]["parent"], msgs[1]["id"])
        self.assertEqual(msgs[3]["parent"], msgs[2]["id"])
        self.assertEqual(
            [m["time"] for m in msgs],
            [
                "2026-12-18T12:00:00Z",
                "2026-12-18T12:00:00.001Z",
                "2026-12-18T12:00:00.002Z",
                "2026-12-18T12:00:00.003Z",
            ],
        )

        # AI Mode in-place snapshot update keeps u0 root with no parent cycle
        v1 = {
            "header": "AI Mode",
            "title": "Searched for python dataclasses",
            "time": "2026-12-19T08:00:00Z",
            "products": ["AI Mode"],
            "safeHtmlItem": [
                {
                    "html": (
                        "<p><strong>Your prompt:</strong><br>python dataclasses</p>"
                        "<p><strong>Search&#39;s response:</strong><br>Use @dataclass.</p>"
                        "<p><strong>Your prompt:</strong><br>frozen?</p>"
                        "<p><strong>Search&#39;s response:</strong><br>Pass frozen=True.</p>"
                    )
                }
            ],
        }
        v2 = {
            **v1,
            "safeHtmlItem": [
                {
                    "html": v1["safeHtmlItem"][0]["html"]
                    + "<p><strong>Your prompt:</strong><br>slots?</p>"
                    "<p><strong>Search&#39;s response:</strong><br>Pass slots=True.</p>"
                }
            ],
        }
        self.state_db = self.tmp / "state_ai_cycle" / "state.db"
        self.atuin.reset_trace()
        make_takeout_zip(
            self.watch_dir / "takeout-20261219T090000Z-001.zip",
            [v1],
            member="Takeout/My Activity/AI Mode/MyActivity.json",
        )
        self.assertEqual(self._run_cli("--watch-dir", str(self.watch_dir)), 0)

        self.atuin.reset_trace()
        make_takeout_zip(
            self.watch_dir / "takeout-20261220T090000Z-001.zip",
            [v2],
            member="Takeout/My Activity/AI Mode/MyActivity.json",
        )
        self.assertEqual(self._run_cli("--watch-dir", str(self.watch_dir)), 0)
        v2_msgs = [p["messages"] for p in self.atuin.read_trace() if p["cmd"] == "push"][0]
        self.assertEqual(len(v2_msgs), 6)
        self.assertNotIn("parent", v2_msgs[0])
        for prev, curr in zip(v2_msgs, v2_msgs[1:], strict=False):
            self.assertEqual(curr["parent"], prev["id"])

    def test_html_to_markdown_list_item_leading_paragraph_no_blank_line(self) -> None:
        ol_html = (
            "<ol><li>\n<p><strong>One:</strong> first</p></li>"
            "<li>\n<p>Second</p><p>Para 2</p></li></ol>"
        )
        self.assertEqual(ing.html_to_markdown(ol_html), "1. **One:** first\n2. Second\nPara 2")

        ul_html = '<ul><li>\n<p><a href="https://example.com">Link</a> and <code>x</code></p></li></ul>'
        self.assertEqual(ing.html_to_markdown(ul_html), "- [Link](https://example.com) and `x`")

    def test_condition_not_met_filters_background_setup_but_keeps_user_prompt(self) -> None:
        items = [
            {
                "header": "Gemini Apps",
                "title": "Prompted This is an automated background setup turn to initialize proactive\ncheck-ins",
                "time": "2026-12-16T23:48:04.356Z",
                "products": ["Gemini Apps"],
                "safeHtmlItem": [{"html": "<p>CONDITION_NOT_MET</p>\n"}],
            },
            {
                "header": "Gemini Apps",
                "title": "Prompted Reply with CONDITION_NOT_MET",
                "time": "2026-12-16T23:50:00Z",
                "products": ["Gemini Apps"],
                "details": [{"url": "https://gemini.google.com/app/conduser01"}],
                "safeHtmlItem": [{"html": "<p>CONDITION_NOT_MET</p>\n"}],
            },
        ]
        entries, stats = ing.parse_activity_entries(items, grouping="auto", source="gemini-apps")
        self.assertEqual(stats.skipped_non_prompt, 1)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].prompt, "Reply with CONDITION_NOT_MET")

    def test_source_key_prevents_duplicate_push_after_formatter_change(self) -> None:
        gem_item = {
            "header": "Gemini Apps",
            "title": "Prompted List check",
            "time": "2026-12-22T07:00:00Z",
            "products": ["Gemini Apps"],
            "details": [{"url": "https://gemini.google.com/app/fmtconv001"}],
            "safeHtmlItem": [{"html": "<ol><li>\n<p>One</p></li><li>\n<p>Two</p></li></ol>"}],
        }
        ai_item_v1 = {
            "header": "AI Mode",
            "title": "Searched for python uv",
            "time": "2026-12-22T07:05:00Z",
            "products": ["AI Mode"],
            "safeHtmlItem": [
                {
                    "html": (
                        "<p><strong>Your prompt:</strong><br>python uv</p>"
                        "<p><strong>Search&#39;s response:</strong><br>Fast installer.</p>"
                        "<p><strong>Your prompt:</strong><br>scripts?</p>"
                        "<p><strong>Search&#39;s response:</strong><br>Use --script.</p>"
                    )
                }
            ],
        }
        ai_item_v2 = {
            **ai_item_v1,
            "safeHtmlItem": [
                {
                    "html": ai_item_v1["safeHtmlItem"][0]["html"]
                    + "<p><strong>Your prompt:</strong><br>offline?</p>"
                    "<p><strong>Search&#39;s response:</strong><br>Pass --offline.</p>"
                }
            ],
        }
        gem_new = {
            "header": "Gemini Apps",
            "title": "Prompted Brand new follow up",
            "time": "2027-02-22T07:10:00Z",
            "products": ["Gemini Apps"],
            "details": [{"url": "https://gemini.google.com/app/fmtconv001"}],
            "safeHtmlItem": [{"html": "<p>New answer.</p>"}],
        }

        # Snapshot 1: initial push populates pushed_entries and pushed_sources
        zip1 = self.watch_dir / "takeout-20261222T070000Z-001.zip"
        with zipfile.ZipFile(zip1, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("Takeout/My Activity/Gemini Apps/MyActivity.json", json.dumps([gem_item]).encode("utf-8"))
            zf.writestr("Takeout/My Activity/AI Mode/MyActivity.json", json.dumps([ai_item_v1]).encode("utf-8"))
        self.assertEqual(self._run_cli("--watch-dir", str(self.watch_dir)), 0)
        self.assertEqual(len([r for r in self.atuin.read_trace() if r["cmd"] == "push"]), 2)

        # Simulate a future Markdown formatter change altering entry_hash
        orig_html_to_md = ing.html_to_markdown

        def tweaked_html_to_md(raw_html: str) -> str:
            md = orig_html_to_md(raw_html)
            return f"{md}\n\n[fmt]" if md else md

        # Snapshot 2: cumulative re-export with unchanged entries -> 0 pushes despite changed entry_hash
        self.atuin.reset_trace()
        zip2 = self.watch_dir / "takeout-20270122T070000Z-001.zip"
        with zipfile.ZipFile(zip2, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("Takeout/My Activity/Gemini Apps/MyActivity.json", json.dumps([gem_item]).encode("utf-8"))
            zf.writestr("Takeout/My Activity/AI Mode/MyActivity.json", json.dumps([ai_item_v1]).encode("utf-8"))
        with mock.patch.object(ing, "html_to_markdown", side_effect=tweaked_html_to_md):
            self.assertEqual(self._run_cli("--watch-dir", str(self.watch_dir)), 0)
        self.assertEqual([r for r in self.atuin.read_trace() if r["cmd"] == "push"], [])

        # Snapshot 3: new Gemini turn + AI Mode expanded 2 -> 3 turns -> push ONLY those two
        self.atuin.reset_trace()
        zip3 = self.watch_dir / "takeout-20270222T070000Z-001.zip"
        with zipfile.ZipFile(zip3, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("Takeout/My Activity/Gemini Apps/MyActivity.json", json.dumps([gem_new, gem_item]).encode("utf-8"))
            zf.writestr("Takeout/My Activity/AI Mode/MyActivity.json", json.dumps([ai_item_v2]).encode("utf-8"))
        with mock.patch.object(ing, "html_to_markdown", side_effect=tweaked_html_to_md):
            self.assertEqual(self._run_cli("--watch-dir", str(self.watch_dir)), 0)
        pushes = [r for r in self.atuin.read_trace() if r["cmd"] == "push"]
        self.assertEqual(len(pushes), 2)
        by_session = {p["session"]: p["messages"] for p in pushes}
        self.assertEqual(len(by_session["gemini-app-fmtconv001"]), 2)
        self.assertEqual(by_session["gemini-app-fmtconv001"][0]["content"][0]["text"], "Brand new follow up")
        ai_sessions = [s for s in by_session if s.startswith("gemini-ai-mode-")]
        self.assertEqual(len(ai_sessions), 1)
        self.assertEqual(len(by_session[ai_sessions[0]]), 6)

    def test_mark_seen_records_state_without_calling_atuin_and_prevents_future_repush(self) -> None:
        item1 = {
            "header": "Gemini Apps",
            "title": "Prompted Already imported elsewhere",
            "time": "2026-12-22T08:00:00Z",
            "products": ["Gemini Apps"],
            "details": [{"url": "https://gemini.google.com/app/markseen01"}],
            "safeHtmlItem": [{"html": "<p>Answer 1</p>"}],
        }
        item2 = {
            "header": "Gemini Apps",
            "title": "Prompted Later turn",
            "time": "2026-12-23T08:00:00Z",
            "products": ["Gemini Apps"],
            "details": [{"url": "https://gemini.google.com/app/markseen01"}],
            "safeHtmlItem": [{"html": "<p>Answer 2</p>"}],
        }
        zip1 = make_takeout_zip(self.watch_dir / "takeout-20261222T090000Z-001.zip", [item1])

        # Daemon down proves --mark-seen never touches Atuin
        self.atuin.configure(daemon_ok=False)

        # Mutually exclusive flags return non-zero without mutating state
        self.assertNotEqual(self._run_cli("--file", str(zip1), "--mark-seen", "--dry-run"), 0)
        self.assertNotEqual(self._run_cli("--file", str(zip1), "--mark-seen", "--repush"), 0)
        self.assertFalse(self.state_db.exists())
        self.assertEqual(self.atuin.read_trace(), [])

        # --mark-seen records pushed_entries + pushed_sources, leaves thread_heads empty, marks archive complete (pushed_count=0)
        self.assertEqual(self._run_cli("--file", str(zip1), "--mark-seen"), 0)
        self.assertEqual(self.atuin.read_trace(), [])
        self.assertEqual(len(self._query_db("SELECT entry_hash FROM pushed_entries")), 1)
        self.assertEqual(len(self._query_db("SELECT source_key FROM pushed_sources")), 1)
        self.assertEqual(self._query_db("SELECT thread_id FROM thread_heads"), [])
        self.assertEqual(
            self._query_db(
                "SELECT status, pushed_count, failed_count FROM processed_archives WHERE archive_path = ?",
                (str(zip1.resolve()),),
            ),
            [("complete", 0, 0)],
        )

        # Subsequent normal run with daemon up pushes ONLY item2 and does NOT re-emit title
        self.atuin.configure(daemon_ok=True)
        make_takeout_zip(self.watch_dir / "takeout-20261223T090000Z-001.zip", [item2, item1])
        self.assertEqual(self._run_cli("--watch-dir", str(self.watch_dir)), 0)
        pushes = [r for r in self.atuin.read_trace() if r["cmd"] == "push"]
        self.assertEqual(len(pushes), 1)
        self.assertEqual(pushes[0]["session"], "gemini-app-markseen01")
        self.assertEqual(len(pushes[0]["messages"]), 2)
        self.assertEqual(pushes[0]["messages"][0]["content"][0]["text"], "Later turn")
        self.assertNotIn("title", pushes[0]["messages"][0])

    def test_json_output_dry_run_mark_seen_and_error_paths(self) -> None:
        items = [
            {
                "header": "Gemini Apps",
                "title": "Prompted JSON smoke item",
                "time": "2026-12-22T10:00:00Z",
                "products": ["Gemini Apps"],
                "details": [{"url": "https://gemini.google.com/app/jsonconv01"}],
                "safeHtmlItem": [{"html": "<p>JSON answer.</p>"}],
            }
        ]
        zip_path = make_takeout_zip(self.watch_dir / "takeout-20261222T100000Z-001.zip", items)

        # --dry-run --json emits one valid JSON object and no plain [dry-run] text
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = self._run_cli("--file", str(zip_path), "--dry-run", "--json")
        self.assertEqual(rc, 0)
        raw = buf.getvalue()
        self.assertNotIn("[dry-run]", raw)
        payload = json.loads(raw)
        self.assertEqual(payload["mode"], "dry_run")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["entries_would_push"], 1)
        self.assertEqual(payload["entries_pushed"], 0)
        self.assertFalse(payload["threads_truncated"])
        self.assertEqual(len(payload["threads"]), 1)
        self.assertEqual(payload["threads"][0]["thread_id"], "gemini-app-jsonconv01")
        self.assertEqual(payload["threads"][0]["status"], "dry_run")
        self.assertEqual(payload["threads"][0]["messages"], 2)

        # --mark-seen --json
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = self._run_cli("--file", str(zip_path), "--mark-seen", "--json")
        self.assertEqual(rc, 0)
        ms_payload = json.loads(buf.getvalue())
        self.assertEqual(ms_payload["mode"], "mark_seen")
        self.assertTrue(ms_payload["ok"])
        self.assertEqual(ms_payload["entries_marked_seen"], 1)
        self.assertEqual(ms_payload["threads"][0]["status"], "marked_seen")

        # Empty watch directory with --json
        empty_dir = self.tmp / "empty-takeout"
        empty_dir.mkdir()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = self._run_cli("--watch-dir", str(empty_dir), "--json")
        self.assertEqual(rc, 0)
        empty_payload = json.loads(buf.getvalue())
        self.assertEqual(empty_payload["mode"], "ingest")
        self.assertTrue(empty_payload["ok"])
        self.assertEqual(empty_payload["archives_seen"], 0)

        # Missing --file with --json
        missing = self.tmp / "does-not-exist.zip"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = self._run_cli("--file", str(missing), "--json")
        self.assertEqual(rc, 1)
        miss_payload = json.loads(buf.getvalue())
        self.assertFalse(miss_payload["ok"])
        self.assertEqual(miss_payload["archives_failed"], 1)
        self.assertTrue(miss_payload["errors"])

        # Invalid flag combo with --json
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = self._run_cli("--file", str(zip_path), "--mark-seen", "--dry-run", "--json")
        self.assertEqual(rc, 2)
        bad_payload = json.loads(buf.getvalue())
        self.assertFalse(bad_payload["ok"])
        self.assertTrue(bad_payload["errors"])

    def test_status_mode_plain_json_and_invalid_combos(self) -> None:
        missing_watch = self.tmp / "no-takeout-yet"
        missing_db = self.tmp / "no-state" / "state.db"

        # Before anything exists
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ing.run(
                [
                    "--status",
                    "--json",
                    "--watch-dir",
                    str(missing_watch),
                    "--state-db",
                    str(missing_db),
                ]
            )
        self.assertEqual(rc, 0)
        before = json.loads(buf.getvalue())
        self.assertEqual(before["mode"], "status")
        self.assertTrue(before["ok"])
        self.assertFalse(before["watch_dir_exists"])
        self.assertEqual(before["archives_in_watch_dir"], 0)
        self.assertFalse(before["state_db_exists"])
        self.assertEqual(before["pushed_entries"], 0)
        self.assertIsNone(before["last_processed_at"])
        self.assertFalse(missing_db.exists())

        # Invalid combos return 2
        for bad_flag in ("--mark-seen", "--repush"):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = ing.run(
                    [
                        "--status",
                        bad_flag,
                        "--json",
                        "--watch-dir",
                        str(self.watch_dir),
                        "--state-db",
                        str(self.state_db),
                    ]
                )
            self.assertEqual(rc, 2)
            bad = json.loads(buf.getvalue())
            self.assertFalse(bad["ok"])
            self.assertTrue(bad["errors"])

        # After ingesting one archive, --status reports counts in JSON and plain text
        items = [
            {
                "header": "Gemini Apps",
                "title": "Prompted Status check item",
                "time": "2026-12-22T11:00:00Z",
                "products": ["Gemini Apps"],
                "details": [{"url": "https://gemini.google.com/app/statusconv1"}],
                "safeHtmlItem": [{"html": "<p>Status answer.</p>"}],
            }
        ]
        make_takeout_zip(self.watch_dir / "takeout-20261222T110000Z-001.zip", items)
        self.assertEqual(self._run_cli("--watch-dir", str(self.watch_dir)), 0)

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ing.run(
                [
                    "--status",
                    "--json",
                    "--watch-dir",
                    str(self.watch_dir),
                    "--state-db",
                    str(self.state_db),
                ]
            )
        self.assertEqual(rc, 0)
        after = json.loads(buf.getvalue())
        self.assertTrue(after["ok"])
        self.assertTrue(after["watch_dir_exists"])
        self.assertEqual(after["archives_in_watch_dir"], 1)
        self.assertTrue(after["state_db_exists"])
        self.assertEqual(after["archives_complete"], 1)
        self.assertEqual(after["archives_partial"], 0)
        self.assertEqual(after["total_pushed_from_archives"], 1)
        self.assertEqual(after["pushed_entries"], 1)
        self.assertEqual(after["pushed_sources"], 1)
        self.assertEqual(after["tracked_threads"], 1)
        self.assertIsNotNone(after["last_processed_at"])

        plain = io.StringIO()
        with contextlib.redirect_stdout(plain):
            rc = ing.run(
                [
                    "--status",
                    "--watch-dir",
                    str(self.watch_dir),
                    "--state-db",
                    str(self.state_db),
                ]
            )
        self.assertEqual(rc, 0)
        self.assertIn("pushed_entries=1", plain.getvalue())
        self.assertIn("archives=1", plain.getvalue())

    def test_threads_truncated_flag_when_exceeding_cap(self) -> None:
        items = [
            {
                "header": "Gemini Apps",
                "title": f"Prompted Thread {idx}",
                "time": f"2026-12-22T12:0{idx}:00Z",
                "products": ["Gemini Apps"],
                "details": [{"url": f"https://gemini.google.com/app/capconv00{idx}"}],
                "safeHtmlItem": [{"html": f"<p>Answer {idx}.</p>"}],
            }
            for idx in range(3)
        ]
        zip_path = make_takeout_zip(self.watch_dir / "takeout-20261222T120000Z-001.zip", items)
        buf = io.StringIO()
        with mock.patch.object(ing, "MAX_SUMMARY_THREADS", 2):
            with contextlib.redirect_stdout(buf):
                rc = self._run_cli("--file", str(zip_path), "--dry-run", "--json")
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["threads_truncated"])
        self.assertEqual(len(payload["threads"]), 2)
        self.assertEqual(payload["entries_would_push"], 3)


if __name__ == "__main__":
    unittest.main()
