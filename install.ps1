# DartCamHannes - install (or repair / update) the desktop version from GitHub.
#
# In PowerShell:
#     irm https://raw.githubusercontent.com/Moritz348/DartCamHannes/main/install.ps1 | iex
#
# What it does:
#   1. Python 3.11+ (installs Python 3.13 with winget if there is none)
#   2. the game into %LOCALAPPDATA%\DartCamHannes (updater.py downloads it from GitHub)
#   3. its own Python environment (.venv) with the packages from requirements.txt
#   4. a "DartCam" shortcut on the desktop and in the start menu
# Running it again is safe: settings, calibration, games and photos stay.
#
# Other folder / repo:  $env:DARTCAM_DIR = "D:\DartCam";  $env:DARTCAM_REPO = "user/repo"  (before the line above)

$ErrorActionPreference = "Stop"
$Repo = if ($env:DARTCAM_REPO) { $env:DARTCAM_REPO } else { "Moritz348/DartCamHannes" }
$Dir  = if ($env:DARTCAM_DIR)  { $env:DARTCAM_DIR }  else { Join-Path $env:LOCALAPPDATA "DartCamHannes" }
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

function Step($t) { Write-Host "`n==> $t" -ForegroundColor Cyan }

# ---- 1. Python
function Find-Python {
    foreach ($v in "3.14", "3.13", "3.12", "3.11") {
        try {
            $exe = & py "-$v" -c "import sys; print(sys.executable)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $exe) { return $exe.Trim() }
        } catch { }
    }
    return $null
}
Step "Python"
$py = Find-Python
if (-not $py) {
    Write-Host "No Python 3.11+ found - installing Python 3.13 with winget ..."
    winget install --id Python.Python.3.13 -e --scope user --accept-package-agreements --accept-source-agreements
    $env:Path = [Environment]::GetEnvironmentVariable("Path", "User") + ";" + [Environment]::GetEnvironmentVariable("Path", "Machine")
    $py = Find-Python
    if (-not $py) { throw "Python could not be installed. Install Python 3.13 from python.org and run this again." }
}
Write-Host "using $py"

# ---- 2. the game
Step "Game files -> $Dir"
New-Item -ItemType Directory -Force $Dir | Out-Null
if (Test-Path (Join-Path $Dir ".git")) { throw "$Dir is a git checkout - update it with git pull instead." }
Invoke-WebRequest -UseBasicParsing "https://raw.githubusercontent.com/$Repo/main/updater.py" -OutFile (Join-Path $Dir "updater.py")

$venvPy = Join-Path $Dir ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) {
    Step "Python environment (.venv)"
    & $py -m venv (Join-Path $Dir ".venv")
    if ($LASTEXITCODE -ne 0) { throw "python -m venv failed" }
}
$env:DARTCAM_REPO = $Repo
& $venvPy (Join-Path $Dir "updater.py") --no-pip
if ($LASTEXITCODE -ne 0) { throw "download from GitHub failed (see above)" }

# remember the repo for the in-game updates (only if this PC has no settings yet)
$settings = Join-Path $Dir "settings.json"
if (-not (Test-Path $settings)) {
    ('{"update_repo": "' + $Repo + '"}') | Out-File -Encoding ascii $settings
}

# ---- 3. packages
Step "Packages (the first time this takes a few minutes - PyTorch is big)"
& $venvPy -m pip install --upgrade pip
& $venvPy -m pip install -r (Join-Path $Dir "requirements.txt")
if ($LASTEXITCODE -ne 0) { throw "pip install failed (see above)" }

# ---- 4. shortcuts
Step "Shortcuts"
$shell = New-Object -ComObject WScript.Shell
$targets = @([Environment]::GetFolderPath("Desktop"), [Environment]::GetFolderPath("Programs"))
foreach ($folder in $targets) {
    $lnk = $shell.CreateShortcut((Join-Path $folder "DartCam.lnk"))
    $lnk.TargetPath = Join-Path $Dir ".venv\Scripts\pythonw.exe"
    $lnk.Arguments = '"' + (Join-Path $Dir "game.py") + '"'
    $lnk.WorkingDirectory = $Dir
    $lnk.Description = "DartCamHannes - automatic dart scorer"
    $lnk.Save()
}

Write-Host "`nDone. Start the game with the 'DartCam' shortcut on the desktop." -ForegroundColor Green
Write-Host "Updates: in the game, Settings -> Updates (GitHub)."
