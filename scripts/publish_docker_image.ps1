#requires -Version 7.0
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$CiReceipt,
    [string]$ImageRepository = 'vargajoe/ogygia-mail-vault',
    [string]$Tag,
    [string]$OutputDirectory,
    [switch]$CollectSources,
    [switch]$IncludeReleaseTag,
    [string]$Python = 'python',
    [switch]$Push
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$RepoRoot = [IO.Path]::GetFullPath((Split-Path -Parent $PSScriptRoot))
$Step = 'preflight'
$Sequence = 0

function Get-DockerSourceTag {
    param([string]$SourceRef, [bool]$IsTag, [string]$RequestedTag)
    if ($IsTag) { $ResolvedTag = $SourceRef -creplace '^v', '' }
    elseif ($SourceRef -ceq 'main') { $ResolvedTag = 'latest' }
    elseif ($SourceRef -ceq 'develop') { $ResolvedTag = 'preview' }
    else {
        $ResolvedTag = ($SourceRef.ToLowerInvariant() -replace '[^a-z0-9_.-]', '-').Trim('-')
        if ($ResolvedTag.Length -gt 128) { $ResolvedTag = $ResolvedTag.Substring(0, 128) }
    }
    if ($ResolvedTag -notmatch '^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$') { throw 'The source ref does not produce a valid Docker tag.' }
    if ($RequestedTag -and $RequestedTag -cne $ResolvedTag) { throw "This source must publish the canonical tag '$ResolvedTag'." }
    if (($ResolvedTag -ceq 'latest' -and $SourceRef -cne 'main') -or ($ResolvedTag -ceq 'preview' -and $SourceRef -cne 'develop') -or
        ($IsTag -and $ResolvedTag -cin @('latest', 'preview'))) { throw 'latest is reserved for main; preview is reserved for develop.' }
    return $ResolvedTag
}

function Invoke-External {
    param([string]$Command, [string[]]$Arguments, [switch]$Quiet, [switch]$AllowFailure)
    $script:Sequence++
    $Log = Join-Path $RunRoot ('{0:d2}-{1}.log' -f $script:Sequence, $Command)
    $Lines = [Collections.Generic.List[string]]::new()
    & $Command @Arguments 2>&1 | ForEach-Object {
        $Line = "$_"
        $Lines.Add($Line)
        if (-not $Quiet) { Write-Host $Line }
    }
    $Code = $LASTEXITCODE
    $Output = $Lines -join "`n"
    [IO.File]::WriteAllText($Log, $Output)
    if ($Code -ne 0 -and -not $AllowFailure) {
        throw "$Command failed (exit $Code) during $script:Step. See $Log"
    }
    return @{ Code = $Code; Output = $Output }
}

function Assert-CleanSource {
    $Head = (Invoke-External git @('rev-parse', 'HEAD') -Quiet).Output.Trim()
    $Status = (Invoke-External git @('status', '--porcelain', '--untracked-files=all') -Quiet).Output
    if ($Head -ne $SourceSha -or $Status) { throw 'Source must remain at the verified commit with a clean index and working tree.' }
}

function Get-RemoteManifest {
    param([string]$Reference, [switch]$AllowMissing)
    $Result = Invoke-External docker @('buildx', 'imagetools', 'inspect', $Reference, '--format', '{{json .Manifest}}') -Quiet -AllowFailure
    if ($Result.Code -ne 0) {
        # Authentication, connectivity and rate-limit failures must never look like an absent tag.
        $MissingRef = '(?m)^(?:ERROR: )?(?:docker\.io/)?' + [regex]::Escape($Reference) + ': not found\s*$'
        if ($AllowMissing -and ($Result.Output -match '(?i)(manifest unknown|no such manifest|manifest.+not found)' -or
            $Result.Output -match $MissingRef) -and
            $Result.Output -notmatch '(?i)(unauthorized|denied|forbidden|429|toomanyrequests)') { return $null }
        throw "Could not inspect Docker Hub reference $Reference. See the retained Docker log."
    }
    $Manifest = $Result.Output | ConvertFrom-Json
    if ($Manifest.digest -notmatch '^sha256:[0-9a-f]{64}$') { throw "Registry returned an invalid manifest digest for $Reference." }
    return $Manifest
}

