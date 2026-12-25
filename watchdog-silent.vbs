' Windowless launcher for the Gemini Web Windows MCP watchdog.
' Double-clicking this file never opens a console window.
' Equivalent to `watchdog.cmd start`: the control plane keeps it idempotent.
'
' IMPORTANT: this file must stay pure ASCII. Windows Script Host reads .vbs as
' ANSI, so UTF-8 comments would be decoded as garbage and fail to parse.
Option Explicit

Dim fs, shell, install, ctl, pythonw
Set fs = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

install = fs.GetParentFolderName(WScript.ScriptFullName)
ctl = install & "\watchdog.cmd"
pythonw = install & "\.runtime\service-venv\Scripts\pythonw.exe"

If Not fs.FileExists(ctl) Then
    MsgBox "watchdog.cmd not found: " & vbCrLf & ctl, 16, "Gemini Web MCP"
    WScript.Quit 1
End If

If Not fs.FileExists(pythonw) Then
    MsgBox "service-venv interpreter not found: " & vbCrLf & pythonw, 16, "Gemini Web MCP"
    WScript.Quit 1
End If

shell.CurrentDirectory = install
' 0 = hidden window, False = do not wait. Status: watchdog.cmd status
shell.Run "cmd /c """ & ctl & """ start", 0, False
