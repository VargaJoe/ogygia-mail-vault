[CmdletBinding()]
param(
    [string]$Python = "python",
    [string]$OutputRoot,
    [switch]$SkipDependencyInstall
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$BuildRoot = Join-Path $RepoRoot ".build\windows-portable"
$VenvRoot = Join-Path $BuildRoot "venv"
$VenvPython = Join-Path $VenvRoot "Scripts\python.exe"
$TestResultDir = Join-Path $BuildRoot "test-results"
$TestLog = Join-Path $TestResultDir "unittest.txt"
$PyInstallerWorkDir = Join-Path $BuildRoot "pyinstaller"
$DistDir = Join-Path $RepoRoot "dist\Ogygia"
$ArtifactDir = Join-Path $RepoRoot "artifacts"
$ArtifactPath = Join-Path $ArtifactDir "Ogygia-portable-win-x64.zip"

function Assert-WorkspaceBuildPath([string]$Path) {
    $Resolved = [IO.Path]::GetFullPath($Path)
    $Prefix = [IO.Path]::GetFullPath((Join-Path $RepoRoot '.build')).TrimEnd('\') + '\'
    if (-not $Resolved.StartsWith($Prefix, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Isolated build paths must stay below the workspace .build directory."
    }
    $Ancestor = $Resolved
    while ($Ancestor -and $Ancestor -ne $RepoRoot) {
        if ((Test-Path -LiteralPath $Ancestor) -and
            ((Get-Item -LiteralPath $Ancestor -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "Build paths cannot traverse a reparse point."
        }
        $Ancestor = Split-Path -Parent $Ancestor
    }
}

# Optional isolated output keeps existing packages and build evidence intact.
if ($OutputRoot) {
    $RunRoot = [IO.Path]::GetFullPath((Join-Path $RepoRoot $OutputRoot))
    $WorkspacePrefix = [IO.Path]::GetFullPath($RepoRoot).TrimEnd('\') + '\'
    if (-not $RunRoot.StartsWith($WorkspacePrefix, [StringComparison]::OrdinalIgnoreCase)) {
        throw "OutputRoot must stay inside the repository workspace."
    }
    Assert-WorkspaceBuildPath $RunRoot
    if (Test-Path -LiteralPath $RunRoot) { throw "OutputRoot must be new to preserve previous packages and evidence." }
    if (-not $SkipDependencyInstall) {
        $VenvRoot = Join-Path $RunRoot "venv"
        $VenvPython = Join-Path $VenvRoot "Scripts\python.exe"
    }
    $TestResultDir = Join-Path $RunRoot "test-results"
    $TestLog = Join-Path $TestResultDir "unittest.txt"
    $PyInstallerWorkDir = Join-Path $RunRoot "pyinstaller"
    $DistDir = Join-Path $RunRoot "dist\Ogygia"
    $ArtifactDir = Join-Path $RunRoot "artifacts"
    $ArtifactPath = Join-Path $ArtifactDir "Ogygia-portable-win-x64.zip"
}
Assert-WorkspaceBuildPath $PyInstallerWorkDir
Assert-WorkspaceBuildPath $VenvRoot

if ($env:OS -ne "Windows_NT") {
    throw "The Windows portable package must be built on Windows."
}

Push-Location $RepoRoot
try {
    $GitSafeDirectory = "safe.directory=$($RepoRoot.Replace('\', '/'))"
    $BuildSourceCommit = (& git -c $GitSafeDirectory rev-parse HEAD).Trim()
    if ($LASTEXITCODE -ne 0 -or $BuildSourceCommit -notmatch '^[0-9a-f]{40}$') { throw "Could not identify the build source commit." }
    $BuildSourceStatus = & git -c $GitSafeDirectory status --porcelain --untracked-files=all
    if ($LASTEXITCODE -ne 0 -or $BuildSourceStatus) { throw "Portable releases require a committed, clean source tree." }
    if (-not (Test-Path -LiteralPath $VenvPython)) {
        & $Python -m venv $VenvRoot
        if ($LASTEXITCODE -ne 0) { throw "Could not create the build virtual environment." }
    }

    if (-not $SkipDependencyInstall) {
        & $VenvPython -m pip --version *> $null
        if ($LASTEXITCODE -ne 0) {
            & $VenvPython -m ensurepip --upgrade
            if ($LASTEXITCODE -ne 0) { throw "Could not bootstrap pip." }
        }
        # pywebview depends on the source-only proxy_tools package. Install its
        # build prerequisites explicitly to avoid a slow isolated resolver loop.
        & $VenvPython -m pip install --only-binary=:all: setuptools wheel
        if ($LASTEXITCODE -ne 0) { throw "Could not install Python build tooling." }
        & $VenvPython -c "import proxy_tools" *> $null
        if ($LASTEXITCODE -ne 0) {
            & $VenvPython -m pip install --no-build-isolation proxy_tools==0.1.0
            if ($LASTEXITCODE -ne 0) { throw "Could not install proxy_tools." }
        }
        # Native dependencies must come from wheels; never silently compile or
        # package a plain-SQLite fallback for the portable release.
        & $VenvPython -m pip install --only-binary=:all: -r requirements-windows-portable.txt
        if ($LASTEXITCODE -ne 0) { throw "Could not install portable build dependencies." }
        & $VenvPython -m pip install -r requirements-test.txt
        if ($LASTEXITCODE -ne 0) { throw "Could not install regression test dependencies." }
    }

    # Reject dependency/native license drift before the long regression suite
    # and PyInstaller build. The final package is assembled again below.
    New-Item -ItemType Directory -Force -Path $TestResultDir | Out-Null
    $LicensePreflightDirectory = Join-Path $TestResultDir ('license-preflight-' + [guid]::NewGuid().ToString('N'))
    & $VenvPython scripts/assemble_release_notices.py --output $LicensePreflightDirectory
    if ($LASTEXITCODE -ne 0) { throw "Release dependency/license preflight failed." }

    & $VenvPython build.py
    if ($LASTEXITCODE -ne 0) { throw "Frontend build failed." }

    New-Item -ItemType Directory -Force -Path $TestResultDir | Out-Null
    # unittest writes its normal verbose progress to stderr. Windows PowerShell
    # turns redirected native stderr into non-terminating ErrorRecords, which
    # become terminating while ErrorActionPreference is Stop. Preserve the
    # output and decide success from Python's exit code instead.
    $PreviousErrorActionPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = "Continue"
        & $VenvPython -m unittest discover -s tests -v 2>&1 | Tee-Object -FilePath $TestLog
        $UnitTestExitCode = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $PreviousErrorActionPreference
    }
    if ($UnitTestExitCode -ne 0) { throw "Unit tests failed. See $TestLog" }

    & $VenvPython -c "from ogygia.storage import _HAS_SQLCIPHER, sqlcipher; assert _HAS_SQLCIPHER, 'SQLCipher is unavailable'; c=sqlcipher.connect(':memory:'); v=c.execute('PRAGMA cipher_version').fetchone(); c.close(); assert v and v[0], 'SQLCipher engine did not report a version'; print('SQLCipher', v[0])"
    if ($LASTEXITCODE -ne 0) { throw "SQLCipher validation failed." }

    & $VenvPython -m PyInstaller --noconfirm --clean --workpath $PyInstallerWorkDir --distpath (Split-Path -Parent $DistDir) ogygia.spec
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed." }

    $PortableDataDir = Join-Path $DistDir "data"
    New-Item -ItemType Directory -Force -Path $PortableDataDir | Out-Null
    Copy-Item -LiteralPath "packaging\windows\data\README.txt" -Destination $PortableDataDir
    Copy-Item -LiteralPath "packaging\windows\README.txt" -Destination $DistDir
    Copy-Item -LiteralPath "docs\alpha-testing.md" -Destination (Join-Path $DistDir "ALPHA-TESTING.md")
    & $VenvPython scripts/distribution_terms.py --stage $DistDir
    if ($LASTEXITCODE -ne 0) { throw "Portable terms staging failed." }
    & $VenvPython scripts/assemble_release_notices.py --output (Join-Path $DistDir "notices")
    if ($LASTEXITCODE -ne 0) { throw "Release notice assembly failed." }
    $env:OGYGIA_BUILD_COMMIT = $BuildSourceCommit
    $env:OGYGIA_BUILD_INFO = Join-Path $DistDir "build-info.json"
    try {
        & $VenvPython -c "import json,os,platform; from pathlib import Path; from ogygia import __version__; from ogygia.storage import sqlcipher; c=sqlcipher.connect(':memory:'); cipher=c.execute('PRAGMA cipher_version').fetchone()[0]; c.close(); Path(os.environ['OGYGIA_BUILD_INFO']).write_text(json.dumps({'version':__version__,'source_commit':os.environ['OGYGIA_BUILD_COMMIT'],'platform':'windows-x64','python':platform.python_version(),'sqlcipher':cipher,'authenticode_signed':False},indent=2)+'\n',encoding='utf-8')"
        if ($LASTEXITCODE -ne 0) { throw "Build provenance generation failed." }
    }
    finally {
        Remove-Item Env:OGYGIA_BUILD_COMMIT, Env:OGYGIA_BUILD_INFO -ErrorAction SilentlyContinue
    }

    $env:OGYGIA_DESKTOP_SMOKE_TEST = "1"
    $env:OGYGIA_LOG_DIR = $TestResultDir
    $ArgumentVault = Join-Path $TestResultDir "file association test.cbox"
    New-Item -ItemType File -Force -Path $ArgumentVault | Out-Null
    try {
        # A GUI executable invoked directly may return control before exiting.
        # Keep its handle and wait so archive creation follows a real smoke pass.
        $SmokeProcess = Start-Process -WindowStyle Hidden -FilePath (Join-Path $DistDir "Ogygia.exe") -ArgumentList @('"' + $ArgumentVault + '"') -PassThru
        $null = $SmokeProcess.Handle
        $SmokeProcess.WaitForExit()
        if ($SmokeProcess.ExitCode -ne 0) { throw "Packaged executable smoke test failed." }
    }
    finally {
        Remove-Item Env:OGYGIA_DESKTOP_SMOKE_TEST -ErrorAction SilentlyContinue
        Remove-Item Env:OGYGIA_LOG_DIR -ErrorAction SilentlyContinue
    }

    New-Item -ItemType Directory -Force -Path $ArtifactDir | Out-Null
    $TemporaryArtifactPath = Join-Path $ArtifactDir ".Ogygia-portable-win-x64-$PID.zip"
    try {
        $ArchiveCreated = $false
        foreach ($Attempt in 1..5) {
            try {
                Compress-Archive -Path (Join-Path $DistDir "*") -DestinationPath $TemporaryArtifactPath -Force -ErrorAction Stop
                Move-Item -LiteralPath $TemporaryArtifactPath -Destination $ArtifactPath -Force
                $ArchiveCreated = $true
                break
            }
            catch {
                Remove-Item -LiteralPath $TemporaryArtifactPath -Force -ErrorAction SilentlyContinue
                if ($Attempt -eq 5) { throw }
                Start-Sleep -Milliseconds (300 * $Attempt)
            }
        }
        if (-not $ArchiveCreated) { throw "Could not create the portable ZIP archive." }
    }
    finally {
        Remove-Item -LiteralPath $TemporaryArtifactPath -Force -ErrorAction SilentlyContinue
    }

    & $VenvPython scripts/distribution_terms.py --archive $ArtifactPath
    if ($LASTEXITCODE -ne 0) { throw "Portable archive notice verification failed." }
    $FinalSourceCommit = (& git -c $GitSafeDirectory rev-parse HEAD).Trim()
    if ($LASTEXITCODE -ne 0) { throw "Could not verify the final source commit." }
    $FinalSourceStatus = & git -c $GitSafeDirectory status --porcelain --untracked-files=all
    if ($LASTEXITCODE -ne 0 -or $FinalSourceStatus -or $FinalSourceCommit -ne $BuildSourceCommit) {
        throw "Source changed during packaging; do not release this artifact."
    }
    Write-Host "Portable package: $ArtifactPath"
    Write-Host "Test results: $TestLog"
}
finally {
    $CleanupPath = [IO.Path]::GetFullPath($PyInstallerWorkDir)
    $BuildPrefix = [IO.Path]::GetFullPath($RepoRoot).TrimEnd('\') + '\.build\'
    if ($CleanupPath.StartsWith($BuildPrefix, [StringComparison]::OrdinalIgnoreCase)) {
        Assert-WorkspaceBuildPath $CleanupPath
        Remove-Item -LiteralPath $CleanupPath -Recurse -Force -ErrorAction SilentlyContinue
    }
    Pop-Location
}