function Get-MatchingReleaseTag {
    # Packaging and site updates may follow the application tag on main.
    $ProjectVersion = (Invoke-External $Python @('-c', 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])') -Quiet).Output.Trim()
    $Version = $ProjectVersion -creplace 'a(\d+)$', '-alpha.$1' -creplace 'b(\d+)$', '-beta.$1' -creplace 'rc(\d+)$', '-rc.$1'
    if ($Version -cnotmatch '^\d+\.\d+\.\d+(-(alpha|beta|rc)\.\d+)?$') { return }
    $Ref = "refs/tags/v$Version"
    $Ancestor = Invoke-External git @('merge-base', '--is-ancestor', $Ref, $SourceSha) -Quiet -AllowFailure
    if ($Ancestor.Code -ne 0) { return }
    $Diff = Invoke-External git @('diff', '--quiet', $Ref, $SourceSha, '--', '.',
        ':(exclude)website/', ':(exclude)docs/', ':(exclude)tests/', ':(exclude).github/',
        ':(exclude)scripts/prepare_alpha_release.py', ':(exclude)scripts/publish_docker_image.ps1',
        ':(exclude)scripts/prepare_website_analytics_fixture.mjs', ':(exclude)scripts/test_website_analytics_browser.py'
    ) -Quiet -AllowFailure
    if ($Diff.Code -ne 0) { return }
    return $Version
}

function Assert-Platforms {
    param($Manifest)
    $Platforms = @($Manifest.manifests | Where-Object { $_.platform.os -eq 'linux' } | ForEach-Object { $_.platform.architecture })
    if ('amd64' -notin $Platforms -or 'arm64' -notin $Platforms) { throw 'Published manifest must contain both linux/amd64 and linux/arm64.' }
}

