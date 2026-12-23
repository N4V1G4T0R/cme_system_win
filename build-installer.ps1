#Requires -Version 5.1
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('\A[0-9a-fA-F]{40}\z')]
    [string]$CertificateThumbprint,
    [ValidateSet('CurrentUser', 'LocalMachine')]
    [string]$CertificateStore = 'CurrentUser',
    [ValidateScript({ $_.IsAbsoluteUri -and $_.Scheme -in 'http', 'https' })]
    [uri]$TimestampServer
)

$ErrorActionPreference = 'Stop'
$installerName = 'install-service.ps1'
$uninstallerName = '_deinstallation_old_mcp_service.ps1'
$templatePath = Join-Path $PSScriptRoot $installerName
$uninstallerTemplatePath = Join-Path $PSScriptRoot $uninstallerName
$serverPath = Join-Path $PSScriptRoot 'code_mode_server.py'
$runtimesPath = Join-Path $PSScriptRoot 'vendor\python'
$outputDirectory = Join-Path $PSScriptRoot 'dist'
# Clients run the installer in Windows PowerShell 5.1, so validation always does too.
$validationShell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'

function Set-TemplateValue([string]$Template, [string]$Pattern, [string]$Value) {
    $sections = [regex]::Matches($Template, $Pattern, 'Multiline')
    if ($sections.Count -ne 1) {
        throw "Expected exactly one installer template section matching $Pattern; found $($sections.Count)."
    }
    $section = $sections[0].Groups[1]
    return $Template.Remove($section.Index, $section.Length).Insert($section.Index, $Value)
}

function Set-InstallerPayload(
    [string]$Template, [byte[]]$Bytes, [string]$PayloadKey, [string]$HashKey, [int]$LineWidth
) {
    $sha256 = [Security.Cryptography.SHA256]::Create()
    try {
        $hash = [BitConverter]::ToString($sha256.ComputeHash($Bytes)).Replace('-', '').ToLowerInvariant()
    } finally {
        $sha256.Dispose()
    }
    $base64 = [Convert]::ToBase64String($Bytes)
    $lines = for ($i = 0; $i -lt $base64.Length; $i += $LineWidth) {
        $base64.Substring($i, [Math]::Min($LineWidth, $base64.Length - $i))
    }
    $payloadPattern = '^' + [regex]::Escape($PayloadKey) + ' = @''\n([A-Za-z0-9+/=\n]+)\n''@$'
    $hashPattern = '^' + [regex]::Escape($HashKey) + ' = ''([0-9a-f]{64})''$'
    $Template = Set-TemplateValue $Template $payloadPattern ($lines -join "`n")
    return Set-TemplateValue $Template $hashPattern $hash
}

function Set-VerifiedSignature([string]$Path, [string]$Label) {
    $signing = @{
        LiteralPath = $Path
        Certificate = $certificate
        HashAlgorithm = 'SHA256'
    }
    if ($TimestampServer) { $signing.TimestampServer = $TimestampServer.AbsoluteUri }
    $signed = Set-AuthenticodeSignature @signing
    if ($signed.Status -ne 'Valid') {
        throw "$Label signing failed: $($signed.Status) $($signed.StatusMessage)"
    }
    $verified = Get-AuthenticodeSignature -LiteralPath $Path
    if ($verified.Status -ne 'Valid' -or $verified.SignatureType -ne 'Authenticode' -or
        $verified.SignerCertificate.Thumbprint -ne $CertificateThumbprint) {
        throw "$Label signature verification failed: $($verified.Status) $($verified.StatusMessage); expected signer $CertificateThumbprint."
    }
    if ($TimestampServer -and -not $verified.TimeStamperCertificate) {
        throw "$Label signature is missing the requested timestamp."
    }
}

$now = Get-Date
$certificates = @(Get-ChildItem -Path "Cert:\$CertificateStore\My" -CodeSigningCert | Where-Object {
    $_.Thumbprint -eq $CertificateThumbprint -and $_.HasPrivateKey -and
    $_.NotBefore -le $now -and $_.NotAfter -gt $now
})
if ($certificates.Count -ne 1) {
    throw "Expected a current code-signing certificate with a private key in Cert:\$CertificateStore\My for thumbprint $CertificateThumbprint."
}
$certificate = $certificates[0]

