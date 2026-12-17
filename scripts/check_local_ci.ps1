#requires -Version 7.0
[CmdletBinding()]
param(
    [string]$ImageTag,
    [string]$OutputDirectory
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$RepoRoot = [IO.Path]::GetFullPath((Split-Path -Parent $PSScriptRoot))
$BuildRoot = Join-Path $RepoRoot '.build'
$StepName = 'initialization'
$StepNumber = 0

function Get-GitOutput {
    param([string[]]$Arguments)
    $PreviousPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        $global:LASTEXITCODE = $null
        $Lines = @(& $Commands.git @Arguments 2>&1)
        $Code = $global:LASTEXITCODE
    }
    finally { $ErrorActionPreference = $PreviousPreference }
    if ($Code -ne 0) { throw "git $($Arguments -join ' ') failed (exit $Code): $($Lines -join ' ')" }
    return ($Lines -join "`n")
}

function Get-TrackedFingerprint {
    $WorkingDiff = Get-GitOutput -Arguments @('diff', '--binary', 'HEAD', '--')
    $IndexDiff = Get-GitOutput -Arguments @('diff', '--cached', '--binary', 'HEAD', '--')
    $Bytes = [Text.Encoding]::UTF8.GetBytes("$WorkingDiff`n--INDEX--`n$IndexDiff")
    $Hasher = [Security.Cryptography.SHA256]::Create()
    try { return ([BitConverter]::ToString($Hasher.ComputeHash($Bytes))).Replace('-', '').ToLowerInvariant() }
    finally { $Hasher.Dispose() }
}

function Invoke-CiCommand {
    param([string]$Name, [string]$Command, [string[]]$Arguments)
    $script:StepName = $Name
    $script:StepNumber += 1
    $LogPath = Join-Path $RunRoot ('{0:d2}-{1}.log' -f $script:StepNumber, $Name)
    Write-Host "=== $Name ==="
    $PreviousPreference = $ErrorActionPreference
    try {
        # Native stderr includes normal Docker and unittest progress on Windows PowerShell.
        $ErrorActionPreference = 'Continue'
        $global:LASTEXITCODE = $null
        & $Commands[$Command] @Arguments 2>&1 | Tee-Object -FilePath $LogPath -ErrorAction Stop | Tee-Object -Variable CiOutput -ErrorAction Stop
        $Code = $global:LASTEXITCODE
        $script:CiCommandOutput = $CiOutput
    }
    finally { $ErrorActionPreference = $PreviousPreference }
    if ($Code -ne 0) { throw "$Name failed (exit $Code). See $LogPath" }
}

