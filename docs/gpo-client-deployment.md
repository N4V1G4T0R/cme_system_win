# GPO deployment to client PCs

This guide covers installing one Code Mode Server endpoint on each client PC through a
computer startup GPO. The service listens on `0.0.0.0:9876` (all IPv4 interfaces)
but accepts only loopback callers by default. An optional remote
profile is described below; it requires an explicit source allowlist and a
scoped Windows Firewall rule. The default port is `9876` (`CODE_MODE_PORT=9876`), so
the local endpoint is `http://127.0.0.1:9876/code-mode-server`, or
`https://localhost:9876/code-mode-server` when TLS is enabled. `CODE_MODE_PORT` can be
overridden if needed; keep the GPO configuration and client URL aligned. When
the installer is run without network options, it reads listener settings from
`%ProgramData%\code-mode-server\system_parameters.env` and preserves existing settings.
To restrict the listener itself to loopback, pre-create that file with
`CODE_MODE_HOST=127.0.0.1` and `CODE_MODE_REQUIRE_LOOPBACK=true`.

## Readiness requirements

Deploy only the generated, self-contained `install-service.ps1`; it embeds the
current server and both supported Python runtime archives. It must not depend
on adjacent files, network access, or a client-side Python installation. The
installer runs the server as LocalSystem. It is read-only by default:
`run_command` and `write_file` are only enabled if the local parameters
file sets `CODE_MODE_READ_ONLY=false`. Validate it with the
[build-offline-installer skill](../.github/skills/build-offline-installer/SKILL.md)
before publishing each update. Verify that the generated installer:

- contains the current server and both supported Python runtime archives;
- needs no neighboring files, downloads, or client-side developer tools;
- withholds `run_command` and `write_file` when `CODE_MODE_READ_ONLY=true`;
- restricts file functions to `CODE_MODE_FILE_ROOTS` when that value is set;
- prepares its `execute_code` sandbox runtime and passes the sandbox self-test
  (`-ValidatePayload` runs it without installing);
- creates a unique API key per PC and preserves an existing `CODE_MODE_READ_ONLY`
  value (default `true`); and
- is idempotent, returning quickly when the installed payload is already current.

The GPO startup process runs with administrative rights to install the service.
The configuration, logs and PEM TLS material are accessible only to SYSTEM and
Administrators. If write access is explicitly enabled, treat each PC's API key
as an administrator credential. When upgrading from a build that wrote `false`
by default, change that value to `true` unless writes are intended.

Model-written code runs in an AppContainer sandbox from
`%ProgramFiles%\code-mode-server\sandbox-python`. Preparing that runtime removes a
manifest resource from its DLL and PYD copies, which invalidates their
Authenticode signatures. Where WDAC, AppLocker or Smart App Control enforce
code integrity, allow that directory by path or hash before deployment, or the
installer's sandbox self-test fails and the update is not applied.

## Optional remote access without TLS

Remote access is opt-in through the protected local parameters file. HTTP does
not encrypt the API key or requests, so use this only on a trusted network and
keep the firewall source scope narrow. The central MCP host must be provisioned
with each PC's unique API key through an approved secret-management process; do
not put keys in SYSVOL or a shared GPO.

This remote example overrides the default port with `8766`. Before a first install, create
`%ProgramData%\code-mode-server\system_parameters.env` with these non-secret settings:

```text
CODE_MODE_HOST=0.0.0.0
CODE_MODE_PORT=8766
CODE_MODE_REQUIRE_LOOPBACK=false
CODE_MODE_ALLOWED_SOURCES=10.193.29.9
# Read-only by default
CODE_MODE_READ_ONLY=true
```

The installer generates a unique `CODE_MODE_API_KEY` if it is absent or blank, then
restricts the file ACL. For GPO deployment, deliver only these non-secret
settings to the local path before the startup installer runs; use a create-only
file preference so an existing per-device API key is not overwritten. Leave
the key out of SYSVOL. Run the installer without network options:

```powershell
.\install-service.ps1
```

The installer adds loopback addresses to the source allowlist for its local
health check. `0.0.0.0` is a bind address, not a client destination. Configure
the central MCP host to call `http://<client-hostname>:8766/code-mode-server`; the
hostname must resolve to the client's IPv4 address. Explicit installer network
options remain available as one-time overrides, but the local parameters file
is authoritative when they are omitted.

