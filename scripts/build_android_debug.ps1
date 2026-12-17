[CmdletBinding()]
param(
    [string]$JavaHome,
    [string]$ArtifactDirectory
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$AndroidRoot = Join-Path $RepoRoot "android"
$GradleWrapper = Join-Path $AndroidRoot "gradlew.bat"
$BuiltApk = Join-Path $AndroidRoot "app\build\outputs\apk\debug\app-debug.apk"
$ArtifactDir = Join-Path $RepoRoot "artifacts"
$ArtifactPath = Join-Path $ArtifactDir "Ogygia-android-debug.apk"
$ChecksumPath = "$ArtifactPath.sha256"
if ($ArtifactDirectory) {
    $ArtifactDir = [IO.Path]::GetFullPath((Join-Path $RepoRoot $ArtifactDirectory))
    $WorkspacePrefix = [IO.Path]::GetFullPath($RepoRoot).TrimEnd('\') + '\'
    if (-not $ArtifactDir.StartsWith($WorkspacePrefix, [StringComparison]::OrdinalIgnoreCase)) {
        throw "ArtifactDirectory must stay inside the repository workspace."
    }
    $ArtifactPath = Join-Path $ArtifactDir "Ogygia-android-debug.apk"
    $ChecksumPath = "$ArtifactPath.sha256"
}

function Test-Java21Home([string]$Candidate) {
    if (-not $Candidate) { return $false }
    $Java = Join-Path $Candidate "bin\java.exe"
    if (-not (Test-Path -LiteralPath $Java)) { return $false }
    $PreviousPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = "Continue"
        $VersionText = (& $Java -version 2>&1 | Out-String)
        return $LASTEXITCODE -eq 0 -and $VersionText -match 'version "(?:21|2[2-9]|[3-9][0-9])'
    }
    finally {
        $ErrorActionPreference = $PreviousPreference
    }
}

$Candidates = @($JavaHome, $env:JAVA_HOME)
$PortableJdkRoot = Join-Path $RepoRoot ".build\temurin-jdk21"
if (Test-Path -LiteralPath $PortableJdkRoot) {
    $Candidates += Get-ChildItem -LiteralPath $PortableJdkRoot -Directory | Select-Object -ExpandProperty FullName
}
$Candidates += "C:\Program Files\Android\Android Studio\jbr"
$SelectedJavaHome = $Candidates | Where-Object { Test-Java21Home $_ } | Select-Object -First 1
if (-not $SelectedJavaHome) {
    throw "JDK 21 or newer is required. Pass -JavaHome or install Android Studio with a complete bundled JBR."
}
if (-not (Test-Path -LiteralPath $GradleWrapper)) {
    throw "Android platform is missing. Run npm install and npx cap add android first."
}

$PreviousJavaHome = $env:JAVA_HOME
$PreviousPath = $env:Path
Push-Location $RepoRoot
try {
    $env:JAVA_HOME = $SelectedJavaHome
    $env:Path = "$(Join-Path $SelectedJavaHome 'bin');$PreviousPath"

    & npm.cmd run android:sync
    if ($LASTEXITCODE -ne 0) { throw "Android web sync failed." }

    Push-Location $AndroidRoot
    try {
        & $GradleWrapper :app:verifyDebugNoticeInventory assembleDebug testDebugUnitTest lintDebug
        if ($LASTEXITCODE -ne 0) { throw "Android Gradle verification failed." }
    }
    finally {
        Pop-Location
    }

    if (-not (Test-Path -LiteralPath $BuiltApk)) { throw "Gradle did not produce the debug APK." }
    & python (Join-Path $PSScriptRoot "android_notices.py") --verify $BuiltApk
    if ($LASTEXITCODE -ne 0) { throw "Android APK notice verification failed." }
    New-Item -ItemType Directory -Force -Path $ArtifactDir | Out-Null
    Copy-Item -LiteralPath $BuiltApk -Destination $ArtifactPath -Force
    $Hash = (Get-FileHash -LiteralPath $ArtifactPath -Algorithm SHA256).Hash.ToLowerInvariant()
    "$Hash  Ogygia-android-debug.apk" | Set-Content -LiteralPath $ChecksumPath -Encoding ascii

    Write-Host "Android debug APK: $ArtifactPath"
    Write-Host "SHA-256: $Hash"
}
finally {
    $env:JAVA_HOME = $PreviousJavaHome
    $env:Path = $PreviousPath
    Pop-Location
}