Push-Location $RepoRoot
try {
    if (-not $OutputDirectory) {
        $OutputDirectory = Join-Path '.build' ('local-ci-{0}-{1}' -f (Get-Date -Format 'yyyyMMdd-HHmmss-fff'), $PID)
    }
    $OutputPath = $OutputDirectory
    if (-not [IO.Path]::IsPathRooted($OutputPath)) { $OutputPath = Join-Path $RepoRoot $OutputPath }
    $RunRoot = [IO.Path]::GetFullPath($OutputPath)
    $BuildPrefix = [IO.Path]::GetFullPath($BuildRoot).TrimEnd([char[]]'\/') + [IO.Path]::DirectorySeparatorChar
    if (-not $RunRoot.StartsWith($BuildPrefix, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'OutputDirectory must be a new directory inside this workspace .build directory.'
    }
    # Reject junction/symlink ancestors rather than following an output path outside the workspace.
    $Ancestor = $RunRoot
    while ($Ancestor -and $Ancestor -ne $RepoRoot) {
        if (Test-Path -LiteralPath $Ancestor) {
            $Item = Get-Item -LiteralPath $Ancestor -Force
            if ($Item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'OutputDirectory cannot traverse a reparse point.' }
        }
        $Ancestor = Split-Path -Parent $Ancestor
    }
    if (Test-Path -LiteralPath $RunRoot) { throw 'OutputDirectory already exists; choose a new directory to preserve prior evidence.' }
    New-Item -ItemType Directory -Path $RunRoot | Out-Null

    $Receipt = [ordered]@{
        head_sha = $null
        status = 'failed'
        tracked_dirty = $null
        image_tag = $ImageTag
        started_utc = [DateTime]::UtcNow.ToString('o')
        output_directory = $RunRoot
    }
    try {
        $StepName = 'tool-preflight'
        $Commands = @{}
        foreach ($RequiredCommand in @('git', 'node', 'npm', 'docker', 'pwsh')) {
            $Commands[$RequiredCommand] = (Get-Command $RequiredCommand -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
        }
        $StepName = 'source-state'
        $HeadSha = Get-GitOutput -Arguments @('rev-parse', 'HEAD')
        if ($HeadSha -notmatch '^[0-9a-f]{40}$') { throw 'Could not resolve a complete source commit SHA.' }
        $Receipt.head_sha = $HeadSha
        if (-not $ImageTag) { $ImageTag = 'ogygia-local-ci:' + $HeadSha.Substring(0, 12) }
        if ($ImageTag -notmatch '^[a-z0-9][a-z0-9._/-]*:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$') {
            throw 'ImageTag must be a local Docker image name with an explicit valid tag.'
        }
        $Receipt.image_tag = $ImageTag
        $InitialStatus = Get-GitOutput -Arguments @('status', '--porcelain', '--untracked-files=no')
        $InitialFingerprint = Get-TrackedFingerprint
        $Untracked = Get-GitOutput -Arguments @('ls-files', '--others', '--exclude-standard')
        $Receipt.tracked_dirty = [bool]$InitialStatus
        $Receipt.tracked_fingerprint_sha256 = $InitialFingerprint
        $Receipt.untracked_files = @($Untracked -split "`n" | Where-Object { $_ })
        Invoke-CiCommand -Name 'node-version' -Command 'node' -Arguments @('-p', 'process.versions.node')
        $NodeVersion = ($CiCommandOutput -join "`n").Trim()
        if (([version]$NodeVersion).Major -ne 22) { throw 'Local CI requires Node.js 22.' }

        Invoke-CiCommand -Name 'docker-engine' -Command 'docker' -Arguments @('info', '--format', '{{.OSType}}')
        if (($CiCommandOutput -join "`n").Trim() -ne 'linux') { throw 'Docker must be running Linux containers.' }
        Invoke-CiCommand -Name 'docker-publish-policy' -Command 'pwsh' -Arguments @('-NoProfile', '-File', 'tests/test_docker_publish_policy.ps1')
        Invoke-CiCommand -Name 'npm-ci' -Command 'npm' -Arguments @('ci')
        Invoke-CiCommand -Name 'frontend-assets' -Command 'npm' -Arguments @('run', 'build:assets')
        $NodeTests = @(Get-ChildItem -LiteralPath (Join-Path $RepoRoot 'tests') -Filter '*.mjs' -File | Sort-Object Name | ForEach-Object { $_.FullName })
        if ($NodeTests.Count -eq 0) { throw 'No Node regression tests were found.' }
        Invoke-CiCommand -Name 'node-regressions' -Command 'node' -Arguments (@('--test') + $NodeTests)
        $JavaScriptFiles = @(Get-ChildItem -LiteralPath (Join-Path $RepoRoot 'ogygia/static/src/js') -Filter '*.js' -File | Sort-Object Name)
        if ($JavaScriptFiles.Count -eq 0) { throw 'No frontend JavaScript source files were found.' }
        foreach ($JavaScriptFile in $JavaScriptFiles) {
            Invoke-CiCommand -Name ('syntax-' + $JavaScriptFile.BaseName) -Command 'node' -Arguments @('--check', $JavaScriptFile.FullName)
        }
        Invoke-CiCommand -Name 'compose-config' -Command 'docker' -Arguments @('compose', 'config', '--quiet')
        # The daemon's local layer cache is reused; no GitHub cache service is required.
        # Local pre-commit checks cover both deployment platforms. The separate
        # manual workspace regression runner has only a native Docker engine.
        $Architectures = if ($env:GITHUB_ACTIONS -ceq 'true') { 'amd64' } else { 'amd64', 'arm64' }
        $Platforms = ($Architectures | ForEach-Object { "linux/$_" }) -join ','
        Invoke-CiCommand -Name 'production-build' -Command 'docker' -Arguments @(
            'buildx', 'build', '--platform', $Platforms, '--load', '--tag', $ImageTag, '.')
        $Smoke = Get-Content -LiteralPath 'tests/docker_runtime_smoke.py' -Raw
        foreach ($Architecture in $Architectures) {
            Invoke-CiCommand -Name "runtime-smoke-$Architecture" -Command 'docker' -Arguments @(
                'run', '--rm', '--network', 'none', '--platform', "linux/$Architecture",
                '--tmpfs', '/data:rw,nosuid,nodev,mode=1777,size=64m', '--env', "EXPECTED_ARCH=$Architecture",
                '--entrypoint', 'python', $ImageTag, '-c', $Smoke.Replace("`r`n", "`n"))
        }
        Invoke-CiCommand -Name 'test-image' -Command 'docker' -Arguments @('build', '--target', 'regression', '--tag', "$ImageTag-tests", '.')
        $ContainerChecks = @'
set -eu
python -m pip install --no-cache-dir -r requirements-test.txt
python scripts/check_sqlcipher_runtime.py
python -m unittest discover -s tests -v
python -m compileall -q ogygia scripts tests
'@
        # No host vault mount or provider configuration: tests run only in this disposable container.
        Invoke-CiCommand -Name 'sqlcipher-python-regressions' -Command 'docker' -Arguments @('run', '--rm', '--user', 'root', '--entrypoint', '/bin/sh', "$ImageTag-tests", '-c', $ContainerChecks.Replace("`r`n", "`n"))
        Invoke-CiCommand -Name 'diff-check' -Command 'git' -Arguments @('diff', '--check')
        $StepName = 'source-state-after-gates'
        $FinalHead = Get-GitOutput -Arguments @('rev-parse', 'HEAD')
        $FinalStatus = Get-GitOutput -Arguments @('status', '--porcelain', '--untracked-files=no')
        $FinalFingerprint = Get-TrackedFingerprint
        $FinalUntracked = Get-GitOutput -Arguments @('ls-files', '--others', '--exclude-standard')
        $Receipt.tracked_dirty = [bool]($InitialStatus -or $FinalStatus)
        if ($FinalHead -ne $HeadSha -or $FinalFingerprint -ne $InitialFingerprint -or $FinalUntracked -ne $Untracked) {
            throw 'Source changed while CI was running. Review the changes and run CI again.'
        }
        $Receipt.status = 'passed'
        Write-Host "Local CI passed. Receipt: $(Join-Path $RunRoot 'ci-result.json')"
    }
    catch {
        $Receipt.failure_step = $StepName
        $Receipt.error = $_.Exception.Message
        throw
    }
    finally {
        # A failed/incomplete run must never assert a clean, verified source state.
        if ($Receipt.status -ne 'passed') { $Receipt.tracked_dirty = $true }
        $Receipt.finished_utc = [DateTime]::UtcNow.ToString('o')
        $Receipt | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath (Join-Path $RunRoot 'ci-result.json') -Encoding UTF8
    }
}
finally { Pop-Location }
