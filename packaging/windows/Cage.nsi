Unicode true
RequestExecutionLevel user
; Per-file decompression avoids a full payload copy in the system TEMP drive.
SetCompressor lzma
SetCompressorDictSize 32
ManifestDPIAware true
ManifestSupportedOS all

!include MUI2.nsh
!define MUI_ICON "Cage.ico"
!define MUI_UNICON "Cage.ico"
!include LogicLib.nsh
!include FileFunc.nsh
!include x64.nsh
!include WinVer.nsh
!include nsDialogs.nsh

!ifndef APP_DIR
  !error "APP_DIR is required"
!endif
!ifndef VERSION
  !error "VERSION is required"
!endif
!ifndef VERSION_NUMERIC
  !error "VERSION_NUMERIC is required"
!endif
!ifndef OUTPUT_FILE
  !error "OUTPUT_FILE is required"
!endif

!define APP_ID "io.github.lee-xeo.claude-cage"
!define UNINSTALL_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\ClaudeCage"
!define WEBVIEW2_APP_ID "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
Name "Super Cage ${VERSION}"
OutFile "${OUTPUT_FILE}"
InstallDir "$LOCALAPPDATA\Programs\Cage"
InstallDirRegKey HKCU "${UNINSTALL_KEY}" "InstallLocation"
VIProductVersion "${VERSION_NUMERIC}"
; ProductName stays "Cage": the in-app updater verifies it before installing.
VIAddVersionKey /LANG=1033 "ProductName" "Cage"
VIAddVersionKey /LANG=1033 "ProductVersion" "${VERSION}"
VIAddVersionKey /LANG=1033 "FileVersion" "${VERSION}"
VIAddVersionKey /LANG=1033 "FileDescription" "Super Cage Windows Installer"
VIAddVersionKey /LANG=1033 "LegalCopyright" "Cage contributors"

!ifdef SIGN_SCRIPT
  !uninstfinalize '"${SIGN_PWSH}" -NoProfile -File "${SIGN_SCRIPT}" -Path "%1"' = 0
!endif
; scripts/release/sign-windows.mjs signs on the release Mac instead.
!ifdef SIGN_COMMAND
  !uninstfinalize '"${SIGN_COMMAND}" "%1"' = 0
!endif

!define MUI_ABORTWARNING
!define MUI_FINISHPAGE_RUN "$INSTDIR\Cage.exe"
!define MUI_FINISHPAGE_RUN_NOTCHECKED
!define MUI_FINISHPAGE_TEXT "Super Cage is installed.$\r$\n$\r$\nIf virtualization is unavailable, enable Windows Hypervisor Platform in Windows Features and restart Windows. Your projects and Super Cage data are preserved during upgrades and uninstall."
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_LICENSE "${APP_DIR}/LICENSE.txt"
!define MUI_DIRECTORYPAGE_TEXT_TOP "$(CageDirectoryHelp)"
!define MUI_PAGE_CUSTOMFUNCTION_LEAVE DirectoryPageLeave
!insertmacro MUI_PAGE_DIRECTORY
Page custom ShortcutOptionsPage ShortcutOptionsLeave
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "English"
!insertmacro MUI_LANGUAGE "SimpChinese"

LangString CageDirectoryHelp ${LANG_ENGLISH} "Choose where to install the Super Cage application. On first launch, you can choose a separate drive for the Linux image, download cache, and virtual disks before starting the environment."
LangString CageDirectoryHelp ${LANG_SIMPCHINESE} "请选择 Super Cage 程序的安装目录。首次打开 Super Cage 后，可以在启动环境前单独选择存放 Linux 镜像、下载缓存和虚拟磁盘的磁盘。"
LangString CageShortcutsTitle ${LANG_ENGLISH} "Shortcuts"
LangString CageShortcutsTitle ${LANG_SIMPCHINESE} "快捷方式"
LangString CageShortcutsHelp ${LANG_ENGLISH} "Choose where to add Super Cage shortcuts for your Windows account."
LangString CageShortcutsHelp ${LANG_SIMPCHINESE} "选择为当前 Windows 用户添加的 Super Cage 快捷方式。"
LangString CageDesktopShortcut ${LANG_ENGLISH} "Add a desktop shortcut"
LangString CageDesktopShortcut ${LANG_SIMPCHINESE} "添加桌面快捷方式"
LangString CageStartMenuShortcuts ${LANG_ENGLISH} "Add to the Start menu"
LangString CageStartMenuShortcuts ${LANG_SIMPCHINESE} "添加到开始菜单"
LangString CageRootDestination ${LANG_ENGLISH} "Choose a dedicated application folder."
LangString CageRootDestination ${LANG_SIMPCHINESE} "请为 Super Cage 选择单独的文件夹，不要直接装到磁盘根目录。"
LangString CageForeignDestination ${LANG_ENGLISH} "The destination contains files that do not belong to Super Cage. Choose an empty folder or the folder of an earlier Super Cage installation."
LangString CageUnwritableDestination ${LANG_ENGLISH} "Could not write to the destination folder. Check its permissions and retry."
LangString CageUnwritableDestination ${LANG_SIMPCHINESE} "无法写入所选文件夹，请检查文件夹权限后重试。"
LangString CageForeignDestination ${LANG_SIMPCHINESE} "所选文件夹里有不属于 Super Cage 的文件。请选择空文件夹，或原来的 Super Cage 安装目录。"