Deploy a matching inbound rule through the client-computer GPO:

1. Under **Computer Configuration > Policies > Windows Settings > Security
   Settings > Windows Defender Firewall with Advanced Security > Inbound
   Rules**, create a **Port** rule for TCP local port `8766`.
2. Allow the connection on the **Domain** profile only. In **Scope**, restrict
   remote IP addresses to `10.193.29.9`.
3. Check that no existing broader rule permits inbound connections to this
   port or to the bundled Python executable. This scoped rule does not narrow
   any other allow rule.

Do not broaden either allowlist to `10.193.29.0/24` unless access from every
host in that subnet is intended. `CODE_MODE_ALLOWED_SOURCES` accepts IP addresses or
hostnames, not CIDR ranges. Hostnames are resolved at startup; failed lookups
are logged and skipped until the service is restarted. Firewall rules still
need the appropriate source IPs. Enable TLS before using this over an untrusted
network.

## Optional TLS setup with AD CS

TLS is deferred for the initial GPO rollout. Leave `CODE_MODE_TLS_CERT`,
`CODE_MODE_TLS_KEY`, and `CODE_MODE_TLS_CLIENT_CA` unset. HTTP does not encrypt the API key
or requests. For loopback-only mode, use a local MCP client; for the explicitly
scoped remote profile, follow the firewall and source-allowlist requirements
above. The following TLS procedure is for a later phase.

The server loads a PEM certificate chain and an unencrypted PEM private key; it
does not load a certificate directly from the Windows certificate store. Use
one certificate and unique private key per PC:

1. Have the AD CS administrator issue a server-authentication certificate
   whose Subject Alternative Name contains `DNS:localhost` and
   `IP:127.0.0.1`. Restrict enrollment to the target computer group. Do not use
   a template that lets untrusted requesters choose arbitrary SAN values.
2. Use an approved per-device process that keeps the private key on that PC
   and produces `server.crt` (PEM chain) and `server.key` (PEM private key)
   locally. Do not put private keys in SYSVOL, the installer, or a shared GPO
   file.
3. If AD CS auto-enrollment only puts the certificate in the Windows
   certificate store, provide and validate a secure local conversion step
   before rollout. The current server cannot consume the store directly. Do
   not silently fall back to HTTP if PEM provisioning fails.
4. Use Group Policy to install the public root CA certificate under **Computer
   Configuration → Policies → Windows Settings → Security Settings → Public
   Key Policies → Trusted Root Certification Authorities**. Install
   intermediate CA certificates in **Intermediate Certification Authorities**
   if the chain requires them.
5. Store each machine's PEM files under `%ProgramData%\code-mode-server\pki`. The private
   key must be unencrypted and readable only by SYSTEM and Administrators; the service cannot prompt for a passphrase.
6. Configure the service with `CODE_MODE_TLS_CERT` and `CODE_MODE_TLS_KEY` pointing at
   those per-PC paths. `CODE_MODE_TLS_CLIENT_CA` is optional and should only be set
   if the local MCP client can present a client certificate. API-key
   authentication remains required with or without mutual TLS.

The endpoint should use settings equivalent to the following:

```text
CODE_MODE_HOST=127.0.0.1
CODE_MODE_PORT=9876
CODE_MODE_REQUIRE_LOOPBACK=true
CODE_MODE_READ_ONLY=true
CODE_MODE_TLS_CERT=C:\ProgramData\code-mode-server\pki\server.crt
CODE_MODE_TLS_KEY=C:\ProgramData\code-mode-server\pki\server.key
```

