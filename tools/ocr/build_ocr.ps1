param(
    [string]$OutDir = ""
)

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = (Resolve-Path (Join-Path $ScriptDir "..\..")).Path
if ([string]::IsNullOrWhiteSpace($OutDir)) {
    $OutDir = Join-Path $RepoRoot "build\ocr"
}

$ProjectPath = Join-Path $ScriptDir "Ff14OcrHelper.csproj"
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

Write-Host "[OCR] Publishing ff14-ocr-helper.exe -> $OutDir"
dotnet publish $ProjectPath -c Release -r win-x64 -o $OutDir --nologo

Get-ChildItem -Path $OutDir -Filter "*.pdb" -ErrorAction SilentlyContinue | Remove-Item -Force

$ExePath = Join-Path $OutDir "ff14-ocr-helper.exe"
if (-not (Test-Path $ExePath)) {
    throw "Build failed: $ExePath not found."
}

$NoticesSrc = Join-Path $ScriptDir "THIRD-PARTY-NOTICES.md"
if (Test-Path $NoticesSrc) {
    Copy-Item -Force $NoticesSrc (Join-Path $OutDir "THIRD-PARTY-NOTICES.md")
}

$Size = (Get-Item $ExePath).Length
Write-Host "[OCR] Built: $ExePath ($Size bytes)"
& $ExePath --diagnose
