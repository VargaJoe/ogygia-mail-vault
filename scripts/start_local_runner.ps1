#Requires -Version 7.0
<#
.SYNOPSIS
Prepares or starts a foreground GitHub Actions runner for one job.
.DESCRIPTION
Uses the configured GitHub CLI authentication. The runner is registered only to
the selected private repository, never installed as a service, and removed after
one job or normal shutdown. Each invocation retains its own isolated checkout,
credentials, and diagnostic logs below the ignored workspace .build directory.
.EXAMPLE
pwsh -File scripts/start_local_runner.ps1 -PrepareOnly
.EXAMPLE
pwsh -File scripts/start_local_runner.ps1
#>
[CmdletBinding()]
param(
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]+$')]
    [string]$Repository = 'VargaJoe/ogygia-mail-vault',
    [switch]$PrepareOnly
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$RepoRoot = [IO.Path]::GetFullPath((Split-Path -Parent $PSScriptRoot))
$BuildRoot = Join-Path $RepoRoot '.build'
$RunnerBase = Join-Path $BuildRoot 'local-runner'
$RunId = '{0}-{1}-{2}' -f (Get-Date -Format 'yyyyMMdd-HHmmss-fff'), $PID, ([guid]::NewGuid().ToString('N').Substring(0, 12))
$RunnerName = 'ogygia-local-' + $RunId
$RunRoot = Join-Path (Join-Path $RunnerBase 'runs') $RunId
$RunnerRoot = Join-Path $RunRoot 'runner'
$ReceiptPath = Join-Path $RunRoot 'runner-result.json'
$RegistrationAttempted = $false
$RunnerId = $null
$ExitCode = 0
$Receipt = [ordered]@{
    repository = $Repository
    runner_name = $RunnerName
    mode = $(if ($PrepareOnly) { 'prepare-only' } else { 'one-job' })
    status = 'failed'
    started_utc = [DateTime]::UtcNow.ToString('o')
    run_directory = $RunRoot
    runner_directory = $RunnerRoot
    work_directory = (Join-Path $RunnerRoot '_work')
    registration_cleanup = 'not-required'
}

