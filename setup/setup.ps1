# First-run installer for Local Voices. START.bat runs this automatically when something is missing.
# Everything goes inside this folder (runtime\, weights\, bin\); nothing is installed system-wide.
# 'Continue' because PowerShell 5.1 turns any stderr line from uv/python into a fatal error;
# every native step checks its exit code instead, and cmdlets use -ErrorAction Stop.
$ErrorActionPreference = 'Continue'
$PSDefaultParameterValues['*:ErrorAction'] = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
New-Item -ItemType Directory -Force bin, runtime, weights | Out-Null

function Step($msg) { Write-Host ""; Write-Host "== $msg" -ForegroundColor Cyan }
function Fetch($url, $out) {
    # curl.exe ships with Windows 10/11; -C - resumes a half-finished download.
    & curl.exe -L --fail --progress-bar --retry 5 --retry-delay 3 -C - -o $out $url
    if ($LASTEXITCODE -ne 0) { throw "Download failed: $url" }
}

Step "Checking the graphics card"
$smi = Get-Command nvidia-smi -ErrorAction SilentlyContinue
if (-not $smi) { throw "No NVIDIA driver found (nvidia-smi is missing). Local Voices needs an NVIDIA GPU." }
$gpu = (& nvidia-smi --query-gpu=name,driver_version,memory.total --format=csv,noheader | Select-Object -First 1)
Write-Host "  $gpu"
$driver = [version](($gpu -split ',')[1].Trim())
if ($driver.Major -lt 570) { throw "NVIDIA driver $driver is too old. Update to 570 or newer (GeForce Experience / nvidia.com), then run START.bat again." }

if (-not (Test-Path bin\uv.exe)) {
    Step "Downloading uv (Python package manager, about 20 MB)"
    Fetch "https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip" "bin\uv.zip"
    Expand-Archive -Force bin\uv.zip bin\uvtmp
    Get-ChildItem bin\uvtmp -Recurse -Filter uv.exe | Select-Object -First 1 | Copy-Item -Destination bin\uv.exe
    Remove-Item -Recurse -Force bin\uv.zip, bin\uvtmp
}
$env:UV_CACHE_DIR = "$root\runtime\uv-cache"
$env:UV_PYTHON_INSTALL_DIR = "$root\runtime\python"
$env:UV_LINK_MODE = "copy"
$py = "$root\runtime\venv\Scripts\python.exe"

if (-not (Test-Path $py)) {
    Step "Setting up Python 3.11"
    & bin\uv.exe venv runtime\venv --python 3.11 --managed-python
    if ($LASTEXITCODE -ne 0) { throw "Could not create the Python environment." }
}

& $py -c "import importlib.util,sys; sys.exit(0 if importlib.util.find_spec('torch') else 1)"
if ($LASTEXITCODE -ne 0) {
    Step "Installing PyTorch with CUDA (about 3 GB, the slow part)"
    & bin\uv.exe pip install --python $py torch==2.11.0 torchaudio==2.11.0 --index-url https://download.pytorch.org/whl/cu128
    if ($LASTEXITCODE -ne 0) { throw "PyTorch install failed." }
}

Step "Installing the rest"
& bin\uv.exe pip install --python $py -r setup\requirements.txt -c setup\constraints.txt
if ($LASTEXITCODE -ne 0) { throw "Package install failed." }

# Original English Chatterbox weights (the June 2025 release TTS.Monster's English v3 matches), pinned revision.
$rev = "1b475dffa71fb191cb6d5901215eb6f55635a9b6"
foreach ($f in @("tokenizer.json", "ve.safetensors", "s3gen.safetensors", "t3_cfg.safetensors")) {
    $dest = "weights\$f"
    if (Test-Path $dest) { continue }
    Step "Downloading model file $f"
    Fetch "https://huggingface.co/ResembleAI/chatterbox/resolve/$rev/$f" "$dest.part"
    Move-Item -Force "$dest.part" $dest
}

# Half-precision storage: 3.2 GB -> 1.6 GB on disk, same output (they load back as full precision).
& $py -c "import sys; sys.path.insert(0, r'$root\app'); import engine; engine.shrink_weights()"
if ($LASTEXITCODE -ne 0) { throw "Could not shrink the model files." }

# PyTorch ships C++ headers and link libraries for building extensions; a running app never uses them.
$torchDir = "$root\runtime\venv\Lib\site-packages\torch"
Remove-Item -Recurse -Force -ErrorAction SilentlyContinue "$torchDir\include"
Get-ChildItem "$torchDir\lib\*.lib" -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue

if (-not (Test-Path weights\whisper-base-en\model.bin)) {
    Step "Downloading the listen-back checker (catches slurs the voice would actually say, ~150 MB)"
    & $py -c "from faster_whisper import download_model; download_model('base.en', output_dir=r'$root\weights\whisper-base-en')"
    if ($LASTEXITCODE -ne 0) { throw "Could not download the listen-back checker." }
}

if (-not (Test-Path bin\cloudflared.exe)) {
    Step "Downloading cloudflared (for the public voices page link)"
    Fetch "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe" "bin\cloudflared.exe"
}

Step "Checking the install"
& $py -c "import sys; sys.path.insert(0, r'$root\app'); import engine; engine.selfcheck()"
if ($LASTEXITCODE -ne 0) { throw "The final check failed (see the error above)." }
Set-Content -Path runtime\installed.ok -Value (Get-Date -Format s)
# The download cache is a second copy of everything just installed (~5 GB); updates re-download only what changes.
& bin\uv.exe cache clean *> $null
Remove-Item -Recurse -Force -ErrorAction SilentlyContinue runtime\uv-cache
Write-Host ""
Write-Host "Setup finished." -ForegroundColor Green
