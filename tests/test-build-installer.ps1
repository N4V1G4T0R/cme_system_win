#Requires -Version 5.1
$ErrorActionPreference = 'Stop'
$thumbprint = '0123456789ABCDEF0123456789ABCDEF01234567'
$root = Join-Path ([IO.Path]::GetTempPath()) "code-mode-build-test-$([guid]::NewGuid().ToString('N'))"
$builder = Join-Path $root 'build-installer.ps1'
$template = Join-Path $root 'install-service.ps1'
$runtimeDirectory = Join-Path $root 'vendor\python'
$output = Join-Path $root 'dist\install-service.ps1'
$uninstallerName = '_deinstallation_old_mcp_service.ps1'
$uninstallerTemplate = Join-Path $root $uninstallerName
$uninstallerOutput = Join-Path $root "dist\$uninstallerName"
$uninstallerStub = "throw 'The build must not execute the uninstaller.'"
$stub = @'
param([switch]$ValidatePayload)
$InstallerVersion = 'V0.1.20000101 AA BB'
$PythonVersion = '3.14.10'
$ServerSha256 = '0000000000000000000000000000000000000000000000000000000000000000'
$RuntimeHashes = @{
    AMD64 = '0000000000000000000000000000000000000000000000000000000000000000'
    ARM64 = '0000000000000000000000000000000000000000000000000000000000000000'
}
$ServerPayloadBase64 = @'
AA==
<here-string-end>
$RuntimePayloadsBase64 = @{
    AMD64 = @'
AA==
<here-string-end>
    ARM64 = @'
AA==
<here-string-end>
}
if (-not $ValidatePayload -or @(Get-ChildItem -Force).Count -ne 1) { throw 'Not a standalone payload check.' }
if ($PSVersionTable.PSEdition -ne 'Desktop') { throw 'Payload validation must run in Windows PowerShell 5.1.' }
if ($env:PSModulePath -match '\\PowerShell\\7') { throw 'Payload validation inherited the PowerShell 7 module path.' }
if ($InstallerVersion -cne 'V2.1.20261223 MO CP') { throw 'Stale installer version.' }
$payloads = @(
    @{ Encoded = $ServerPayloadBase64; Hash = $ServerSha256; Expected = "current server`nVersion 2.1.20261223 MO CP" }
    @{ Encoded = $RuntimePayloadsBase64.AMD64; Hash = $RuntimeHashes.AMD64; Expected = 'amd64' }
    @{ Encoded = $RuntimePayloadsBase64.ARM64; Hash = $RuntimeHashes.ARM64; Expected = 'arm64' }
)
$sha256 = [Security.Cryptography.SHA256]::Create()
try {
    foreach ($payload in $payloads) {
        $bytes = [Convert]::FromBase64String($payload.Encoded)
        $hash = [BitConverter]::ToString($sha256.ComputeHash($bytes)).Replace('-', '')
        if ([Text.Encoding]::ASCII.GetString($bytes) -cne $payload.Expected -or $hash -ne $payload.Hash) {
            throw "Stale payload or hash: $($payload.Expected)"
        }
    }
} finally {
    $sha256.Dispose()
}
'@
$stub = $stub.Replace('<here-string-end>', "'@").Replace("`r`n", "`n")

function Get-ChildItem {
    param($Path, [switch]$CodeSigningCert)
    if ($Path -ne 'Cert:\CurrentUser\My' -or -not $CodeSigningCert) { throw 'Wrong certificate store.' }
    [pscustomobject]@{
        Thumbprint = $thumbprint
        HasPrivateKey = $true
        NotBefore = (Get-Date).AddDays(-1)
        NotAfter = (Get-Date).AddDays(1)
    }
}

function Set-AuthenticodeSignature($LiteralPath, $Certificate, $HashAlgorithm) {
    if ($Certificate.Thumbprint -ne $thumbprint -or $HashAlgorithm -ne 'SHA256') {
        throw 'Unexpected signing parameters.'
    }
    $state.SignCalls++
    [IO.File]::AppendAllText($LiteralPath, "`r`n# mock signature`r`n")
    @{ Status = 'Valid' }
}

