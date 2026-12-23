#Requires -Version 5.1
$ErrorActionPreference = 'Stop'
$source = Get-Content -LiteralPath (Join-Path (Split-Path -Parent $PSScriptRoot) '_deinstallation_old_mcp_service.ps1') -Raw
$tokens = $null
$parseErrors = $null
$syntax = [Management.Automation.Language.Parser]::ParseInput($source, [ref]$tokens, [ref]$parseErrors)
if ($parseErrors.Count) { throw ($parseErrors.Message -join "`n") }

$adminCheck = $syntax.EndBlock.Statements | Where-Object {
    $_ -is [Management.Automation.Language.IfStatementAst] -and
    $_.Extent.Text.Contains('[Security.Principal.WindowsIdentity]::GetCurrent()')
}
if (@($adminCheck).Count -ne 1) { throw 'Expected exactly one elevation check.' }
$source = $source.Remove($adminCheck.Extent.StartOffset, $adminCheck.Extent.Text.Length)
$cleanup = [scriptblock]::Create($source)

Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Security.Principal;
namespace CodeModeCleanup {
    public static class AppContainer {
        public static int Deletes;
        public static int DeleteAppContainerProfile(string name) { Deletes++; return 0; }
        public static int DeriveAppContainerSidFromAppContainerName(string name, out IntPtr sid) {
            var value = new SecurityIdentifier("S-1-15-2-12345");
            var bytes = new byte[value.BinaryLength];
            value.GetBinaryForm(bytes, 0);
            sid = Marshal.AllocHGlobal(bytes.Length);
            Marshal.Copy(bytes, 0, sid, bytes.Length);
            return 0;
        }
        public static IntPtr FreeSid(IntPtr sid) { Marshal.FreeHGlobal(sid); return IntPtr.Zero; }
    }
}
'@

$script:actions = [Collections.Generic.List[string]]::new()
$script:checkedPaths = [Collections.Generic.List[string]]::new()
$script:stage = Join-Path $env:ProgramFiles ('code-mode-server.stage.' + ('a' * 32))
$script:unrelated = Join-Path $env:ProgramFiles 'unrelated-mcp'
$script:installed = $true
$script:failRemoval = $false
$script:testHives = $false
$script:staleHive = $false
$script:staleLocked = $false
$script:unrelatedLoadFails = $false
$script:unloadFailures = 0

