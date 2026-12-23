#Requires -Version 5.1
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$InstallerPath
)

$ErrorActionPreference = 'Stop'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run this test in an elevated PowerShell window.'
}

$tokens = $null
$errors = $null
$installer = [System.Management.Automation.Language.Parser]::ParseFile(
    (Resolve-Path -LiteralPath $InstallerPath).ProviderPath, [ref]$tokens, [ref]$errors
)
if ($errors.Count) { throw "Installer parse failed: $($errors -join '; ')" }
$names = @(
    'ConvertTo-NativeCommandLineArgument', 'Invoke-Sc', 'Initialize-RecoveryInterop',
    'Get-ServiceRecovery', 'Restore-ServiceRecovery', 'Set-ServiceRecovery'
)
foreach ($node in $installer.FindAll({
    param($candidate)
    $candidate -is [System.Management.Automation.Language.FunctionDefinitionAst]
}, $true)) {
    if ($names -contains $node.Name) { Invoke-Expression $node.Extent.Text }
}
foreach ($name in $names) {
    if (-not (Get-Command $name -CommandType Function -ErrorAction SilentlyContinue)) {
        throw "Missing installer function: $name"
    }
}

$ServiceName = "code-mode-recovery-test-$([guid]::NewGuid().ToString('N'))"
$RestartDelayMs = 5000
$RestartAttempts = 5
$FailureResetSeconds = 60
$created = $false
try {
    $binary = Join-Path $env:SystemRoot 'System32\cmd.exe'
    Invoke-Sc @('create', $ServiceName, 'binPath=', "`"$binary`"", 'start=', 'demand') 'creating the disposable service'
    $created = $true
    Invoke-Sc @(
        'failure', $ServiceName, 'reset=', '42', 'actions=', 'restart/1234/restart/2345'
    ) 'setting the previous failure actions'
    Invoke-Sc @('failureflag', $ServiceName, '0') 'setting the previous failure flag'
    $previous = Get-ServiceRecovery
    Set-ServiceRecovery
    $configured = Get-ServiceRecovery
    if (-not $configured.Flag -or $configured.ResetPeriod -ne 60 -or
        $configured.Actions.Length -ne 6) {
        throw 'Installer recovery policy was not applied.'
    }
    for ($i = 0; $i -lt 5; $i++) {
        if ($configured.Actions[$i].Type -ne 1 -or $configured.Actions[$i].Delay -ne 5000) {
            throw "Unexpected restart action at index $i."
        }
    }
    Restore-ServiceRecovery $previous
    $restored = Get-ServiceRecovery
    if ($restored.Flag -ne $previous.Flag -or $restored.ResetPeriod -ne $previous.ResetPeriod -or
        $restored.Actions.Length -ne $previous.Actions.Length -or
        $restored.Command -cne $previous.Command -or $restored.RebootMessage -cne $previous.RebootMessage) {
        throw 'Previous recovery configuration was not restored.'
    }
    for ($i = 0; $i -lt $previous.Actions.Length; $i++) {
        if ($restored.Actions[$i].Type -ne $previous.Actions[$i].Type -or
            $restored.Actions[$i].Delay -ne $previous.Actions[$i].Delay) {
            throw "Previous recovery action $i was not restored."
        }
    }
    Write-Host 'Disposable service recovery reconciliation and restore passed.'
} finally {
    if ($created) { Invoke-Sc @('delete', $ServiceName) 'deleting the disposable service' }
}
