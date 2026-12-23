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
$ahkExeName = [System.IO.Path]::GetFileName($AhkExe)
$ahkExeFilterName = $ahkExeName.Replace("'", "''")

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

    $pyArgsList = @((Format-WinArg $PyScript))
    if ($Gui)       { $pyArgsList += "--gui" }
    if ($Workspace) { $pyArgsList += @("--workspace", (Format-WinArg $Workspace)) }
    if ($Mode)      { $pyArgsList += @("--mode", (Format-WinArg $Mode)) }
    if ($Workflow)  { $pyArgsList += @("--workflow", (Format-WinArg $Workflow)) }
    if ($Skill)     { $pyArgsList += @("--skill", (Format-WinArg $Skill)) }

    $py = Start-Process -FilePath $PyExe -ArgumentList ($pyArgsList -join " ") -NoNewWindow -PassThru
    Start-Sleep -Milliseconds 500
    if ($py.HasExited) { return }

    $ahkArgsList = @(
        (Format-WinArg $AhkScript),
        "--owner-pid=$($py.Id)"
    )
    $ahk = Start-Process -FilePath $AhkExe -ArgumentList ($ahkArgsList -join " ") -PassThru

    while ($true) {
        if ($ahk.HasExited -or $py.HasExited) { break }
        if ($ParentPid -gt 0 -and -not (Get-Process -Id $ParentPid -ErrorAction SilentlyContinue)) {
            break
        }
        Start-Sleep -Milliseconds 500
    }
}
finally {
    if ($py -and -not $py.HasExited) {
        Stop-Process -Id $py.Id -Force -ErrorAction SilentlyContinue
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
}