function Get-Service {
    param($Name, $ErrorAction)
    if ($script:installed) {
        $service = [pscustomobject]@{ Status = 'Running' }
        $service | Add-Member ScriptMethod WaitForStatus { param($Status, $Timeout) }
        $service | Add-Member ScriptMethod Dispose {}
        $service
    }
}
function Set-Service { param($Name, $StartupType) $script:actions.Add("disable:$Name") }
function Stop-Service { param($Name, [switch]$Force, [switch]$NoWait) $script:actions.Add("stop:$Name") }
function sc.exe { param($Operation, $Name) $script:actions.Add("service:$Name"); $global:LASTEXITCODE = 0 }
function Stop-Process { param($Id, [switch]$Force, $ErrorAction) $script:actions.Add("process:$Id") }
function Get-Process { param($Id, $ErrorAction) throw 'Unexpected process retry.' }
function Get-CimInstance {
    param($ClassName)
    if ($ClassName -eq 'Win32_UserProfile' -and $script:installed) {
        [pscustomobject]@{ LocalPath = "$env:SystemRoot\ServiceProfiles\mcp-system" }
        [pscustomobject]@{ LocalPath = 'C:\Users\Unrelated' }
    }
    if ($ClassName -eq 'Win32_Process' -and $script:installed) {
        [pscustomobject]@{ Name = 'python.exe'; ProcessId = 101; ExecutablePath = "$script:stage\python\python.exe" }
        [pscustomobject]@{ Name = 'python.exe'; ProcessId = 102; ExecutablePath = "$script:unrelated\python.exe" }
        [pscustomobject]@{ Name = 'python.exe'; ProcessId = 103; ExecutablePath = "$($env:ProgramFiles)\code-mode-server-other\python.exe" }
    }
}
function Remove-CimInstance { param($InputObject) $script:actions.Add("profile:$($InputObject.LocalPath)") }
function Get-ChildItem {
    param($LiteralPath, [switch]$Directory, [switch]$Force)
    if ($LiteralPath -eq 'Registry::HKEY_USERS') {
        if ($script:staleHive) {
            [pscustomobject]@{ PSChildName = 'CodeModeCleanup_' + ('b' * 32) }
            [pscustomobject]@{ PSChildName = 'CodeModeCleanup_not-ours' }
        }
        return
    }
    if ($LiteralPath -like 'HKLM:*') {
        if ($script:testHives) {
            foreach ($account in @('S-1-5-21-1001', 'S-1-5-21-1002', 'S-1-5-18')) {
                $entry = [pscustomobject]@{ PSChildName = $account; ProfileImagePath = "C:\Users\$account" }
                $entry | Add-Member ScriptMethod GetValue { param($Name) return $this.ProfileImagePath }
                $entry
            }
        }
        return
    }
    if ($script:installed -and $LiteralPath -eq $env:ProgramFiles) {
        [pscustomobject]@{ Name = (Split-Path -Leaf $script:stage); FullName = $script:stage }
        [pscustomobject]@{ Name = 'unrelated-mcp'; FullName = $script:unrelated }
        [pscustomobject]@{ Name = 'code-mode-server.stage.not-an-installer-directory'; FullName = 'C:\keep' }
    }
}
function Test-Path {
    param($LiteralPath)
    $script:checkedPaths.Add($LiteralPath)
    if ($LiteralPath -like 'Registry::*') {
        if ($LiteralPath -like 'Registry::HKEY_USERS\CodeModeCleanup_*') { return $script:staleLocked }
        return $script:testHives -and (
            $LiteralPath -eq 'Registry::HKEY_USERS\S-1-5-21-1001_Classes' -or
            $LiteralPath -like '*\AppContainer\*\S-1-15-2-12345'
        )
    }
    return $script:installed -and $LiteralPath -notlike 'Registry::*'
}
function Remove-Item {
    param($LiteralPath, [switch]$Recurse, [switch]$Force)
    if ($script:failRemoval) { throw 'Injected removal failure.' }
    $script:actions.Add("path:$LiteralPath")
}
function Get-NetFirewallRule {
    param($PolicyStore)
    if ($script:installed) {
        [pscustomobject]@{ Name = 'code-mode-server'; DisplayName = 'Code Mode Server' }
        [pscustomobject]@{ Name = 'unrelated'; DisplayName = 'Unrelated MCP Server' }
        [pscustomobject]@{ Name = 'custom-program-rule'; DisplayName = 'Custom program rule' }
        [pscustomobject]@{ Name = 'custom-service-rule'; DisplayName = 'Custom service rule' }
    }
}
function Get-NetFirewallServiceFilter {
    [CmdletBinding()] param([Parameter(ValueFromPipeline = $true)]$InputObject)
    process {
        $service = if ($InputObject.Name -eq 'custom-service-rule') { 'mcp-system' } else { 'Any' }
        [pscustomobject]@{ Service = $service }
    }
}
function Get-NetFirewallApplicationFilter {
    [CmdletBinding()] param([Parameter(ValueFromPipeline = $true)]$InputObject)
    process {
        $program = if ($InputObject.Name -eq 'custom-program-rule') { "$script:stage\python\python.exe" } else { 'Any' }
        [pscustomobject]@{ Program = $program }
    }
}
function Remove-NetFirewallRule {
    [CmdletBinding()] param([Parameter(ValueFromPipeline = $true)]$InputObject)
    process { $script:actions.Add("firewall:$($InputObject.Name)") }
}
function Write-RegFailure([string]$Message) {
    # Mirrors reg.exe stderr: the message line plus a blank line, which must not abort the cleanup.
    Write-Error -Exception ([Management.Automation.RemoteException]::new($Message)) -TargetObject $Message
    Write-Error -Exception ([Management.Automation.RemoteException]::new('')) -TargetObject ''
    $global:LASTEXITCODE = 1
}
function reg.exe {
    param($Operation, $Hive, $Path)
    if (-not $script:testHives -and -not $script:staleHive) { throw 'Unexpected registry command.' }
    if ($Operation -eq 'query') { $global:LASTEXITCODE = 0; return }
    $script:actions.Add("registry:${Operation}:$Hive")
    $stale = $Hive -like 'HKU\CodeModeCleanup_bbbb*'
    if ($Operation -eq 'unload' -and ($script:unloadFailures -gt 0 -or ($stale -and $script:staleLocked))) {
        if (-not $stale) { $script:unloadFailures-- }
        Write-RegFailure 'ERROR: Access is denied.'
        return
    }
    if ($Operation -eq 'load' -and (($script:staleLocked -and $Path -like '*S-1-5-21-1002*') -or
            ($script:unrelatedLoadFails -and $Path -like '*S-1-5-18*'))) {
        Write-RegFailure 'ERROR: The process cannot access the file because it is being used by another process.'
        return
    }
    $global:LASTEXITCODE = 0
}
function Get-ItemProperty {
    param($LiteralPath, $ErrorAction)
    if ($LiteralPath -ne 'HKLM:\SYSTEM\CurrentControlSet\Control\hivelist') { throw "Unexpected property read: $LiteralPath" }
    $hives = @{}
    if ($script:staleHive) {
        $hives['\REGISTRY\USER\CodeModeCleanup_' + ('b' * 32)] =
            '\Device\HarddiskVolume3\Users\S-1-5-21-1002\AppData\Local\Microsoft\Windows\UsrClass.dat'
    }
    [pscustomobject]$hives
}
function Start-Sleep { param($Seconds) }

