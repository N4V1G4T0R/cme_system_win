# Code Mode Server for Windows

The server runs as an automatic-start Windows service and gives an AI assistant
system access in Code Mode: it offers a single `execute_code` tool over the MCP
streamable-HTTP protocol.
The model writes a short Python program that calls typed functions such as
`system_info()`, `processes()` and `network()`, filters and summarizes their
data, and returns one `result`. The program runs in an isolated, resource-limited
Windows AppContainer sandbox; the service runs only the functions its policy allows.
The server is **read-only by default**. Set `CODE_MODE_READ_ONLY=false` in the
parameters file to enable `run_command()` and `write_file()`. The generated
installer runs it as LocalSystem. By default it listens on all IPv4 interfaces
but accepts requests only from loopback callers with an API key.
In read-write mode, treat the key as an administrator credential.

## Requirements

- 64-bit Windows 10/11 or Windows Server 2019+, on x64 or ARM64.
- Windows PowerShell 5.1 and administrator privileges.
- The signed standalone `install-service.ps1` generated for the current source. It
  embeds the server and both supported Python runtimes; no neighboring files,
  Python installation, network access, or pip downloads are required.

## Build a signed installer

On the Windows build machine, run from the repository root using
Windows PowerShell 5.1 or PowerShell 7:

```powershell
Get-ChildItem Cert:\CurrentUser\My -CodeSigningCert | Select-Object Subject, Thumbprint, NotAfter
.\build-installer.ps1 -CertificateThumbprint '<thumbprint>'
```

Use an approved code-signing certificate with a private key and a chain
trusted on the build machine. Specify `-CertificateStore LocalMachine` if
that's where the key is installed. Optionally pass
`-TimestampServer <approved-timestamp-url>` to require a timestamp.
Use an approved build shell whose execution policy allows validation of the
locally generated unsigned script. The build does not change execution policy
or certificate trust.

The build refreshes the embedded server and runtime archives, runs
`-ValidatePayload` on the standalone installer, and syntax-checks the uninstaller
without running it. It signs both with SHA-256 and verifies both signatures
before publishing `dist\install-service.ps1` and
`dist\_deinstallation_old_mcp_service.ps1`. The tracked inputs stay unsigned.
Ship only the signed files from `dist` and rebuild after any changes; editing a
signed file invalidates its signature. Target machines must trust the signer.

The build takes the release label from the `Version 1.0.20261222 MO CP` line
in `code_mode_server.py`. To print `V1.0.20261222 MO CP` without installing
or changing the service, run:

```powershell
.\dist\install-service.ps1 -Version
```

## Install

1. Open **Windows PowerShell as Administrator** and change to the directory
   containing the generated signed installer:

   ```powershell
   Set-Location 'C:\path\to\installer'
   ```

2. Install and start the service:

   ```powershell
   .\install-service.ps1
   ```

   If execution policy blocks the script, follow the organization's approved
   code-signing and execution-policy configuration; do not bypass the policy.

3. Check that the service is running:

   ```powershell
   Get-Service code-mode-server
   ```

