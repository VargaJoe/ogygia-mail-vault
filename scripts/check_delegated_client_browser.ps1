[CmdletBinding()]
param(
    [string]$Python = ".build/workspace-venv/Scripts/python.exe",
    [int]$ServerPort = 8772,
    [int]$UiPort = 8773
)
$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$RunName = "delegated-browser-" + (Get-Date -Format "yyyyMMdd-HHmmss") + "-" + $PID
$RunDirectory = Join-Path $RepoRoot ".build\$RunName"
New-Item -ItemType Directory -Path $RunDirectory | Out-Null
$Fixture = $null
$Ui = $null
$OwnedProcesses = @{}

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
    # Windows venv launchers start a base-python child. Capture descendants while
    # the exact parent identity is alive, retaining their own creation identities.
    for ($Pass = 0; $Pass -lt 8; $Pass++) {
        foreach ($Entry in $Snapshot) {
            $ParentId = [int]$Entry.ParentProcessId
            $Parent = $OwnedProcesses[$ParentId]
            if ($Parent -and $ById.ContainsKey($ParentId) -and $ById[$ParentId].CreationDate -eq $Parent.Created -and
                $Entry.CreationDate -ge $Parent.Created) {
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
    foreach ($Entry in @(Get-CimInstance -ClassName Win32_Process | Select-Object ProcessId,CreationDate)) {
        $ById[[int]$Entry.ProcessId] = $Entry
    }
    foreach ($Owned in @($OwnedProcesses.Values | Sort-Object Depth -Descending)) {
        if ($ById.ContainsKey($Owned.Id) -and $ById[$Owned.Id].CreationDate -eq $Owned.Created) {
            Stop-Process -Id $Owned.Id -ErrorAction SilentlyContinue
        }
    }
}
Push-Location $RepoRoot
try {
    $Interpreter = (Resolve-Path -LiteralPath $Python).Path
    & $Interpreter build.py
    if ($LASTEXITCODE -ne 0) { throw "Packaged UI build failed." }
    $Fixture = Start-Process -WindowStyle Hidden -FilePath $Interpreter -ArgumentList @(
        "scripts/delegated_client_fixture.py", "--directory", ('"' + $RunDirectory + '"'), "--port", $ServerPort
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
    & node scripts/delegated_client_browser_smoke.cjs $RunDirectory
    if ($LASTEXITCODE -ne 0) { throw "Browser smoke failed; disposable evidence remains in $RunDirectory" }
    Write-Host "Browser evidence: $RunDirectory\browser-evidence.json"
} finally {
    Stop-OwnedProcessTrees
    Remove-Item Env:OGYGIA_SMOKE_SERVER,Env:OGYGIA_SMOKE_UI -ErrorAction SilentlyContinue
    Pop-Location
}