function Assert-BuildPath {
    param([Parameter(Mandatory)][string]$Path)
    $FullPath = [IO.Path]::GetFullPath($Path)
    $Prefix = [IO.Path]::GetFullPath($BuildRoot).TrimEnd([char[]]'\/') + [IO.Path]::DirectorySeparatorChar
    if (-not $FullPath.StartsWith($Prefix, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Runner files must stay inside this workspace .build directory.'
    }
    # A checked string prefix alone does not protect against a junction or symlink.
    $Ancestor = $FullPath
    while ($Ancestor) {
        if (Test-Path -LiteralPath $Ancestor) {
            $Item = Get-Item -LiteralPath $Ancestor -Force
            if ($Item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw 'Runner paths cannot traverse a reparse point.'
            }
        }
        if ($Ancestor -eq $RepoRoot) { break }
        $Ancestor = Split-Path -Parent $Ancestor
    }
}

function Invoke-GhRaw {
    param([Parameter(Mandatory)][string[]]$Arguments)
    # Capture both streams: an API error or debug setting must not echo a token
    # response, signed download URL, or authentication diagnostics.
    $Output = @(& gh api --hostname github.com @Arguments 2>&1)
    $Code = $LASTEXITCODE
    if ($Code -ne 0) {
        if ($script:ExitCode -eq 0) { $script:ExitCode = $Code }
        throw "GitHub API request failed (exit $Code). Check gh authentication and repository administration access."
    }
    return ($Output -join "`n")
}

function Invoke-GhJson {
    param([Parameter(Mandatory)][string[]]$Arguments)
    $Json = Invoke-GhRaw -Arguments $Arguments
    try { return ($Json | ConvertFrom-Json -ErrorAction Stop) }
    catch { throw 'GitHub returned an invalid JSON response; response content was suppressed.' }
}

function Assert-PrivateRepository {
    $Info = Invoke-GhJson -Arguments @("repos/$Repository")
    if ($Info.private -ne $true -or -not [string]::Equals($Info.full_name, $Repository, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'This helper only registers a runner to the explicitly selected private repository.'
    }
}

function Get-OwnedRunner {
    # Match our generated name across all pages; never remove another runner.
    $Filter = '.runners[] | select(.name == "' + $RunnerName + '") | .id'
    $Ids = Invoke-GhRaw -Arguments @("repos/$Repository/actions/runners?per_page=100", '--paginate', '--jq', $Filter)
    if ([string]::IsNullOrWhiteSpace($Ids)) { return }
    foreach ($Line in ($Ids -split "`n")) {
        if ($Line.Trim()) {
            if ($Line.Trim() -notmatch '^\d+$') { throw 'Could not safely identify this invocation runner registration.' }
            [pscustomobject]@{ id = [long]$Line.Trim(); name = $RunnerName }
        }
    }
}

try {
    if (-not $IsWindows -or [Runtime.InteropServices.RuntimeInformation]::ProcessArchitecture -ne 'X64') {
        throw 'The local runner helper requires 64-bit PowerShell 7 on Windows.'
    }
    $null = Get-Command gh -CommandType Application -ErrorAction Stop
    $null = Get-Command git -CommandType Application -ErrorAction Stop
    Assert-BuildPath -Path $RunRoot
    # Refuse to retain runner credentials in a directory that Git would stage.
    & git -C $RepoRoot check-ignore --quiet -- '.build/local-runner/ignore-check'
    if ($LASTEXITCODE -ne 0) { throw 'The workspace .build/local-runner directory must be ignored by Git.' }
    if (Test-Path -LiteralPath $RunRoot) { throw 'The generated runner directory already exists; no existing run will be overwritten.' }
    $null = New-Item -ItemType Directory -Path $RunRoot
    Assert-PrivateRepository

    $Packages = @(Invoke-GhJson -Arguments @("repos/$Repository/actions/runners/downloads"))
    $WindowsPackages = @($Packages | Where-Object { $_.os -eq 'win' -and $_.architecture -eq 'x64' })
    if ($WindowsPackages.Count -ne 1) { throw 'GitHub did not offer exactly one Windows x64 runner package.' }
    $Package = $WindowsPackages[0]
    if ($Package.filename -notmatch '^actions-runner-win-x64-(\d+\.\d+\.\d+)\.zip$') {
        throw 'GitHub offered an unexpected runner archive filename.'
    }
    $Version = [regex]::Match($Package.filename, '^actions-runner-win-x64-(\d+\.\d+\.\d+)\.zip$').Groups[1].Value
    $Checksum = [string]$Package.sha256_checksum
    if ($Checksum -notmatch '^[a-fA-F0-9]{64}$') { throw 'GitHub did not provide a valid runner SHA-256 checksum.' }
    try { $DownloadUri = [uri]$Package.download_url }
    catch { throw 'GitHub offered an invalid runner download URL; URL content was suppressed.' }
    $ExpectedPath = '/actions/runner/releases/download/v' + $Version + '/' + $Package.filename
    if ($DownloadUri.Scheme -ne 'https' -or $DownloadUri.Host -ne 'github.com' -or
        $DownloadUri.Port -ne 443 -or $DownloadUri.UserInfo -or $DownloadUri.Query -or
        $DownloadUri.Fragment -or $DownloadUri.AbsolutePath -cne $ExpectedPath) {
        throw 'The runner package URL is not an official actions/runner release URL.'
    }
    $CacheRoot = Join-Path (Join-Path $RunnerBase 'cache') $Checksum.ToLowerInvariant()
    $ArchivePath = Join-Path $CacheRoot $Package.filename
    Assert-BuildPath -Path $ArchivePath
    $null = New-Item -ItemType Directory -Path $CacheRoot -Force
    if (-not (Test-Path -LiteralPath $ArchivePath)) {
        $PartialPath = $ArchivePath + '.partial-' + $RunId
        Write-Host "Downloading official GitHub Actions runner $Version."
        try { Invoke-WebRequest -Uri $DownloadUri -OutFile $PartialPath -ErrorAction Stop }
        catch { throw 'Official runner package download failed; diagnostic URL content was suppressed. The partial file is retained under .build.' }
        $ActualHash = (Get-FileHash -LiteralPath $PartialPath -Algorithm SHA256).Hash
        if ($ActualHash -ine $Checksum) { throw 'The downloaded runner SHA-256 does not match GitHub metadata. The file was retained without extraction.' }
        Move-Item -LiteralPath $PartialPath -Destination $ArchivePath
    }
    if ((Get-FileHash -LiteralPath $ArchivePath -Algorithm SHA256).Hash -ine $Checksum) {
        throw 'The cached runner SHA-256 does not match GitHub metadata. The existing cache was preserved without extraction.'
    }

    Assert-BuildPath -Path $RunnerRoot
    # Validate extraction destinations before creating any package files.
    $Zip = [IO.Compression.ZipFile]::OpenRead($ArchivePath)
    try {
        $RunnerPrefix = [IO.Path]::GetFullPath($RunnerRoot).TrimEnd([char[]]'\/') + [IO.Path]::DirectorySeparatorChar
        foreach ($Entry in $Zip.Entries) {
            $Destination = [IO.Path]::GetFullPath((Join-Path $RunnerRoot $Entry.FullName))
            if (-not $Destination.StartsWith($RunnerPrefix, [StringComparison]::OrdinalIgnoreCase)) {
                throw 'The runner archive contains a path outside its extraction directory.'
            }
        }
    }
    finally { $Zip.Dispose() }
    [IO.Compression.ZipFile]::ExtractToDirectory($ArchivePath, $RunnerRoot)
    foreach ($RequiredFile in @('config.cmd', 'run.cmd', 'bin/Runner.Listener.exe')) {
        if (-not (Test-Path -LiteralPath (Join-Path $RunnerRoot $RequiredFile) -PathType Leaf)) {
            throw 'The official runner archive is missing a required executable or command file.'
        }
    }
    $Receipt.runner_version = $Version
    $Receipt.archive_sha256 = $Checksum.ToLowerInvariant()
    $Receipt.archive_path = $ArchivePath
    if ($PrepareOnly) {
        $Receipt.status = 'prepared'
        Write-Host "Runner package verified and extracted: $RunnerRoot"
    }
    else {
        # Recheck immediately before registration in case visibility changed
        # during package preparation. No registration token is fetched earlier.
        Assert-PrivateRepository
        if (@(Get-OwnedRunner).Count -ne 0) { throw 'The generated runner name is already registered; refusing to replace it.' }
        $SavedInputs = @{}
        foreach ($InputVariable in @(Get-ChildItem Env: | Where-Object { $_.Name -like 'ACTIONS_RUNNER_INPUT_*' })) {
            $SavedInputs[$InputVariable.Name] = $InputVariable.Value
            [Environment]::SetEnvironmentVariable($InputVariable.Name, $null, 'Process')
        }
        try {
            $Registration = Invoke-GhJson -Arguments @('--method', 'POST', "repos/$Repository/actions/runners/registration-token")
            if ([string]::IsNullOrWhiteSpace($Registration.token)) { throw 'GitHub did not return a registration token.' }
            # Runner.Listener supports this secret environment input and masks
            # it. It never appears in the command line or this helper receipt.
            $env:ACTIONS_RUNNER_INPUT_TOKEN = [string]$Registration.token
            $RegistrationAttempted = $true
            Push-Location $RunnerRoot
            try {
                $ConfigOutput = @(& (Join-Path $RunnerRoot 'config.cmd') --unattended --ephemeral --url "https://github.com/$Repository" --name $RunnerName --labels 'ogygia-local' --work '_work' 2>&1)
                $ConfigCode = $LASTEXITCODE
                foreach ($Line in $ConfigOutput) { Write-Host ([string]$Line).Replace([string]$Registration.token, '***') }
                if ($ConfigCode -ne 0) {
                    $ExitCode = $ConfigCode
                    throw "Runner configuration failed (exit $ConfigCode)."
                }
            }
            finally { Pop-Location }
        }
        finally {
            [Environment]::SetEnvironmentVariable('ACTIONS_RUNNER_INPUT_TOKEN', $null, 'Process')
            $Registration = $ConfigOutput = $null
            foreach ($InputName in $SavedInputs.Keys) {
                [Environment]::SetEnvironmentVariable($InputName, $SavedInputs[$InputName], 'Process')
            }
            $SavedInputs.Clear()
        }
        $OwnedRunners = @(Get-OwnedRunner)
        if ($OwnedRunners.Count -ne 1 -or $OwnedRunners[0].id -notmatch '^\d+$') {
            throw 'Could not verify the newly registered runner identity.'
        }
        $RunnerId = [long]$OwnedRunners[0].id
        $Receipt.runner_id = $RunnerId
        Write-Host "Running $RunnerName for one job in the foreground. Stop with Ctrl+C."
        Write-Host "Isolated workflow checkout: $(Join-Path $RunnerRoot '_work')"
        Push-Location $RunnerRoot
        try {
            & (Join-Path $RunnerRoot 'run.cmd')
            $ExitCode = $LASTEXITCODE
            $Receipt.runner_exit_code = $ExitCode
        }
        finally { Pop-Location }
        if ($ExitCode -ne 0) { throw "Foreground runner exited with code $ExitCode." }
        $Receipt.status = 'runner-exited'
    }
}
catch {
    if ($ExitCode -eq 0) { $ExitCode = 1 }
    # Errors above are deliberately phrased without API response bodies/secrets.
    $Receipt.error = $_.Exception.Message
    Write-Error -Message $_.Exception.Message -ErrorAction Continue
}
finally {
    if ($Receipt.status -eq 'failed' -and $ExitCode -eq 0) {
        $ExitCode = 130
        $Receipt.status = 'interrupted'
    }
    if ($RegistrationAttempted) {
        try {
            $Remaining = @(Get-OwnedRunner)
            if ($Remaining.Count -eq 0) { $Receipt.registration_cleanup = 'already-removed' }
            elseif ($Remaining.Count -eq 1 -and $Remaining[0].id -match '^\d+$' -and
                ($null -eq $RunnerId -or [long]$Remaining[0].id -eq $RunnerId)) {
                $null = Invoke-GhRaw -Arguments @('--method', 'DELETE', "repos/$Repository/actions/runners/$($Remaining[0].id)")
                $Receipt.registration_cleanup = 'removed-own-runner'
                Write-Host 'Removed this invocation runner registration.'
            }
            else { throw 'The runner identity was ambiguous; no registration was removed.' }
        }
        catch {
            $Receipt.status = 'cleanup-failed'
            $Receipt.registration_cleanup = 'failed'
            $Receipt.cleanup_error = $_.Exception.Message
            if ($ExitCode -eq 0) { $ExitCode = 1 }
            Write-Warning "Could not remove $RunnerName. Check this exact runner in the repository Actions settings."
        }
    }
    if (Test-Path -LiteralPath $RunRoot -PathType Container) {
        Assert-BuildPath -Path $ReceiptPath
        $Receipt.finished_utc = [DateTime]::UtcNow.ToString('o')
        $Receipt.exit_code = $ExitCode
        $Receipt | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $ReceiptPath -Encoding UTF8
        Write-Host "Runner receipt: $ReceiptPath"
    }
}

if ($ExitCode -ne 0) { exit $ExitCode }