LangString CageReleasing ${LANG_ENGLISH} "Waiting for the Super Cage background service to end..."
LangString CageReleasing ${LANG_SIMPCHINESE} "正在等待 Super Cage 后台服务退出…"
LangString CageWindowOpen ${LANG_ENGLISH} "Super Cage is still open. Closing its window only hides it.$\r$\n$\r$\nRight-click the Super Cage icon in the notification area, choose Quit Super Cage, then retry. If it does not respond, restart Windows and run this program before opening Super Cage."
LangString CageWindowOpen ${LANG_SIMPCHINESE} "Super Cage 仍在运行，关闭窗口只会把它隐藏到托盘。$\r$\n$\r$\n请右键任务栏托盘中的 Super Cage 图标，选择“退出 Super Cage…”，退出后点“重试”。如果没有响应，请重新启动 Windows，先不要打开 Super Cage，直接运行本程序。"
LangString CageEnvironmentRunning ${LANG_ENGLISH} "A Super Cage environment is still running or busy in the background. $StopMessage$\r$\n$\r$\nOpen Super Cage, save your work, stop the environment and quit (Stop environment and quit), then retry."
LangString CageEnvironmentRunning ${LANG_SIMPCHINESE} "Super Cage 环境仍在后台运行或执行任务。$StopMessage$\r$\n$\r$\n请打开 Super Cage，保存工作后选择“停止环境并退出”，再点“重试”。"
LangString CageBackgroundRefused ${LANG_ENGLISH} "The Super Cage background service did not end:$\r$\n$StopMessage$\r$\n$\r$\nResolve this and retry. If it does not respond, restart Windows and run this program before opening Super Cage."
LangString CageBackgroundRefused ${LANG_SIMPCHINESE} "Super Cage 后台服务未能退出：$\r$\n$StopMessage$\r$\n$\r$\n请按提示处理后点“重试”。如果后台没有响应，请重新启动 Windows，先不要打开 Super Cage，直接运行本程序。"
LangString CageMachineRunning ${LANG_ENGLISH} "A Super Cage virtual machine is still running: $StopMessage$\r$\n$\r$\nOpen Super Cage, save your work, stop the environment and quit, then retry."
LangString CageMachineRunning ${LANG_SIMPCHINESE} "Super Cage 虚拟机仍在运行：$StopMessage$\r$\n$\r$\n请打开 Super Cage，保存工作后选择“停止环境并退出”，再点“重试”。"
LangString CageFileInUse ${LANG_ENGLISH} "$INSTDIR\$BlockedFile is in use (Windows error $BlockedError). $StopMessage$\r$\n$\r$\nClose the program that uses it and retry. If you cannot find it, restart Windows and run this program before opening Super Cage."
LangString CageFileInUse ${LANG_SIMPCHINESE} "$INSTDIR\$BlockedFile 正在使用中（Windows 错误 $BlockedError）。$StopMessage$\r$\n$\r$\n请结束占用它的程序后点“重试”。如果找不到，请重新启动 Windows，先不要打开 Super Cage，直接运行本程序。"
LangString CageFileUnwritable ${LANG_ENGLISH} "$INSTDIR\$BlockedFile cannot be written (Windows error $BlockedError).$\r$\n$\r$\nCheck the file's permissions and read-only attribute, and whether security software blocks it, then retry."
LangString CageFileUnwritable ${LANG_SIMPCHINESE} "无法写入 $INSTDIR\$BlockedFile（Windows 错误 $BlockedError）。$\r$\n$\r$\n请检查文件权限和只读属性，以及是否被安全软件拦截，然后点“重试”。"

!include "CageInstallerOptions.nsh"
Var StageDir
Var BackupDir
Var ExistingInstall
Var DesktopShortcutControl
Var StartMenuShortcutsControl
Var InstallationMutex
Var TransactionRecord
Var InstallPhase
Var InstallOutcome
Var HelperExit
Var DiagnosticArguments
Var BlockedFile
Var BlockedError
Var StopCode
Var StopMessage

Function WriteInstallDiagnostic
  ${If} $DiagnosticFile != ""
    Push $2
    Push $3
    StrCpy $3 0
    IfErrors 0 +2
      StrCpy $3 1
    ClearErrors
    FileOpen $2 "$DiagnosticFile" w
    ${IfNot} ${Errors}
      FileWrite $2 '{"phase":"$InstallPhase","status":"$InstallOutcome","helperExit":"$HelperExit"}$\r$\n'
      FileClose $2
    ${EndIf}
    ${If} $3 == 1
      SetErrors
    ${Else}
      ClearErrors
    ${EndIf}
    Pop $3
    Pop $2
  ${EndIf}
FunctionEnd

!macro InstallPhase NAME
  StrCpy $InstallPhase "${NAME}"
  Call WriteInstallDiagnostic
!macroend

