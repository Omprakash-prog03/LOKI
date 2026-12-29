; ---------------------------------------------------------------------------
;  LOKI — Windows installer (Inno Setup 6)
;
;  Design rules, all deliberate:
;
;  * Per-user install (PrivilegesRequired=lowest): no administrator prompt and
;    no machine-wide changes.  PATH is edited in HKCU only.
;  * The PATH task is optional and clearly labelled; the change is announced
;    and existing terminals get a refresh instruction.
;  * Start Menu shortcut always, desktop shortcut opt-in.
;  * No model weights are installed.  LOKI downloads a model only after the
;    user confirms the size and the source in the app.
;  * User data (settings, conversations, memories, logs, models) lives in
;    %LOCALAPPDATA%\LOKI and is KEPT on uninstall unless the user explicitly
;    answers "yes" to the removal question (default: No).
;
;  Build with:  iscc /DAppVersion=2.0.0 packaging\windows\loki.iss
; ---------------------------------------------------------------------------

#ifndef AppVersion
  #define AppVersion "2.0.0"
#endif
#ifndef SourceDir
  #define SourceDir "..\..\dist\LOKI"
#endif
#ifndef OutputDir
  #define OutputDir "..\..\dist\installer"
#endif

#define AppName "LOKI"
#define AppPublisher "LOKI"
#define AppExeName "LOKI.exe"
#define CliExeName "loki.exe"
#define AppId "{{8B3F2C74-9E4A-4E1B-9D0F-6A1C7B2E5D31}"