Push-Location $RepoRoot
try {
    foreach ($Command in @('git', 'docker', 'tar')) { Get-Command $Command -CommandType Application -ErrorAction Stop | Out-Null }
    $Stamp = [DateTime]::UtcNow.ToString('yyyyMMdd-HHmmss') + '-' + [Guid]::NewGuid().ToString('N').Substring(0, 8)
    if (-not $OutputDirectory) { $OutputDirectory = ".build/docker-publish-$Stamp" }
    $RunRoot = [IO.Path]::GetFullPath((Join-Path $RepoRoot $OutputDirectory))
    $BuildPrefix = [IO.Path]::GetFullPath((Join-Path $RepoRoot '.build')).TrimEnd([char[]]'\/') + [IO.Path]::DirectorySeparatorChar
    if (-not $RunRoot.StartsWith($BuildPrefix, [StringComparison]::OrdinalIgnoreCase)) { throw 'OutputDirectory must be a new directory inside this workspace .build.' }
    $Ancestor = $RunRoot
    while ($Ancestor -and $Ancestor -ne $RepoRoot) {
        if ((Test-Path -LiteralPath $Ancestor) -and ((Get-Item -LiteralPath $Ancestor -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw 'OutputDirectory cannot traverse a reparse point.'
        }
        $Ancestor = Split-Path -Parent $Ancestor
    }
    if (Test-Path -LiteralPath $RunRoot) { throw 'OutputDirectory exists; use a new directory to preserve prior evidence.' }
    New-Item -ItemType Directory -Path $RunRoot | Out-Null
    $Receipt = [ordered]@{ status = 'failed'; started_utc = [DateTime]::UtcNow.ToString('o'); push_requested = [bool]$Push; smoke = @() }
    try {
        $SourceSha = (Invoke-External git @('rev-parse', 'HEAD') -Quiet).Output.Trim()
        if ($SourceSha -notmatch '^[0-9a-f]{40}$') { throw 'Could not resolve a full source SHA.' }
        Assert-CleanSource
        $CiPath = (Resolve-Path -LiteralPath $CiReceipt).Path
        $Ci = Get-Content -LiteralPath $CiPath -Raw | ConvertFrom-Json
        if ($Ci.status -ne 'passed' -or $Ci.head_sha -ne $SourceSha -or $Ci.tracked_dirty -isnot [bool] -or $Ci.tracked_dirty -or
            'untracked_files' -notin $Ci.PSObject.Properties.Name -or @($Ci.untracked_files).Count -ne 0) {
            throw 'Publication requires a passed local CI receipt for this exact commit, with no tracked or untracked source changes.'
        }
        if ($ImageRepository -notmatch '^[a-z0-9][a-z0-9_.-]*/[a-z0-9][a-z0-9_.-]*$') { throw 'Use a Docker Hub namespace/repository, without a tag or registry host.' }
        $BranchResult = Invoke-External git @('symbolic-ref', '--quiet', '--short', 'HEAD') -Quiet -AllowFailure
        $Branch = $BranchResult.Output.Trim()
        $SourceRef = $Branch
        $IsTag = $false
        if (-not $Branch) {
            if ($env:GITHUB_SHA -eq $SourceSha -and $env:GITHUB_REF_TYPE -in @('branch', 'tag') -and $env:GITHUB_REF_NAME) {
                $SourceRef = $env:GITHUB_REF_NAME
                $IsTag = $env:GITHUB_REF_TYPE -eq 'tag'
                $Candidates = if ($IsTag) { @("refs/tags/$SourceRef") } else { @("refs/heads/$SourceRef", "refs/remotes/origin/$SourceRef") }
                $MatchingRef = $false
                foreach ($Candidate in $Candidates) {
                    $Resolved = Invoke-External git @('rev-parse', '--verify', "${Candidate}^{commit}") -Quiet -AllowFailure
                    if ($Resolved.Code -eq 0 -and $Resolved.Output.Trim() -eq $SourceSha) { $MatchingRef = $true }
                }
                if (-not $MatchingRef) { throw 'GitHub source ref does not resolve to the verified commit.' }
                if (-not $IsTag) { $Branch = $SourceRef }
            }
            else {
                $ExactTags = @((Invoke-External git @('tag', '--points-at', $SourceSha) -Quiet).Output -split "`n" | Where-Object { $_ })
                if ($ExactTags.Count -ne 1) { throw 'Detached local source must have exactly one Git tag pointing at the verified commit.' }
                $SourceRef = $ExactTags[0]
                $IsTag = $true
            }
        }
        $Tag = Get-DockerSourceTag -SourceRef $SourceRef -IsTag $IsTag -RequestedTag $Tag
        # A local-only candidate keeps the deployed channel untouched until both runtime checks pass.
        $CandidateRef = "ogygia-publish-check:$Stamp"
        $AliasRef = "${ImageRepository}:$Tag"
        $Receipt.head_sha = $SourceSha
        $Receipt.source_ref = $SourceRef
        $Receipt.ci_receipt = $CiPath
        $Receipt.ci_receipt_sha256 = (Get-FileHash -LiteralPath $CiPath -Algorithm SHA256).Hash.ToLowerInvariant()
        $Receipt.candidate_ref = $CandidateRef
        $Receipt.image_ref = $AliasRef
        $Receipt.alias_ref = $AliasRef

        $Step = 'committed-source-context'
        $Context = Join-Path $RunRoot 'source'
        New-Item -ItemType Directory -Path $Context | Out-Null
        $Archive = Join-Path $RunRoot 'source.tar'
        Invoke-External git @('archive', '--format=tar', "--output=$Archive", $SourceSha) -Quiet | Out-Null
        Invoke-External tar @('-xf', $Archive, '-C', $Context) -Quiet | Out-Null
        $Receipt.source_archive_sha256 = (Get-FileHash -LiteralPath $Archive -Algorithm SHA256).Hash.ToLowerInvariant()
        $Step = 'local-multiarch-build'
        # No registry publication occurs during build or smoke. Docker Desktop's containerd store is required for --load.
        Invoke-External docker @('buildx', 'build', '--platform', 'linux/amd64,linux/arm64', '--load',
            '--label', "org.opencontainers.image.revision=$SourceSha", '--label', 'org.opencontainers.image.source=https://github.com/VargaJoe/ogygia-mail-vault',
            '--tag', $CandidateRef, '--metadata-file', (Join-Path $RunRoot 'build-metadata.json'), $Context) | Out-Null
        $Metadata = Get-Content -LiteralPath (Join-Path $RunRoot 'build-metadata.json') -Raw | ConvertFrom-Json
        $ExpectedDigest = $Metadata.'containerimage.digest'
        if ($ExpectedDigest -notmatch '^sha256:[0-9a-f]{64}$') { throw 'Build metadata did not identify the local multiarchitecture image.' }
        $Receipt.local_digest = $ExpectedDigest

        $SmokeScript = @'
import json, os, platform, subprocess, sys, time, urllib.request
from pathlib import Path
subprocess.run([sys.executable, 'scripts/check_sqlcipher_runtime.pyc'], check=True)
expected = os.environ['EXPECTED_ARCH']
assert platform.machine().lower() in ({'amd64': {'x86_64', 'amd64'}, 'arm64': {'aarch64', 'arm64'}}[expected]), platform.machine()
assert Path('/app/ogygia/static/index.html').is_file()
subprocess.run([sys.executable, 'scripts/distribution_terms.pyc', '--image'], check=True)
assert not list(Path('/app').rglob('*.cbox')) and not Path('/app/.env').exists(), 'Private data in image'
env = dict(os.environ, OGYGIA_HOST='127.0.0.1', OGYGIA_VAULT_PATH='/data/smoke.cbox', OGYGIA_VAULT_DIR='/data', OGYGIA_NO_BROWSER='1')
server = subprocess.Popen([sys.executable, '-m', 'ogygia.main'], env=env)
try:
    deadline = time.monotonic() + 120
    while True:
        try:
            with urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3) as response:
                assert response.status == 200
            break
        except (OSError, TimeoutError):
            if server.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError('Server failed to become ready')
            time.sleep(1)
    for url, local in [('/', 'index.html'), ('/static/app.css', 'app.css'), ('/static/brand/ogygia-lockup.svg', 'brand/ogygia-lockup.svg')]:
        with urllib.request.urlopen('http://127.0.0.1:8000' + url, timeout=10) as response:
            actual = response.read()
        assert actual == Path('/app/ogygia/static', local).read_bytes(), 'HTTP asset differs: ' + url
    print(json.dumps({'platform': 'linux/' + expected, 'sqlcipher': 'passed', 'http_health_and_ui': 'passed'}))
finally:
    server.terminate()
    try:
        server.wait(timeout=15)
    except subprocess.TimeoutExpired:
        server.kill()
        server.wait(timeout=5)
'@
        foreach ($Architecture in @('amd64', 'arm64')) {
            $Step = "runtime-smoke-$Architecture"
            $Name = "ogygia-publish-$Stamp-$Architecture"
            try {
                Invoke-External docker @('run', '--rm', '--name', $Name, '--platform', "linux/$Architecture", '--network', 'none',
                    '--tmpfs', '/data:rw,nosuid,nodev,mode=1777,size=64m', '--env', "EXPECTED_ARCH=$Architecture", '--entrypoint', 'python', $CandidateRef,
                    '-c', $SmokeScript.Replace("`r`n", "`n")) | Out-Null
                $Receipt.smoke += @{ platform = "linux/$Architecture"; sqlcipher = 'passed'; http_health_and_ui = 'passed' }
            }
            finally {
                # Remove only this invocation's container, including an interrupted smoke run.
                Invoke-External docker @('rm', '-f', $Name) -Quiet -AllowFailure | Out-Null
            }
        }
        Assert-CleanSource
        if ($CollectSources -or $IsTag -or $Push) {
            $Step = 'corresponding-sources'
            $SourcesDirectory = Join-Path $RunRoot 'corresponding-sources'
            Invoke-External $Python @('scripts/collect_image_sources.py', '--image', $CandidateRef,
                '--commit', $SourceSha, '--output', $SourcesDirectory) | Out-Null
            $SourcesReceipt = Join-Path $SourcesDirectory 'sources-result.json'
            $Sources = Get-Content -LiteralPath $SourcesReceipt -Raw | ConvertFrom-Json
            if ($Sources.status -ne 'passed' -or $Sources.image_digest -ne $ExpectedDigest -or $Sources.head_sha -ne $SourceSha) {
                throw 'Corresponding sources do not match the verified image and source commit.'
            }
            $Receipt.sources_receipt = $SourcesReceipt
            $Receipt.sources_receipt_sha256 = (Get-FileHash -LiteralPath $SourcesReceipt -Algorithm SHA256).Hash.ToLowerInvariant()
        }
        Assert-CleanSource
        if ($Push) {
            $Step = 'registry-preflight-and-rollback'
            $Previous = Get-RemoteManifest $AliasRef -AllowMissing
            if ($Previous) {
                $RollbackTag = 'rollback-' + $Tag.Substring(0, [Math]::Min(90, $Tag.Length)) + '-' + $Stamp
                $RollbackRef = "${ImageRepository}:$RollbackTag"
                Invoke-External docker @('buildx', 'imagetools', 'create', '--tag', $RollbackRef, "${ImageRepository}@$($Previous.digest)") | Out-Null
                $Rollback = Get-RemoteManifest $RollbackRef
                if ($Rollback.digest -ne $Previous.digest) { throw 'Rollback tag does not match the previous remote image.' }
                $Receipt.previous_digest = $Previous.digest
                $Receipt.rollback_ref = $RollbackRef
            }
            $Step = 'preserve-local-channel'
            $LocalPrevious = Invoke-External docker @('image', 'inspect', $AliasRef, '--format', '{{.Id}}') -Quiet -AllowFailure
            if ($LocalPrevious.Code -eq 0) {
                $LocalRollback = 'ogygia-publish-rollback:' + $Tag.Substring(0, [Math]::Min(90, $Tag.Length)) + '-' + $Stamp
                Invoke-External docker @('tag', $AliasRef, $LocalRollback) | Out-Null
                $Receipt.local_rollback_ref = $LocalRollback
            }
            elseif ($LocalPrevious.Output -notmatch '(?i)No such image:') { throw 'Could not inspect the previous local channel image.' }
            $Step = 'publish-source-channel'
            Invoke-External docker @('tag', $CandidateRef, $AliasRef) | Out-Null
            Invoke-External docker @('push', $AliasRef) | Out-Null
            $Published = Get-RemoteManifest $AliasRef
            Assert-Platforms $Published
            if ($Published.digest -ne $ExpectedDigest) { throw 'Published channel digest differs from the tested local image.' }
            $Receipt.remote_digest = $Published.digest
            Write-Host "Published and verified: $AliasRef ($($Published.digest))"
            if ($IncludeReleaseTag -and $Tag -ceq 'latest') {
                $Version = Get-MatchingReleaseTag
                if ($Version) {
                    $Step = 'publish-release-tag'
                    $ReleaseRef = "${ImageRepository}:$Version"
                    $Existing = Get-RemoteManifest $ReleaseRef -AllowMissing
                    if ($Existing) {
                        Write-Host "Keeping existing release: $ReleaseRef"
                    } else {
                        Invoke-External docker @('buildx', 'imagetools', 'create', '--tag', $ReleaseRef, "${ImageRepository}@$ExpectedDigest") | Out-Null
                        $Release = Get-RemoteManifest $ReleaseRef
                        if ($Release.digest -ne $ExpectedDigest) { throw 'Release tag differs from the tested image.' }
                        $Receipt.release_ref = $ReleaseRef
                        Write-Host "Published and verified: $ReleaseRef ($ExpectedDigest)"
                    }
                }
            }
        }
        else { Write-Host "Built and verified locally: $CandidateRef. With -Push, this source publishes $AliasRef after the same gates." }
        $Receipt.status = 'passed'
    }
    catch { $Receipt.failure_step = $Step; $Receipt.error = $_.Exception.Message; throw }
    finally {
        $Receipt.finished_utc = [DateTime]::UtcNow.ToString('o')
        $Receipt | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $RunRoot 'publish-result.json') -Encoding utf8
        Write-Host "Docker publication receipt: $(Join-Path $RunRoot 'publish-result.json')"
    }
}
finally { Pop-Location }
