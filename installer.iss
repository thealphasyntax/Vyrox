; Watch Together Inno Setup Installer Script

#define MyAppName "VYROX"
#define MyAppExeName "VYROX.exe"
#define MyAppVersion "1.0.0"
#define MyAppPublisher "Alpha Syntax"

#if !FileExists(SourcePath + "dist\VYROX\VYROX.exe")
  #error "dist\VYROX\VYROX.exe was not found. Run .\build.ps1 in PowerShell first to build the PyInstaller bundle before compiling installer.iss."
#endif

[Setup]
AppId={{8F9B3C4E-6B5A-4E1C-9C84-3A2C4D5E6F71}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
#if Ver >= 0x06000000
DefaultDirName={autopf}\VYROX
WizardStyle=modern
#else
DefaultDirName={pf}\VYROX
#endif
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
OutputDir=dist
OutputBaseFilename=VYROX-Setup
SetupIconFile=assets\icon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2/normal
SolidCompression=yes
PrivilegesRequired=admin
#if Ver >= 0x06030000
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
#else
ArchitecturesAllowed=x64
ArchitecturesInstallIn64BitMode=x64
#endif
AppMutex=WatchTogether_SingleInstance
CloseApplications=force
CloseApplicationsFilter=*.exe,*.dll,*.pyd
RestartApplications=yes
ChangesAssociations=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "autostart"; Description: "Start Watch Together minimized when Windows starts"; GroupDescription: "Startup options:"; Flags: unchecked
Name: "firewall"; Description: "Add Windows Defender Firewall rule for LAN viewers"; GroupDescription: "Network:"

[InstallDelete]
Type: files; Name: "{app}\WatchTogether.exe"
Type: filesandordirs; Name: "{autoprograms}\Watch Together"
Type: files; Name: "{autodesktop}\Watch Together.lnk"
Type: files; Name: "{commondesktop}\Watch Together.lnk"

[Files]
Source: "dist\VYROX\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\Uninstall {#MyAppName}"; Filename: "{uninstallexe}"
#if Ver >= 0x06000000
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon
#else
Name: "{commondesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon
#endif

[Registry]
#if Ver >= 0x06000000
Root: HKA; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "WatchTogether"; ValueData: """{app}\{#MyAppExeName}"" --minimized"; Flags: uninsdeletevalue; Tasks: autostart
#else
Root: HKLM; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "WatchTogether"; ValueData: """{app}\{#MyAppExeName}"" --minimized"; Flags: uninsdeletevalue; Tasks: autostart
#endif

; Windows Explorer "Open with" & Default Apps registration (never overrides existing user defaults)
Root: HKLM; Subkey: "Software\Microsoft\Windows\CurrentVersion\App Paths\{#MyAppExeName}"; ValueType: string; ValueData: "{app}\{#MyAppExeName}"; Flags: uninsdeletekey
Root: HKLM; Subkey: "Software\Microsoft\Windows\CurrentVersion\App Paths\{#MyAppExeName}"; ValueType: string; ValueName: "Path"; ValueData: "{app}"

Root: HKLM; Subkey: "Software\Classes\Applications\{#MyAppExeName}"; ValueType: string; ValueName: "FriendlyAppName"; ValueData: "{#MyAppName}"; Flags: uninsdeletekey
Root: HKLM; Subkey: "Software\Classes\Applications\{#MyAppExeName}"; ValueType: string; ValueName: "ApplicationCompany"; ValueData: "{#MyAppPublisher}"
Root: HKLM; Subkey: "Software\Classes\Applications\{#MyAppExeName}\DefaultIcon"; ValueType: string; ValueData: "{app}\{#MyAppExeName},0"
Root: HKLM; Subkey: "Software\Classes\Applications\{#MyAppExeName}\shell\open"; ValueType: string; ValueName: "FriendlyAppName"; ValueData: "{#MyAppName}"
Root: HKLM; Subkey: "Software\Classes\Applications\{#MyAppExeName}\shell\open\command"; ValueType: string; ValueData: """{app}\{#MyAppExeName}"" ""%1"""
Root: HKLM; Subkey: "Software\Classes\Applications\{#MyAppExeName}\SupportedTypes"; ValueType: string; ValueName: ".mp4"; ValueData: ""
Root: HKLM; Subkey: "Software\Classes\Applications\{#MyAppExeName}\SupportedTypes"; ValueType: string; ValueName: ".mkv"; ValueData: ""
Root: HKLM; Subkey: "Software\Classes\Applications\{#MyAppExeName}\SupportedTypes"; ValueType: string; ValueName: ".webm"; ValueData: ""
Root: HKLM; Subkey: "Software\Classes\Applications\{#MyAppExeName}\SupportedTypes"; ValueType: string; ValueName: ".mov"; ValueData: ""
Root: HKLM; Subkey: "Software\Classes\Applications\{#MyAppExeName}\SupportedTypes"; ValueType: string; ValueName: ".avi"; ValueData: ""
Root: HKLM; Subkey: "Software\Classes\Applications\{#MyAppExeName}\SupportedTypes"; ValueType: string; ValueName: ".m4v"; ValueData: ""
Root: HKLM; Subkey: "Software\Classes\Applications\{#MyAppExeName}\SupportedTypes"; ValueType: string; ValueName: ".ts"; ValueData: ""
Root: HKLM; Subkey: "Software\Classes\Applications\{#MyAppExeName}\SupportedTypes"; ValueType: string; ValueName: ".m2ts"; ValueData: ""
Root: HKLM; Subkey: "Software\Classes\Applications\{#MyAppExeName}\SupportedTypes"; ValueType: string; ValueName: ".flv"; ValueData: ""
Root: HKLM; Subkey: "Software\Classes\Applications\{#MyAppExeName}\SupportedTypes"; ValueType: string; ValueName: ".wmv"; ValueData: ""
Root: HKLM; Subkey: "Software\Classes\Applications\{#MyAppExeName}\SupportedTypes"; ValueType: string; ValueName: ".mpg"; ValueData: ""
Root: HKLM; Subkey: "Software\Classes\Applications\{#MyAppExeName}\SupportedTypes"; ValueType: string; ValueName: ".mpeg"; ValueData: ""
Root: HKLM; Subkey: "Software\Classes\Applications\{#MyAppExeName}\SupportedTypes"; ValueType: string; ValueName: ".ogv"; ValueData: ""
Root: HKLM; Subkey: "Software\Classes\Applications\{#MyAppExeName}\SupportedTypes"; ValueType: string; ValueName: ".3gp"; ValueData: ""
Root: HKLM; Subkey: "Software\Classes\Applications\{#MyAppExeName}\SupportedTypes"; ValueType: string; ValueName: ".mp3"; ValueData: ""
Root: HKLM; Subkey: "Software\Classes\Applications\{#MyAppExeName}\SupportedTypes"; ValueType: string; ValueName: ".aac"; ValueData: ""
Root: HKLM; Subkey: "Software\Classes\Applications\{#MyAppExeName}\SupportedTypes"; ValueType: string; ValueName: ".flac"; ValueData: ""
Root: HKLM; Subkey: "Software\Classes\Applications\{#MyAppExeName}\SupportedTypes"; ValueType: string; ValueName: ".ogg"; ValueData: ""
Root: HKLM; Subkey: "Software\Classes\Applications\{#MyAppExeName}\SupportedTypes"; ValueType: string; ValueName: ".opus"; ValueData: ""
Root: HKLM; Subkey: "Software\Classes\Applications\{#MyAppExeName}\SupportedTypes"; ValueType: string; ValueName: ".wav"; ValueData: ""
Root: HKLM; Subkey: "Software\Classes\Applications\{#MyAppExeName}\SupportedTypes"; ValueType: string; ValueName: ".m4a"; ValueData: ""

Root: HKLM; Subkey: "Software\Classes\WatchTogether.Media"; ValueType: string; ValueData: "Watch Together Media"; Flags: uninsdeletekey
Root: HKLM; Subkey: "Software\Classes\WatchTogether.Media"; ValueType: string; ValueName: "FriendlyTypeName"; ValueData: "Watch Together Media"
Root: HKLM; Subkey: "Software\Classes\WatchTogether.Media\DefaultIcon"; ValueType: string; ValueData: "{app}\{#MyAppExeName},0"
Root: HKLM; Subkey: "Software\Classes\WatchTogether.Media\shell\open"; ValueType: string; ValueData: "Play / Stream with Watch Together"
Root: HKLM; Subkey: "Software\Classes\WatchTogether.Media\shell\open\command"; ValueType: string; ValueData: """{app}\{#MyAppExeName}"" ""%1"""

Root: HKLM; Subkey: "Software\WatchTogether\Capabilities"; ValueType: string; ValueName: "ApplicationName"; ValueData: "{#MyAppName}"; Flags: uninsdeletekey
Root: HKLM; Subkey: "Software\WatchTogether\Capabilities"; ValueType: string; ValueName: "ApplicationDescription"; ValueData: "Play videos and stream them to friends on your Wi-Fi with Watch Together."
Root: HKLM; Subkey: "Software\RegisteredApplications"; ValueType: string; ValueName: "Watch Together"; ValueData: "Software\WatchTogether\Capabilities"; Flags: uninsdeletevalue

Root: HKLM; Subkey: "Software\Classes\.mp4\OpenWithProgids"; ValueType: string; ValueName: "WatchTogether.Media"; ValueData: ""; Flags: uninsdeletevalue
Root: HKLM; Subkey: "Software\Classes\.mkv\OpenWithProgids"; ValueType: string; ValueName: "WatchTogether.Media"; ValueData: ""; Flags: uninsdeletevalue
Root: HKLM; Subkey: "Software\Classes\.webm\OpenWithProgids"; ValueType: string; ValueName: "WatchTogether.Media"; ValueData: ""; Flags: uninsdeletevalue
Root: HKLM; Subkey: "Software\Classes\.mov\OpenWithProgids"; ValueType: string; ValueName: "WatchTogether.Media"; ValueData: ""; Flags: uninsdeletevalue
Root: HKLM; Subkey: "Software\Classes\.avi\OpenWithProgids"; ValueType: string; ValueName: "WatchTogether.Media"; ValueData: ""; Flags: uninsdeletevalue
Root: HKLM; Subkey: "Software\Classes\.m4v\OpenWithProgids"; ValueType: string; ValueName: "WatchTogether.Media"; ValueData: ""; Flags: uninsdeletevalue
Root: HKLM; Subkey: "Software\Classes\.ts\OpenWithProgids"; ValueType: string; ValueName: "WatchTogether.Media"; ValueData: ""; Flags: uninsdeletevalue
Root: HKLM; Subkey: "Software\Classes\.m2ts\OpenWithProgids"; ValueType: string; ValueName: "WatchTogether.Media"; ValueData: ""; Flags: uninsdeletevalue
Root: HKLM; Subkey: "Software\Classes\.flv\OpenWithProgids"; ValueType: string; ValueName: "WatchTogether.Media"; ValueData: ""; Flags: uninsdeletevalue
Root: HKLM; Subkey: "Software\Classes\.wmv\OpenWithProgids"; ValueType: string; ValueName: "WatchTogether.Media"; ValueData: ""; Flags: uninsdeletevalue
Root: HKLM; Subkey: "Software\Classes\.mpg\OpenWithProgids"; ValueType: string; ValueName: "WatchTogether.Media"; ValueData: ""; Flags: uninsdeletevalue
Root: HKLM; Subkey: "Software\Classes\.mpeg\OpenWithProgids"; ValueType: string; ValueName: "WatchTogether.Media"; ValueData: ""; Flags: uninsdeletevalue
Root: HKLM; Subkey: "Software\Classes\.ogv\OpenWithProgids"; ValueType: string; ValueName: "WatchTogether.Media"; ValueData: ""; Flags: uninsdeletevalue
Root: HKLM; Subkey: "Software\Classes\.3gp\OpenWithProgids"; ValueType: string; ValueName: "WatchTogether.Media"; ValueData: ""; Flags: uninsdeletevalue
Root: HKLM; Subkey: "Software\Classes\.mp3\OpenWithProgids"; ValueType: string; ValueName: "WatchTogether.Media"; ValueData: ""; Flags: uninsdeletevalue
Root: HKLM; Subkey: "Software\Classes\.aac\OpenWithProgids"; ValueType: string; ValueName: "WatchTogether.Media"; ValueData: ""; Flags: uninsdeletevalue
Root: HKLM; Subkey: "Software\Classes\.flac\OpenWithProgids"; ValueType: string; ValueName: "WatchTogether.Media"; ValueData: ""; Flags: uninsdeletevalue
Root: HKLM; Subkey: "Software\Classes\.ogg\OpenWithProgids"; ValueType: string; ValueName: "WatchTogether.Media"; ValueData: ""; Flags: uninsdeletevalue
Root: HKLM; Subkey: "Software\Classes\.opus\OpenWithProgids"; ValueType: string; ValueName: "WatchTogether.Media"; ValueData: ""; Flags: uninsdeletevalue
Root: HKLM; Subkey: "Software\Classes\.wav\OpenWithProgids"; ValueType: string; ValueName: "WatchTogether.Media"; ValueData: ""; Flags: uninsdeletevalue
Root: HKLM; Subkey: "Software\Classes\.m4a\OpenWithProgids"; ValueType: string; ValueName: "WatchTogether.Media"; ValueData: ""; Flags: uninsdeletevalue

Root: HKLM; Subkey: "Software\WatchTogether\Capabilities\FileAssociations"; ValueType: string; ValueName: ".mp4"; ValueData: "WatchTogether.Media"
Root: HKLM; Subkey: "Software\WatchTogether\Capabilities\FileAssociations"; ValueType: string; ValueName: ".mkv"; ValueData: "WatchTogether.Media"
Root: HKLM; Subkey: "Software\WatchTogether\Capabilities\FileAssociations"; ValueType: string; ValueName: ".webm"; ValueData: "WatchTogether.Media"
Root: HKLM; Subkey: "Software\WatchTogether\Capabilities\FileAssociations"; ValueType: string; ValueName: ".mov"; ValueData: "WatchTogether.Media"
Root: HKLM; Subkey: "Software\WatchTogether\Capabilities\FileAssociations"; ValueType: string; ValueName: ".avi"; ValueData: "WatchTogether.Media"
Root: HKLM; Subkey: "Software\WatchTogether\Capabilities\FileAssociations"; ValueType: string; ValueName: ".m4v"; ValueData: "WatchTogether.Media"
Root: HKLM; Subkey: "Software\WatchTogether\Capabilities\FileAssociations"; ValueType: string; ValueName: ".ts"; ValueData: "WatchTogether.Media"
Root: HKLM; Subkey: "Software\WatchTogether\Capabilities\FileAssociations"; ValueType: string; ValueName: ".m2ts"; ValueData: "WatchTogether.Media"
Root: HKLM; Subkey: "Software\WatchTogether\Capabilities\FileAssociations"; ValueType: string; ValueName: ".flv"; ValueData: "WatchTogether.Media"
Root: HKLM; Subkey: "Software\WatchTogether\Capabilities\FileAssociations"; ValueType: string; ValueName: ".wmv"; ValueData: "WatchTogether.Media"
Root: HKLM; Subkey: "Software\WatchTogether\Capabilities\FileAssociations"; ValueType: string; ValueName: ".mpg"; ValueData: "WatchTogether.Media"
Root: HKLM; Subkey: "Software\WatchTogether\Capabilities\FileAssociations"; ValueType: string; ValueName: ".mpeg"; ValueData: "WatchTogether.Media"
Root: HKLM; Subkey: "Software\WatchTogether\Capabilities\FileAssociations"; ValueType: string; ValueName: ".ogv"; ValueData: "WatchTogether.Media"
Root: HKLM; Subkey: "Software\WatchTogether\Capabilities\FileAssociations"; ValueType: string; ValueName: ".3gp"; ValueData: "WatchTogether.Media"
Root: HKLM; Subkey: "Software\WatchTogether\Capabilities\FileAssociations"; ValueType: string; ValueName: ".mp3"; ValueData: "WatchTogether.Media"
Root: HKLM; Subkey: "Software\WatchTogether\Capabilities\FileAssociations"; ValueType: string; ValueName: ".aac"; ValueData: "WatchTogether.Media"
Root: HKLM; Subkey: "Software\WatchTogether\Capabilities\FileAssociations"; ValueType: string; ValueName: ".flac"; ValueData: "WatchTogether.Media"
Root: HKLM; Subkey: "Software\WatchTogether\Capabilities\FileAssociations"; ValueType: string; ValueName: ".ogg"; ValueData: "WatchTogether.Media"
Root: HKLM; Subkey: "Software\WatchTogether\Capabilities\FileAssociations"; ValueType: string; ValueName: ".opus"; ValueData: "WatchTogether.Media"
Root: HKLM; Subkey: "Software\WatchTogether\Capabilities\FileAssociations"; ValueType: string; ValueName: ".wav"; ValueData: "WatchTogether.Media"
Root: HKLM; Subkey: "Software\WatchTogether\Capabilities\FileAssociations"; ValueType: string; ValueName: ".m4a"; ValueData: "WatchTogether.Media"

[Run]
Filename: "netsh"; Parameters: "advfirewall firewall delete rule name=""Watch Together"""; Flags: runhidden; Tasks: firewall
Filename: "netsh"; Parameters: "advfirewall firewall delete rule name=""Watch Together TCP"""; Flags: runhidden; Tasks: firewall
Filename: "netsh"; Parameters: "advfirewall firewall add rule name=""Watch Together"" dir=in action=allow program=""{app}\{#MyAppExeName}"" enable=yes profile=any"; StatusMsg: "Configuring Windows Firewall program rule..."; Flags: runhidden; Tasks: firewall
Filename: "netsh"; Parameters: "advfirewall firewall add rule name=""Watch Together TCP"" dir=in action=allow protocol=TCP localport=8080 enable=yes profile=any"; StatusMsg: "Configuring Windows Firewall TCP port 8080 rule..."; Flags: runhidden; Tasks: firewall
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "netsh"; Parameters: "advfirewall firewall delete rule name=""Watch Together"""; Flags: runhidden; RunOnceId: "RemoveWatchTogetherFwProgram"
Filename: "netsh"; Parameters: "advfirewall firewall delete rule name=""Watch Together TCP"""; Flags: runhidden; RunOnceId: "RemoveWatchTogetherFwPort"

[Code]
const
  WebView2RegKey32 = 'SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}';
  WebView2RegKey64 = 'SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}';
  WebView2UserKey = 'Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}';
  WebView2Url = 'https://go.microsoft.com/fwlink/p/?LinkId=2124703';

function IsWebView2Installed(): Boolean;
var
  VerStr: string;
begin
  Result :=
    (RegQueryStringValue(HKLM, WebView2RegKey64, 'pv', VerStr) and (VerStr <> '') and (VerStr <> '0.0.0.0')) or
    (RegQueryStringValue(HKLM, WebView2RegKey32, 'pv', VerStr) and (VerStr <> '') and (VerStr <> '0.0.0.0')) or
    (RegQueryStringValue(HKCU, WebView2UserKey, 'pv', VerStr) and (VerStr <> '') and (VerStr <> '0.0.0.0'));
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
#if Ver >= 0x06010000
var
  InstallerPath: string;
  ResultCode: Integer;
#endif
begin
  Result := '';
  if not IsWebView2Installed() then
  begin
#if Ver >= 0x06010000
    try
      InstallerPath := ExpandConstant('{tmp}\MicrosoftEdgeWebview2Setup.exe');
      DownloadTemporaryFile(WebView2Url, 'MicrosoftEdgeWebview2Setup.exe', '', nil);
      if FileExists(InstallerPath) then
      begin
        if not Exec(InstallerPath, '/silent /install', '', SW_HIDE, ewWaitUntilTerminated, ResultCode) then
          Log('WebView2 bootstrapper failed to launch')
        else if ResultCode <> 0 then
          Log('WebView2 bootstrapper exited with code ' + IntToStr(ResultCode));
      end;
    except
      Log('Unable to download WebView2 Evergreen Bootstrapper (offline environment?)');
    end;
#else
    Log('WebView2 Runtime not found and installer compiled with Inno Setup < 6.1; skipping auto-download.');
#endif
  end;
end;
