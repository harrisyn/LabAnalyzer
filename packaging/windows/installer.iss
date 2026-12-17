; Inno Setup script for LabSync. Build after PyInstaller:
;   iscc /DAppVersion=2.0.0 packaging\windows\installer.iss
; AppId stays "LabSync" (the 1.x default) so this upgrades existing installs in place.
; Signed builds (release.yml, when signing secrets are set) also pass
;   /DSignBuild "/Slabsync=powershell ... sign.ps1 $f"
; so the setup and the uninstaller are signed too.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

[Setup]
AppId=LabSync
AppName=LabSync
AppVersion={#AppVersion}
AppVerName=LabSync {#AppVersion}
AppPublisher=Technote Consult
AppCopyright=Copyright (c) 2025-2026 Technote Consult
AppPublisherURL=https://github.com/harrisyn/LabAnalyzer
VersionInfoVersion={#AppVersion}
DefaultDirName={autopf}\LabSync
DefaultGroupName=LabSync
DisableProgramGroupPage=yes
OutputDir=..\..\dist
OutputBaseFilename=LabSync-Setup-{#AppVersion}
SetupIconFile=..\..\src\labsync\resources\icon.ico
UninstallDisplayIcon={app}\LabSync.exe
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=admin
; LabSync is stopped by PrepareToInstall below ("labsync-cli quit", then taskkill). Restart Manager
; is the backstop: "force" ends anything still holding files instead of asking the user, and *.pyd
; covers the Python extension modules in _internal. We relaunch LabSync ourselves ([Run]).
CloseApplications=force
CloseApplicationsFilter=*.exe,*.dll,*.pyd
RestartApplications=no
#ifdef SignBuild
SignTool=labsync
SignedUninstaller=yes
#endif
MinVersion=10.0

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked
Name: "autostart"; Description: "Start LabSync when I sign in (minimised)"; GroupDescription: "Startup:"
Name: "firewall"; Description: "Allow analyzers and imaging devices on the local network to connect (Windows Firewall rule)"; GroupDescription: "Network:"

[InstallDelete]
; 1.x shipped a single-file exe plus a resources folder; remove leftovers before laying down the new build.
Type: filesandordirs; Name: "{app}\resources"
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "..\..\dist\LabSync\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\LabSync"; Filename: "{app}\LabSync.exe"
Name: "{group}\Uninstall LabSync"; Filename: "{uninstallexe}"
Name: "{autodesktop}\LabSync"; Filename: "{app}\LabSync.exe"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "LabSync"; \
  ValueData: """{app}\LabSync.exe"" --minimized"; Flags: uninsdeletevalue; Tasks: autostart

[Run]
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""LabSync"""; Flags: runhidden waituntilterminated; Tasks: firewall
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall add rule name=""LabSync"" dir=in action=allow program=""{app}\LabSync.exe"" enable=yes profile=domain,private"; Flags: runhidden waituntilterminated; Tasks: firewall
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall add rule name=""LabSync"" dir=in action=allow program=""{app}\labsync-cli.exe"" enable=yes profile=domain,private"; Flags: runhidden waituntilterminated; Tasks: firewall
; If LabSync was running before the upgrade, start it again (silent installs from the in-app updater too).
Filename: "{app}\LabSync.exe"; Flags: nowait runasoriginaluser; Check: LabSyncWasRunning
Filename: "{app}\LabSync.exe"; Description: "{cm:LaunchProgram,LabSync}"; Flags: nowait postinstall skipifsilent; Check: not LabSyncWasRunning

[UninstallRun]
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""LabSync"""; Flags: runhidden; RunOnceId: "DelFirewall"

[Code]
var
  WasRunning: Boolean;

{ Number of processes with this image name in any session, or -1 if WMI could not tell. }
function CountProcesses(const ImageName: String): Integer;
var
  Locator, Service, Items: Variant;
begin
  try
    Locator := CreateOleObject('WbemScripting.SWbemLocator');
    Service := Locator.ConnectServer('.', 'root\CIMV2');
    Items := Service.ExecQuery('SELECT ProcessId FROM Win32_Process WHERE Name = ''' + ImageName + '''');
    Result := Items.Count;
  except
    Result := -1;
  end;
end;

function AnyLabSyncRunning: Boolean;
begin
  Result := (CountProcesses('LabSync.exe') <> 0) or (CountProcesses('labsync-cli.exe') <> 0);
end;

function LabSyncWasRunning: Boolean;
begin
  Result := WasRunning;
end;

{ Ask LabSync to quit cleanly (it finishes what it is sending and closes its database), then end
  whatever is left: copies in other users' sessions, a stuck copy, or a version too old to
  understand "quit". No /T: the in-app updater starts this setup, so it may be LabSync's child. }
procedure StopLabSync(AsOriginalUser: Boolean);
var
  Cli: String;
  ResultCode, I: Integer;
begin
  Cli := ExpandConstant('{app}\labsync-cli.exe');
  if FileExists(Cli) then
  begin
    if AsOriginalUser then
      ExecAsOriginalUser(Cli, 'quit --wait 30', '', SW_HIDE, ewWaitUntilTerminated, ResultCode)
    else
      Exec(Cli, 'quit --wait 30', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  end;
  for I := 1 to 5 do
  begin
    if not AnyLabSyncRunning then
      Exit;
    Log('LabSync is still running; ending it with taskkill');
    Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM LabSync.exe /IM labsync-cli.exe', '', SW_HIDE,
      ewWaitUntilTerminated, ResultCode);
    Sleep(1000);
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  WasRunning := CountProcesses('LabSync.exe') > 0;
  if AnyLabSyncRunning then
    StopLabSync(True);
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if (CurUninstallStep = usUninstall) and AnyLabSyncRunning then
    StopLabSync(False);
end;
