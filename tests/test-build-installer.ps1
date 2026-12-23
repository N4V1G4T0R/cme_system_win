#Requires -Version 5.1
$ErrorActionPreference = 'Stop'
$thumbprint = '0123456789ABCDEF0123456789ABCDEF01234567'
$root = Join-Path ([IO.Path]::GetTempPath()) "code-mode-build-test-$([guid]::NewGuid().ToString('N'))"
$builder = Join-Path $root 'build-installer.ps1'
$template = Join-Path $root 'install-service.ps1'
$runtimeDirectory = Join-Path $root 'vendor\python'
$output = Join-Path $root 'dist\install-service.ps1'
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
    @{
        Status = 'Valid'
        SignatureType = 'Authenticode'
        SignerCertificate = @{ Thumbprint = $state.VerifiedThumbprint }
    }
}

function Assert-FailedBuild([string]$ExpectedError, [string]$PreviousHash) {
    try {
        & $builder -CertificateThumbprint $thumbprint
        throw 'Build unexpectedly succeeded.'
    } catch {
        if ($_.Exception.Message -notlike "$ExpectedError*") { throw }
    }
    if ((Get-FileHash -LiteralPath $output).Hash -ne $PreviousHash) {
        throw 'A failed build replaced the published installer.'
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
    $state = @{ SignCalls = 0; VerifiedThumbprint = $thumbprint }
    & $builder -CertificateThumbprint $thumbprint
    if ($state.SignCalls -ne 1 -or -not [IO.File]::Exists($output) -or [IO.File]::ReadAllText($template) -ne $stub) {
        throw 'Successful build did not publish exactly one signed artifact and preserve its input.'
    }
    $previousHash = (Get-FileHash -LiteralPath $output).Hash

    [IO.File]::WriteAllText($template, "$stub`nthrow 'injected payload validation failure'")
    Assert-FailedBuild 'Installer payload validation failed' $previousHash
    if ($state.SignCalls -ne 1) { throw 'The builder tried to sign after failed payload validation.' }

    [IO.File]::WriteAllText($template, $stub)
    $state.VerifiedThumbprint = 'different signer'
    Assert-FailedBuild 'Installer signature verification failed' $previousHash
    if ($state.SignCalls -ne 2) { throw 'The verification test did not reach signing.' }
    [IO.File]::WriteAllText($server, 'unversioned server')
    Assert-FailedBuild 'Expected one server release line' $previousHash
    if ($state.SignCalls -ne 2) { throw 'The builder tried to sign an unversioned server.' }
    Write-Host 'Installer build, validation gate and signature verification gate passed.'
} finally {
    Remove-Item -LiteralPath $root -Recurse -Force
}