[Setup]
AppId={#AppId}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
VersionInfoVersion={#AppVersion}
DefaultDirName={localappdata}\Programs\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
DisableDirPage=auto
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir={#OutputDir}
OutputBaseFilename=LOKI-Setup
SetupIconFile=..\..\loki\assets\loki.ico
UninstallDisplayIcon={app}\{#AppExeName}
UninstallDisplayName={#AppName} {#AppVersion}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
CloseApplications=yes
RestartApplications=no
AllowNoIcons=yes
LicenseFile=..\..\LICENSE
; The engine keeps its endpoint/token/pid files under the user's data
; directory, never inside {app}, so upgrades never touch user data.

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts:"; Flags: unchecked
Name: "modifypath"; Description: "Add the LOKI commands (loki, start, stop, status...) to my PATH"; GroupDescription: "Terminal integration:"; Flags: checkedonce

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
; Ship the CLI reference next to the app so it is available offline.
Source: "..\..\docs\CLI.md"; DestDir: "{app}\docs"; Flags: ignoreversion
Source: "..\..\docs\WINDOWS.md"; DestDir: "{app}\docs"; Flags: ignoreversion

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExeName}"; WorkingDir: "{app}"
Name: "{group}\LOKI in the terminal"; Filename: "{cmd}"; Parameters: "/k ""{app}\{#CliExeName}"" status"; WorkingDir: "{app}"; Comment: "Open a terminal running `loki status`"
Name: "{group}\LOKI diagnostics"; Filename: "{app}\{#CliExeName}"; Parameters: "diagnostics"; WorkingDir: "{app}"
Name: "{group}\Uninstall {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
; Stop any engine started from a previous install before the files changed.
Filename: "{app}\{#CliExeName}"; Parameters: "stop"; Flags: runhidden waituntilterminated; StatusMsg: "Stopping any running LOKI engine..."
Filename: "{app}\{#AppExeName}"; Description: "Start {#AppName} now"; Flags: nowait postinstall skipifsilent

[UninstallRun]
; Ask the engine to shut down first; never kill unrelated processes.
Filename: "{app}\{#CliExeName}"; Parameters: "stop"; Flags: runhidden waituntilterminated; RunOnceId: "LokiStopEngine"

[UninstallDelete]
; Only build artefacts inside {app}.  Anything the user created lives in
; %LOCALAPPDATA%\LOKI and is handled (with a question) in [Code] below.
Type: filesandordirs; Name: "{app}\_internal"

[Registry]
; Nothing machine-wide: the only registry write is the user PATH below.

[Code]
const
  EnvironmentKey = 'Environment';
  WM_SETTINGCHANGE = $001A;
  SMTO_ABORTIFHUNG = $0002;

function SendEnvironmentChanged(): Boolean;
var
  ResultCode: DWORD;
begin
  Result := SendMessageTimeout(HWND_BROADCAST, WM_SETTINGCHANGE, 0,
    LPARAM('Environment'), SMTO_ABORTIFHUNG, 5000, ResultCode) <> 0;
end;

function ReadUserPath(): string;
begin
  if not RegQueryStringValue(HKCU, EnvironmentKey, 'Path', Result) then
    Result := '';
end;

function PathEntry(): string;
begin
  Result := ExpandConstant('{app}');
end;

function PathContains(PathValue, Entry: string): Boolean;
var
  Normalised, Candidate: string;
begin
  Normalised := ';' + Lowercase(PathValue) + ';';
  Candidate := ';' + Lowercase(Entry) + ';';
  Result := Pos(Candidate, Normalised) > 0;
end;

procedure AddToUserPath(Entry: string);
var
  Current, Updated: string;
begin
  Current := ReadUserPath();
  if PathContains(Current, Entry) then
    Exit;
  if Current = '' then
    Updated := Entry
  else
    Updated := Current + ';' + Entry;
  RegWriteExpandStringValue(HKCU, EnvironmentKey, 'Path', Updated);
  SendEnvironmentChanged();
end;

procedure RemoveFromUserPath(Entry: string);
var
  Current, Updated: string;
  I: Integer;
begin
  Current := ReadUserPath();
  if not PathContains(Current, Entry) then
    Exit;
  Updated := '';
  if Length(Current) > 0 then
  begin
    // Split on ';' and drop the exact match, preserving everything else.
    while Pos(';', Current) > 0 do
    begin
      I := Pos(';', Current);
      if Lowercase(Copy(Current, 1, I - 1)) <> Lowercase(Entry) then
      begin
        if Updated = '' then
          Updated := Copy(Current, 1, I - 1)
        else
          Updated := Updated + ';' + Copy(Current, 1, I - 1);
      end;
      Current := Copy(Current, I + 1, Length(Current));
    end;
    if Lowercase(Current) <> Lowercase(Entry) then
    begin
      if Updated = '' then
        Updated := Current
      else
        Updated := Updated + ';' + Current;
    end;
  end;
  RegWriteExpandStringValue(HKCU, EnvironmentKey, 'Path', Updated);
  SendEnvironmentChanged();
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
  begin
    if WizardIsTaskSelected('modifypath') then
      AddToUserPath(PathEntry());
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DataDir: string;
  Answer: Integer;
begin
  if CurUninstallStep = usUninstall then
    RemoveFromUserPath(PathEntry());

  if CurUninstallStep = usPostUninstall then
  begin
    DataDir := ExpandConstant('{localappdata}\LOKI');
    if DirExists(DataDir) then
    begin
      Answer := MsgBox('Keep your LOKI data?' + #13#10#13#10 +
        'Your conversations, memories, settings, logs and any models you downloaded '
        + 'are stored in:' + #13#10 + DataDir + #13#10#13#10 +
        'Choose Yes to keep them (a reinstall will pick up where you left off).' + #13#10 +
        'Choose No to delete them permanently.',
        mbConfirmation, MB_YESNO or MB_DEFBUTTON1);
      if Answer = IDNO then
      begin
        if MsgBox('Delete all LOKI data permanently? This cannot be undone.',
            mbError, MB_YESNO or MB_DEFBUTTON2) = IDYES then
        begin
          DelTree(DataDir, True, True, True);
        end;
      end;
    end;
  end;
end;

[Messages]
FinishedHeadingLabel=LOKI is installed
FinishedLabelNoIcons=LOKI is ready.%n%nOpen a NEW terminal (PowerShell, CMD or Windows Terminal) to use the `loki` command. A terminal that was already open when you installed LOKI keeps its old PATH until you restart it — see docs\WINDOWS.md for the one-line refresh command.
FinishedLabel=LOKI is ready.%n%nOpen a NEW terminal (PowerShell, CMD or Windows Terminal) to use the `loki` command. A terminal that was already open when you installed LOKI keeps its old PATH until you restart it — see docs\WINDOWS.md for the one-line refresh command.
