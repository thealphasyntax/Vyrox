<#
.SYNOPSIS
  Package VYROX as a Microsoft Store-ready MSIX (dist\VYROX_x64.msix).
.DESCRIPTION
  Uses PyInstaller output (dist\VYROX\), generates Microsoft Store PNG visual assets,
  builds resources.pri with Windows SDK makepri.exe, packs dist\VYROX_x64.msix via
  makeappx.exe, verifies the archive contents via makeappx.exe unpack, and optionally signs with signtool.exe.
#>
param(
    [string]$AppDisplayName = "VYROX",
    [string]$PackageName = "AlphaSyntax.VYROX",
    [string]$Publisher = "CN=4330B302-FBFE-484F-BB0D-11CFF052AC2D",
    [string]$PublisherDisplayName = "Alpha Syntax",
    [string]$Version = "1.0.0.0",
    [switch]$SkipPyInstaller,
    [string]$CertPfx = "",
    [string]$CertPassword = "",
    [string]$TimestampUrl = "http://timestamp.digicert.com",
    [string]$VenvDir = ".build-venv"
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

Push-Location $PSScriptRoot
try {
    if ($Version -notmatch '^\d+\.\d+\.\d+\.\d+$') {
        throw "MSIX Version must have 4 numeric components (e.g. 1.0.0.0); got '$Version'."
    }

    if (-not $SkipPyInstaller -or -not (Test-Path "dist\VYROX\VYROX.exe")) {
        Write-Host "==> Ensuring PyInstaller bundle via build.ps1..."
        & powershell -ExecutionPolicy Bypass -File "build.ps1" -VenvDir $VenvDir
        if ($LASTEXITCODE -ne 0) { throw "build.ps1 failed" }
    }

    $DistAppDir = Join-Path $PSScriptRoot "dist\VYROX"
    if (-not (Test-Path (Join-Path $DistAppDir "VYROX.exe"))) {
        throw "Missing $DistAppDir\VYROX.exe"
    }

    $SdkBinCandidates = @(
        Get-ChildItem "${env:ProgramFiles(x86)}\Windows Kits\10\bin" -Directory -ErrorAction SilentlyContinue |
        Sort-Object Name -Descending |
        ForEach-Object { Join-Path $_.FullName "x64" } |
        Where-Object { Test-Path (Join-Path $_ "makeappx.exe") }
    )
    if ($SdkBinCandidates.Count -eq 0) {
        throw "Windows 10/11 SDK x64 tools (makeappx.exe) not found under ${env:ProgramFiles(x86)}\Windows Kits\10\bin."
    }
    $SdkBin = $SdkBinCandidates[0]
    $MakeAppx = Join-Path $SdkBin "makeappx.exe"
    $MakePri = Join-Path $SdkBin "makepri.exe"
    $SignTool = Join-Path $SdkBin "signtool.exe"
    Write-Host "==> Using Windows SDK tools: $SdkBin"

    $VenvPython = Join-Path $PSScriptRoot "$VenvDir\Scripts\python.exe"
    if (-not (Test-Path $VenvPython)) { $VenvPython = "python" }

    $AssetsOut = Join-Path $PSScriptRoot "store_msix\Assets"
    Write-Host "==> Generating Microsoft Store PNG visual assets..."
    & $VenvPython "store_msix\generate_store_assets.py" --out $AssetsOut
    if ($LASTEXITCODE -ne 0) { throw "Asset generation failed" }

    $StageDir = Join-Path $PSScriptRoot "build\msix_stage"
    $VerifyDir = Join-Path $PSScriptRoot "build\msix_verify"
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $StageDir, $VerifyDir
    New-Item -ItemType Directory -Path $StageDir | Out-Null

    Write-Host "==> Staging WatchTogether files into $StageDir..."
    Copy-Item -Path (Join-Path $DistAppDir "*") -Destination $StageDir -Recurse -Force
    $StageAssets = Join-Path $StageDir "Assets"
    New-Item -ItemType Directory -Path $StageAssets -Force | Out-Null
    Copy-Item -Path (Join-Path $AssetsOut "*.png") -Destination $StageAssets -Force

    $TemplatePath = Join-Path $PSScriptRoot "store_msix\AppxManifest.template.xml"
    $ManifestXml = (Get-Content $TemplatePath -Raw -Encoding UTF8) `
        -replace '__APP_DISPLAY_NAME__', [System.Security.SecurityElement]::Escape($AppDisplayName) `
        -replace '__PACKAGE_NAME__', [System.Security.SecurityElement]::Escape($PackageName) `
        -replace '__PUBLISHER__', [System.Security.SecurityElement]::Escape($Publisher) `
        -replace '__PUBLISHER_DISPLAY__', [System.Security.SecurityElement]::Escape($PublisherDisplayName) `
        -replace '__VERSION__', $Version

    $ManifestOut = Join-Path $StageDir "AppxManifest.xml"
    $Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($ManifestOut, $ManifestXml, $Utf8NoBom)

    if (Test-Path $MakePri) {
        $PriCfg = Join-Path $PSScriptRoot "build\priconfig.xml"
        $PriOut = Join-Path $StageDir "resources.pri"
        if (Test-Path $PriCfg) { Remove-Item -Force $PriCfg }
        Get-ChildItem $StageDir -Filter "resources*.pri" -ErrorAction SilentlyContinue | Remove-Item -Force
        & $MakePri createconfig /cf $PriCfg /dq en-US /pv 10.0.0 /o | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "makepri createconfig failed" }
        # Scope PRI indexing to Assets\ only (avoid Python *.cp313-win_amd64.pyd warnings) and emit one unified resources.pri
        $priXml = Get-Content $PriCfg -Raw -Encoding UTF8
        $priXml = $priXml -replace 'startIndexAt="\\"', 'startIndexAt="\Assets"'
        $priXml = [regex]::Replace($priXml, '<packaging>[\s\S]*?</packaging>\s*', '')
        [System.IO.File]::WriteAllText($PriCfg, $priXml, $Utf8NoBom)
        & $MakePri new /pr $StageDir /cf $PriCfg /mn $ManifestOut /of $PriOut /o
        if ($LASTEXITCODE -ne 0) { throw "makepri new failed" }
    }

    $MsixPath = Join-Path $PSScriptRoot "dist\VYROX_x64.msix"
    if (Test-Path $MsixPath) { Remove-Item -Force $MsixPath }

    Write-Host "==> Packing MSIX: $MsixPath..."
    & $MakeAppx pack /d $StageDir /p $MsixPath /o
    if ($LASTEXITCODE -ne 0) { throw "makeappx pack failed" }

    if ($CertPfx) {
        if (-not (Test-Path $SignTool)) { throw "signtool.exe not found at $SignTool" }
        Write-Host "==> Signing MSIX with $CertPfx..."
        $SignArgs = @("sign", "/fd", "SHA256", "/f", $CertPfx)
        if ($CertPassword) { $SignArgs += @("/p", $CertPassword) }
        if ($TimestampUrl) { $SignArgs += @("/tr", $TimestampUrl, "/td", "SHA256") }
        $SignArgs += $MsixPath
        & $SignTool @SignArgs
        if ($LASTEXITCODE -ne 0) { throw "signtool failed" }
    } else {
        Write-Host "==> Note: MSIX left unsigned (ready for Microsoft Partner Center ingestion, which applies Store signing)."
    }

    Write-Host "==> Verifying MSIX package integrity via makeappx unpack..."
    & $MakeAppx unpack /p $MsixPath /d $VerifyDir /o | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "makeappx unpack verification failed" }
    if (-not (Test-Path (Join-Path $VerifyDir "AppxManifest.xml")) -or -not (Test-Path (Join-Path $VerifyDir "VYROX.exe"))) {
        throw "MSIX unpack verification missing expected files"
    }
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $VerifyDir

    $Item = Get-Item $MsixPath
    Write-Host "==> MSIX Ready: $($Item.FullName) ($($Item.Length) bytes)"
} finally {
    Pop-Location
}
