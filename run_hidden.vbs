' ============================================================
'  run_hidden.vbs  (optional)
'  Runs refresh_only.bat with NO console window, so a scheduled
'  task will not flash a black box on screen.
'
'  In Task Scheduler, point the action at:
'      wscript.exe "D:\...\run_hidden.vbs"
'  The exit code of refresh_only.bat is passed back to the task,
'  so "Last Run Result" in Task Scheduler still reflects success.
' ============================================================

Option Explicit

Dim fso, sh, base, rc
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh  = CreateObject("WScript.Shell")

base = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = base

' 0 = hidden window, True = wait for completion (so we get the exit code)
' NOTE: """ produces the single leading quote; the trailing """ closes it.
rc = sh.Run(""" & base & "\refresh_only.bat""", 0, True)
WScript.Quit rc