function Get-AuthenticodeSignature($LiteralPath) {
    if (-not [IO.File]::ReadAllText($LiteralPath).EndsWith("# mock signature`r`n")) {
        throw 'Verification did not read the signed file.'
    }
    $signerThumbprint = if ($state.FailUninstallerVerification -and (Split-Path -Leaf $LiteralPath) -eq $uninstallerName) {
        'different signer'
    } else {
        $thumbprint
    }
    @{
        Status = 'Valid'
        SignatureType = 'Authenticode'
        SignerCertificate = @{ Thumbprint = $signerThumbprint }
    }
}

function Assert-FailedBuild([string]$ExpectedError) {
    try {
        & $builder -CertificateThumbprint $thumbprint
        throw 'Build unexpectedly succeeded.'
    } catch {
        if ($_.Exception.Message -notlike "$ExpectedError*") { throw }
    }
    $currentHashes = (Get-FileHash -LiteralPath $output, $uninstallerOutput).Hash -join ','
    if ($currentHashes -ne $publishedHashes) {
        throw 'A failed build replaced a published script.'
    }
    if ([IO.Directory]::GetDirectories((Split-Path -Parent $output)).Length) {
        throw 'A failed build left a staging directory.'
    }
}

[void][IO.Directory]::CreateDirectory($runtimeDirectory)
try {
    Copy-Item -LiteralPath (Join-Path (Split-Path -Parent $PSScriptRoot) 'build-installer.ps1') -Destination $builder
    $server = Join-Path $root 'code_mode_server.py'
    [IO.File]::WriteAllText($server, "current server`nVersion 2.1.20261223 MO CP")
    foreach ($architecture in 'amd64', 'arm64') {
        [IO.File]::WriteAllText((Join-Path $runtimeDirectory "python-3.14.10-embed-$architecture.zip"), $architecture)
    }
    [IO.File]::WriteAllText($template, $stub)
    [IO.File]::WriteAllText($uninstallerTemplate, $uninstallerStub)
    $state = @{ SignCalls = 0; FailUninstallerVerification = $false }
    & $builder -CertificateThumbprint $thumbprint
    if ($state.SignCalls -ne 2 -or -not [IO.File]::Exists($output) -or [IO.File]::ReadAllText($template) -ne $stub -or
        [IO.File]::ReadAllText($uninstallerOutput) -ne "$uninstallerStub`r`n# mock signature`r`n" -or
        [IO.File]::ReadAllText($uninstallerTemplate) -ne $uninstallerStub) {
        throw 'Successful build did not publish both signed scripts and preserve the unsigned inputs.'
    }
    $publishedHashes = (Get-FileHash -LiteralPath $output, $uninstallerOutput).Hash -join ','

    [IO.File]::WriteAllText($template, "$stub`nthrow 'injected payload validation failure'")
    Assert-FailedBuild 'Installer payload validation failed'
    if ($state.SignCalls -ne 2) { throw 'The builder tried to sign after failed payload validation.' }

    [IO.File]::WriteAllText($template, $stub)
    [IO.File]::WriteAllText($uninstallerTemplate, 'if (')
    Assert-FailedBuild 'Uninstaller syntax validation failed'
    if ($state.SignCalls -ne 2) { throw 'The builder tried to sign after failed uninstaller syntax validation.' }

    [IO.File]::WriteAllText($template, "$stub`n# revised source")
    [IO.File]::WriteAllText($uninstallerTemplate, "$uninstallerStub`n# revised source")
    $state.FailUninstallerVerification = $true
    Assert-FailedBuild 'Uninstaller signature verification failed'
    if ($state.SignCalls -ne 4) { throw 'The verification test did not reach both signing steps.' }
    [IO.File]::WriteAllText($server, 'unversioned server')
    Assert-FailedBuild 'Expected one server release line'
    if ($state.SignCalls -ne 4) { throw 'The builder tried to sign an unversioned server.' }
    Write-Host 'Release build, validation gates and signature verification gate passed.'
} finally {
    Remove-Item -LiteralPath $root -Recurse -Force
}
