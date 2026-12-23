; Handset's Windows installer: for the person who runs it alone, in their own app folder, so Windows
; asks for no administrator. makensis -DVERSION=... -DFROM=dist\Handset -DTO=Handset-Setup.exe windows.nsi
; Silent: /S to install, uninstall.exe /S to take it off.
Unicode true
SetCompressor /SOLID lzma
!include MUI2.nsh
!include FileFunc.nsh

!define ENTRY "Software\Microsoft\Windows\CurrentVersion\Uninstall\Handset"

Name "Handset"
OutFile "${TO}"
InstallDir "$LOCALAPPDATA\Programs\Handset"
RequestExecutionLevel user
BrandingText " "
ShowInstDetails nevershow
ShowUninstDetails nevershow
VIProductVersion "${VERSION}.0"
VIAddVersionKey ProductName "Handset"
VIAddVersionKey FileDescription "Handset's installer"
VIAddVersionKey FileVersion "${VERSION}"
VIAddVersionKey ProductVersion "${VERSION}"
VIAddVersionKey LegalCopyright "GNU General Public License 3 or later"

!define MUI_ICON "${ICON}"
!define MUI_UNICON "${ICON}"
!define MUI_FINISHPAGE_RUN "$INSTDIR\Handset.exe"
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE English

; Handset holds its own files while it runs. What it does without a window (Handset --sync) is told to go
; (system/windows.py); its windows are the person's to close (silent: the installer stops). Its helpers,
; and GLib's session bus (gdbus.exe), end by themselves a few seconds after it.
!macro CLOSED un
Function ${un}Closed
  StrCpy $2 0 ; how many half seconds more it may take
  System::Call 'kernel32::OpenEventW(i 2, i 0, w "Local\HandsetGo") p .r0'
  StrCmp $0 0 again
  System::Call 'kernel32::SetEvent(p r0)'
  System::Call 'kernel32::CloseHandle(p r0)'
  StrCpy $2 30
  again:
  StrCpy $3 "$INSTDIR\Handset.exe"
  Call ${un}Held
  StrCmp $0 0 parts
  StrCmp $2 0 open
  IntOp $2 $2 - 1
  Sleep 500
  Goto again
  open:
  MessageBox MB_RETRYCANCEL "Handset is open. Close its windows, then try again." /SD IDCANCEL IDRETRY again
  SetErrorLevel 2
  Quit
  parts:
  StrCpy $2 24
  part:
  StrCpy $3 "$INSTDIR\_internal\gdbus.exe"
  Call ${un}Held
  StrCmp $0 0 0 wait
  StrCpy $3 "$INSTDIR\_internal\handset-desk.exe"
  Call ${un}Held
  StrCmp $0 0 0 wait
  StrCpy $3 "$INSTDIR\_internal\handset-ios.exe"
  Call ${un}Held
  StrCmp $0 0 done
  wait:
  IntOp $2 $2 - 1
  Sleep 500
  StrCmp $2 0 done part
  done:
FunctionEnd

; Handset's parts gone. Its camera may be in use by a video app, which Windows lets be moved, not deleted:
; out of the way, then, and gone the next time.
Function ${un}PartsGone
  RMDir /r "$INSTDIR\camera-before"
  IfFileExists "$INSTDIR\_internal\handset-camera*.dll" 0 none
  CreateDirectory "$INSTDIR\camera-before"
  GetTempFileName $1 "$INSTDIR\camera-before"
  Delete "$1"
  CreateDirectory "$1"
  Rename "$INSTDIR\_internal\handset-camera.dll" "$1\handset-camera.dll"
  Rename "$INSTDIR\_internal\handset-camera-32.dll" "$1\handset-camera-32.dll"
  RMDir /r "$INSTDIR\camera-before"
  none:
  RMDir /r "$INSTDIR\_internal"
FunctionEnd

; $0: 1 where the program $3 runs, 0 where it doesn't, or isn't there.
Function ${un}Held
  StrCpy $0 0
  IfFileExists "$3" 0 not
  ClearErrors
  FileOpen $1 "$3" a
  IfErrors 0 free
  StrCpy $0 1
  Goto not
  free:
  FileClose $1
  not:
FunctionEnd
!macroend
!insertmacro CLOSED ""
!insertmacro CLOSED "un."

Section
  Call Closed
  SetOutPath "$INSTDIR"
  Call PartsGone ; the last version's own parts
  File /r "${FROM}\*"
  WriteUninstaller "$INSTDIR\uninstall.exe"
  CreateShortcut "$SMPROGRAMS\Handset.lnk" "$INSTDIR\Handset.exe"
  CreateShortcut "$SENDTO\Nearby phone.lnk" "$INSTDIR\Handset.exe" "--send" ; the Explorer's Send to
  WriteRegStr HKCU "${ENTRY}" DisplayName "Handset"
  WriteRegStr HKCU "${ENTRY}" DisplayVersion "${VERSION}"
  WriteRegStr HKCU "${ENTRY}" DisplayIcon "$INSTDIR\Handset.exe"
  WriteRegStr HKCU "${ENTRY}" InstallLocation "$INSTDIR"
  WriteRegStr HKCU "${ENTRY}" UninstallString '"$INSTDIR\uninstall.exe"'
  WriteRegStr HKCU "${ENTRY}" QuietUninstallString '"$INSTDIR\uninstall.exe" /S'
  WriteRegDWORD HKCU "${ENTRY}" NoModify 1
  WriteRegDWORD HKCU "${ENTRY}" NoRepair 1
  ${GetSize} "$INSTDIR" "/S=0K" $0 $1 $2
  IntFmt $0 "0x%08X" $0
  WriteRegDWORD HKCU "${ENTRY}" EstimatedSize "$0"
SectionEnd

; Handset's settings and its phones stay, for if it comes back.
Section Uninstall
  Call un.Closed
  ExecWait '"$INSTDIR\Handset.exe" --forget-all' ; the phones' apps in the Start menu, and what Windows knows of it
  Call un.PartsGone
  Delete "$INSTDIR\Handset.exe"
  Delete "$INSTDIR\uninstall.exe"
  RMDir "$INSTDIR"
  Delete "$SMPROGRAMS\Handset.lnk"
  Delete "$SENDTO\Nearby phone.lnk"
  DeleteRegKey HKCU "${ENTRY}"
SectionEnd
