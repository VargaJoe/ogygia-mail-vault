#requires -Version 7.0
$ErrorActionPreference = 'Stop'
$Publisher = Join-Path (Split-Path -Parent $PSScriptRoot) 'scripts/publish_docker_image.ps1'
$Tokens = $null; $Errors = $null
$Ast = [Management.Automation.Language.Parser]::ParseFile($Publisher, [ref]$Tokens, [ref]$Errors)
if ($Errors.Count) { throw "Publisher syntax errors: $Errors" }
$Root = Split-Path -Parent $PSScriptRoot
$Workflow = Get-Content -LiteralPath (Join-Path $Root '.github/workflows/docker-publish.yml') -Raw
if ($Workflow -notmatch 'publish_docker_image\.ps1 -GitHubBuild\b' -or
    $Workflow -match 'check_local_ci|setup-node|docker_runtime_smoke|[ -]CiReceipt|npm test|unittest|pytest') {
    throw 'Docker publication must use the build-only path.'
}
if ((Get-Content -LiteralPath (Join-Path $Root 'Dockerfile') -Raw) -match '(?im)^RUN .*?(check_sqlcipher_runtime|distribution_terms\.pyc|unittest|pytest)') {
    throw 'Run application checks locally, outside the Dockerfile.'
}
$LocalSmoke = $Ast.Find({ param($Node) $Node -is [Management.Automation.Language.IfStatementAst] -and
    $Node.Extent.Text.StartsWith('if (-not $GitHubBuild) {') }, $true)
if ($LocalSmoke.Extent.Text -notmatch 'docker_runtime_smoke\.py') { throw 'Expected local-only image checks.' }
foreach ($Name in @('Get-DockerSourceTag', 'Assert-Platforms', 'Get-MatchingReleaseTag', 'Get-RemoteManifest')) {
    $Definition = $Ast.Find({ param($Node) $Node -is [Management.Automation.Language.FunctionDefinitionAst] -and $Node.Name -eq $Name }, $true)
    if (-not $Definition) { throw "Missing publisher function: $Name" }
    Invoke-Expression $Definition.Extent.Text
}
$Cases = @(
    @('main', $false, 'latest'), @('develop', $false, 'preview'),
    @('feature/outbound-correspondence', $false, 'feature-outbound-correspondence'),
    @('Feature/Test+Mail', $false, 'feature-test-mail'), @('Develop', $false, 'develop'),
    @('---Feature/test---', $false, 'feature-test'),
    @('v9.8.7-alpha.6', $true, '9.8.7-alpha.6'), @('0.3.0', $true, '0.3.0'), @('vLATEST', $true, 'LATEST'),
    @(('feature/' + ('a' * 140)), $false, ('feature-' + ('a' * 120))),
    @(('v' + ('a' * 128)), $true, ('a' * 128))
)
foreach ($Case in $Cases) {
    $Actual = Get-DockerSourceTag -SourceRef $Case[0] -IsTag $Case[1]
    if ($Actual -cne $Case[2]) { throw "Source tag mapping mismatch: $($Case[0]) -> $Actual" }
    if ((Get-DockerSourceTag -SourceRef $Case[0] -IsTag $Case[1] -RequestedTag $Actual) -cne $Actual) { throw 'Matching explicit tag rejected.' }
}
foreach ($Case in @(
    @('feature/work', $false, 'preview'), @('feature/work', $false, 'latest'),
    @('develop', $false, 'sha-123456'), @('develop', $false, 'arbitrary'),
    @('main', $false, 'preview'), @('v1.0.0', $true, '2.0.0'),
    @('vpreview', $true, ''), @('vlatest', $true, ''),
    @('---', $false, ''), @('vbad/tag', $true, ''), @(('v' + ('a' * 129)), $true, '')
)) {
    $Rejected = $false
    try { $null = Get-DockerSourceTag -SourceRef $Case[0] -IsTag $Case[1] -RequestedTag $Case[2] } catch { $Rejected = $true }
    if (-not $Rejected) { throw "Unexpected source/override accepted: $Case" }
}
Write-Host 'PASS: canonical source tags, legacy normalization/128-character boundary, rejected overrides and protected channels'

function Invoke-External { return @{Code=1;Output=$script:RegistryError} }
$Ref = 'fixture/mail:latest'
$script:RegistryError = "ERROR: docker.io/${Ref}: not found"
if ($null -ne (Get-RemoteManifest $Ref -AllowMissing)) { throw 'Expected a new channel.' }
foreach ($Failure in @('unauthorized', 'denied', '429', 'ERROR: docker.io/another/mail:latest: not found')) {
    $script:RegistryError = $Failure
    $Rejected = $false
    try { Get-RemoteManifest $Ref -AllowMissing } catch { $Rejected = $true }
    if (-not $Rejected) { throw 'Unexpected registry error accepted.' }
}

