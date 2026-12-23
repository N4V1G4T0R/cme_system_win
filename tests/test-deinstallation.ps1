#Requires -Version 5.1
$ErrorActionPreference = 'Stop'
$source = Get-Content -LiteralPath (Join-Path (Split-Path -Parent $PSScriptRoot) '_deinstallation_old_mcp_service') -Raw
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
function reg.exe {
    param($Operation, $Hive, $Path)
    if (-not $script:testHives) { throw 'Unexpected registry command.' }
    $script:actions.Add("registry:${Operation}:$Hive")
    $global:LASTEXITCODE = 0
}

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
$script:testHives = $false
$script:installed = $false
$script:actions.Clear()
& $cleanup -Confirm:$false
if ($script:actions.Count) { throw 'An empty installation was not handled cleanly.' }
Write-Host 'Cleanup tests passed: WhatIf, target selection, unrelated products, error reporting and repeat execution.'