Function un.WriteInstallDiagnostic
  ${If} $DiagnosticFile != ""
    Push $2
    Push $3
    StrCpy $3 0
    IfErrors 0 +2
      StrCpy $3 1
    ClearErrors
    FileOpen $2 "$DiagnosticFile" w
    ${IfNot} ${Errors}
      FileWrite $2 '{"phase":"$InstallPhase","status":"$InstallOutcome","helperExit":"$HelperExit"}$\r$\n'
      FileClose $2
    ${EndIf}
    ${If} $3 == 1
      SetErrors
    ${Else}
      ClearErrors
    ${EndIf}
    Pop $3
    Pop $2
  ${EndIf}
FunctionEnd

!macro UninstallPhase NAME
  StrCpy $InstallPhase "${NAME}"
  Call un.WriteInstallDiagnostic
!macroend

Function un.onUninstFailed
  StrCpy $InstallOutcome "failed"
  Call un.WriteInstallDiagnostic
FunctionEnd

Function un.onUninstSuccess
  StrCpy $InstallOutcome "success"
  !insertmacro UninstallPhase "completed"
FunctionEnd

Function .onInstFailed
  StrCpy $InstallOutcome "failed"
  Call WriteInstallDiagnostic
FunctionEnd

Function .onInstSuccess
  StrCpy $InstallOutcome "success"
  Call WriteInstallDiagnostic
FunctionEnd

!macro RemoveLegacyShortcuts
  Delete "$DESKTOP\Cage.lnk"
  Delete "$SMPROGRAMS\Cage\Cage.lnk"
  Delete "$SMPROGRAMS\Cage\Uninstall Cage.lnk"
  RMDir "$SMPROGRAMS\Cage"
!macroend

!macro AcquireInstallationMutex
  ; NSIS and UpdateInstaller both reject an existing named object and keep
  ; their handle until the transaction ends. No caller waits for ownership.
  System::Call 'kernel32::CreateMutexW(p 0, i 0, w "Global\Cage.Installation") p.r0 ?e'
  Pop $1
  ${If} $0 == 0
    SetErrorLevel 2
    Abort "无法锁定 Super Cage 安装操作，请核对系统权限后重试。"
  ${EndIf}
  StrCpy $InstallationMutex $0
  ${If} $1 == 183
    SetErrorLevel 2
    Abort "另一个 Super Cage 安装或卸载仍在进行，请等待完成后重试。"
  ${EndIf}
!macroend

Function .onGUIEnd
  ${If} $InstallationMutex != ""
    System::Call 'kernel32::CloseHandle(p $InstallationMutex)'
  ${EndIf}
FunctionEnd

Function un.onGUIEnd
  ${If} $InstallationMutex != ""
    System::Call 'kernel32::CloseHandle(p $InstallationMutex)'
  ${EndIf}
FunctionEnd

Function LoadShortcutOptions
  ; Fresh installs enable both entries. Older installs inherit actual shortcuts.
  StrCpy $DesktopShortcut 1
  StrCpy $StartMenuShortcuts 1
  ReadRegStr $0 HKCU "${UNINSTALL_KEY}" "InstallLocation"
  ${If} $0 != ""
    StrCpy $DesktopShortcut 0
    StrCpy $StartMenuShortcuts 0
    ; Installs from before the Super Cage rename use the Cage shortcut names.
    ${If} ${FileExists} "$DESKTOP\Super Cage.lnk"
    ${OrIf} ${FileExists} "$DESKTOP\Cage.lnk"
      StrCpy $DesktopShortcut 1
    ${EndIf}
    ${If} ${FileExists} "$SMPROGRAMS\Super Cage\Super Cage.lnk"
    ${OrIf} ${FileExists} "$SMPROGRAMS\Cage\Cage.lnk"
      StrCpy $StartMenuShortcuts 1
    ${EndIf}
  ${EndIf}
  ClearErrors
  ReadRegDWORD $0 HKCU "${UNINSTALL_KEY}" "DesktopShortcut"
  ${IfNot} ${Errors}
    StrCpy $DesktopShortcut $0
  ${EndIf}
  ClearErrors
  ReadRegDWORD $0 HKCU "${UNINSTALL_KEY}" "StartMenuShortcuts"
  ${IfNot} ${Errors}
    StrCpy $StartMenuShortcuts $0
  ${EndIf}
FunctionEnd

Function ShortcutOptionsPage
  !insertmacro MUI_HEADER_TEXT "$(CageShortcutsTitle)" "$(CageShortcutsHelp)"
  nsDialogs::Create 1018
  Pop $0
  ${If} $0 == error
    Abort
  ${EndIf}
  ${NSD_CreateCheckbox} 0 8u 100% 16u "$(CageDesktopShortcut)"
  Pop $DesktopShortcutControl
  ${NSD_SetState} $DesktopShortcutControl $DesktopShortcut
  ${NSD_CreateCheckbox} 0 36u 100% 16u "$(CageStartMenuShortcuts)"
  Pop $StartMenuShortcutsControl
  ${NSD_SetState} $StartMenuShortcutsControl $StartMenuShortcuts
  ${NSD_OnBack} ShortcutOptionsLeave
  nsDialogs::Show
FunctionEnd

Function ShortcutOptionsLeave
  ${NSD_GetState} $DesktopShortcutControl $DesktopShortcut
  ${NSD_GetState} $StartMenuShortcutsControl $StartMenuShortcuts
FunctionEnd