The installer extracts and validates the embedded program and matching runtime,
prepares and self-tests a sandbox copy of the runtime in
`%ProgramFiles%\code-mode-server\sandbox-python` before switching files, checks that an
authenticated `execute_code` call succeeds, registers automatic startup and failure recovery, and
runs the server as LocalSystem.
When `run_command` is enabled, its PowerShell process puts the server's bundled
Python directory first on its PATH, ahead of any Microsoft Store alias. This
does not change the machine or user PATH.
Each successful installer run resets the service's failure actions to the
installer-managed restart policy, including for an existing service.
It generates a unique API key in
`%ProgramData%\code-mode-server\system_parameters.env` on first install. Existing keys
and PEM TLS settings are preserved. For an existing parameters file, the
installer sets the owner to Administrators and restricts access to SYSTEM and
Administrators before reading it. An existing `CODE_MODE_READ_ONLY` value is
preserved; a missing value defaults to `true` (read-only). If upgrading from a
build that wrote `false` by default, change it to `true` unless you intend to
keep write access. Payload validation, including the sandbox self-test, without
installation is available with `.\install-service.ps1 -ValidatePayload`.
Preparing the sandbox removes a Common Controls manifest that AppContainer
processes cannot load from the copied runtime DLLs, so those copies are no
longer Authenticode-signed; application-control policies (WDAC, AppLocker,
Smart App Control) must allow `%ProgramFiles%\code-mode-server\sandbox-python`.
To remove the service, use the [signed uninstaller](#uninstall).

## Configure and connect

Edit `%ProgramData%\code-mode-server\system_parameters.env` as Administrator. Keep the
generated `CODE_MODE_API_KEY` and add only the settings you need. For example:

```text
CODE_MODE_HOST=0.0.0.0
CODE_MODE_PORT=9876
CODE_MODE_REQUIRE_LOOPBACK=false
CODE_MODE_ALLOWED_SOURCES=127.0.0.1,::1
# Default: withhold run_command and write_file; set false to opt in
CODE_MODE_READ_ONLY=true
```

By default, the service binds to `0.0.0.0:9876` (all IPv4 interfaces), accepts
only loopback callers, and uses **plain HTTP**. An empty source list allows
only loopback callers, not all addresses. Allowed sources are comma-separated IP addresses
or hostnames, not CIDR ranges. The service spends at most five seconds total
resolving hostnames at startup; unresolved and unattempted entries are logged
and skipped. Explicit IP addresses remain active. Restart after changing settings
or DNS records:

```powershell
Restart-Service code-mode-server
```

When the installer is run without network options, it preserves `CODE_MODE_HOST`,
`CODE_MODE_PORT`, `CODE_MODE_REQUIRE_LOOPBACK`, and `CODE_MODE_ALLOWED_SOURCES` from this file;
missing values use the defaults above. Pre-create the file with non-default
settings before a first install if needed. The installer generates a unique
`CODE_MODE_API_KEY` when it is missing or blank. Explicit network options on the
installer command line override the file.

To move an existing installation to the new defaults, apply the network settings
above and restart the service. To bind only to loopback, set `CODE_MODE_HOST=127.0.0.1`
and `CODE_MODE_REQUIRE_LOOPBACK=true`.

`0.0.0.0` is a bind address, not a client destination. Connect a local MCP
client to `http://127.0.0.1:9876/code-mode-server` and send
`Authorization: Bearer <API key>` or `X-API-Key: <API key>` on every request.
For intentional remote access, configure `CODE_MODE_HOST`,
`CODE_MODE_REQUIRE_LOOPBACK=false`, `CODE_MODE_ALLOWED_SOURCES` and the firewall for the
intended clients. Use TLS to protect the API key and traffic.

TLS and optional mutual TLS are configured separately; they are not enabled
by the installer. Follow the [TLS instructions](<./Code Mode Server.md#tls-optional-https-and-client-certificates>)
to create or supply certificates, configure the service, and verify HTTPS.
Clients must trust the server's CA; with mutual TLS they also need a client
certificate and key. Do not put keys or the generated parameters file in Git.

See [the full guide](<./Code Mode Server.md>) and
[parameter examples](./system_parameters.env.example) for all settings,
client setup, security considerations and troubleshooting.

## Deploy with Group Policy

Use a **computer startup script** to install the service as LocalSystem on each
target PC. Test with a pilot OU before linking the GPO to production computers.

### Trust the signed installer

The signed installer must be trusted on target PCs. For a self-signed code
signing certificate, import its **public `.cer` file only** into both machine
certificate stores using Group Policy Management:

1. Edit the computer GPO and go to **Computer Configuration → Policies →
   Windows Settings → Security Settings → Public Key Policies → Trusted Root
   Certification Authorities**. Right-click the store, choose **Import…**, and
   complete the wizard with the signing certificate.
2. Repeat under **Public Key Policies → Trusted Publishers** with the same
   public certificate.

For this project's OEKO signer, use `_cert\OEKO-CodeSigning.cer` and verify its
thumbprint is `C39D7FD03D7BAA792B6790522D1CE3A601597F51`. Never deploy the
private signing key.

To require signatures for PowerShell scripts, configure **Computer
Configuration → Policies → Administrative Templates → Windows Components →
Windows PowerShell → Turn on Script Execution** as **Enabled → Allow only
signed scripts**. This affects all PowerShell scripts covered by the policy;
coordinate with the policy owner, especially if another GPO currently sets the
execution policy. Do not use an execution-policy bypass.

### Configure the startup script

1. Place the generated, signed `dist\install-service.ps1` in a versioned,
   read-only SYSVOL location. Allow target computer accounts to read it and
   restrict write access to deployment administrators.
2. In the GPO, enable **Computer Configuration → Policies → Administrative
   Templates → System → Logon → Always wait for the network at computer startup
   and logon**. Leave **System → Scripts → Run startup scripts asynchronously**
   as **Not Configured** so the installation completes synchronously.
3. Go to **Computer Configuration → Policies → Windows Settings → Scripts
   (Startup/Shutdown) → Startup → PowerShell Scripts**, choose **Add…**, and
   select the installer from SYSVOL. Add only the required script parameters.
   Startup scripts run as the computer's SYSTEM account and must not prompt.

For the default profile, omit network switches: the installer uses
`0.0.0.0:9876`, while allowing only loopback callers. To allow the two remote
clients `10.193.29.1` and `10.193.29.9`, first plan a narrowly scoped inbound
TCP 9876 firewall rule, then use this **Script Parameters** value:

```text
-EnableRemoteAccess -AllowedSourceIPs "10.193.29.1,10.193.29.9"
```

Do not include `-ValidatePayload`; that option validates and exits without
installing. Do not put API keys or private keys in GPO arguments or SYSVOL; the
installer generates a unique API key locally on each PC. The example enables
remote access but does not enable TLS, so use it only on a trusted network or
configure TLS separately.

After policy has applied, reboot a pilot PC and check the service and listener:

```powershell
Get-Service code-mode-server
Get-NetTCPConnection -LocalPort 9876 -State Listen |
    Select-Object LocalAddress, LocalPort, State
```

For full pilot checks and remote-access precautions, see the
[GPO deployment guide](./docs/gpo-client-deployment.md).

## Maintenance

From an elevated PowerShell prompt in the installer directory:

```powershell
# Update the installed payload while retaining configuration.
.\install-service.ps1

# Read the service log.
Get-Content "$env:ProgramData\code-mode-server\logs\code-mode-server.log" -Tail 50
```

## Uninstall

The signed `_deinstallation_old_mcp_service.ps1` is the only uninstaller. It
removes Code Mode Server and older MCP System installations, including their
configuration, keys, logs and sandbox profiles. Back up any data you need.
From the repository root in an elevated PowerShell, preview the cleanup first:

```powershell
.\dist\_deinstallation_old_mcp_service.ps1 -WhatIf
```

If the preview matches what you intend to remove, run the signed script again
without `-WhatIf`. Use the signed copy from `dist`, not the unsigned source
in the repository root.