& $cleanup -WhatIf
if ($script:actions.Count -or [CodeModeCleanup.AppContainer]::Deletes) { throw 'WhatIf made changes.' }
if ($script:stage -notin $script:checkedPaths -or
    'C:\Users\Unrelated\AppData\Local\Packages\code-mode-server.sandbox' -notin $script:checkedPaths) {
    throw 'WhatIf did not discover staging directories or user sandbox profiles.'
}

& $cleanup -Confirm:$false
foreach ($expected in @('service:mcp-system', 'service:code-mode-server', 'process:101',
        'firewall:code-mode-server', 'firewall:custom-program-rule', 'firewall:custom-service-rule',
        "profile:$env:SystemRoot\ServiceProfiles\mcp-system",
        "path:$script:stage", "path:$env:ProgramData\mcp", "path:$env:ProgramData\code-mode-server")) {
    if ($expected -notin $script:actions) { throw "Missing cleanup: $expected" }
}
if ('process:102' -in $script:actions -or 'process:103' -in $script:actions -or
    'firewall:unrelated' -in $script:actions -or "path:$script:unrelated" -in $script:actions -or
    'profile:C:\Users\Unrelated' -in $script:actions -or
    'path:C:\keep' -in $script:actions) {
    throw 'Cleanup touched an unrelated installation.'
}

$script:testHives = $true
$script:actions.Clear()
& $cleanup -Confirm:$false
foreach ($expected in @(
        'Registry::HKEY_USERS\S-1-5-21-1001_Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppContainer\Mappings\S-1-15-2-12345',
        'Registry::HKEY_USERS\.DEFAULT\Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppContainer\Storage\S-1-15-2-12345')) {
    if ("path:$expected" -notin $script:actions) { throw "Sandbox registration was not removed: $expected" }
}
$loadedHives = @($script:actions | Where-Object { $_ -like 'registry:load:*' })
$unloadedHives = @($script:actions | Where-Object { $_ -like 'registry:unload:*' })
if ($loadedHives.Count -ne 2 -or $unloadedHives.Count -ne 2) { throw 'Offline hives were not loaded and unloaded.' }
foreach ($loadedHive in $loadedHives) {
    if ($loadedHive.Replace('registry:load:', 'registry:unload:') -notin $unloadedHives) {
        throw 'An offline hive was left loaded.'
    }
    $mounted = $loadedHive.Replace('registry:load:', '')
    if ("registry:delete:$mounted\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppContainer\Mappings\S-1-15-2-12345" -notin $script:actions) {
        throw 'Sandbox keys in an offline hive were not removed through reg.exe.'
    }
}
if (@($script:actions | Where-Object { $_ -like 'path:Registry::HKEY_USERS\CodeModeCleanup_*' }).Count) {
    throw 'An offline hive was opened through the registry provider, which can block unloading.'
}