# Exercise the actual push orchestration against a recording Docker/registry boundary.
# No daemon, registry credentials or source repository mutation is involved.
$PublishIf = $Ast.Find({ param($Node) $Node -is [Management.Automation.Language.IfStatementAst] -and $Node.Extent.Text.StartsWith('if ($Push) {') }, $true)
if (-not $PublishIf) { throw 'Missing push orchestration.' }
$Body = $PublishIf.Clauses[0].Item2.Extent.Text
$PublishBody = [ScriptBlock]::Create($Body.Substring(1, $Body.Length - 2))
function Invoke-External {
    param([string]$Command, [string[]]$Arguments, [switch]$Quiet, [switch]$AllowFailure)
    $script:Calls.Add(@{ command = $Command; arguments = $Arguments })
    if ($Command -eq 'python') { return @{Code=0;Output=$script:ProjectVersion} }
    if ($Command -eq 'git' -and $Arguments[0] -eq 'diff' -and $script:Scenario -eq 'changed') {
        return @{Code=1;Output=''}
    }
    if (($Arguments[0..1] -join ' ') -eq 'image inspect') {
        if ($script:Scenario -eq 'local-error') { return @{Code=1;Output='permission denied'} }
        if ($script:Scenario -eq 'no-previous') { return @{Code=1;Output='No such image: fixture'} }
        return @{Code=0;Output=('sha256:' + ('c' * 64))}
    }
    if ($Arguments[0] -eq 'push') {
        if ($script:Scenario -eq 'push-failed') { throw 'Fixture registry refused push.' }
        $script:Pushed = $true
    }
    return @{Code=0;Output='fixture success'}
}
function Get-RemoteManifest {
    param([string]$Reference, [switch]$AllowMissing)
    if ($script:Scenario -eq 'registry-error') { throw 'Fixture registry unavailable.' }
    if ($AllowMissing -and $script:Scenario -in @('no-previous', 'changed')) { return $null }
    $Digest = if ($script:Pushed) { $ExpectedDigest } else { 'sha256:' + ('a' * 64) }
    if ($script:Scenario -eq 'bad-rollback' -and $Reference -like '*:rollback-*') { $Digest = 'sha256:' + ('b' * 64) }
    if ($script:Scenario -eq 'bad-published' -and $script:Pushed) { $Digest = 'sha256:' + ('b' * 64) }
    $Platforms = @(@{platform=@{os='linux';architecture='amd64'}}, @{platform=@{os='linux';architecture='arm64'}})
    if ($script:Scenario -eq 'missing-arm' -and $script:Pushed) { $Platforms = @($Platforms[0]) }
    return @{digest=$Digest;manifests=$Platforms}
}
$Python = 'python'
$SourceSha = 'a' * 40
$IncludeReleaseTag = $false
foreach ($ScenarioName in @('normal', 'no-previous', 'registry-error', 'bad-rollback', 'local-error', 'push-failed', 'bad-published', 'missing-arm')) {
    $script:Scenario = $ScenarioName
    $script:Calls = [Collections.Generic.List[object]]::new()
    $script:Pushed = $false
    $Receipt = [ordered]@{}
    $ExpectedDigest = 'sha256:' + ('d' * 64)
    $CandidateRef = 'ogygia-publish-check:fixture'
    $ImageRepository = 'fixture/ogygia'
    $Tag = 'preview'
    $AliasRef = "$ImageRepository`:$Tag"
    $Stamp = '20261018-120000-12345678'
    $Failed = $false
    try { . $PublishBody } catch { $Failed = $true }
    $ShouldPass = $ScenarioName -in @('normal', 'no-previous')
    if ($Failed -eq $ShouldPass) { throw "Unexpected publication result for $ScenarioName" }
    $Pushes = @($script:Calls | Where-Object { $_.arguments[0] -eq 'push' })
    if ($ScenarioName -in @('registry-error', 'bad-rollback', 'local-error') -and $Pushes.Count) { throw "Unsafe push after failed preflight: $ScenarioName" }
    foreach ($Call in $Pushes) {
        if ($Call.arguments.Count -ne 2 -or $Call.arguments[1] -cne $AliasRef) { throw 'Publisher pushed a tag other than the canonical source channel.' }
    }
    if ($ShouldPass -and ($Pushes.Count -ne 1 -or $Receipt.remote_digest -ne $ExpectedDigest)) { throw 'Canonical push/digest not verified.' }
    if ($ScenarioName -eq 'normal' -and (-not $Receipt.rollback_ref -or -not $Receipt.local_rollback_ref)) { throw 'Previous remote/local images not retained.' }
    if ($ScenarioName -eq 'no-previous' -and $Receipt.rollback_ref) { throw 'Missing image produced a fake rollback.' }
    if (@($script:Calls | Where-Object { ($_.arguments -join ' ') -match ':sha-' }).Count) { throw 'A SHA tag reached a registry command.' }
    Write-Host "PASS: publication scenario $ScenarioName"
}

foreach ($Pair in @(@('2.3.4', '2.3.4'), @('2.3.4b8', '2.3.4-beta.8'), @('3.0.0rc1', '3.0.0-rc.1'))) {
    $script:ProjectVersion = $Pair[0]
    if ((Get-MatchingReleaseTag) -cne $Pair[1]) { throw 'Unexpected release name.' }
}
$script:ProjectVersion = '1.2.3a4'
foreach ($ScenarioName in @('normal', 'no-previous', 'changed')) {
    $script:Scenario = $ScenarioName
    $script:Calls.Clear()
    $script:Pushed = $false
    $Receipt = [ordered]@{}
    $Tag = 'latest'
    $AliasRef = "${ImageRepository}:latest"
    $IncludeReleaseTag = $true
    & $PublishBody
    $Creates = @($script:Calls | Where-Object { $_.arguments[4] -eq "${ImageRepository}:1.2.3-alpha.4" })
    if ($ScenarioName -eq 'no-previous') {
        if ($Creates.Count -ne 1 -or $Creates[0].arguments[5] -ne "${ImageRepository}@$ExpectedDigest") {
            throw 'The release must reuse the verified main image.'
        }
    } elseif ($Creates.Count) { throw 'Unexpected release tag update.' }
}
Write-Host 'PASS: main release alias, existing version and changed application'
