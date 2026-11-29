; 网页视频字幕采集器 —— Inno Setup 安装脚本
#define MyAppName "网页视频字幕采集器"
#define MyAppVersion "1.3.0"
#define MyAppPublisher "BMB-LiuWD"
#define MyAppCopyright "© 2026 BMB-LiuWD 版权所有"
#define MyExeName "VideoSubCapture.exe"
#define MySrcDir "..\dist\VideoSubCapture"

[Setup]
AppId={{7C4A9E31-5B2D-4F8A-9E61-2A8D3F0C7B12}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppCopyright={#MyAppCopyright}
VersionInfoVersion={#MyAppVersion}
VersionInfoProductTextVersion={#MyAppVersion}
VersionInfoCompany={#MyAppPublisher}
VersionInfoCopyright={#MyAppCopyright}
VersionInfoDescription={#MyAppName} 安装程序
DefaultDirName={localappdata}\Programs\VideoSubCapture
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\dist
OutputBaseFilename=VideoSubCapture-Setup
SetupIconFile=..\app_icon.ico
UninstallDisplayIcon={app}\{#MyExeName}
UninstallDisplayName={#MyAppName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "chinesesimplified"; MessagesFile: "ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务："

[Files]
Source: "{#MySrcDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyExeName}"; Description: "启动{#MyAppName}"; Flags: nowait postinstall skipifsilent

[Code]
function InitializeSetup(): Boolean;
var
  WV: String;
begin
  Result := True;
  WV := ExpandConstant('{localappdata}\Microsoft\EdgeWebView\Application');
  if not DirExists(WV) then
    WV := ExpandConstant('{commonpf32}\Microsoft\EdgeWebView\Application');
  if not DirExists(WV) then
    WV := ExpandConstant('{commonpf64}\Microsoft\EdgeWebView\Application');
  if not DirExists(WV) then
    if MsgBox('未检测到 Microsoft Edge WebView2 运行时，软件界面可能无法正常显示。' + #13#10 +
              '是否继续安装？（可稍后安装 WebView2 Runtime 后再使用）',
              mbConfirmation, MB_YESNO) = IDNO then
      Result := False;
end;