Function SetDefaultInstallDirectory
  ${If} $CageInstallDirectory != ""
    StrCpy $INSTDIR $CageInstallDirectory
    Return
  ${EndIf}
  ; Keep upgrades in the registered location, including installations on C:.
  ReadRegStr $0 HKCU "${UNINSTALL_KEY}" "InstallLocation"
  ${If} $0 != ""
    StrCpy $INSTDIR $0
    Return
  ${EndIf}
  System::Call 'kernel32::GetDriveTypeW(w "D:\") i .r0'
  ${If} $0 == 3
    StrCpy $1 $INSTDIR
    StrCpy $INSTDIR "D:\Cage"
    ; Another program's D:\Cage keeps the per-user default.
    Call ClassifyDestination
    ${If} $0 == "foreign"
      StrCpy $INSTDIR $1
    ${EndIf}
  ${EndIf}
FunctionEnd

!macro ProbeProgramFile FILE
  ${If} $BlockedFile == ""
  ${AndIf} ${FileExists} "$INSTDIR\${FILE}"
    ; Exclusive write access also detects images whose VM/controller has no window.
    System::Call 'kernel32::CreateFileW(w "$INSTDIR\${FILE}", i 0x40000000, i 0, p 0, i 3, i 0, p 0) p .r0 ?e'
    Pop $1
    ${If} $0 == -1
      StrCpy $BlockedFile "${FILE}"
      StrCpy $BlockedError $1
    ${Else}
      System::Call 'kernel32::CloseHandle(p r0)'
    ${EndIf}
  ${EndIf}
!macroend

!macro ApplicationReleaseFunctions UN
; Sets $BlockedFile and $BlockedError for the first program file that cannot be
; replaced, or $BlockedFile to "". Process exit can precede release of its
; executable's sharing lock, so sharing and lock violations are retried briefly.
Function ${UN}FindBlockedFile
  Push $0
  Push $1
  Push $2
  StrCpy $2 0
  ${Do}
    StrCpy $BlockedFile ""
    StrCpy $BlockedError ""
    !insertmacro ProbeProgramFile "Cage.exe"
    !insertmacro ProbeProgramFile "resources\cage.exe"
    !insertmacro ProbeProgramFile "resources\cage-attach.exe"
    !insertmacro ProbeProgramFile "resources\mihomo.exe"
    !insertmacro ProbeProgramFile "resources\runtime\qemu\qemu-system-x86_64.exe"
    ${If} $BlockedFile == ""
      ${ExitDo}
    ${EndIf}
    ${If} $BlockedError != 32
    ${AndIf} $BlockedError != 33
      ${ExitDo}
    ${EndIf}
    IntOp $2 $2 + 1
    ${If} $2 >= 30
      ${ExitDo}
    ${EndIf}
    Sleep 100
  ${Loop}
  Pop $2
  Pop $1
  Pop $0
FunctionEnd

; Sets $StopCode and $StopMessage.
Function ${UN}RunStopHelper
  Push $1
  Push $2
  InitPluginsDir
  SetOutPath "$PLUGINSDIR"
  File /oname=stop-application.ps1 "stop-application.ps1"
  ; The helper and the program it asks must not keep the installation folder.
  SetOutPath "$TEMP"
  Delete "$PLUGINSDIR\stop-application.txt"
  nsExec::ExecToStack '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "$PLUGINSDIR\stop-application.ps1" -Target "$INSTDIR" -Report "$PLUGINSDIR\stop-application.txt"'
  Pop $StopCode
  Pop $1
  StrCpy $StopMessage ""
  ClearErrors
  FileOpen $2 "$PLUGINSDIR\stop-application.txt" r
  ${IfNot} ${Errors}
    FileReadUTF16LE $2 $StopMessage
    FileClose $2
  ${EndIf}
  ClearErrors
  Pop $2
  Pop $1
FunctionEnd

; Returns once every program file can be replaced, or aborts. Quitting Super
; Cage keeps its controllers, so a blocked file usually means one of them: it
; is asked to leave, and refuses while its environment has work. Processes are
; never ended and an environment is never stopped from here.
Function ${UN}ReleaseApplication
  Call ${UN}FindBlockedFile
  ${DoWhile} $BlockedFile != ""
    StrCpy $HelperExit "application_file_in_use"
    ${If} $BlockedError != 32
    ${AndIf} $BlockedError != 33
      StrCpy $HelperExit "application_file_unwritable"
      StrCpy $StopMessage "$(CageFileUnwritable)"
    ${ElseIf} $BlockedFile == "Cage.exe"
      StrCpy $HelperExit "application_window_open"
      StrCpy $StopMessage "$(CageWindowOpen)"
    ${Else}
      DetailPrint "$(CageReleasing)"
      Call ${UN}RunStopHelper
      Call ${UN}FindBlockedFile
      ${If} $BlockedFile == ""
        ${ExitDo}
      ${EndIf}
      ${If} $StopCode == 20
        StrCpy $HelperExit "application_environment_running"
        StrCpy $StopMessage "$(CageEnvironmentRunning)"
      ${ElseIf} $StopCode == 21
        StrCpy $HelperExit "application_background_refused"
        StrCpy $StopMessage "$(CageBackgroundRefused)"
      ${ElseIf} $StopCode == 22
        StrCpy $HelperExit "application_machine_running"
        StrCpy $StopMessage "$(CageMachineRunning)"
      ${Else}
        StrCpy $StopMessage "$(CageFileInUse)"
      ${EndIf}
    ${EndIf}
    MessageBox MB_RETRYCANCEL|MB_ICONEXCLAMATION "$StopMessage" /SD IDCANCEL IDRETRY check_again
    SetErrorLevel 2
    Abort "$StopMessage"
    check_again:
    Call ${UN}FindBlockedFile
  ${Loop}
  StrCpy $HelperExit ""
  ClearErrors
