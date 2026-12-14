<#
.SYNOPSIS
  Build VYROX.exe (--onedir), VYROX-Portable.zip, and VYROX-Setup.exe.
#>
param(
    [switch]$Clean,
    [string]$PythonExe = "python",
    [string]$VenvDir = ".build-venv"
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

Push-Location $PSScriptRoot
try {
    if ($Clean) {
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue "build", "dist", $VenvDir
    }

    $VenvPython = Join-Path $VenvDir "Scripts\python.exe"
    $VenvPyInstaller = Join-Path $VenvDir "Scripts\pyinstaller.exe"

    # Rebuild venv automatically if moved/copied from another machine or broken
    if (Test-Path $VenvDir) {
        $VenvHealthy = $false
        if ((Test-Path $VenvPython) -and (Test-Path $VenvPyInstaller)) {
            try {
                & $VenvPython -c "import sys" *> $null
                $pyOk = ($LASTEXITCODE -eq 0)
                & $VenvPyInstaller --version *> $null
                $piOk = ($LASTEXITCODE -eq 0)
                $VenvHealthy = $pyOk -and $piOk
            } catch {
                $VenvHealthy = $false
            }
        }
        if (-not $VenvHealthy) {
            Write-Host "==> Existing $VenvDir is stale/moved; recreating virtual environment..."
            Remove-Item -Recurse -Force $VenvDir
        }
    }

    if (-not (Test-Path $VenvDir)) {
        Write-Host "==> Creating build virtual environment in $VenvDir..."
        & $PythonExe -m venv $VenvDir
        if ($LASTEXITCODE -ne 0) { throw "Failed creating virtual environment with '$PythonExe'" }
    }

    Write-Host "==> Installing requirements..."
    & $VenvPython -m pip install --upgrade pip
    if ($LASTEXITCODE -ne 0) { throw "pip upgrade failed" }
    & $VenvPython -m pip install -r requirements.txt
    if ($LASTEXITCODE -ne 0) { throw "pip install failed" }

    Write-Host "==> Syncing icons & Store assets from assets\icon.png..."
    & $VenvPython "store_msix\generate_store_assets.py" --sync-all
    if ($LASTEXITCODE -ne 0) { throw "Icon generation failed" }

    Write-Host "==> Running pytest..."
    & $VenvPython -m pytest -q
    if ($LASTEXITCODE -ne 0) { throw "pytest failed" }

    Write-Host "==> Running PyInstaller (WatchTogether.spec)..."
    & $VenvPyInstaller --noconfirm --clean WatchTogether.spec
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }

    $AppDir = Join-Path $PSScriptRoot "dist\VYROX"
    $ExePath = Join-Path $AppDir "VYROX.exe"
    if (-not (Test-Path $ExePath)) {
        throw "Build failed: $ExePath was not created."
    }

    $ZipPath = Join-Path $PSScriptRoot "dist\VYROX-Portable.zip"
    if (Test-Path $ZipPath) { Remove-Item -Force $ZipPath }
    Write-Host "==> Creating portable archive: $ZipPath..."
    Compress-Archive -Path $AppDir -DestinationPath $ZipPath -CompressionLevel Optimal

    $RegIscc = @(
        "HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\Inno Setup 6_is1",
        "HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Inno Setup 6_is1",
        "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Inno Setup 6_is1"
    ) | ForEach-Object {
        if (Test-Path $_) {
            $loc = (Get-ItemProperty $_ -ErrorAction SilentlyContinue).InstallLocation
            if ($loc) { Join-Path $loc "ISCC.exe" }
        }
    }

    $StaticIscc = @(
        "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
        "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
        "${env:ProgramFiles}\Inno Setup 6\ISCC.exe",
        (Get-Command iscc -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -ErrorAction SilentlyContinue)
    )
    $IsccCandidates = @(@($StaticIscc + @($RegIscc)) | Where-Object { $_ -is [string] -and $_ -and (Test-Path $_) })

    if ($IsccCandidates.Count -gt 0) {
        $Iscc = $IsccCandidates[0]
        Write-Host "==> Compiling Inno Setup installer using $Iscc..."
        & $Iscc "installer.iss"
        if ($LASTEXITCODE -ne 0) { throw "Inno Setup compilation failed" }
    } else {
        Write-Warning "ISCC.exe (Inno Setup 6) not found. Skipping VYROX-Setup.exe compilation."
    }

    Write-Host "==> Build complete:"
    Get-ChildItem "dist" | Select-Object Name, Length
} finally {
    Pop-Location
}
