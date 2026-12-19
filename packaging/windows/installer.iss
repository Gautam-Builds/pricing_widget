; Inno Setup 6 script for Daily Pricing Desktop Widget
; Override defaults on the CLI via:
;   ISCC.exe /DAppVersion=0.1.0 /DSourceDir=... /DOutputDir=... packaging\windows\installer.iss

#ifndef AppVersion
  #define AppVersion "0.1.0"
#endif

#ifndef SourceDir
  #define SourceDir "..\..\dist\DailyPricingWidget"
#endif

#ifndef OutputDir
  #define OutputDir "..\..\Output"
#endif

#ifndef IconFile
  #define IconFile "app.ico"
#endif

#define MyAppName "Daily Pricing"
#define MyAppPublisher "Daily Pricing"
#define MyAppExeName "DailyPricingWidget.exe"
#define MyRegValueName "DailyPricingWidget"

[Setup]
; Fixed GUID so future upgrades replace the previous installation cleanly.
AppId={{8F3B4A72-5C19-4E6D-9B2A-7D4C1E8A3F51}}
AppName={#MyAppName}
AppVersion={#AppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={localappdata}\Programs\DailyPricingWidget
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir={#OutputDir}
OutputBaseFilename=DailyPricingWidget-Setup-{#AppVersion}
SetupIconFile={#IconFile}
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
CloseApplicationsFilter=*.exe,*.dll
RestartApplications=no
UsePreviousTasks=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Additional options:"
Name: "autostart"; Description: "Start automatically when I sign in to Windows"; GroupDescription: "Additional options:"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Registry]
; Matches widget/platform.py (WindowsRegistryAutoStart.RUN_KEY and APP_REG_NAME).
; Double-quotes around the exe path handle spaces safely; uninsdeletevalue cleans up on uninstall.
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; \
  ValueType: string; ValueName: "{#MyRegValueName}"; \
  ValueData: """{app}\{#MyAppExeName}"" --minimized"; \
  Flags: uninsdeletevalue; Tasks: autostart

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Launch {#MyAppName}"; \
  Flags: nowait postinstall skipifsilent