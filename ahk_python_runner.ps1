param(
    [Parameter(Mandatory = $true)][string]$AhkExe,
    [Parameter(Mandatory = $true)][string]$AhkScript,
    [Parameter(Mandatory = $true)][string]$PyExe,
    [Parameter(Mandatory = $true)][string]$PyScript,
    [switch]$Gui,
    [string]$Workspace = "",
    [string]$Mode = "",
    [string]$Workflow = "",
    [string]$Skill = "",
    [string]$Model = "",
    [switch]$UseMemory,
    [switch]$NoMemory,
    [string]$RunRoutine = "",
    [int]$ParentPid = 0
)

function Format-WinArg([string]$Arg) {
    if ($Arg.Length -eq 0) { return '""' }
    if ($Arg -notmatch '[\s"]') { return $Arg }
    $escaped = $Arg -replace '(\\*)\"', '$1$1\"'
    $escaped = $escaped -replace '(\\+)$', '$1$1'
    return '"' + $escaped + '"'
}

$agentRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$heartbeatPath = Join-Path $agentRoot "state\orchestrator.heartbeat"
$restartFlagPath = Join-Path $agentRoot "state\ahk_restart.flag"
$ahkExeName = [System.IO.Path]::GetFileName($AhkExe)
$ahkExeFilterName = $ahkExeName.Replace("'", "''")

function Find-AhkBridgeProcess([string]$FilterName, [string]$ScriptPath, [int]$ExcludePid = 0) {
    Get-CimInstance Win32_Process -Filter "Name='$FilterName'" -ErrorAction SilentlyContinue |
        Where-Object {
            $_.ProcessId -ne $ExcludePid -and
            $_.CommandLine -and
            $_.CommandLine.IndexOf($ScriptPath, [System.StringComparison]::OrdinalIgnoreCase) -ge 0
        } |
        Select-Object -First 1
}

if ($ParentPid -le 0) {
    try {
        $self = Get-CimInstance Win32_Process -Filter "ProcessId=$PID" -ErrorAction Stop
        if ($self -and $self.ParentProcessId -gt 0) {
            $ParentPid = [int]$self.ParentProcessId
        }
    } catch { }
}

$ahk = $null
$py = $null

try {
    if (Test-Path -LiteralPath $heartbeatPath) {
        Remove-Item -LiteralPath $heartbeatPath -Force -ErrorAction SilentlyContinue
    }
    if (Test-Path -LiteralPath $restartFlagPath) {
        Remove-Item -LiteralPath $restartFlagPath -Force -ErrorAction SilentlyContinue
    }

    $pyArgsList = @((Format-WinArg $PyScript))
    if ($Gui)       { $pyArgsList += "--gui" }
    if ($Workspace) { $pyArgsList += @("--workspace", (Format-WinArg $Workspace)) }
    if ($Mode)      { $pyArgsList += @("--mode", (Format-WinArg $Mode)) }
    if ($Workflow)   { $pyArgsList += @("--workflow", (Format-WinArg $Workflow)) }
    if ($Skill)      { $pyArgsList += @("--skill", (Format-WinArg $Skill)) }
    if ($Model)      { $pyArgsList += @("--model", (Format-WinArg $Model)) }
    if ($UseMemory)  { $pyArgsList += "--use-memory" }
    if ($NoMemory)   { $pyArgsList += "--no-memory" }
    if ($RunRoutine) { $pyArgsList += @("--run-routine", (Format-WinArg $RunRoutine)) }

    $py = Start-Process -FilePath $PyExe -ArgumentList ($pyArgsList -join " ") -NoNewWindow -PassThru
    Start-Sleep -Milliseconds 500
    if ($py.HasExited) { return }

    $ahkArgsList = @(
        (Format-WinArg $AhkScript),
        "--owner-pid=$($py.Id)"
    )
    $ahk = Start-Process -FilePath $AhkExe -ArgumentList ($ahkArgsList -join " ") -PassThru

    while ($true) {
        if ($py.HasExited) { break }
        if ($ahk.HasExited) {
            if (Test-Path -LiteralPath $restartFlagPath) {
                Remove-Item -LiteralPath $restartFlagPath -Force -ErrorAction SilentlyContinue
                $oldAhkPid = $ahk.Id
                $reattached = $null
                $deadline = (Get-Date).AddSeconds(5)
                while ((Get-Date) -lt $deadline) {
                    if ($py.HasExited) { break }
                    $candidate = Find-AhkBridgeProcess -FilterName $ahkExeFilterName -ScriptPath $AhkScript -ExcludePid $oldAhkPid
                    if ($candidate) {
                        $reattached = Get-Process -Id $candidate.ProcessId -ErrorAction SilentlyContinue
                        if ($reattached) { break }
                    }
                    Start-Sleep -Milliseconds 150
                }
                if ($reattached) {
                    $ahk = $reattached
                    continue
                }
            }
            break
        }
        if ($ParentPid -gt 0 -and -not (Get-Process -Id $ParentPid -ErrorAction SilentlyContinue)) {
            break
        }
        Start-Sleep -Milliseconds 500
    }
}
finally {
    if ($py -and -not $py.HasExited) {
        try {
            $taskkill = Get-Command taskkill.exe -ErrorAction SilentlyContinue
            if ($taskkill) {
                & $taskkill.Source /PID $py.Id /T /F *> $null
            }
        } catch { }
        if (-not $py.HasExited) {
            Stop-Process -Id $py.Id -Force -ErrorAction SilentlyContinue
        }
    }
    if ($ahk -and -not $ahk.HasExited) {
        Stop-Process -Id $ahk.Id -Force -ErrorAction SilentlyContinue
    }
    Get-CimInstance Win32_Process -Filter "Name='$ahkExeFilterName'" -ErrorAction SilentlyContinue |
        Where-Object {
            $_.CommandLine -and
            $_.CommandLine.IndexOf($AhkScript, [System.StringComparison]::OrdinalIgnoreCase) -ge 0
        } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    if (Test-Path -LiteralPath $heartbeatPath) {
        Remove-Item -LiteralPath $heartbeatPath -Force -ErrorAction SilentlyContinue
    }
    if (Test-Path -LiteralPath $restartFlagPath) {
        Remove-Item -LiteralPath $restartFlagPath -Force -ErrorAction SilentlyContinue
    }
}
