#ifndef AppVersion
  #define AppVersion "2.1"
#endif
#define AppName "MotorCAN Studio"
#define AppExe "MotorCAN-Studio.exe"
#define DriverUrl "https://www.peak-system.com/support/downloads/drivers/"

[Setup]
; Keep this identity across releases.
AppId={{4A78D495-0B4F-4ECC-A3E0-E311C22F3A21}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} V{#AppVersion}
VersionInfoVersion={#AppVersion}
DefaultDirName={localappdata}\Programs\MotorCAN Studio
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
DisableDirPage=no
PrivilegesRequired=lowest
ArchitecturesAllowed=x64os
ArchitecturesInstallIn64BitMode=x64os
MinVersion=10.0
SetupIconFile=MotorCAN-Studio.ico
UninstallDisplayIcon={app}\{#AppExe}
OutputBaseFilename=MotorCAN-Studio-{#AppVersion}-Setup-x64
VersionInfoDescription={#AppName} 安装程序
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "zhcn"; MessagesFile: "ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; Flags: unchecked

[Files]
Source: "{#Payload}\{#AppExe}"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#Payload}\_internal\*"; DestDir: "{app}\_internal"; Flags: ignoreversion recursesubdirs
Source: "{#Payload}\licenses\*"; DestDir: "{app}\licenses"; Flags: ignoreversion recursesubdirs

[Icons]
Name: "{userprograms}\{#AppName}"; Filename: "{app}\{#AppExe}"; WorkingDir: "{app}"
Name: "{userdesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExe}"; WorkingDir: "{app}"; Description: "{cm:LaunchProgram,{#AppName}}"; Flags: nowait postinstall skipifsilent
Filename: "{#DriverUrl}"; Description: "打开 PEAK-System 官方驱动下载页"; Flags: shellexec nowait postinstall unchecked skipifsilent; Check: NeedsPcan

[Code]
var
  PcanMissing: Boolean;

function IsX64Dll(const FileName: String): Boolean;
var
  Stream: TFileStream;
  Buffer: AnsiString;
  Header: LongWord;
begin
  Result := False;
  if not FileExists(FileName) then
    Exit;

  try
    Stream := TFileStream.Create(FileName, fmOpenRead or fmShareDenyNone);
    try
      if Stream.Size < 64 then
        Exit;
      SetLength(Buffer, 4);
      Stream.Position := 60;
      Stream.ReadBuffer(Buffer, 4);
      Header := Ord(Buffer[1]) or (Ord(Buffer[2]) shl 8) or
        (Ord(Buffer[3]) shl 16) or (Ord(Buffer[4]) shl 24);
      if (Header < 64) or (Header > Stream.Size - 24) then
        Exit;
      Stream.Position := Header;
      SetLength(Buffer, 24);
      Stream.ReadBuffer(Buffer, 24);
      Result := (Copy(Buffer, 1, 4) = 'PE' + #0#0) and
        (Ord(Buffer[5]) = $64) and (Ord(Buffer[6]) = $86) and
        ((Ord(Buffer[24]) and $20) <> 0);
    finally
      Stream.Free;
    end;
  except
    Log('Could not inspect PCANBasic.dll: ' + GetExceptionMessage);
  end;
end;

function NeedsPcan: Boolean;
begin
  Result := PcanMissing;
end;

procedure InitializeWizard;
var
  SystemDir, Missing: String;
  DriverFound, DllFound: Boolean;
begin
  SystemDir := ExpandConstant('{sysnative}');
  DriverFound :=
    FileExists(SystemDir + '\drivers\PCAN_USB.SYS') or
    FileExists(SystemDir + '\drivers\PCAN_PCI.SYS') or
    FileExists(SystemDir + '\drivers\PCAN_PCC.SYS') or
    FileExists(SystemDir + '\drivers\PCAN_LAN.SYS') or
    FileExists(SystemDir + '\drivers\PCAN_VIRTUAL.SYS');
  DllFound := IsX64Dll(SystemDir + '\PCANBasic.dll');
  PcanMissing := not (DriverFound and DllFound);

  Missing := '';
  if not DriverFound then
    Missing := 'PCAN 驱动';
  if not DllFound then
  begin
    if Missing <> '' then
      Missing := Missing + '、';
    Missing := Missing + '64 位 PCANBasic.dll';
  end;
  if PcanMissing then
  begin
    Log('PCAN prerequisite missing: ' + Missing);
    if not WizardSilent then
      MsgBox('系统目录未检测到以下组件：' + Missing + '。' + #13#10 +
        '安装和模拟模式可以继续使用。使用真实 PCAN 设备前，请从以下官网安装驱动及 PCAN-Basic：'  + #13#10 +
         '{#DriverUrl}', mbInformation, MB_OK);
  end
  else
    Log('PCAN driver and x64 DLL files detected; hardware connection was not tested.');
end;