$script:failRemoval = $true
$script:actions.Clear()
try {
    & $cleanup -Confirm:$false
    throw 'Removal failure was not reported.'
} catch {
    if ($_.Exception.Message -notlike 'Cleanup incomplete.*Injected removal failure.*') { throw }
}
if (@($script:actions | Where-Object { $_ -like 'registry:unload:*' }).Count -ne 2) {
    throw 'Offline hives were not unloaded after a cleanup failure.'
}
$script:failRemoval = $false

$script:actions.Clear()
$script:unloadFailures = 2
& $cleanup -Confirm:$false
$unloads = @($script:actions | Where-Object { $_ -like 'registry:unload:*' })
if ($unloads.Count -ne 4 -or @($unloads | Sort-Object -Unique).Count -ne 2) {
    throw 'A transiently locked hive was not retried until it unloaded.'
}

$script:actions.Clear()
$script:unloadFailures = 100
try {
    & $cleanup -Confirm:$false
    throw 'A permanent unload failure was not reported.'
} catch {
    if ($_.Exception.Message -notlike 'Cleanup incomplete.*Cannot unload CodeModeCleanup_*Access is denied.*' -or
        $_.Exception.Message -like '*RemoteException*') { throw }
}
if (@($script:actions | Where-Object { $_ -like 'registry:load:*' }).Count -ne 2 -or
    "profile:$env:SystemRoot\ServiceProfiles\mcp-system" -notin $script:actions) {
    throw 'An unload failure aborted the remaining cleanup.'
}
$script:unloadFailures = 0

$script:testHives = $false
$script:staleHive = $true
$script:actions.Clear()
& $cleanup -Confirm:$false
$staleName = 'HKU\CodeModeCleanup_' + ('b' * 32)
if ("registry:unload:$staleName" -notin $script:actions -or
    "registry:delete:$staleName\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppContainer\Storage\S-1-15-2-12345" -notin $script:actions -or
    @($script:actions | Where-Object { $_ -like 'registry:*' -and $_ -notlike "*$staleName*" }).Count) {
    throw 'A hive left by an earlier run was not cleaned and unloaded, or an unrelated hive was touched.'
}

$script:testHives = $true
$script:staleLocked = $true
$script:actions.Clear()
try {
    & $cleanup -Confirm:$false
    throw 'A stale hive that is still open elsewhere was not reported.'
} catch {
    $message = $_.Exception.Message
    if ($message -notlike '*Cannot unload CodeModeCleanup_bbbb*close other PowerShell windows*' -or
        $message -like '*Cannot load hive*' -or $message -like '*RemoteException*') { throw }
}
if ("registry:delete:$staleName\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppContainer\Mappings\S-1-15-2-12345" -notin $script:actions) {
    throw 'Sandbox keys in a locked stale hive were not removed.'
}

$script:unrelatedLoadFails = $true
$script:actions.Clear()
try {
    & $cleanup -Confirm:$false
    throw 'An unrelated hive load failure was not reported.'
} catch {
    $message = $_.Exception.Message
    if ($message -notlike '*Sandbox registration for C:\Users\S-1-5-18: Cannot load hive*' -or
        $message -like '*Sandbox registration for C:\Users\S-1-5-21-1002*') { throw }
}
$script:unrelatedLoadFails = $false
$script:staleLocked = $false
$script:staleHive = $false
$script:testHives = $false
$script:installed = $false
$script:actions.Clear()
& $cleanup -Confirm:$false
if ($script:actions.Count) { throw 'An empty installation was not handled cleanly.' }
Write-Host 'Cleanup tests passed: WhatIf, target selection, unrelated products, error reporting and repeat execution.'