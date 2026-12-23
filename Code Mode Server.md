# Code Mode Server — OFFLINE EDITION (stdlib only, zero pip installs)

Supported runtime: 64-bit Windows 10/11 or Windows Server 2019+ on x64 or ARM64. The repository includes Python 3.14.10 and its standard library for both architectures; no Python installation, internet, or pip downloads are required.

**The LLM assistant is local on this box** (for example Open WebUI). It connects to this server directly over localhost; no tunnel, cloud or external connectivity is needed.

Uses ONLY the Python standard library: `http.server`, `json` and Win32 APIs through `ctypes`. Windows PowerShell 5.1 is required for local commands.
Endpoint: `http://127.0.0.1:9876/code-mode-server`, or `https://…` when TLS is enabled (see [TLS](#tls-optional-https-and-client-certificates)).

## Deploy (Windows service)

Build the [signed standalone installer](./README.md#build-a-signed-installer)
and deploy the copy from `dist\install-service.ps1`.

The generated offline installer runs the Windows service `code-mode-server` as **LocalSystem**, starts automatically at boot and restarts on failure. Every successful install or update enforces the installer-managed restart policy, replacing existing failure actions. It embeds the server and both Python runtimes, so the installer does not need repository files beside it. From an **elevated** PowerShell prompt in the installer directory:

```powershell
.\install-service.ps1
```

If the execution policy blocks local scripts, use the organization's approved code-signing and execution-policy configuration; do not use an execution-policy bypass. The installer validates the embedded SHA-256 payloads, stages and checks the server and native runtime before switching files, and installs the server with `--service`. The service listens on `0.0.0.0:9876` by default but accepts only loopback callers unless remote sources are explicitly allowed. It requires API-key authentication. The server is **read-only by default** (see [Write access](#write-access)).

The installer generates a unique API key per PC and preserves an existing key and PEM TLS settings. It is idempotent when the installed payload is already current, including checking hashes for sandbox DLL and PYD files after their isolation manifests are removed. Run `.\install-service.ps1 -ValidatePayload` to verify the embedded payload without installing it. For removal, use the [signed uninstaller](./README.md#uninstall), which deletes configuration, keys and logs as well as installed program files.

Day-to-day operation (elevated):

```powershell
Get-Service code-mode-server
Restart-Service code-mode-server          # after editing the parameters file
Get-Content "$env:ProgramData\code-mode-server\logs\code-mode-server.log" -Tail 50
```

The service writes its startup line, request log and errors to `%ProgramData%\code-mode-server\logs\code-mode-server.log`. The log rotates at 10 MB and keeps 3 old files. A configuration error, such as an empty key or an invalid value, stops the service with a service-specific error. The reason is in that log. The installer repairs access to existing logs on each run; if an older installer left a log inaccessible, rerun the updated installer from an elevated prompt. With TLS enabled the installer runs its authenticated smoke test over HTTPS and pins the configured server certificate; it skips the smoke test for mutual TLS (the test cannot present a client certificate) or when the test's local source address is not explicitly allowed. Verify connectivity from an approved client in those cases.

Smoke test from the box (elevated, because the parameters file is admin-only):

```powershell
$key = ((Get-Content "$env:ProgramData\code-mode-server\system_parameters.env") -match '^CODE_MODE_API_KEY=' -replace '^CODE_MODE_API_KEY=', '')
Invoke-RestMethod http://127.0.0.1:9876/code-mode-server -Method Post -ContentType 'application/json' `
  -Headers @{ Authorization = "Bearer $key" } `
  -Body '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","clientInfo":{"name":"test","version":"0"},"capabilities":{}}}'
# expect a result with serverInfo name "code-mode-server"
# without the key (or with a wrong key) you get HTTP 401 {"error":"unauthorized", ...}
```

### Parameters file

`%ProgramData%\code-mode-server\system_parameters.env` holds one `NAME=VALUE` per line, and lines starting with `#` or `;` are comments. Values are literal: one pair of surrounding quotes is removed, and variables such as `%USERPROFILE%` or `$env:X` are not expanded. The service loads the file only in service mode. It refuses to start if anyone other than SYSTEM or Administrators can access the file. Before reading an existing file, the installer checks that its current owner and allowed access entries are limited to SYSTEM and Administrators, then secures its ACL. If another identity previously had access, it tightens the ACL and aborts without applying the file's settings; an administrator should review the file and rerun the installer. The installer preserves existing settings; it preserves existing network settings unless explicit network options are supplied, and rejects a `CODE_MODE_READ_ONLY` or `CODE_MODE_ALLOW_ALL` value other than `true` or `false`. See `system_parameters.env.example` for other options. Restart the service after every change.

### Write access

`CODE_MODE_READ_ONLY` defaults to `true`. To enable writes, explicitly set
`CODE_MODE_READ_ONLY=false` in the parameters file and restart the service.
In read-only mode, `run_command` and `write_file` are absent from the sandbox,
omitted from the tool description and rejected by the service; `system_info`,
`processes`, `network`, `read_file` and `list_directory` remain available. This
setting is independent of `CODE_MODE_ALLOW_ALL`, which only controls the
best-effort destructive-command denylist.

For per-PC Group Policy deployment prerequisites, see the
[GPO client deployment guide](./docs/gpo-client-deployment.md).

### Manual run (debugging)

After installation, `& "$env:ProgramFiles\code-mode-server\python\python.exe" "$env:ProgramFiles\code-mode-server\code_mode_server.py"` (elevated, with `CODE_MODE_API_KEY` etc. set in the process environment) runs the same server in the foreground and uses the installed sandbox runtime. A manual run does not read the parameters file. Stop the service first if it uses the same port.

## Attach to the assistant (local Open WebUI)

In the Open WebUI admin interface: **Tools → MCP Server → Add** (path varies by version, e.g. Workspace → Tools → MCP):

*   Name: `system-access`

*   URL: `http://127.0.0.1:9876/code-mode-server`

*   Auth / Headers: the client must send the key with every request. Either set the **Authorization** header to `Bearer <your-key>`, or set an **X-API-Key** header to `<your-key>`; both are accepted. If your Open WebUI version has an "Extra headers" / "Headers" JSON field, use `{"Authorization":"Bearer <your-key>"}` or `{"X-API-Key":"<your-key>"}`.


The key is the value of `CODE_MODE_API_KEY` in `%ProgramData%\code-mode-server\system_parameters.env`. After adding the server, enable it and its `execute_code` tool for the model, then test in chat: "use execute_code to report this computer's hostname and free disk space". If the call fails with a 401, the header is missing or the key doesn't match the parameters file. Optionally give the model the `code-mode-skill` prompt from this repository.

## Code Mode: the `execute_code` tool

The server offers one MCP tool, `execute_code`, with a single `code` argument containing Python 3 source. Instead of calling one tool per step, the model writes a program that calls the functions below, filters and combines their data, and assigns the answer to `result`. The tool returns JSON: `{"result": ..., "stdout": ..., "stdout_truncated": ..., "api_calls": N}` on success, or `{"error": "<traceback or reason>", ...}` with `isError: true`. The tool description lists the functions enabled by the current policy with their signatures.

Functions return JSON data and raise `ToolError` on failure:

*   `system_info()` — hostname, Windows version, CPU model, logical processors and sampled CPU load, memory, uptime, boot time and fixed disks.
*   `processes(name_filter="", top=20)` — processes by working-set memory (`top` at most 200), with an optional case-insensitive name filter, plus the number of inaccessible processes.
*   `network()` — local IPv4 addresses, per-interface byte counters, listening TCP sockets with the owning process ID, and any sections that could not be read.
*   `read_file(path, max_chars)`, `list_directory(path)` — any local path, or only paths under `CODE_MODE_FILE_ROOTS` when set: UTF-8 text reads and directory listings capped at 500 entries. UNC paths and mapped network drives are rejected.
*   `run_command(command, timeout=60)` — only with `CODE_MODE_READ_ONLY=false`: runs the command as a **Windows PowerShell 5.1** script (`powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File <temp script>`) and returns `exit_code`, `output` (stdout and stderr combined, UTF-8), `truncated` and `timed_out`. The script lives in the service account's (LocalSystem's) temp folder and is deleted afterwards. The command and every process it starts belong to one Windows job object. On timeout or output truncation the whole job is terminated. After a normal exit, processes the command left running keep running, so `Restart-Service code-mode-server` from a command works. Its timeout is also limited by the remaining execution time.
*   `write_file(path, content)` — only with `CODE_MODE_READ_ONLY=false`: creates or overwrites a UTF-8 file with the exact content (no newline translation).

Example program:

```python
info = system_info()
top = processes(top=5)["processes"]
result = {
    "host": info["hostname"],
    "free_gb": {d["root"]: round(d["free_bytes"] / 2**30, 1) for d in info["disks"] if "free_bytes" in d},
    "top_memory": [(p["name"], p["working_set_bytes"] // 2**20) for p in top],
}
```

### Sandbox

Each `execute_code` call starts a fresh interpreter from `%ProgramFiles%\code-mode-server\sandbox-python` in a Less Privileged AppContainer (LPAC) inside a Windows job object:

*   No file, registry or network access of its own: user profiles, `%ProgramData%`, the parameters file and private keys are unreadable, nothing can be written, and sockets cannot be created. LPAC can still read what Windows grants to all such sandboxes, such as `%ProgramFiles%` and `%SystemRoot%`.
*   It cannot start processes (job limit and child-process policy) or open the service process, and its environment contains only `SystemRoot` and `LOCALAPPDATA` (redirected to the sandbox profile), never the API key.
*   It is terminated after `CODE_MODE_CODE_TIMEOUT` seconds and is limited to `CODE_MODE_CODE_MAX_MEMORY_MB` of memory and `CODE_MODE_CODE_MAX_TOOL_CALLS` function calls. `result` and printed output are each limited to `CODE_MODE_MAX_OUTPUT` characters. At most `CODE_MODE_MAX_CONCURRENT_EXECUTIONS` sandboxes run at once.
*   Only the Python standard library that ships with the embedded runtime is available. Function calls travel as JSON lines over the sandbox's standard input and output; the service checks each call against the policy, validates its arguments and fails closed on any malformed message.

The installer prepares the sandbox runtime with `code_mode_server.py --prepare-sandbox-runtime <runtime> <target>`. That step copies the runtime, removes the `ISOLATIONAWARE` Common Controls manifest from its DLL and PYD files (AppContainer processes cannot activate it and would fail to start with `0xC0150002`), grants the sandbox read and execute access, and runs a sandboxed self-test. The modified copies are no longer Authenticode-signed, so WDAC, AppLocker or Smart App Control policies must allow that directory. Preparing also registers the `code-mode-server.sandbox` AppContainer profile for the installing account.

When enabled, `run_command` executes PowerShell with the server's Python directory first on its process PATH. For the installed service this is `%ProgramFiles%\code-mode-server\python`, so `python` resolves to the bundled runtime rather than a Microsoft Store alias. Other PATH entries remain available, and no machine or user PATH is changed. The sandbox itself still cannot start processes.

## TLS (optional): HTTPS and client certificates

TLS is optional and **independent of `CODE_MODE_REQUIRE_LOOPBACK`**: any combination of TLS on/off and loopback-only on/off is allowed. TLS uses the stdlib `ssl` module, so nothing needs installing. You can create certificates with any `openssl` CLI, for example the one shipped with Git for Windows (`C:\Program Files\Git\usr\bin\openssl.exe`).

*   `CODE_MODE_TLS_CERT` + `CODE_MODE_TLS_KEY` set: the server speaks **HTTPS only** (TLS 1.2 or newer). Both unset: plain HTTP. Only one set: the server refuses to start.
*   `CODE_MODE_TLS_CLIENT_CA` set as well: every client must **also** present a certificate signed by that CA (mutual TLS), in addition to the API key.

*   Certificates are loaded at startup. After replacing certificate files at unchanged paths, run `Restart-Service code-mode-server`. The private key must be unencrypted, because the service cannot prompt for a passphrase. Startup refuses a key that anyone other than SYSTEM or Administrators can access.

**Installer handling.** The installer does not create, obtain, import, copy or renew certificates; Windows certificate-store entries and PFX files are unsupported. Before installing or changing TLS paths, securely provision PEM files on each client at local drive paths (UNC paths are rejected), then set the variables below. The installer checks that each configured path is an existing local file; the LocalSystem service needs no extra access grants. PEM parsing and certificate/key matching are checked when the service starts. Never put private keys in SYSVOL/GPO or embed them in the installer.

You can use your own CA or certificates — just point the variables at the PEM files. Otherwise, create a small private CA (elevated PowerShell; `openssl` on `PATH`):

```powershell
New-Item -ItemType Directory -Force "$env:ProgramData\code-mode-server\pki" | Out-Null
Set-Location "$env:ProgramData\code-mode-server\pki"   # inherits the SYSTEM/Administrators-only ACL

# 1) Private CA. Keep ca.key secret; ideally move it off this box afterwards.
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes `
  -keyout ca.key -out ca.crt -days 3650 -subj "/CN=code-mode-server CA" `
  -addext "basicConstraints=critical,CA:TRUE" `
  -addext "keyUsage=critical,keyCertSign,cRLSign"

# 2) Server certificate. subjectAltName MUST list every name/IP that clients
#    put in the URL (add e.g. DNS:mybox.lan,IP:192.168.10.5 for remote access).
@'
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature
extendedKeyUsage=serverAuth
subjectKeyIdentifier=hash
authorityKeyIdentifier=keyid
subjectAltName=IP:127.0.0.1,DNS:localhost
'@ | Set-Content -Encoding ascii server.ext
openssl req -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes `
  -keyout server.key -out server.csr -subj "/CN=code-mode-server"
openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial `
  -days 825 -extfile server.ext -out server.crt

# 3) Optional, for mTLS only: a client certificate.
@'
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature
extendedKeyUsage=clientAuth
subjectKeyIdentifier=hash
authorityKeyIdentifier=keyid
'@ | Set-Content -Encoding ascii client.ext
openssl req -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes `
  -keyout client.key -out client.csr -subj "/CN=open-webui"
openssl x509 -req -in client.csr -CA ca.crt -CAkey ca.key -CAcreateserial `
  -days 825 -extfile client.ext -out client.crt
```

Check that each OpenSSL command succeeded. The server requires the owner and
access entries of `server.key` to be limited to SYSTEM or Administrators. An elevated administrator can still create a file owned by
their individual user account; set the server key's owner to Administrators and
inspect its ACL:

```powershell
icacls.exe "$env:ProgramData\code-mode-server\pki\server.key" /setowner "*S-1-5-32-544"
if ($LASTEXITCODE -ne 0) { throw 'Could not set the server key owner.' }
icacls.exe "$env:ProgramData\code-mode-server\pki\server.key"
```

Ensure the key has no grants to other accounts, including inherited grants.
Protect `ca.key` and `client.key` as well; do not put private keys in the
repository. Clients running without administrator privileges need their own
securely provisioned client certificate and key accessible to their account.

Set these values in the parameters file, then rerun the installer so it can validate the files. It restarts the service when the configuration changes. If you replace certificate contents without changing paths, use `Restart-Service code-mode-server` to reload them.

```
CODE_MODE_TLS_CERT=C:\ProgramData\code-mode-server\pki\server.crt
CODE_MODE_TLS_KEY=C:\ProgramData\code-mode-server\pki\server.key
# optional mTLS:
CODE_MODE_TLS_CLIENT_CA=C:\ProgramData\code-mode-server\pki\ca.crt
```

The startup log line shows `https://…` and `(TLS)` or `(TLS + client certificate REQUIRED)`. Smoke test from an elevated prompt with the Windows `curl.exe` (drop `--cert`/`--key` without mTLS). Piping the body avoids Windows PowerShell 5.1 stripping JSON quotes passed as a native command argument:

```powershell
$key = ((Get-Content "$env:ProgramData\code-mode-server\system_parameters.env") -match '^CODE_MODE_API_KEY=' -replace '^CODE_MODE_API_KEY=', '')
'{"jsonrpc":"2.0","id":1,"method":"ping"}' | curl.exe -s https://127.0.0.1:9876/code-mode-server --cacert C:\ProgramData\code-mode-server\pki\ca.crt `
  --cert C:\ProgramData\code-mode-server\pki\client.crt --key C:\ProgramData\code-mode-server\pki\client.key `
  -X POST -H "Content-Type: application/json" -H "Authorization: Bearer $key" `
  --data-binary '@-'
# expect {"jsonrpc": "2.0", "id": 1, "result": {}}
```

**Open WebUI side.** Change the MCP server URL to `https://127.0.0.1:9876/code-mode-server`; the host must match the certificate's `subjectAltName`. The client must trust your CA. Open WebUI's MCP client is built on `httpx`, which honors `SSL_CERT_FILE`. That variable *replaces* the default trust store, so point it at a bundle containing the public CAs plus yours (for example `certifi`'s `cacert.pem` with `ca.crt` appended). Set it in the Open WebUI process environment.

For mTLS, the client must present `client.crt`/`client.key`. Only enable `CODE_MODE_TLS_CLIENT_CA` if your Open WebUI version, or a TLS proxy in front of it, can send a client certificate. Otherwise its connections fail the handshake, and the service log shows `PEER_DID_NOT_RETURN_A_CERTIFICATE`.

## Security

*   **API-key auth is always required.** Every POST/GET/DELETE to `/code-mode-server` must present the key via `Authorization: Bearer <key>` or `X-API-Key: <key>`; anything else gets a JSON `401`. The comparison is constant-time (`hmac.compare_digest`). The key lives in a file only SYSTEM and Administrators can access. The server refuses to start if `CODE_MODE_API_KEY` is empty; there is no unauthenticated override.
    
*   **In read-write mode, the API key is an administrator credential.** The service runs as LocalSystem. Keep the key secret, restrict callers to loopback where possible, and use TLS and an exact source allowlist for remote access.

*   **Model-written code runs only in the sandbox.** `execute_code` never runs code in the service process; the AppContainer, job object and function relay described under [Sandbox](#sandbox) are the boundary. Code can still consume its CPU, memory and time budget, and can read what Windows grants to all LPAC processes (for example program and system files). The sandbox has been verified on ARM64 Windows under an administrator account; verify `-ValidatePayload` and the installer's `execute_code` smoke test on each new platform, architecture or service account configuration.

*   **Scoped file access.** With `CODE_MODE_FILE_ROOTS` set, every directory from the drive root to the target is opened without delete sharing, and symlinks and junctions are rejected. Path components therefore cannot be renamed or swapped while a file operation runs.

*   **Command-execution limitations.** With write access enabled, best-effort guards block common attempts to modify the program directory, parameters directory, server source, and service registration, but are not a security boundary. No CPU, memory or process limits are applied, and processes a command leaves running after it exits normally can outlive the command.

*   The destructive-command guard is ON by default for `run_command`. It blocks:
    *   deleting a drive root (`Remove-Item C:\ -Recurse`, `rd /s /q C:\`, `del \*`)
    *   `format X:`, `Format-Volume`, `Clear-Disk`, `Initialize-Disk`, `Remove-Partition`, `diskpart`, raw `\\.\PhysicalDriveN` access
    Shutdown, reboot and service restarts remain allowed. `CODE_MODE_ALLOW_ALL=true` disables the destructive-command guard but not the self-modification guard.
    
*   The default bind address `0.0.0.0` listens on all IPv4 interfaces. Use `127.0.0.1` for local client URLs. The server warns on non-loopback binds, even when the source filter permits only loopback callers. To restrict the socket itself to loopback, set `CODE_MODE_HOST=127.0.0.1` and `CODE_MODE_REQUIRE_LOOPBACK=true`. For remote access, restrict both `CODE_MODE_ALLOWED_SOURCES` and Windows Defender Firewall to the intended clients and use TLS.

*   **Optional TLS.** With `CODE_MODE_TLS_CERT`/`CODE_MODE_TLS_KEY` the API key, requests and command output are encrypted in transit (TLS 1.2+), and `CODE_MODE_TLS_CLIENT_CA` adds mandatory client certificates. TLS handshakes run in the per-connection worker thread and are bounded by the 60 s socket timeout. When all handler slots are busy, TLS connections are closed instead of receiving the plaintext 503.
    
*   DoS guards:
    *   command output, `result` and printed output each truncated or rejected at 20,000 chars (`CODE_MODE_MAX_OUTPUT`)
    *   each `execute_code` sandbox limited to `CODE_MODE_CODE_TIMEOUT` seconds, `CODE_MODE_CODE_MAX_MEMORY_MB` and `CODE_MODE_CODE_MAX_TOOL_CALLS`; concurrent sandboxes capped at `CODE_MODE_MAX_CONCURRENT_EXECUTIONS` (default 4)
    *   concurrent `run_command` calls capped at `CODE_MODE_MAX_CONCURRENT_COMMANDS` (default 4)
    *   active HTTP handlers capped at `CODE_MODE_MAX_HTTP_CONNECTIONS` (default 64)
    *   `run_command` timeout capped at 600 s; the command's job object is terminated on timeout or truncation
    *   `read_file` size clamped to `CODE_MODE_MAX_OUTPUT`
    

## Extra env vars

*   `CODE_MODE_HOST` — bind address (default `0.0.0.0`); IPv6 literals such as `::1` are supported.

*   `CODE_MODE_PORT` — listening port; must be an integer from 1 through 65535 (default 9876).

*   `CODE_MODE_ALLOWED_SOURCES` — comma-separated IPv4 or IPv6 addresses or hostnames of callers; CIDR ranges are not accepted. Hostnames are resolved once at startup, with a five-second total limit in service mode. Failures and hostnames not resolved within that limit are logged and skipped; explicit IP addresses remain active. Restart the service to pick up DNS changes or retry failed lookups. If every configured entry fails to resolve, no callers are accepted. If unset or blank, only loopback callers (`127.0.0.1` and `::1`) are accepted. When set, include loopback addresses if local callers are also needed. The service checks the TCP peer address before TLS negotiation; behind a proxy, this is the proxy's address, and forwarded headers are ignored.

*   `CODE_MODE_REQUIRE_LOOPBACK` — defaults to `false` for `0.0.0.0` and `true` for other hosts. When `true`, an omitted host selects `127.0.0.1` and an explicit non-loopback host is rejected, independent of TLS. Setting it to `false` does not disable source filtering.

*   `CODE_MODE_TLS_CERT`, `CODE_MODE_TLS_KEY` — PEM server certificate (chain) and unencrypted private key; set both to serve HTTPS only (default: unset = plain HTTP).

*   `CODE_MODE_TLS_CLIENT_CA` — PEM CA bundle; requires TLS and makes a client certificate signed by it mandatory (mTLS) in addition to the API key (default: unset).
    
*   `CODE_MODE_READ_ONLY=true` — default; withholds `run_command` and `write_file`. Set `false` to enable both.

*   `CODE_MODE_FILE_ROOTS=C:\data;D:\shared` — semicolon-separated roots that restrict `read_file`/`write_file`/`list_directory` (default: unrestricted). The server's own program, configuration and keys stay protected either way.
    
*   `CODE_MODE_MAX_OUTPUT=N` — maximum data characters, from 1 through 1048576 (default 20000). It limits command output, file reads, and the `result` and printed output of each `execute_code` call. Status and error diagnostics can add characters beyond this limit. Serialized responses are separately limited to 1 MiB.

*   `CODE_MODE_MAX_CONCURRENT_COMMANDS=N` — max concurrent `run_command` (default 4; range 1 through 256).

*   `CODE_MODE_CODE_TIMEOUT=N` — seconds before an `execute_code` sandbox is terminated (default 30; range 1 through 300).

*   `CODE_MODE_CODE_MAX_MEMORY_MB=N` — memory limit of each sandbox in MB (default 256; range 1 through 4096).

*   `CODE_MODE_CODE_MAX_TOOL_CALLS=N` — function calls allowed per `execute_code` call (default 200; range 1 through 10000).

*   `CODE_MODE_MAX_CONCURRENT_EXECUTIONS=N` — sandboxes that may run at once (default 4; range 1 through 64); excess calls fail immediately with a retry message.

*   `CODE_MODE_MAX_HTTP_CONNECTIONS=N` — maximum active HTTP handlers, including open SSE streams (default 64; range 1 through 1024; excess connections receive HTTP 503).

## Protocol request/response limits

POST request bodies are limited to 1 MiB. JSON-RPC batches may contain at most 32 requests, and each serialized response body is limited to 1 MiB. Larger batches are rejected before any batch member runs; results exceeding the response limit are replaced with a bounded JSON-RPC error.

## Known issue (fixed in v1.0.1, 2026-06-25)

Open WebUI's MCP client (official Python SDK) sends `Accept: application/json, text/event-stream` on `initialize`. If the server answers that in SSE mode, the client then opens a **GET** stream for server→client messages. An old build answered that GET with `405 Use POST /code-mode-server`. The client's stream task died, and the UI showed "no connection" even though all POSTs returned 200. The fix answers POST in plain JSON when the client accepts JSON, and `do_GET` returns a real SSE stream (stateless, heartbeat-only). If "no connection" recurs, check the service log for `GET /code-mode-server 405`.

## Known issue (fixed in the current build)

An installation failed with `sandbox protocol violation: Failed to find real location of <runtime>\python.exe` during the sandbox self-test. CPython resolves the sandbox executable's real path at start-up; when security software briefly holds the freshly staged, unsigned `python.exe`, that resolution prints a warning to stderr — the same channel that carries the JSON protocol — and the server fails closed on the unexpected line. The sandbox interpreter now starts with `-X pathconfig_warnings=0`, so CPython start-up warnings no longer reach the protocol channel. If the self-test still fails, check the antivirus and application-control logs for the staging directory.

## Code

Code in file code_mode_server.py; Windows service installer in install-service.ps1.
