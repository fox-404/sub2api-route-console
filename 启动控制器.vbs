' Sub2API Channel Controller - silent launcher (no console window)
' Double-click this file: only the control GUI shows, no cmd window.
Option Explicit
Dim WshShell, fso, here, py, script
Set WshShell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
here = fso.GetParentFolderName(WScript.ScriptFullName)
py = "D:\program\anaconda\pythonw.exe"
If Not fso.FileExists(py) Then py = "pythonw.exe"
script = here & "\channel_controller.py"
WshShell.CurrentDirectory = here
WshShell.Run """" & py & """ """ & script & """", 0, False
