Option Explicit
Dim files, shell, folder, state, cmd, launch
Set files = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
folder = files.GetParentFolderName(WScript.ScriptFullName)
state = folder & "\.local"
If Not files.FolderExists(state) Then files.CreateFolder state
cmd = shell.ExpandEnvironmentStrings("%ComSpec%")
shell.CurrentDirectory = folder
launch = Chr(34) & cmd & Chr(34) & " /d /s /c " & Chr(34) & _
         "start.cmd --background >> .local\launcher.log 2>&1" & Chr(34)
shell.Run launch, 0, False