FunctionEnd
!macroend
!insertmacro ApplicationReleaseFunctions ""
!insertmacro ApplicationReleaseFunctions "un."

Function .onInit
  StrCpy $InstallOutcome "running"
  StrCpy $HelperExit ""
  SetShellVarContext current
  SetRegView 64
  Call LoadShortcutOptions
  Call ParseCageInstallOptions
  ${If} $CageOptionError != ""
    StrCpy $InstallPhase "parsing_arguments"
    StrCpy $InstallOutcome "failed"
    StrCpy $HelperExit "invalid_installer_arguments"
    Call WriteInstallDiagnostic
    MessageBox MB_ICONSTOP "$CageOptionError" /SD IDOK
    SetErrorLevel 2
    Quit
  ${EndIf}
  StrCpy $DiagnosticArguments ""
  ${If} $DiagnosticFile != ""
    StrCpy $DiagnosticArguments '-Diagnostics "$DiagnosticFile.helper.json"'
  ${EndIf}
  !insertmacro InstallPhase "initializing"
  ${IfNot} ${IsNativeAMD64}
    MessageBox MB_ICONSTOP "This Super Cage package requires an Intel/AMD 64-bit version of Windows. Windows on ARM and 32-bit Windows are not supported."
    SetErrorLevel 1633
    Quit
  ${EndIf}
  ReadRegStr $0 HKLM "SOFTWARE\Microsoft\Windows NT\CurrentVersion" "CurrentBuildNumber"
  ${If} $0 < 19045
    MessageBox MB_ICONSTOP "Super Cage requires Windows 10 22H2 (build 19045) or Windows 11. Update Windows and try again."
    SetErrorLevel 1633
    Quit
  ${EndIf}
  Call SetDefaultInstallDirectory
FunctionEnd

; Sets $0 to root, fresh, existing or foreign for $INSTDIR.
Function ClassifyDestination
  Push $1
  Push $2
  ${GetRoot} "$INSTDIR" $0
  ${If} $0 == ""
  ${OrIf} $INSTDIR == $0
  ${OrIf} $INSTDIR == "$0\"
    StrCpy $0 "root"
    Goto classified
  ${EndIf}
  ${If} ${FileExists} "$INSTDIR\Cage.install-id"
    StrCpy $2 ""
    ClearErrors
    FileOpen $1 "$INSTDIR\Cage.install-id" r
    ${IfNot} ${Errors}
      FileRead $1 $2
      FileClose $1
    ${EndIf}
    StrCpy $0 "foreign"
    ${If} $2 == "${APP_ID}"
      StrCpy $0 "existing"
    ${EndIf}
    Goto classified
  ${EndIf}
  ; IfFileExists with a wildcard also matches an empty directory.
  ${DirState} "$INSTDIR" $0
  ${If} $0 != 1
    StrCpy $0 "fresh"
    Goto classified
  ${EndIf}
  ; A Super Cage folder loses its identity file when it is cleaned by hand,
  ; for example after deleting a VM, while CageData or other entries stay.
  ; It takes the update path: CageData stays in place and every file the
  ; manifest does not prove to be an old program file moves into the new
  ; installation instead of being deleted.
  StrCpy $0 "existing"
  ReadRegStr $1 HKCU "${UNINSTALL_KEY}" "InstallLocation"
  ${If} $1 != ""
    ${If} $1 == $INSTDIR
    ${OrIf} $1 == "$INSTDIR\"
      Goto classified
    ${EndIf}
  ${EndIf}
  ${If} ${FileExists} "$INSTDIR\CageData\*.*"
  ${OrIf} ${FileExists} "$INSTDIR\Cage-preserved-files\*.*"
  ${OrIf} ${FileExists} "$INSTDIR\Cage.install-files.json"
    Goto classified
  ${EndIf}
  ${If} ${FileExists} "$INSTDIR\Cage.exe"
  ${AndIf} ${FileExists} "$INSTDIR\resources\cage.exe"
    Goto classified
  ${EndIf}
  StrCpy $0 "foreign"
  classified:
  Pop $2
  Pop $1
FunctionEnd

; Interactive installs reject an unusable folder while it can still be changed.
Function DirectoryPageLeave
  Call ClassifyDestination
  ${If} $0 == "root"
    MessageBox MB_ICONEXCLAMATION|MB_OK "$(CageRootDestination)"
    Abort
  ${ElseIf} $0 == "foreign"
    MessageBox MB_ICONEXCLAMATION|MB_OK "$(CageForeignDestination)"
    Abort
  ${EndIf}
FunctionEnd