The installer must generate the API key separately on each PC; never add a
shared `CODE_MODE_API_KEY` to the GPO. Make the local MCP client trust the issuing
CA. Some Python clients use their own CA bundle rather than the Windows
certificate store; configure that client trust separately as described in the
TLS section of the [main server guide](../Code%20Mode%20Server.md#tls-optional-https-and-client-certificates).

TLS and loopback are independent. Do not set `CODE_MODE_REQUIRE_LOOPBACK=false` or
change the bind address during this phase. When remote connectivity is designed
later, reassess certificate names, client authentication, source allowlists,
and firewall rules rather than reusing the loopback configuration blindly.

## Sign the installer

Use the [signed installer build](../README.md#build-a-signed-installer) from
the repository root, on the Windows machine and account that can access the
approved signing key. The build fails if the signer is not trusted on that
machine.

```powershell
$thumbprint = '<approved signing certificate thumbprint>'
.\build-installer.ps1 -CertificateThumbprint $thumbprint
```

After the build succeeds, export only the public certificate for a
self-signed pilot signer:

```powershell
$certificate = Get-Item -LiteralPath "Cert:\CurrentUser\My\$thumbprint" -ErrorAction Stop
Export-Certificate -Cert $certificate -FilePath "$env:TEMP\code-mode-server-code-signing.cer"
```

Publish `dist\install-service.ps1` only after the current build succeeds.
Before deployment, `Get-AuthenticodeSignature` should report `Valid` on a
pilot client and show the approved signer. Never export or distribute the
private key. Without a timestamp, plan to rotate the certificate and rebuild
before it expires.

## Prepare the GPO

1. For a self-signed pilot signer, in GPMC import the exported public
   certificate under **Computer Configuration > Policies > Windows Settings >
   Security Settings > Public Key Policies > Trusted Root Certification
   Authorities**, and repeat under **Trusted Publishers**. For a CA-issued
   signer, deploy its approved CA chain and publisher trust as required.
   Set PowerShell execution policy at **Computer Configuration > Policies >
   Administrative Templates > Windows Components > Windows PowerShell > Turn
   on Script Execution** to **Allow only signed scripts**. Confirm these
   policies have applied before the startup script runs. Do not use an
   execution-policy bypass.
2. Put the single signed installer in a versioned, read-only SYSVOL location.
   Give target computer accounts read access and restrict write access to the
   deployment administrators. Do not store API keys or TLS private keys there.
3. Create a pilot computer group and a test workstation OU. Link a dedicated
   computer GPO to that OU and security-filter it to the pilot group first.
4. In the GPO, enable **Always wait for the network at computer startup and
   logon** so SYSVOL is available before the startup script runs.
5. Add the installer under **Computer Configuration → Policies → Windows
   Settings → Scripts (Startup/Shutdown) → Startup → PowerShell Scripts**.
   Startup scripts run as the computer/SYSTEM context, so the installer must be
   non-interactive.
6. TLS is deferred: do not configure PEM paths or set any `CODE_MODE_TLS_*`
   parameters. Use the loopback HTTP URL for the default profile, or the
   tightly scoped remote URL only when the remote profile and firewall rule
   above are configured. Do not put a common API key or private key in the GPO. The installer generates
   a unique API key locally.
7. For the default local-caller profile, leave Windows Defender Firewall
   unchanged. For remote access, deploy only the narrowly scoped rule described
   above; do not enable a broad inbound rule.

## Pilot and verification

Use the test OU before linking the GPO to production workstation OUs. Reboot a
pilot PC to run the startup script, then verify:

```powershell
Get-Service code-mode-server
Get-CimInstance Win32_Service -Filter "Name='code-mode-server'" |
    Select-Object Name, State, StartName
Get-Content "$env:ProgramData\code-mode-server\logs\code-mode-server.log" -Tail 30
Get-NetTCPConnection -LocalPort 9876 -State Listen |
    Select-Object LocalAddress, LocalPort, State
```

Confirm the service is running as `LocalSystem` and the
log shows the intended bind address (`0.0.0.0:9876` by default). For the remote
example, use `-LocalPort 8766` instead and verify the listener is on
`0.0.0.0:8766`, then make an authenticated `ping` request from the
approved central host to `http://<client-hostname>:8766/code-mode-server`. For TLS
mode, use a client that trusts the issuing CA and the configured HTTPS URL.
Call `tools/list` and confirm that `execute_code` is the only tool. Then call
`execute_code` with `result = system_info()["hostname"]` and confirm `isError`
is false. With the default read-only policy, `run_command` and `write_file`
must not appear in the tool description, and calling either fails with a
`NameError`. Calls to any other tool name must be
rejected. Do not print or log the API key while testing.

After the pilot passes on each supported Windows architecture, expand the GPO
security filter gradually. For updates, publish a newly signed installer and
allow its payload hash/version check to apply the update. For removal, use the
[signed uninstaller](../README.md#uninstall), which deletes configuration,
keys and logs. Unlinking the GPO alone does not remove an installed Windows
service.

## Central host setup

This guide configures client endpoints, not the central MCP host. The central
host still needs a securely provisioned per-client API key and a client
connection entry using each workstation's hostname and configured port.
