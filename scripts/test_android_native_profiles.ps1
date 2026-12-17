[CmdletBinding()]
param(
    [string]$JavaHome,
    [string]$AndroidSdk,
    [string]$DeviceSerial,
    [switch]$BuildOnly
)

$ErrorActionPreference = 'Stop'
$RepoRoot = Split-Path -Parent $PSScriptRoot
$AndroidRoot = Join-Path $RepoRoot 'android'
$RunRoot = Join-Path $RepoRoot ('.build/native-profile-tests/' + (Get-Date -Format 'yyyyMMdd-HHmmss') + '-' + $PID)
New-Item -ItemType Directory -Force -Path $RunRoot | Out-Null
$InitScript = Join-Path $RunRoot 'isolate.gradle'
@'
allprojects {
    buildDir = new File(rootProject.findProperty('ogygiaProfileBuildRoot'), project.name)
    afterEvaluate {
        if (plugins.hasPlugin('com.android.application')) {
            android.buildTypes.debug.applicationIdSuffix = '.profiletest'
        }
    }
}
'@ | Set-Content -LiteralPath $InitScript -Encoding ascii

$JavaCandidates = @($JavaHome, $env:JAVA_HOME)
$BundledJdkRoot = Join-Path $RepoRoot '.build/temurin-jdk21'
if (Test-Path -LiteralPath $BundledJdkRoot) {
    $JavaCandidates += Get-ChildItem -LiteralPath $BundledJdkRoot -Directory | Select-Object -ExpandProperty FullName
}
$JavaCandidates += 'C:/Program Files/Android/Android Studio/jbr'
function Test-Java21Home([string]$Candidate) {
    if (-not $Candidate) { return $false }
    $JavaExecutable = Join-Path $Candidate 'bin/java.exe'
    if (-not (Test-Path -LiteralPath $JavaExecutable)) { return $false }
    $PreviousPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        $Version = (& $JavaExecutable -version 2>&1 | Out-String)
        return $LASTEXITCODE -eq 0 -and $Version -match 'version "(?:21|2[2-9]|[3-9][0-9])'
    }
    finally { $ErrorActionPreference = $PreviousPreference }
}
$SelectedJava = $JavaCandidates | Where-Object { Test-Java21Home $_ } | Select-Object -First 1
if (-not $SelectedJava) { throw 'JDK 21 or newer is required. Pass -JavaHome.' }

$SdkCandidates = @($AndroidSdk, $env:ANDROID_HOME, $env:ANDROID_SDK_ROOT)
if ($env:LOCALAPPDATA) { $SdkCandidates += Join-Path $env:LOCALAPPDATA 'Android/Sdk' }
$SelectedSdk = $SdkCandidates | Where-Object { $_ -and (Test-Path -LiteralPath (Join-Path $_ 'platforms')) } | Select-Object -First 1
if (-not $SelectedSdk) { throw 'Android SDK is required. Pass -AndroidSdk.' }

$PreviousJava = $env:JAVA_HOME
$PreviousSdk = $env:ANDROID_HOME
$PreviousSerial = $env:ANDROID_SERIAL
try {
    $env:JAVA_HOME = $SelectedJava
    $env:ANDROID_HOME = $SelectedSdk
    if ($DeviceSerial) { $env:ANDROID_SERIAL = $DeviceSerial }
    $Arguments = @(
        '-p', $AndroidRoot, '--init-script', $InitScript,
        "-PogygiaProfileBuildRoot=$RunRoot", '--console=plain',
        '-Pandroid.testInstrumentationRunnerArguments.class=com.vargajoe.ogygia.SecureProfileStoreInstrumentedTest,com.vargajoe.ogygia.NativeLifecycleInstrumentedTest',
        ':app:assembleDebug', ':app:assembleDebugAndroidTest', ':app:testDebugUnitTest', ':app:lintDebug'
    )
    if (-not $BuildOnly) { $Arguments += ':app:connectedDebugAndroidTest' }
    & (Join-Path $AndroidRoot 'gradlew.bat') @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Native Android profile verification failed; output is under $RunRoot." }
    Write-Host "Native profile verification output: $RunRoot"
    Write-Host 'Disposable applicationId: com.vargajoe.ogygia.profiletest (the installed Ogygia app is preserved).'
}
finally {
    $env:JAVA_HOME = $PreviousJava
    $env:ANDROID_HOME = $PreviousSdk
    $env:ANDROID_SERIAL = $PreviousSerial
}