Function CheckDestination
  Call ClassifyDestination
  ${If} $0 == "root"
    SetErrorLevel 2
    Abort "$(CageRootDestination)"
  ${ElseIf} $0 == "foreign"
    SetErrorLevel 2
    Abort "$(CageForeignDestination)"
  ${EndIf}
  StrCpy $ExistingInstall "0"
  ${If} $0 == "existing"
    StrCpy $ExistingInstall "1"
    Call ReleaseApplication
    ; A reused folder gets its identity back before the transaction, so a
    ; rollback restores an ordinary installation and finishes its receipt.
    ${IfNot} ${FileExists} "$INSTDIR\Cage.install-id"
      ClearErrors
      FileOpen $1 "$INSTDIR\Cage.install-id" w
      ${If} ${Errors}
        SetErrorLevel 2
        Abort "$(CageUnwritableDestination)"
      ${EndIf}
      FileWrite $1 "${APP_ID}"
      FileClose $1
    ${EndIf}
  ${EndIf}
  ClearErrors
FunctionEnd

Function RestorePreservedFiles
  nsExec::ExecToStack '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "$PLUGINSDIR\installation-files.ps1" -Operation restore -Target "$BackupDir" -Source "$StageDir" -Receipt "$TransactionRecord" $DiagnosticArguments'
  Pop $0
  Pop $1
  ${If} $0 != 0
    DetailPrint "$1"
    SetErrorLevel 2
    Abort "安装恢复尚未完成。文件分别保留在 $BackupDir 和 $StageDir，请保留这两个目录后重试。"
  ${EndIf}
  ; The installation folder was kept, so the previous entries move back into it.
  nsExec::ExecToStack '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "$PLUGINSDIR\installation-files.ps1" -Operation attach -Target "$INSTDIR" -Source "$BackupDir" $DiagnosticArguments'
  Pop $0
  Pop $1
  ${If} $0 != 0
    DetailPrint "$1"
    SetErrorLevel 2
    Abort "原安装目录未能恢复。文件保留在 $BackupDir，新程序保留在 $StageDir。"
  ${EndIf}
  nsExec::ExecToStack '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "$PLUGINSDIR\installation-files.ps1" -Operation complete -Target "$INSTDIR" -Receipt "$TransactionRecord" $DiagnosticArguments'
  Pop $0
  Pop $1
  ${If} $0 != 0
    SetErrorLevel 2
    Abort "仍有文件需要核对，安装回执保留在 $TransactionRecord。请保留相关目录后处理。"
  ${EndIf}
FunctionEnd

Section "Super Cage" Main
  !insertmacro InstallPhase "acquiring_installation_lock"
  !insertmacro AcquireInstallationMutex
  StrCpy $TransactionRecord "$INSTDIR.cage-installation.json"
  ${If} ${FileExists} "$TransactionRecord"
    SetErrorLevel 2
    Abort "存在未处理的安装事务记录：$TransactionRecord。请先按记录恢复保留的目录，再重试。"
  ${EndIf}
  !insertmacro InstallPhase "checking_destination"
  Call CheckDestination
  ${GetParent} "$INSTDIR" $0
  CreateDirectory "$0"
  GetTempFileName $StageDir "$0"
  Delete "$StageDir"
  CreateDirectory "$StageDir"
  !insertmacro InstallPhase "unpacking_application"
  SetOutPath "$StageDir"
  ClearErrors
!ifdef NSIS_WIN32_MAKENSIS
  File /r "${APP_DIR}\*"
!else
  File /r "${APP_DIR}/*"
