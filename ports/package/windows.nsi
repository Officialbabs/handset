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

; A Handset that's open holds its own file: it has to be closed first (silent: the installer stops).
; GLib's session bus (gdbus.exe), which it started, ends by itself a few seconds after it.
!macro CLOSED un
Function ${un}Closed
  StrCpy $1 0
  bus:
  IfFileExists "$INSTDIR\_internal\gdbus.exe" 0 again
  ClearErrors
  FileOpen $0 "$INSTDIR\_internal\gdbus.exe" a
  IfErrors 0 gone
  IntOp $1 $1 + 1
  IntCmp $1 24 again ; twelve seconds: Handset's open, then
  Sleep 500
  Goto bus
  gone:
  FileClose $0
  again:
  IfFileExists "$INSTDIR\Handset.exe" 0 done
  ClearErrors
  FileOpen $0 "$INSTDIR\Handset.exe" a
  IfErrors open
  FileClose $0
  Goto done
  open:
  MessageBox MB_RETRYCANCEL "Handset is open. Close its windows, then try again." /SD IDCANCEL IDRETRY again
  SetErrorLevel 2
  Quit
  done:
FunctionEnd
!macroend
!insertmacro CLOSED ""
!insertmacro CLOSED "un."

Section
  Call Closed
  SetOutPath "$INSTDIR"
  RMDir /r "$INSTDIR\_internal" ; the last version's own parts
  File /r "${FROM}\*"
  WriteUninstaller "$INSTDIR\uninstall.exe"
  CreateShortcut "$SMPROGRAMS\Handset.lnk" "$INSTDIR\Handset.exe"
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
  RMDir /r "$INSTDIR\_internal"
  Delete "$INSTDIR\Handset.exe"
  Delete "$INSTDIR\uninstall.exe"
  RMDir "$INSTDIR"
  Delete "$SMPROGRAMS\Handset.lnk"
  DeleteRegKey HKCU "${ENTRY}"
SectionEnd
