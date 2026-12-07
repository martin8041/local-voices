# Makes dist\LocalVoices.zip to send to someone: code + voices, no downloads. Your Twitch login and other
# data\ stay here. Only these settings travel (as setup\preset.json), so the kit works out of the box:
# the clips webhook, and the Cloudflare Pages site (account, name, Pages-only token).
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$stage = Join-Path $env:TEMP "LocalVoices-pack"
if (Test-Path $stage) { Remove-Item -Recurse -Force $stage }
New-Item -ItemType Directory -Force "$stage\LocalVoices" | Out-Null
$dst = "$stage\LocalVoices"
Copy-Item "$root\START.bat", "$root\README.txt", "$root\Restore previous version.bat" $dst
Copy-Item -Recurse "$root\setup" $dst
Copy-Item -Recurse "$root\app" $dst
New-Item -ItemType Directory -Force "$dst\voices\_inbox" | Out-Null
Get-ChildItem "$root\voices" -Directory | Where-Object { -not $_.Name.StartsWith('_') } | ForEach-Object {
    New-Item -ItemType Directory -Force "$dst\voices\$($_.Name)" | Out-Null
    Get-ChildItem $_.FullName -File | Where-Object { $_.Name -in 'ref.wav', 'source.wav', 'voice.json', 'preview.wav' } |
        Copy-Item -Destination "$dst\voices\$($_.Name)"
}
if (Test-Path "$root\sounds") {
    New-Item -ItemType Directory -Force "$dst\sounds" | Out-Null
    Get-ChildItem "$root\sounds" -File | Where-Object { $_.Extension -in '.wav', '.json' } | Copy-Item -Destination "$dst\sounds"
}
Get-ChildItem $dst -Recurse -Directory -Filter __pycache__ | Remove-Item -Recurse -Force
Remove-Item -Force -ErrorAction SilentlyContinue "$dst\setup\preset.json"
$cfgPath = "$root\data\config.json"
if (Test-Path $cfgPath) {
    $c = Get-Content $cfgPath -Raw | ConvertFrom-Json
    $preset = [ordered]@{
        clips  = [ordered]@{ webhook = $c.clips.webhook }
        pages  = [ordered]@{ account_id = $c.pages.account_id; project = $c.pages.project; token = $c.pages.token; title = $c.pages.title }
    }
    $preset | ConvertTo-Json -Depth 4 | Set-Content -Encoding utf8 "$dst\setup\preset.json"
    "Included settings: clips webhook, Pages site '$($c.pages.project)'"
}
New-Item -ItemType Directory -Force "$root\dist" | Out-Null
$zip = "$root\dist\LocalVoices.zip"
if (Test-Path $zip) { Remove-Item $zip }
# Python's zip writer: Windows PowerShell's Compress-Archive stores "\" in paths, which some extractors mangle.
& "$root\runtime\venv\Scripts\python.exe" -I -c "import shutil,sys; shutil.make_archive(sys.argv[1][:-4], 'zip', sys.argv[2], 'LocalVoices')" $zip $stage
if ($LASTEXITCODE -ne 0) { throw "Couldn't build the zip." }
Remove-Item -Recurse -Force $stage
"{0} ({1:N0} MB)" -f $zip, ((Get-Item $zip).Length / 1MB)
