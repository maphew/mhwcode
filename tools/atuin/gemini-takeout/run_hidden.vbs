' Run any command hidden (no console window flash) and propagate its exit code.
Option Explicit

Dim sh, i, arg, cmd, rc
If WScript.Arguments.Count = 0 Then
    WScript.Quit 2
End If

cmd = ""
For i = 0 To WScript.Arguments.Count - 1
    arg = WScript.Arguments(i)
    arg = Replace(arg, """", """""")
    If cmd <> "" Then
        cmd = cmd & " "
    End If
    cmd = cmd & """" & arg & """"
Next

Set sh = CreateObject("WScript.Shell")
rc = sh.Run(cmd, 0, True)
WScript.Quit rc