!endif
  WriteUninstaller "$StageDir\Uninstall.exe"
  ${If} ${Errors}
    SetOutPath "$TEMP"
    RMDir /r "$StageDir"
    SetErrorLevel 2
    Abort "Could not unpack Super Cage. Check free disk space and folder permissions."
  ${EndIf}

  ; Install the bundled offline runtime only when WebView2 is absent.
  !insertmacro InstallPhase "detecting_webview_runtime"
  SetRegView 32
  ReadRegStr $0 HKLM "SOFTWARE\Microsoft\EdgeUpdate\Clients\${WEBVIEW2_APP_ID}" "pv"
  ReadRegStr $1 HKCU "Software\Microsoft\EdgeUpdate\Clients\${WEBVIEW2_APP_ID}" "pv"
  SetRegView 64
  ${If} $0 == ""
  ${OrIf} $0 == "0.0.0.0"
    ${If} $1 == ""
    ${OrIf} $1 == "0.0.0.0"
      DetailPrint "Installing the bundled Microsoft WebView2 runtime..."
      !insertmacro InstallPhase "installing_webview_runtime"
      ExecWait '"$StageDir\resources\runtime\MicrosoftEdgeWebView2RuntimeInstallerX64.exe" /silent /install' $0
      StrCpy $HelperExit $0
      Call WriteInstallDiagnostic
      ${If} $0 != 0
        SetOutPath "$TEMP"
        RMDir /r "$StageDir"
        SetErrorLevel 2
        Abort "Microsoft WebView2 installation failed ($0). Install the runtime and retry."
      ${EndIf}
    ${EndIf}
  ${EndIf}

  SetOutPath "$TEMP"
  StrCpy $BackupDir ""
  ${If} $ExistingInstall == "1"
    ${GetParent} "$INSTDIR" $0
    GetTempFileName $BackupDir "$0"
    Delete "$BackupDir"
  ${EndIf}
  InitPluginsDir
  SetOutPath "$PLUGINSDIR"
  File /oname=installation-files.ps1 "installation-files.ps1"
  File /oname=verified-file-deletion.cs "verified-file-deletion.cs"
  DetailPrint "正在检查并保留已有项目和修改文件…"
  !insertmacro InstallPhase "preparing_file_transaction"
  ; CageData is the default storage of a packaged Windows installation. It
  ; stays in place: a VM registered on it keeps its paths and open handles.
  nsExec::ExecToStack '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "$PLUGINSDIR\installation-files.ps1" -Operation prepare -Target "$StageDir" -Source "$INSTDIR" -Backup "$BackupDir" -Receipt "$TransactionRecord" -KeepInPlace CageData $DiagnosticArguments'
  Pop $0
  Pop $1
  StrCpy $HelperExit $0
  Call WriteInstallDiagnostic
  DetailPrint "$1"
  ${If} $0 != 0
    SetOutPath "$TEMP"
    RMDir /r "$StageDir"
    SetErrorLevel 2
    Abort "无法安全保留现有文件，安装已停止。原安装目录已保留，请检查磁盘空间、文件占用和安装日志。"
  ${EndIf}
  SetOutPath "$TEMP"
  ${If} $ExistingInstall == "1"
    !insertmacro InstallPhase "moving_previous_application"
    ; The installation folder itself stays; only its program and personal
    ; entries move, so kept data and open handles below it are untouched.
    nsExec::ExecToStack '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "$PLUGINSDIR\installation-files.ps1" -Operation detach -Target "$BackupDir" -Source "$INSTDIR" -Receipt "$TransactionRecord" $DiagnosticArguments'
    Pop $0
    Pop $1
    StrCpy $HelperExit $0
    Call WriteInstallDiagnostic
    ${If} $0 != 0
      DetailPrint "$1"
      nsExec::ExecToStack '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "$PLUGINSDIR\installation-files.ps1" -Operation complete -Target "$INSTDIR" -Receipt "$TransactionRecord" $DiagnosticArguments'
      Pop $0
      Pop $1
      RMDir /r "$StageDir"
      SetErrorLevel 2
      Abort "Could not move the installed application. Quit Super Cage, close programs using files in its folder, and retry."
    ${EndIf}
    DetailPrint "正在迁入个人文件并保留原有链接…"
    !insertmacro InstallPhase "moving_personal_files"
    nsExec::ExecToStack '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "$PLUGINSDIR\installation-files.ps1" -Operation move -Target "$StageDir" -Source "$BackupDir" -Receipt "$TransactionRecord" $DiagnosticArguments'
    Pop $0
    Pop $1
    StrCpy $HelperExit $0
    Call WriteInstallDiagnostic
    DetailPrint "$1"
    ${If} $0 != 0
      Call RestorePreservedFiles
      RMDir /r "$StageDir"
      SetErrorLevel 2
      Abort "个人文件未能迁入新程序目录，原安装已恢复。请关闭占用文件的程序后重试。"
    ${EndIf}
  ${Else}
    RMDir "$INSTDIR"
  ${EndIf}
  !insertmacro InstallPhase "publishing_application"
  ClearErrors
  ${If} $BackupDir != ""
    ; The kept installation folder receives the staged entries one by one.
    nsExec::ExecToStack '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "$PLUGINSDIR\installation-files.ps1" -Operation attach -Target "$INSTDIR" -Source "$StageDir" $DiagnosticArguments'
    Pop $0
    Pop $1
    StrCpy $HelperExit $0
    Call WriteInstallDiagnostic
    ${If} $0 != 0
      DetailPrint "$1"
      SetErrors
    ${EndIf}
  ${Else}
    Rename "$StageDir" "$INSTDIR"
  ${EndIf}
  ${If} ${Errors}
    ${If} $BackupDir != ""
      Call RestorePreservedFiles
    ${EndIf}
    RMDir /r "$StageDir"
    SetErrorLevel 2
    Abort "Could not install Super Cage. The previous installation has been restored."
  ${EndIf}
  ${If} $BackupDir != ""
    !insertmacro InstallPhase "cleaning_previous_application"
    DetailPrint "正在清理已核对的旧程序文件…"
    nsExec::ExecToStack '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "$PLUGINSDIR\installation-files.ps1" -Operation cleanup -Target "$INSTDIR" -Source "$BackupDir" -Receipt "$TransactionRecord" $DiagnosticArguments'
    Pop $0
    Pop $1
    StrCpy $HelperExit $0
    Call WriteInstallDiagnostic
    DetailPrint "$1"
    ${If} $0 != 0
      DetailPrint "旧目录中仍有需要保留的文件：$BackupDir"
      SetErrorLevel 2
      Abort "安装仍有待恢复的文件。请保留 $TransactionRecord 及其中记录的目录，再处理恢复。"
    ${EndIf}
  ${Else}
    !insertmacro InstallPhase "completing_file_transaction"
    nsExec::ExecToStack '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "$PLUGINSDIR\installation-files.ps1" -Operation complete -Target "$INSTDIR" -Receipt "$TransactionRecord" $DiagnosticArguments'
    Pop $0
    Pop $1
    StrCpy $HelperExit $0
    Call WriteInstallDiagnostic
    ${If} $0 != 0
      SetErrorLevel 2
      Abort "安装回执未能完成，记录保留在 $TransactionRecord。"
    ${EndIf}
  ${EndIf}
  !insertmacro InstallPhase "registering_installation"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayName" "Super Cage"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "Publisher" "Cage contributors"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "UninstallString" '$\"$INSTDIR\Uninstall.exe$\"'
  WriteRegStr HKCU "${UNINSTALL_KEY}" "QuietUninstallString" '$\"$INSTDIR\Uninstall.exe$\" /S'
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayIcon" "$INSTDIR\Cage.exe,0"
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "NoModify" 1
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "NoRepair" 1
  SetOutPath "$INSTDIR"
  ; Replace the shortcuts created before the Super Cage rename.
  !insertmacro RemoveLegacyShortcuts
  ${If} $DesktopShortcut == 1
    CreateShortcut "$DESKTOP\Super Cage.lnk" "$INSTDIR\Cage.exe"
  ${Else}
    Delete "$DESKTOP\Super Cage.lnk"
  ${EndIf}
  ${If} $StartMenuShortcuts == 1
    CreateDirectory "$SMPROGRAMS\Super Cage"
    CreateShortcut "$SMPROGRAMS\Super Cage\Super Cage.lnk" "$INSTDIR\Cage.exe"
    CreateShortcut "$SMPROGRAMS\Super Cage\Uninstall Super Cage.lnk" "$INSTDIR\Uninstall.exe"
  ${Else}
    Delete "$SMPROGRAMS\Super Cage\Super Cage.lnk"
    Delete "$SMPROGRAMS\Super Cage\Uninstall Super Cage.lnk"
    RMDir "$SMPROGRAMS\Super Cage"
  ${EndIf}
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "DesktopShortcut" $DesktopShortcut
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "StartMenuShortcuts" $StartMenuShortcuts
  !insertmacro InstallPhase "completed"
  SetErrorLevel 0
