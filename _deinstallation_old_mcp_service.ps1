#Requires -Version 5.1
[CmdletBinding(SupportsShouldProcess = $true)]
param()

$ErrorActionPreference = 'Stop'
$ServiceNames = @('mcp-system', 'code-mode-server')
$DisplayNames = @('MCP System Access Server', 'Code Mode Server')
$DataNames = @('mcp', 'mcp-system', 'code-mode-server')
$ProgramRoots = @($env:ProgramW6432, $env:ProgramFiles, ${env:ProgramFiles(x86)}) |
	Where-Object { $_ } | Sort-Object -Unique
$SandboxName = 'code-mode-server.sandbox'
$AppContainerRegistryPath = 'Local Settings\Software\Microsoft\Windows\CurrentVersion\AppContainer'
$ServiceWaitSeconds = 30
$CleanupErrors = [Collections.Generic.List[string]]::new()

if (-not $WhatIfPreference) {
	$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
	$principal = [Security.Principal.WindowsPrincipal]::new($identity)
	if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
		throw 'Run this cleanup in an elevated PowerShell session.'
	}
}

function Test-InstallationPath([string]$Path) {
	if (-not $Path) { return $false }
	foreach ($directory in $InstallDirectories) {
		if ($Path.Equals($directory, [StringComparison]::OrdinalIgnoreCase) -or
			$Path.StartsWith($directory + '\', [StringComparison]::OrdinalIgnoreCase)) {
			return $true
		}
	}
	return $false
}

function Remove-CleanupPath {
	[CmdletBinding(SupportsShouldProcess = $true)]
	param([string]$Path)

	if ((Test-Path -LiteralPath $Path) -and $PSCmdlet.ShouldProcess($Path, 'Permanently remove')) {
		try {
			Remove-Item -LiteralPath $Path -Recurse -Force
		} catch {
			$CleanupErrors.Add("${Path}: $($_.Exception.Message)")
		}
	}
}

function Invoke-Reg([string[]]$Arguments) {
	# Windows PowerShell 5.1 turns redirected native stderr into a terminating error under 'Stop'.
	$ErrorActionPreference = 'Continue'
	$output = & reg.exe @Arguments 2>&1
	$lines = foreach ($line in $output) {
		$text = if ($line -is [Management.Automation.ErrorRecord]) { [string]$line.TargetObject } else { [string]$line }
		if ($text.Trim()) { $text.Trim() }
	}
	[pscustomobject]@{ ExitCode = $LASTEXITCODE; Output = $lines -join ' ' }
}

# Temporarily loaded hives are only touched through reg.exe so this process never holds a handle that blocks unloading.
function Remove-HiveSandboxKeys([string]$Name) {
	foreach ($branch in @('Mappings', 'Storage')) {
		$key = "HKU\$Name\$AppContainerRegistryPath\$branch\$sandboxSid"
		if ((Invoke-Reg @('query', $key)).ExitCode -ne 0) { continue }
		if ($PSCmdlet.ShouldProcess("Registry::HKEY_USERS\$Name\$AppContainerRegistryPath\$branch\$sandboxSid", 'Permanently remove')) {
			$deleted = Invoke-Reg @('delete', $key, '/f')
			if ($deleted.ExitCode -ne 0) { $CleanupErrors.Add("${key}: $($deleted.Output)") }
		}
	}
}

function Get-MountedHiveFile([string]$Name) {
	$hiveList = Get-ItemProperty -LiteralPath 'HKLM:\SYSTEM\CurrentControlSet\Control\hivelist' -ErrorAction SilentlyContinue
	$devicePath = [string]$hiveList."\REGISTRY\USER\$Name"
	# hivelist stores NT device paths (\Device\HarddiskVolumeN\...); compare them without the volume prefix.
	if ($devicePath -match '^\\Device\\[^\\]+(\\.+)$') { $Matches[1] }
}

function Dismount-CleanupHive([string]$Name) {
	$result = $null
	for ($attempt = 1; $attempt -le 5; $attempt++) {
		[GC]::Collect()
		[GC]::WaitForPendingFinalizers()
		$result = Invoke-Reg @('unload', "HKU\$Name")
		if ($result.ExitCode -eq 0) { return }
		Start-Sleep -Seconds 1
	}
	$CleanupErrors.Add("Cannot unload ${Name}: $($result.Output) Another process still has it open; close other PowerShell windows that ran this cleanup (or restart Windows) and rerun.")
}

$InstallDirectories = @(
	foreach ($root in $ProgramRoots) {
		foreach ($name in $ServiceNames) {
			Join-Path $root $name
		}
		if (Test-Path -LiteralPath $root) {
			Get-ChildItem -LiteralPath $root -Directory -Force | Where-Object {
				$_.Name -match '^(mcp-system|code-mode-server)\.(stage|backup)\.[0-9a-f]{32}$'
			} | ForEach-Object { $_.FullName }
		}
	}
)

foreach ($name in $ServiceNames) {
	try {
		$service = Get-Service -Name $name -ErrorAction SilentlyContinue
		if (-not $service) { continue }
		if ($PSCmdlet.ShouldProcess($name, 'Stop and delete Windows service')) {
			Set-Service -Name $name -StartupType Disabled
			if ($service.Status -ne 'Stopped') {
				Stop-Service -Name $name -Force -NoWait
				$service.WaitForStatus('Stopped', [TimeSpan]::FromSeconds($ServiceWaitSeconds))
			}
			$service.Dispose()
			$output = & sc.exe delete $name 2>&1
			if ($LASTEXITCODE -notin @(0, 1060, 1072)) {
				throw "sc.exe delete failed: $($output -join ' ')"
			}
		}
	} catch {
		$CleanupErrors.Add("Service ${name}: $($_.Exception.Message)")
	} finally {
		if ($service) { $service.Dispose() }
	}
}

foreach ($process in Get-CimInstance Win32_Process) {
	if ((Test-InstallationPath $process.ExecutablePath) -and
		$PSCmdlet.ShouldProcess("$($process.Name) (PID $($process.ProcessId))", 'Terminate leftover process')) {
		try {
			Stop-Process -Id $process.ProcessId -Force -ErrorAction Stop
		} catch {
			if (Get-Process -Id $process.ProcessId -ErrorAction SilentlyContinue) {
				$CleanupErrors.Add("Process $($process.ProcessId): $($_.Exception.Message)")
			}
		}
	}
}

try {
	foreach ($rule in Get-NetFirewallRule -PolicyStore PersistentStore) {
		$serviceFilter = $rule | Get-NetFirewallServiceFilter
		$applicationFilter = $rule | Get-NetFirewallApplicationFilter
		$program = [Environment]::ExpandEnvironmentVariables([string]$applicationFilter.Program).Trim('"')
		if ($rule.Name -in $ServiceNames -or $rule.DisplayName -in $DisplayNames -or
			$serviceFilter.Service -in $ServiceNames -or (Test-InstallationPath $program)) {
			if ($PSCmdlet.ShouldProcess($rule.DisplayName, 'Remove local firewall rule')) {
				$rule | Remove-NetFirewallRule
			}
		}
	}
} catch {
	$CleanupErrors.Add("Firewall rules: $($_.Exception.Message)")
}

foreach ($directory in $InstallDirectories) { Remove-CleanupPath $directory }
foreach ($name in $DataNames) { Remove-CleanupPath (Join-Path $env:ProgramData $name) }

try {
	if (-not ('CodeModeCleanup.AppContainer' -as [type])) {
		Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
namespace CodeModeCleanup {
	public static class AppContainer {
		[DllImport("userenv.dll", CharSet = CharSet.Unicode)]
		public static extern int DeleteAppContainerProfile(string name);
		[DllImport("userenv.dll", CharSet = CharSet.Unicode)]
		public static extern int DeriveAppContainerSidFromAppContainerName(string name, out IntPtr sid);
		[DllImport("advapi32.dll")]
		public static extern IntPtr FreeSid(IntPtr sid);
	}
}
'@
	}
	$sidPointer = [IntPtr]::Zero
	$result = [CodeModeCleanup.AppContainer]::DeriveAppContainerSidFromAppContainerName($SandboxName, [ref]$sidPointer)
	if ($result -ne 0) { throw "Cannot derive sandbox SID (HRESULT $result)." }
	try {
		$sandboxSid = [Security.Principal.SecurityIdentifier]::new($sidPointer).Value
	} finally {
		[void][CodeModeCleanup.AppContainer]::FreeSid($sidPointer)
	}
	if ($PSCmdlet.ShouldProcess($SandboxName, 'Delete current account AppContainer profile')) {
		$result = [CodeModeCleanup.AppContainer]::DeleteAppContainerProfile($SandboxName)
		if ($result -notin @(0, -2147024894, -2147024893)) {
			throw "Cannot delete sandbox profile (HRESULT $result)."
		}
	}

	$userProfiles = @(Get-CimInstance Win32_UserProfile)
	$profiles = @($userProfiles | ForEach-Object { $_.LocalPath })
	$profiles += @(
		$env:USERPROFILE
		(Join-Path $env:SystemRoot 'System32\config\systemprofile')
		(Join-Path $env:SystemRoot 'SysWOW64\config\systemprofile')
		(Join-Path $env:SystemRoot 'ServiceProfiles\LocalService')
		(Join-Path $env:SystemRoot 'ServiceProfiles\NetworkService')
	)
	foreach ($profilePath in ($profiles | Where-Object { $_ } | Sort-Object -Unique)) {
		Remove-CleanupPath (Join-Path $profilePath "AppData\Local\Packages\$SandboxName")
	}

	$staleHiveFiles = [Collections.Generic.List[string]]::new()
	foreach ($staleHive in Get-ChildItem -LiteralPath 'Registry::HKEY_USERS') {
		if ($staleHive.PSChildName -match '^CodeModeCleanup_[0-9a-f]{32}$' -and
			$PSCmdlet.ShouldProcess($staleHive.PSChildName, 'Unload hive left by an earlier cleanup run')) {
			$staleFile = Get-MountedHiveFile $staleHive.PSChildName
			Remove-HiveSandboxKeys $staleHive.PSChildName
			Dismount-CleanupHive $staleHive.PSChildName
			if ($staleFile -and (Test-Path -LiteralPath "Registry::HKEY_USERS\$($staleHive.PSChildName)")) {
				$staleHiveFiles.Add($staleFile)
			}
		}
	}

	$profileList = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList'
	foreach ($entry in Get-ChildItem -LiteralPath $profileList) {
		$profilePath = [Environment]::ExpandEnvironmentVariables([string]$entry.GetValue('ProfileImagePath'))
		if (-not $profilePath) { continue }
		$userHives = @($entry.PSChildName)
		if ($entry.PSChildName -eq 'S-1-5-18') { $userHives += '.DEFAULT' }
		foreach ($userHive in $userHives) {
			foreach ($branch in @('Mappings', 'Storage')) {
				Remove-CleanupPath "Registry::HKEY_USERS\$userHive\Software\Classes\$AppContainerRegistryPath\$branch\$sandboxSid"
			}
		}
		$hiveFile = Join-Path $profilePath 'AppData\Local\Microsoft\Windows\UsrClass.dat'
		$hiveName = "$($entry.PSChildName)_Classes"
		$loadedHere = $false
		try {
			if (-not (Test-Path -LiteralPath "Registry::HKEY_USERS\$hiveName")) {
				if (-not (Test-Path -LiteralPath $hiveFile)) { continue }
				if (-not $PSCmdlet.ShouldProcess($hiveFile, 'Load user classes hive to remove sandbox registrations')) {
					continue
				}
				$hiveName = "CodeModeCleanup_$([guid]::NewGuid().ToString('N'))"
				$loaded = Invoke-Reg @('load', "HKU\$hiveName", $hiveFile)
				if ($loaded.ExitCode -ne 0) {
					# This file is still mounted under a stale name whose keys were cleaned above; its unload failure is already reported.
					if (($hiveFile -replace '^[A-Za-z]:', '') -in $staleHiveFiles) { continue }
					throw "Cannot load hive: $($loaded.Output)"
				}
				$loadedHere = $true
				Remove-HiveSandboxKeys $hiveName
			} else {
				foreach ($branch in @('Mappings', 'Storage')) {
					Remove-CleanupPath "Registry::HKEY_USERS\$hiveName\$AppContainerRegistryPath\$branch\$sandboxSid"
				}
			}
		} catch {
			$CleanupErrors.Add("Sandbox registration for ${profilePath}: $($_.Exception.Message)")
		} finally {
			if ($loadedHere) { Dismount-CleanupHive $hiveName }
		}
	}
	$serviceProfiles = @($ServiceNames | ForEach-Object { Join-Path $env:SystemRoot "ServiceProfiles\$_" })
	foreach ($userProfile in $userProfiles) {
		if ($userProfile.LocalPath -in $serviceProfiles -and
			$PSCmdlet.ShouldProcess($userProfile.LocalPath, 'Delete dedicated Windows service account profile')) {
			try {
				Remove-CimInstance -InputObject $userProfile
			} catch {
				$CleanupErrors.Add("Service account profile $($userProfile.LocalPath): $($_.Exception.Message)")
			}
		}
	}
} catch {
	$CleanupErrors.Add("Sandbox profiles: $($_.Exception.Message)")
}

if ($CleanupErrors.Count) {
	throw "Cleanup incomplete. Resolve these errors and rerun:`n$($CleanupErrors -join "`n")"
}
if (-not $WhatIfPreference) {
	Write-Host 'Removed old MCP System and Code Mode Server installations, configuration, keys, logs and sandbox profiles.'
	Write-Host 'Shared Python, certificates, external TLS files and unrelated MCP products were not removed.'
}
