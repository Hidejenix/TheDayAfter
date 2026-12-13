Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

scriptPath = fso.BuildPath(fso.GetParentFolderName(WScript.ScriptFullName), "tdb_launcher.py")
command = "pythonw -I " & Chr(34) & scriptPath & Chr(34)

On Error Resume Next
shell.Run command, 0, False
If Err.Number <> 0 Then
    MsgBox "Python 3.11+ with pythonw.exe was not found on PATH.", vbExclamation, "TDB Online"
End If
