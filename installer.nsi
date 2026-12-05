Unicode true
ManifestDPIAware true

!define APP_NAME "MarkizAgent"
!define APP_VERSION "1.9.1"
!define APP_PUBLISHER "MarkizAgent contributors"
!define APP_URL "https://github.com/ilyshaxoroshi/markizagent"
!define APP_EXE "markizagent.exe"
!define UNINST_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\MarkizAgent"

Name "${APP_NAME} ${APP_VERSION}"
OutFile "dist\MarkizAgent-${APP_VERSION}-setup.exe"
InstallDir "$LOCALAPPDATA\Programs\MarkizAgent"
InstallDirRegKey HKCU "Software\MarkizAgent" "InstallDir"
RequestExecutionLevel user
SetCompressor /SOLID lzma
SetCompressorDictSize 32
CRCCheck on
XPStyle on
BrandingText "${APP_NAME} ${APP_VERSION}"

VIProductVersion "${APP_VERSION}.0"
VIAddVersionKey "ProductName" "${APP_NAME}"
VIAddVersionKey "ProductVersion" "${APP_VERSION}"
VIAddVersionKey "FileVersion" "${APP_VERSION}"
VIAddVersionKey "FileDescription" "${APP_NAME} installer"
VIAddVersionKey "LegalCopyright" "MIT License"
VIAddVersionKey "CompanyName" "${APP_PUBLISHER}"

!include "MUI2.nsh"

!define MUI_ABORTWARNING
!define MUI_FINISHPAGE_SHOWREADME "$INSTDIR\README-FIRST.txt"
!define MUI_FINISHPAGE_SHOWREADME_TEXT "Open the quick-start guide"
!define MUI_FINISHPAGE_LINK "GitHub: MarkizAgent"
!define MUI_FINISHPAGE_LINK_LOCATION "${APP_URL}"
!define MUI_FINISHPAGE_TEXT "MarkizAgent is installed.$\r$\n$\r$\nOpen a new Command Prompt and type: markizagent$\r$\n$\r$\nIf the command is not found, close and reopen Command Prompt - PATH updates for new windows."

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES

!insertmacro MUI_LANGUAGE "English"

Section "MarkizAgent" SecCore
  SectionIn RO
  SetShellVarContext current
  SetOutPath "$INSTDIR"
  File "dist\markizagent.exe"
  File "README.md"
  File "LICENSE"
  File ".env.example"
  File "installer\README-FIRST.txt"
  File "installer\path.ps1"
  WriteUninstaller "$INSTDIR\uninstall.exe"

  ExecWait 'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$INSTDIR\path.ps1" "$INSTDIR"' $0
  StrCmp $0 "0" path_ok
    IfSilent path_ok
    MessageBox MB_ICONEXCLAMATION|MB_OK "Could not add MarkizAgent to PATH automatically.$\r$\n$\r$\nAdd this folder manually:$\r$\n$INSTDIR"
  path_ok:
  SendMessage 0xFFFF 0x001A 0 "STR:Environment" /TIMEOUT=5000

  WriteRegStr HKCU "Software\MarkizAgent" "InstallDir" "$INSTDIR"
  WriteRegStr HKCU "${UNINST_KEY}" "DisplayName" "${APP_NAME}"
  WriteRegStr HKCU "${UNINST_KEY}" "DisplayVersion" "${APP_VERSION}"
  WriteRegStr HKCU "${UNINST_KEY}" "Publisher" "${APP_PUBLISHER}"
  WriteRegStr HKCU "${UNINST_KEY}" "URLInfoAbout" "${APP_URL}"
  WriteRegStr HKCU "${UNINST_KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${UNINST_KEY}" "DisplayIcon" "$INSTDIR\${APP_EXE}"
  WriteRegStr HKCU "${UNINST_KEY}" "UninstallString" "$INSTDIR\uninstall.exe"
  WriteRegDWORD HKCU "${UNINST_KEY}" "NoModify" 1
  WriteRegDWORD HKCU "${UNINST_KEY}" "NoRepair" 1
  WriteRegDWORD HKCU "${UNINST_KEY}" "EstimatedSize" 30000
SectionEnd

Section "Uninstall"
  SetShellVarContext current
  ExecWait 'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$INSTDIR\path.ps1" "$INSTDIR" -Remove' $0
  SendMessage 0xFFFF 0x001A 0 "STR:Environment" /TIMEOUT=5000

  Delete "$INSTDIR\markizagent.exe"
  Delete "$INSTDIR\README.md"
  Delete "$INSTDIR\LICENSE"
  Delete "$INSTDIR\.env.example"
  Delete "$INSTDIR\README-FIRST.txt"
  Delete "$INSTDIR\path.ps1"
  Delete "$INSTDIR\uninstall.exe"
  RMDir "$INSTDIR"

  DeleteRegKey HKCU "${UNINST_KEY}"
  DeleteRegKey HKCU "Software\MarkizAgent"
SectionEnd
