# Run from PowerShell with Python 3.12, MSVC and Rust installed.
$ErrorActionPreference = "Stop"
$root = (Resolve-Path (Join-Path $PSScriptRoot "../../..")).Path
Push-Location $root
try {
    $python = Join-Path $root ".venv/Scripts/python.exe"
    if (!(Test-Path -LiteralPath $python)) {
        python -m venv .venv
        if ($LASTEXITCODE) { throw "Could not create .venv" }
    }
    $deps = @("-e", ".[voice]", "faster-whisper==1.2.1", "pystray==0.19.5", "psutil==7.2.2")
    if (Get-Command uv -ErrorAction SilentlyContinue) {
        uv pip install --python $python @deps
    } else {
        & $python -m pip install @deps
    }
    if ($LASTEXITCODE) { throw "Dependency installation failed" }
    cargo build --manifest-path clients/Cargo.toml --locked --bin freefall-windows
    if ($LASTEXITCODE) { throw "Windows build failed" }
    $model = Join-Path $root ".venv/whisper-small"
    New-Item -ItemType Directory -Force -Path $model | Out-Null
    $files = @{
        "config.json" = "B55496AC7940A7AE47D2C01EAB40EDFD8701FEEC1229D9CCE3B40014383FB828"
        "model.bin" = "3E305921506D8872816023E4C273E75D2419FB89B24DA97B4FE7BCE14170D671"
        "tokenizer.json" = "FB7B63191E9BB045082C79FD742A3106A12C99513AB30DF4A0D47FA6CB6FD0AB"
        "vocabulary.txt" = "34CE3FE1C5041027B3F8D42912270993F986DBC4BB34CF27F951E34A1E453913"
    }
    foreach ($name in $files.Keys) {
        $path = Join-Path $model $name
        if ((Test-Path -LiteralPath $path) -and (Get-FileHash -LiteralPath $path).Hash -eq $files[$name]) { continue }
        curl.exe -fsSL --retry 2 "https://huggingface.co/Systran/faster-whisper-small/resolve/main/$name" -o "$path.partial"
        if ($LASTEXITCODE -or (Get-FileHash -LiteralPath "$path.partial").Hash -ne $files[$name]) {
            throw "Could not verify $name"
        }
        Move-Item -LiteralPath "$path.partial" -Destination $path -Force
    }
    & $python -X utf8 "$PSScriptRoot/test_desktop.py"
    if ($LASTEXITCODE) { throw "Offline smoke test failed" }
    $link = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $root "Freefall Voice.lnk"))
    $link.TargetPath = Join-Path $root ".venv/Scripts/pythonw.exe"
    $link.Arguments = '-X utf8 "' + (Join-Path $PSScriptRoot "app.py") + '"'
    $link.WorkingDirectory = $root
    $link.Save()
    Write-Host "Ready. Double-click Freefall Voice in $root."
} finally {
    Pop-Location
}
