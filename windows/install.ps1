[CmdletBinding()]
param(
    [string]$ServerUrl,
    [string]$Token,
    [string]$MpvPath,
    # Used by stopandgo-update.lua: copy the scripts only. No prompts, and the
    # existing stopandgo.conf / clip-last.conf are left untouched.
    [switch]$UpdateOnly,
    [string]$ConfigDir
)

$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $PSScriptRoot
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Install-StopAndGoScripts([string]$TargetConfigDir) {
    $scriptsDir = Join-Path $TargetConfigDir "scripts"
    $optionsDir = Join-Path $TargetConfigDir "script-opts"
    New-Item -ItemType Directory -Force -Path $scriptsDir, $optionsDir | Out-Null
    foreach ($name in "stopandgo.lua", "clip-last.lua", "stopandgo-update.lua") {
        Copy-Item (Join-Path $projectRoot "client\$name") (Join-Path $scriptsDir $name) -Force
    }
    # Installer-owned: tells stopandgo-update.lua which clone to update from.
    $updateConfig = @"
# Written by windows\install.ps1. Rewritten on every install.
repo_dir=$projectRoot
"@
    [IO.File]::WriteAllText(
        (Join-Path $optionsDir "stopandgo-update.conf"),
        $updateConfig,
        $utf8NoBom
    )
}

if ($UpdateOnly) {
    if (-not $ConfigDir) {
        $ConfigDir = Join-Path $env:APPDATA "mpv"
    }
    Install-StopAndGoScripts $ConfigDir
    Write-Host "StopAndGo scripts updated in $ConfigDir. Restart mpv to load them."
    exit 0
}

if (-not $ServerUrl) {
    $ServerUrl = Read-Host "StopAndGo server URL (for example http://100.x.y.z:8765)"
}
if ($ServerUrl -notmatch '^https?://[^/\s]+(?:/.*)?$') {
    throw "ServerUrl must be a complete http:// or https:// URL."
}

if (-not $Token) {
    $secureToken = Read-Host "StopAndGo application token" -AsSecureString
    $tokenPointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureToken)
    try {
        $Token = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($tokenPointer)
    } finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($tokenPointer)
    }
}

if (-not $MpvPath) {
    $mpvCommand = Get-Command mpv.exe -ErrorAction SilentlyContinue
    if ($mpvCommand) {
        $MpvPath = $mpvCommand.Source
    }
}

if (-not $MpvPath) {
    $candidates = @(
        "$env:USERPROFILE\scoop\apps\mpv\current\mpv.exe",
        "$env:ProgramFiles\mpv\mpv.exe",
        "$env:LOCALAPPDATA\Programs\mpv\mpv.exe"
    )
    $MpvPath = $candidates | Where-Object { Test-Path $_ } | Select-Object -First 1
}

if (-not $MpvPath -or -not (Test-Path $MpvPath)) {
    throw "mpv.exe was not found. Install mpv or pass -MpvPath C:\path\to\mpv.exe"
}

if (-not (Get-Command curl.exe -ErrorAction SilentlyContinue)) {
    throw "curl.exe is required but was not found in PATH."
}

$portableConfig = Join-Path (Split-Path -Parent $MpvPath) "portable_config"
$configDir = if (Test-Path $portableConfig) {
    $portableConfig
} else {
    Join-Path $env:APPDATA "mpv"
}
$optionsDir = Join-Path $configDir "script-opts"
Install-StopAndGoScripts $configDir

$baseUrl = $ServerUrl.TrimEnd("/")
$libraryConfig = @"
api_url=$baseUrl/api/files
clips_api_url=$baseUrl/api/clips
token=$Token
key=Ctrl+b
timeout=10
rows=8
open_on_start=no
"@
[IO.File]::WriteAllText(
    (Join-Path $optionsDir "stopandgo.conf"),
    $libraryConfig,
    $utf8NoBom
)

$exportConfig = @"
clip_key=5
screenshot_key=s
seconds=15
server_url=$baseUrl
token=$Token
timeout=30
"@
[IO.File]::WriteAllText(
    (Join-Path $optionsDir "clip-last.conf"),
    $exportConfig,
    $utf8NoBom
)

# Register the original mpv for Explorer's Open With menu. This is per-user.
& $MpvPath --register

# Add a distinct searchable launcher without changing the original mpv entry.
$startMenu = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"
$shortcutPath = Join-Path $startMenu "MPV Library.lnk"
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($shortcutPath)
$shortcut.TargetPath = $MpvPath
$shortcut.Arguments = "--idle=yes --force-window=yes --script-opts=stopandgo-open_on_start=yes"
$shortcut.WorkingDirectory = Split-Path -Parent $MpvPath
$shortcut.IconLocation = "$MpvPath,0"
$shortcut.Description = "Open the StopAndGo movie library in mpv"
$shortcut.Save()

try {
    $response = Invoke-WebRequest -UseBasicParsing -TimeoutSec 10 -Uri "$baseUrl/healthz"
    if ($response.StatusCode -ne 200) {
        throw "Unexpected health response: $($response.StatusCode)"
    }
} catch {
    Write-Warning "Installed successfully, but the server is not reachable yet: $($_.Exception.Message)"
}

Write-Host "StopAndGo installed in $configDir"
Write-Host "Search for 'MPV Library' in Start, or launch the original mpv for local files."
Write-Host "Ctrl+b opens the library; 5 clips; s saves a server screenshot."
