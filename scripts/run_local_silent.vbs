Set fso = CreateObject("Scripting.FileSystemObject")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
psScript = scriptDir & "\run_local.ps1"
cmd = "powershell.exe -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File """ & psScript & """"
' 0 = SW_HIDE (Win32 level hidden: never flashes a console window or steals game focus)
CreateObject("WScript.Shell").Run cmd, 0, False
