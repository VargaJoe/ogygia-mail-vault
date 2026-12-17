[CmdletBinding()]
param(
    [string]$Python = ".build/workspace-venv/Scripts/python.exe",
    [int]$ServerPort = 8782,
    [int]$UiPort = 8783,
    [switch]$SkipBuild,
    [ValidateSet('outbound', 'archive')][string]$Scenario = 'outbound'
)
$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$RunName = "$Scenario-browser-" + (Get-Date -Format "yyyyMMdd-HHmmss") + "-" + $PID
$RunDirectory = Join-Path $RepoRoot ".build\$RunName"
New-Item -ItemType Directory -Path $RunDirectory | Out-Null
$Fixture = $null
$Ui = $null
$OwnedProcesses = @{}
$OldPycache = $env:PYTHONPYCACHEPREFIX
$OldTemp = $env:TEMP
$OldTmp = $env:TMP

function Save-OwnedProcessTree {
    param([System.Diagnostics.Process]$RootProcess)
    $Snapshot = @(Get-CimInstance -ClassName Win32_Process | Select-Object ProcessId,ParentProcessId,CreationDate)
    $ById = @{}
    foreach ($Entry in $Snapshot) { $ById[[int]$Entry.ProcessId] = $Entry }
    if ($RootProcess) {
        $RootProcess.Refresh()
        if (-not $RootProcess.HasExited -and $ById.ContainsKey($RootProcess.Id)) {
            $Entry = $ById[$RootProcess.Id]
            if ([Math]::Abs(($Entry.CreationDate.ToUniversalTime() - $RootProcess.StartTime.ToUniversalTime()).TotalMilliseconds) -lt 1) {
                $OwnedProcesses[$RootProcess.Id] = @{ Id=$RootProcess.Id; Created=$Entry.CreationDate; Depth=0 }
            }
        }
    }
    for ($Pass = 0; $Pass -lt 8; $Pass++) {
        foreach ($Entry in $Snapshot) {
            $ParentId = [int]$Entry.ParentProcessId
            $Parent = $OwnedProcesses[$ParentId]
            if ($Parent -and $ById.ContainsKey($ParentId) -and $ById[$ParentId].CreationDate -eq $Parent.Created -and $Entry.CreationDate -ge $Parent.Created) {
                $OwnedProcesses[[int]$Entry.ProcessId] = @{ Id=[int]$Entry.ProcessId; Created=$Entry.CreationDate; Depth=$Parent.Depth+1 }
            }
        }
    }
    @($OwnedProcesses.Values | Sort-Object Id | ForEach-Object { @{id=$_.Id;created=$_.Created.ToUniversalTime().ToString('o');depth=$_.Depth} }) |
        ConvertTo-Json | Set-Content -LiteralPath (Join-Path $RunDirectory "owned-processes.json")
}
function Stop-OwnedProcessTrees {
    Save-OwnedProcessTree
    $ById = @{}
    foreach ($Entry in @(Get-CimInstance -ClassName Win32_Process | Select-Object ProcessId,CreationDate)) { $ById[[int]$Entry.ProcessId] = $Entry }
    foreach ($Owned in @($OwnedProcesses.Values | Sort-Object Depth -Descending)) {
        if ($ById.ContainsKey($Owned.Id) -and $ById[$Owned.Id].CreationDate -eq $Owned.Created) { Stop-Process -Id $Owned.Id -ErrorAction SilentlyContinue }
    }
}
Push-Location $RepoRoot
try {
    $env:PYTHONPYCACHEPREFIX = Join-Path $RunDirectory "pycache"
    $env:TEMP = Join-Path $RunDirectory "tmp"
    New-Item -ItemType Directory -Path $env:TEMP | Out-Null
    $env:TMP = $env:TEMP
    $Interpreter = (Resolve-Path -LiteralPath $Python).Path
    # Fail before starting helpers if exact owned-process inspection is blocked.
    $null = Get-CimInstance -ClassName Win32_Process -Filter "ProcessId=$PID"
    if (-not $SkipBuild) {
        & $Interpreter build.py
        if ($LASTEXITCODE -ne 0) { throw "Packaged UI build failed." }
    }
    $Fixture = Start-Process -WindowStyle Hidden -FilePath $Interpreter -ArgumentList @(
        "scripts/outbound_fixture.py", "--directory", ('"' + $RunDirectory + '"'), "--port", $ServerPort
    ) -PassThru -RedirectStandardOutput (Join-Path $RunDirectory "server.out.log") -RedirectStandardError (Join-Path $RunDirectory "server.err.log")
    Save-OwnedProcessTree $Fixture
    $Ui = Start-Process -WindowStyle Hidden -FilePath $Interpreter -ArgumentList @(
        "scripts/delegated_client_ui_server.py", "--port", $UiPort
    ) -PassThru -RedirectStandardOutput (Join-Path $RunDirectory "ui.out.log") -RedirectStandardError (Join-Path $RunDirectory "ui.err.log")
    Save-OwnedProcessTree $Ui
    $env:OGYGIA_SMOKE_SERVER = "http://127.0.0.1:$ServerPort"
    $env:OGYGIA_SMOKE_UI = "http://127.0.0.1:$UiPort"
    $Ready = $false
    for ($Attempt = 0; $Attempt -lt 60; $Attempt++) {
        Save-OwnedProcessTree
        if ($Fixture.HasExited -or $Ui.HasExited) { throw "A fixture process exited; see $RunDirectory" }
        try {
            $null = Invoke-WebRequest -UseBasicParsing -Uri "$env:OGYGIA_SMOKE_SERVER/health" -TimeoutSec 1
            $Identity = Invoke-RestMethod -Uri "$env:OGYGIA_SMOKE_SERVER/fixture/identity" -TimeoutSec 1
            if ($Identity.fixture -ne $RunName) { throw "A different fixture owns the test port." }
            $null = Invoke-WebRequest -UseBasicParsing -Uri $env:OGYGIA_SMOKE_UI -TimeoutSec 1
            if (Test-Path -LiteralPath (Join-Path $RunDirectory "fixture.json")) { $Ready = $true; break }
        } catch {}
        Start-Sleep -Milliseconds 500
    }
    if (-not $Ready) { throw "Fixture startup timed out; see $RunDirectory" }
    $Browser = Start-Process -WindowStyle Hidden -FilePath (Get-Command node).Source -ArgumentList @(
        "scripts/${Scenario}_browser_smoke.cjs", ('"' + $RunDirectory + '"')
    ) -PassThru -RedirectStandardOutput (Join-Path $RunDirectory "browser.out.log") -RedirectStandardError (Join-Path $RunDirectory "browser.err.log")
    # Retain the native handle before polling; Windows PowerShell can otherwise
    # lose the exit status once a redirected child has already exited.
    $null = $Browser.Handle
    $PrintedLines = 0
    while (-not $Browser.HasExited) {
        Save-OwnedProcessTree $Browser
        $Lines = @(Get-Content -LiteralPath (Join-Path $RunDirectory "browser.out.log") -ErrorAction SilentlyContinue)
        if ($Lines.Count -gt $PrintedLines) { $Lines[$PrintedLines..($Lines.Count-1)] | Write-Host; $PrintedLines=$Lines.Count }
        Start-Sleep -Milliseconds 300
        $Browser.Refresh()
    }
    $Browser.WaitForExit()
    Get-Content -LiteralPath (Join-Path $RunDirectory "browser.err.log") -ErrorAction SilentlyContinue | Write-Host
    if ($Browser.ExitCode -ne 0) { throw "Outbound browser smoke failed; disposable evidence remains in $RunDirectory" }
    Write-Host "Browser evidence: $RunDirectory\$Scenario-browser-evidence.json"
} finally {
    Stop-OwnedProcessTrees
    Remove-Item Env:OGYGIA_SMOKE_SERVER,Env:OGYGIA_SMOKE_UI -ErrorAction SilentlyContinue
    $env:PYTHONPYCACHEPREFIX = $OldPycache
    $env:TEMP = $OldTemp
    $env:TMP = $OldTmp
    Pop-Location
}
