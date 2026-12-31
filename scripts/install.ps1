# Installs (or updates) ai-team for the current user:
#   %LOCALAPPDATA%\Programs\ai-team, a desktop shortcut, the user PATH and the
#   shared-memo server registration in Antigravity.
# Run it from an unzipped release folder, or from the repo after scripts\build.ps1:
#   powershell -ExecutionPolicy Bypass -File install.ps1
# It asks what the shortcut should open: the app window or the terminal version.
# Skip the question with -Mode App or -Mode Terminal. Run it again to switch.
param(
    [string]$Source,
    [ValidateSet("App", "Terminal")][string]$Mode
)
$ErrorActionPreference = "Stop"

if (-not $Source) {
    # inside a release folder the exe sits next to this script; in the repo it is in dist\
    if (Test-Path (Join-Path $PSScriptRoot "ai-team.exe")) {
        $Source = $PSScriptRoot
    } else {
        $Source = Join-Path $PSScriptRoot "..\dist\ai-team"
    }
}
$Source = [IO.Path]::GetFullPath($Source).TrimEnd("\")
if (-not (Test-Path (Join-Path $Source "ai-team.exe"))) { throw "ai-team.exe not found in $Source" }

$dest = [IO.Path]::GetFullPath((Join-Path $env:LOCALAPPDATA "Programs\ai-team")).TrimEnd("\")
$running = Get-Process ai-team -ErrorAction SilentlyContinue | Where-Object { $_.Path -like "$dest\*" }
if ($running) { throw "ai-team is running from $dest. Close it (and any running team job) first." }

$shell = New-Object -ComObject WScript.Shell
$linkPath = Join-Path ([Environment]::GetFolderPath("Desktop")) "AI Team.lnk"

if (-not $Mode) {
    # an update offers the current choice as the default
    $default = "App"
    if ((Test-Path $linkPath) -and $shell.CreateShortcut($linkPath).Arguments -ne "ui") { $default = "Terminal" }
    Write-Host "How do you want to use ai-team?"
    Write-Host "  1) App       a window with buttons, opened in your browser"
    Write-Host "  2) Terminal  text only, no browser"
    while (-not $Mode) {
        $answer = Read-Host "Choose 1 or 2 (Enter = $default)"
        if (-not $answer) { $Mode = $default }
        elseif ($answer.Trim() -eq "1") { $Mode = "App" }
        elseif ($answer.Trim() -eq "2") { $Mode = "Terminal" }
    }
}

if ($Source -ne $dest) {  # running install.ps1 from the installed folder itself needs no copy
    if (Test-Path $dest) { Remove-Item $dest -Recurse -Force }
    New-Item -ItemType Directory -Force $dest | Out-Null
    Copy-Item (Join-Path $Source "*") $dest -Recurse -Force
}
$exe = Join-Path $dest "ai-team.exe"
$version = (& $exe --version).Trim()

# desktop shortcut
$link = $shell.CreateShortcut($linkPath)
$link.TargetPath = $exe
if ($Mode -eq "App") {  # the app's console stays minimized (closing it quits ai-team)
    $link.Arguments = "ui"
    $link.WindowStyle = 7
} else {                # no command = interactive mode in a normal terminal window
    $link.Arguments = ""
    $link.WindowStyle = 1
}
$link.WorkingDirectory = $HOME
$link.IconLocation = "$(Join-Path $dest 'ai-team.ico'),0"
$link.Description = $version
$link.Save()

# user PATH, so `ai-team` works in any terminal
$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
if (($userPath -split ";") -notcontains $dest) {
    [Environment]::SetEnvironmentVariable("Path", (($userPath.TrimEnd(";"), $dest) -join ";"), "User")
    Write-Output "Added $dest to your user PATH (open a new terminal to use it)."
}

# point Antigravity's shared-memo server at this install
if (Get-Command agy -ErrorAction SilentlyContinue) { & $exe mcp install | Out-Null }

Write-Output "Installed $version to $dest"
Write-Output "The AI Team desktop shortcut opens the $(if ($Mode -eq 'App') { 'app window' } else { 'terminal version' })."
Write-Output "Both always work from a terminal: 'ai-team' (terminal) and 'ai-team ui' (app)."