$template = [IO.File]::ReadAllText($templatePath).Replace("`r`n", "`n")
if ($template.Contains('# SIG # Begin signature block') -or $template -match '[^\x00-\x7f]') {
    throw 'The installer build input must be unsigned ASCII.'
}
$version = [regex]::Match($template, '(?m)^\$PythonVersion = ''(\d+\.\d+\.\d+)''$')
if (-not $version.Success) { throw 'The installer template is missing its Python version pin.' }
$pythonVersion = $version.Groups[1].Value

$serverBytes = [IO.File]::ReadAllBytes($serverPath)
$release = [regex]::Matches([Text.Encoding]::UTF8.GetString($serverBytes), '(?m)^Version ([0-9]+\.[0-9]+\.[0-9]{8} [A-Z]+ [A-Z]+)\r?$')
if ($release.Count -ne 1) { throw 'Expected one server release line: Version <major>.<minor>.<YYYYMMDD> <initials> <initials>.' }
$installer = Set-TemplateValue $template '^\$InstallerVersion = ''([^'']+)''$' ('V' + $release[0].Groups[1].Value)
$installer = Set-InstallerPayload $installer $serverBytes '$ServerPayloadBase64' '$ServerSha256' 120
foreach ($architecture in 'AMD64', 'ARM64') {
    $runtimePath = Join-Path $runtimesPath "python-$pythonVersion-embed-$($architecture.ToLowerInvariant()).zip"
    $key = "    $architecture"
    $installer = Set-InstallerPayload $installer ([IO.File]::ReadAllBytes($runtimePath)) $key $key 4096
}

[void][IO.Directory]::CreateDirectory($outputDirectory)
$stageDirectory = Join-Path $outputDirectory "stage-$([guid]::NewGuid().ToString('N'))"
[void][IO.Directory]::CreateDirectory($stageDirectory)
try {
    $stagedPath = Join-Path $stageDirectory $installerName
    [IO.File]::WriteAllText($stagedPath, $installer.Replace("`n", "`r`n"), [Text.Encoding]::ASCII)
    $buildHash = (Get-FileHash -LiteralPath $stagedPath -Algorithm SHA256).Hash
    Push-Location -LiteralPath $stageDirectory
    # A PowerShell 7 module path would load PowerShell 7 modules into 5.1.
    $modulePath = $env:PSModulePath
    try {
        Remove-Item Env:PSModulePath -ErrorAction SilentlyContinue
        # The staged installer is unsigned until validation succeeds.
        & $validationShell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $stagedPath -ValidatePayload
        if ($LASTEXITCODE -ne 0) {
            throw "Installer payload validation failed (exit code $LASTEXITCODE)."
        }
    } finally {
        $env:PSModulePath = $modulePath
        Pop-Location
    }
    if ((Get-FileHash -LiteralPath $stagedPath -Algorithm SHA256).Hash -ne $buildHash) {
        throw 'The staged installer changed during validation; refusing to sign it.'
    }

    $stagedUninstaller = Join-Path $stageDirectory $uninstallerName
    [IO.File]::Copy($uninstallerTemplatePath, $stagedUninstaller)
    $tokens = $null
    $parseErrors = $null
    $null = [System.Management.Automation.Language.Parser]::ParseFile($stagedUninstaller, [ref]$tokens, [ref]$parseErrors)
    if ($parseErrors) {
        throw "Uninstaller syntax validation failed: $($parseErrors -join '; ')"
    }

    Set-VerifiedSignature $stagedPath 'Installer'
    Set-VerifiedSignature $stagedUninstaller 'Uninstaller'
    foreach ($name in $installerName, $uninstallerName) {
        $stagedFile = Join-Path $stageDirectory $name
        $outputPath = Join-Path $outputDirectory $name
        if ([IO.File]::Exists($outputPath)) {
            [IO.File]::Replace($stagedFile, $outputPath, [NullString]::Value)
        } else {
            [IO.File]::Move($stagedFile, $outputPath)
        }
        Write-Host "Built, validated and verified signed script: $outputPath"
    }
} finally {
    Remove-Item -LiteralPath $stageDirectory -Recurse -Force
}
