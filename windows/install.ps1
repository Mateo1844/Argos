# Argos for Windows: one-time setup.
#
# In PowerShell, from the folder you cloned/downloaded (named DUX-AI):
#     powershell -ExecutionPolicy Bypass -File windows\install.ps1
#
# It installs the Python packages, Claude Code (if missing), adds Argos to
# the Start menu and starts it. Nothing here needs administrator rights.
#
# Add  -Lecture  to also install lecture mode (speech-to-text, about 300 MB):
#     powershell -ExecutionPolicy Bypass -File windows\install.ps1 -Lecture
param([switch]$Lecture)

$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$app = Join-Path $here "duxai_windows.pyw"

function Ok($text)   { Write-Host "  [ok] $text" -ForegroundColor Green }
function Warn($text) { Write-Host "  [!]  $text" -ForegroundColor Yellow }

Write-Host "Argos installer"

# 1. Python (from python.org or the Microsoft Store)
$python = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $python -or $python -like "*WindowsApps\python.exe") {
    $py = (Get-Command py -ErrorAction SilentlyContinue).Source
    if ($py) { $python = (& $py -3 -c "import sys; print(sys.executable)").Trim() }
}
if (-not $python) {
    Warn "Python not found. Install Python 3.11+ from https://www.python.org (tick 'Add python.exe to PATH'), then run this again."
    exit 1
}
Ok "Python: $python"

# 2. Python packages (PySide6 = the window toolkit, Pillow = screenshots,
#    ziamath = draws math formulas), in
#    their own short folder: C:\Users\<you>\.duxai-venv. Python from the
#    Microsoft Store otherwise puts packages in a folder so deep that PySide6
#    hits Windows' 260-character path limit. No admin rights needed.
$venv = Join-Path $env:USERPROFILE ".duxai-venv"
if (-not (Test-Path (Join-Path $venv "Scripts\python.exe"))) {
    Write-Host "  Creating .venv (one time)..."
    & $python -m venv $venv
    if ($LASTEXITCODE -ne 0) { Warn "Could not create the .venv folder."; exit 1 }
}
$python = Join-Path $venv "Scripts\python.exe"
$pythonw = Join-Path $venv "Scripts\pythonw.exe"
Write-Host "  Installing PySide6 + Pillow + ziamath (about 100 MB, takes a minute)..."
& $python -m pip install --upgrade --quiet -r (Join-Path $here "requirements.txt")
if ($LASTEXITCODE -ne 0) {
    Warn "Installing the Python packages failed (see the error above)."
    exit 1
}
Ok "Python packages installed"
if ($Lecture) {
    Write-Host "  Installing lecture mode: faster-whisper + soundcard (about 300 MB)..."
    & $python -m pip install --upgrade --quiet -r (Join-Path $here "requirements-lecture.txt")
    if ($LASTEXITCODE -ne 0) { Warn "Installing lecture mode failed (see the error above)." } else { Ok "Lecture mode installed" }
}

# 3. Claude Code (the native installer puts it in C:\Users\<you>\.local\bin)
$claudeDir = Join-Path $env:USERPROFILE ".local\bin"
$claude = Join-Path $claudeDir "claude.exe"
$found = Get-Command claude -ErrorAction SilentlyContinue
if ($found -and -not (Test-Path $claude)) { $claude = $found.Source }   # e.g. installed with npm
if (Test-Path $claude) {
    Ok "Claude Code found: $claude"
} else {
    Write-Host "  Installing Claude Code (no progress bar, takes a minute)..."
    try { Invoke-RestMethod https://claude.ai/install.ps1 | Invoke-Expression } catch { Warn "Claude Code installer: $_" }
    if (-not (Test-Path $claude)) {
        Warn "Claude Code didn't install. Install it yourself (see https://claude.com/claude-code), then run this again."
        exit 1
    }
    Ok "Claude Code installed: $claude"
}
# Make  claude  work as a command: its folder in your PATH (for new windows,
# and for this one right away). The Claude Code installer doesn't always do it.
if ($claude -like "$claudeDir*") {
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    if (-not $userPath) { $userPath = "" }
    if (-not (($userPath -split ";") -contains $claudeDir)) {
        [Environment]::SetEnvironmentVariable("Path", (($userPath.TrimEnd(";"), $claudeDir) -join ";").TrimStart(";"), "User")
        Ok "Added $claudeDir to your PATH"
    }
    if (-not (($env:Path -split ";") -contains $claudeDir)) { $env:Path += ";$claudeDir" }
}

# 4. Start menu shortcut (search "Argos" in Start to launch it)
$startMenu = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Argos.lnk"
# (Argos used to be called DUX-AI: remove the old shortcut.)
Remove-Item (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\DUX-AI.lnk") -ErrorAction SilentlyContinue
$shell = New-Object -ComObject WScript.Shell
$link = $shell.CreateShortcut($startMenu)
$link.TargetPath = $pythonw
$link.Arguments = "`"$app`""
$link.WorkingDirectory = Split-Path $here
$link.Description = "Claude in your tray"
# Draw the icon (Argos keeps it up to date in its data folder). Its path is
# built here, not read back from Python: that garbles names with accents.
$ico = Join-Path $env:USERPROFILE ".dux-ai\duxai.ico"
$ErrorActionPreference = "Continue"; & $python $app --write-icon *> $null; $ErrorActionPreference = "Stop"
if (Test-Path $ico) { $link.IconLocation = "$ico,0" } else { Warn "Couldn't draw the icon: the shortcut shows the Python icon." }
$link.Save()
Ok "Start menu shortcut created"

# 5. Start it
# Quick check that the window toolkit really works before starting.
& $python -c "import PySide6.QtQuick, PIL; print('ok')" | Out-Null
if ($LASTEXITCODE -ne 0) { Warn "PySide6 doesn't load: see the error above."; exit 1 }
Start-Process -FilePath $pythonw -ArgumentList "`"$app`""
Ok "Argos started: look for the eye icon next to the clock (maybe under the ^ arrow)"

# 6. Log in to Claude Code once (opens in its own window, unless already logged in)
if (-not (Test-Path (Join-Path $env:USERPROFILE ".claude\.credentials.json"))) {
    Write-Host ""
    Write-Host "Log in to Claude Code once: a Claude Code window opens now. Type  /login , choose your"
    Write-Host "Claude subscription and finish in the browser, then type  /exit ."
    Start-Process powershell -ArgumentList "-NoExit", "-Command", "& '$claude'"
}
Write-Host ""
Write-Host "Next steps:"
Write-Host "  1. Not logged in yet? Open a new PowerShell window, type  claude  and use /login."
Write-Host "  2. Tray icon -> right-click -> Settings: 'Start with Windows', floating bubble, shortcuts."
Write-Host "  3. Shortcuts: Win+Shift+A = ask about a screen region, Win+Shift+X = ask about selected text,"
Write-Host "     Win+Shift+Z = explain the last minutes of a lecture (lecture mode)."
if (-not $Lecture) { Write-Host "  Optional: run this again with  -Lecture  to install lecture mode (about 300 MB)." }
Write-Host "  Optional: Git for Windows (git-scm.com) lets agent mode use bash instead of PowerShell."