SectionEnd

Function un.onInit
  StrCpy $InstallOutcome "running"
  StrCpy $HelperExit ""
  StrCpy $DiagnosticArguments ""
  ${GetParameters} $0
  ${GetOptions} $0 "/DIAGNOSTICS=" $DiagnosticFile
  ${If} $DiagnosticFile != ""
    StrCpy $DiagnosticArguments '-Diagnostics "$DiagnosticFile.helper.json"'
  ${EndIf}
  !insertmacro UninstallPhase "checking_installation_identity"
  SetShellVarContext current
  SetRegView 64
  FileOpen $0 "$INSTDIR\Cage.install-id" r
  FileRead $0 $1
  FileClose $0
  ${If} $1 != "${APP_ID}"
    StrCpy $HelperExit "identity_mismatch"
    Call un.WriteInstallDiagnostic
    SetErrorLevel 2
    Abort "This is not a Super Cage installation folder."
  ${EndIf}
FunctionEnd

Section "Uninstall"
  !insertmacro UninstallPhase "acquiring_installation_lock"
  !insertmacro AcquireInstallationMutex
  !insertmacro UninstallPhase "checking_pending_transaction"
  ${If} ${FileExists} "$INSTDIR.cage-installation.json"
    StrCpy $HelperExit "pending_install_transaction"
    Call un.WriteInstallDiagnostic
    SetErrorLevel 2
    Abort "存在待恢复的安装事务，请先处理 $INSTDIR.cage-installation.json 中记录的目录。"
  ${EndIf}
  !insertmacro UninstallPhase "checking_stopped_processes"
  Call un.ReleaseApplication
  InitPluginsDir
  SetOutPath "$PLUGINSDIR"
  File /oname=installation-files.ps1 "installation-files.ps1"
  File /oname=verified-file-deletion.cs "verified-file-deletion.cs"
  File /oname=install-files.json "${FILE_MANIFEST}"
  ; PowerShell 5.1 Add-Type must not resolve NSIS's native System.dll as a
  ; managed compiler reference from the plugin working directory.
  SetOutPath "$TEMP"
  !insertmacro UninstallPhase "removing_owned_files"
  nsExec::ExecToStack '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "$PLUGINSDIR\installation-files.ps1" -Operation uninstall -Target "$INSTDIR" -Manifest "$PLUGINSDIR\install-files.json" $DiagnosticArguments'
  Pop $0
  Pop $1
  StrCpy $HelperExit $0
  Call un.WriteInstallDiagnostic
  DetailPrint "$1"
  ${If} $0 != 0
    SetErrorLevel 2
    Abort "部分程序文件正在使用或无法读取，卸载未完成。个人文件已保留，请关闭占用程序后重试。"
  ${EndIf}
  !insertmacro UninstallPhase "removing_shortcuts_and_registration"
  Delete "$DESKTOP\Super Cage.lnk"
  Delete "$SMPROGRAMS\Super Cage\Super Cage.lnk"
  Delete "$SMPROGRAMS\Super Cage\Uninstall Super Cage.lnk"
  RMDir "$SMPROGRAMS\Super Cage"
  !insertmacro RemoveLegacyShortcuts
  DeleteRegKey HKCU "${UNINSTALL_KEY}"
  !insertmacro UninstallPhase "removing_install_directory"
  RMDir "$INSTDIR"
SectionEnd
