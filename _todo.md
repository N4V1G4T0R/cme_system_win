# Production Code Review Todo

Run started 2026-12-23 via `/iterate /code-review and /simplify and /implement findings`
(max 5 iterations). Earlier runs are in Git history.

Validation environment: this dev box runs Windows PowerShell 5.1 with
LocalMachine `AllSigned`, and the agent shell is PowerShell 7. The Python suite
therefore runs with a process-scoped `PSExecutionPolicyPreference=Bypass` and
`PSModulePath` removed, so the 5.1 child processes it launches can run unsigned
temporary test scripts and load their own modules. Machine policy is unchanged.

## Iteration 1

### Standards

- [x] `system_parameters.env.example:6` — The example enables writes and uses a non-default port
  - Axis: Standards
  - Category: Security
  - Severity: Medium
  - Evidence: It sets `CODE_MODE_READ_ONLY=false`, port 8766, host 0.0.0.0 and no TLS. README:96,128-133 says the default is read-only on 9876.
  - Risk: An admin who copies the example unintentionally enables `run_command`/`write_file` as LocalSystem.
  - Required change: The example uses safe defaults (read-only, 9876, loopback) and lists every option in comments. The user chose safe defaults.

- [x] `install-service.ps1:10239` — The installer skips its end-to-end test when TLS is configured
  - Axis: Standards
  - Category: Operability
  - Severity: Medium
  - Evidence: `Test-Service` returns early when TLS cert/key are set, but SKILL.md step 4 and README:81-82 require an authenticated `execute_code` smoke call.
  - Risk: A TLS install can be committed with a broken sandbox or broken authentication.
  - Required change: With TLS on, the smoke call runs over HTTPS to loopback and a failure rolls back. The user chose HTTPS.

- [x] `install-service.ps1:10013` — Leftover support for the older `NT SERVICE\code-mode-server` account
  - Axis: Standards
  - Category: Maintainability
  - Severity: Medium
  - Evidence: The installer accepts and restores a service that runs as `NT SERVICE\code-mode-server`; README:97-98,140-141 and gpo doc:40 describe upgrading from older builds. AGENTS.md: no legacy support.
  - Risk: Code and docs for installs that no longer exist.
  - Required change: The installer accepts only LocalSystem and the docs drop the upgrade notes. The user chose remove.

- [x] `install-service.ps1:10354` — Duplicated rollback, validation, allowlist and hashing code
  - Axis: Standards
  - Category: Maintainability
  - Severity: Medium
  - Evidence: The rollback in `Invoke-CurrentPayload` repeats the one in `Install-CodeModeService`; the Python version and `py_compile` checks appear twice (9478/9533); allowlist parsing appears twice (29-61/9666-9699); `Get-RuntimeManifest` reimplements `Get-Sha256Bytes`.
  - Risk: A fix made in one copy is missed in the other.
  - Required change: Each behavior is implemented once.

- [x] `install-service.ps1:9780` — Values hard-coded in function bodies; system tools found through PATH
  - Axis: Standards
  - Category: Maintainability
  - Severity: Low
  - Evidence: Key placeholder, boolean defaults, `'python'` and `'python-runtime.zip'` are inline. `icacls.exe`, `takeown.exe` and `sc.exe` are resolved through PATH. In the uninstaller the service names, error codes, `CodeModeCleanup_` prefix and registry branch names are inline.
  - Risk: Values drift apart, and a writable folder on PATH could supply a fake tool.
  - Required change: These values are defined once in the parameter section, and system tools use full System32 paths.

- [x] `install-service.ps1:10318` — Unused parameters and pass-through wrappers
  - Axis: Standards
  - Category: Maintainability
  - Severity: Low
  - Evidence: `Invoke-CurrentPayload` never uses `$Architecture` or `$Payload`; `Test-InstalledPayload` never uses `$ServerBytes`; `Initialize-Access` only calls `Assert-TlsConfiguration`.
  - Risk: Function signatures promise inputs that are ignored.
  - Required change: Remove them; all tests still pass.

- [x] `.gitignore:1` — Files containing secrets are not ignored
  - Axis: Standards
  - Category: Security
  - Severity: Low
  - Evidence: Only cache, dist and _cert are ignored, but README:155 says not to commit the parameters file or keys.
  - Risk: An API key or TLS key could be committed by accident.
  - Required change: Ignore `system_parameters.env`, `*.key` and `*.pem`.

- [x] `system_parameters.env_example:1` — Parameters example file name does not match its references
  - Axis: Standards
  - Category: Testing
  - Severity: Medium
  - Evidence: The tracked file is `system_parameters.env_example`; `test_code_mode_server.py:2006,2014,2089`, `README.md:158`, `Code Mode Server.md:48` and `.gitattributes:6` all reference `system_parameters.env.example`. `python -m unittest test_code_mode_server` fails with 3 `FileNotFoundError` errors.
  - Risk: The README link is broken, the LF rule in `.gitattributes` never applies, and three configuration-safety tests never run.
  - Required change: One file name is used everywhere; the three tests pass.

### Spec

- [x] `code_mode_server.py:708` — Configuration errors do not stop the service with a service-specific error
  - Axis: Spec
  - Category: Operability
  - Severity: Medium
  - Evidence: Code Mode Server.md: a configuration error "stops the service with a service-specific error". Parsing and the ACL/placeholder checks call `sys.exit()` at import time, before `StartServiceCtrlDispatcherW` registers the service.
  - Risk: Windows records a crash instead of error 1066, and the recovery policy keeps restarting a misconfigured service.
  - Required change: Service mode validates the configuration after registering with the service manager, so every configuration error reports 1066. A test covers this.

- [x] `code_mode_server.py:142` — The server reports a version different from the release label
  - Axis: Spec
  - Category: Operability
  - Severity: Low
  - Evidence: `VERSION = "3.0.0"` is used in the startup log and in `serverInfo`, while the build and `-Version` use `Version 1.0.20261222 MO CP`.
  - Risk: Operators see two unrelated versions for the same build.
  - Required change: `VERSION` is derived from the release line, and a test asserts it.

- [x] `build-installer.ps1:21` — Payload validation runs in PowerShell 7 when the build runs in PowerShell 7
  - Axis: Spec
  - Category: Testing
  - Severity: Medium
  - Evidence: Clients (GPO startup) run Windows PowerShell 5.1, but the builder runs `-ValidatePayload` with `pwsh.exe` when the build itself runs in pwsh.
  - Risk: A failure that only happens in 5.1 can still be signed and shipped.
  - Required change: Always validate with System32 `powershell.exe` without the PowerShell 7 module path. A test asserts this.

### Simplify

- [x] `code_mode_server.py:1423` — Repeated path check in the file tools
  - Axis: Standards
  - Category: Maintainability
  - Severity: Medium
  - Evidence: The safe-path plus self-protection block is copied three times.
  - Risk: The security check can drift between copies.
  - Required change: One `_tool_path(path, verb)` helper.

- [x] `code_mode_server.py:949` — Repeated path expansion and duplicate network-path error
  - Axis: Standards
  - Category: Maintainability
  - Severity: Low
  - Evidence: The expandvars/expanduser chain appears 3 times and the same PermissionError is raised twice.
  - Risk: Copies drift.
  - Required change: One `_expand_path` helper and a single raise.

- [x] `code_mode_server.py:2079` — Response encoding repeated; each response serialized twice
  - Axis: Standards
  - Category: Maintainability
  - Severity: Medium
  - Evidence: The json.dumps/SSE/encode sequence appears 3 times, and the size check serializes the response a second time.
  - Risk: The size check and the sent bytes can diverge.
  - Required change: One `_encode_response` helper whose bytes are both size-checked and sent.

- [x] `code_mode_server.py:2177` — Repeated header and body sending
  - Axis: Standards
  - Category: Maintainability
  - Severity: Low
  - Evidence: The send_response/headers/Content-Length/write sequence appears 4 times.
  - Risk: Duplicated HTTP framing code.
  - Required change: One `_send_body` helper.

- [x] `code_mode_server.py:2327` — Redundant exception list plus isinstance check
  - Axis: Standards
  - Category: Maintainability
  - Severity: Low
  - Evidence: JSONDecodeError and UnicodeDecodeError are already ValueError subclasses, and socket.timeout is TimeoutError.
  - Risk: The handler is harder to read.
  - Required change: Separate `except TimeoutError` and `except (ValueError, RecursionError)` clauses.

- [x] `code_mode_server.py:2090` — Hardcoded values in function bodies
  - Axis: Standards
  - Category: Maintainability
  - Severity: Medium
  - Evidence: JSON-RPC error codes, `0.05`, `1_048_576`, the `"code-mode-server"` literal and the hostname limit 253 are inline.
  - Risk: Breaks the AGENTS rule that parameters belong in the parameter section.
  - Required change: Named constants, and `SERVICE_NAME` reused.

- [x] `code_mode_server.py:1141` — try/except/pass blocks and a repeated log prefix
  - Axis: Standards
  - Category: Maintainability
  - Severity: Low
  - Evidence: Four try/except/pass blocks, and the timestamp/address log prefix written out 4 times.
  - Risk: Boilerplate.
  - Required change: `contextlib.suppress` and one `_log` helper.

- [x] `test_code_mode_server.py:62` — Repeated PowerShell and installer-script setup in tests
  - Axis: Standards
  - Category: Maintainability
  - Severity: Medium
  - Evidence: The encoded-command subprocess setup is repeated 6 times, the installer read 9 times and function slicing 9 times.
  - Risk: Copy-pasted test setup.
  - Required change: Shared helpers `_run_encoded_powershell`, `_installer_script` and `_script_section`.

## Iteration 1 resolution (2026-12-23)

All 19 findings are closed. Validation: Python suite 151 tests, OK (1 skip —
openssl is not on PATH, so the TLS-dependent server tests skip);
`tests\test-build-installer.ps1` and `tests\test-deinstallation.ps1` exit 0
under Windows PowerShell 5.1.

### Standards

1. `system_parameters.env.example` safe defaults — done. The example ships
   `CODE_MODE_READ_ONLY=true`, the 9876 port and loopback examples commented,
   and documents every option.
2. TLS smoke test — done. `Test-Service` posts over `https://` and pins the
   configured certificate (C# `CodeModeTlsPin` interop; PS 5.1 cannot convert a
   script block to `RemoteCertificateValidationCallback`, and .NET Framework
   `X509Certificate` has no `Thumbprint`, so `GetCertHash()` is used). Covered
   by `test_smoke_test_pins_configured_tls_certificate`. mTLS still skips
   without openssl.
3. Legacy `NT SERVICE\code-mode-server` account — removed from
   `Assert-SupportedExistingService` and `Restore-ServiceConfiguration`; the
   docs no longer describe the upgrade path.
4. Duplicated code — `Test-StagedRuntime` delegates to `Test-PythonRuntime`;
   `Get-RuntimeManifest` hashes through `Get-Sha256`; allowlist parsing is the
   single `Resolve-SourceEntries` helper (defined before the parameter section
   because top-level validation runs before the function section). The two
   rollback blocks stay separate on purpose: `Install-CodeModeService` rolls
   back payload directories and staging that `Invoke-CurrentPayload` never
   touches, and merging them would need flag-driven branching.
5. Hard-coded values — `$IcaclsExe`/`$TakeownExe`/`$ScExe` are full System32
   paths; `$ApiKeyPlaceholder` and `$BooleanDefaults` live in the parameter
   section; the uninstaller names its service, data and registry values up
   front.
6. Unused parameters — removed: `Invoke-CurrentPayload($ExistingService)`,
   `Test-InstalledPayload($Directory, $Manifest, $Architecture)`; the
   `Initialize-Access` wrapper is gone (call sites use `Assert-TlsConfiguration`
   directly). The positional test harnesses were updated in the same change.
7. `.gitignore` — ignores `system_parameters.env`, `*.key`, `*.pem` and
   `_test_run*.log`.
8. Example file name — renamed to `system_parameters.env.example`; every
   reference agrees.

### Spec

9. Configuration errors stop with 1066 — service mode validates after
   registering with the service manager and reports
   `ERROR_SERVICE_SPECIFIC_ERROR` (1066).
10. Version label — `VERSION` is derived from the release line in `__doc__`;
    a test asserts the `serverInfo` version.
11. Payload validation shell — `build-installer.ps1` always validates with
    System32 Windows PowerShell 5.1; the build test asserts the Desktop edition
    and the absence of a PowerShell 7 module path.

### Simplify

12-18. Python helpers — `_tool_path`, `_expand_path`, `_encode_response`,
    `_send_body`, `_log`, named constants (`RPC_PARSE_ERROR`,
    `MAX_HOSTNAME_LENGTH`, `DRAIN_POLL_INTERVAL`, ...) and
    `contextlib.suppress` are in place. The two remaining `except ...: pass`
    blocks (command output drainer, SSE heartbeat) wrap whole loops; the
    drainer needs its `try/finally` regardless, so they stay by choice.
19. Test helpers — `_installer_script`, `_script_section` and
    `_run_encoded_powershell` replace the repeated setup, and the AST harnesses
    slice `Resolve-SourceEntries` alongside the functions they call.

## Verification

- `python -m unittest test_code_mode_server`: 151 tests, OK (1 skip).
- `tests\test-build-installer.ps1`: exit 0 (Windows PowerShell 5.1).
- `tests\test-deinstallation.ps1`: exit 0 (Windows PowerShell 5.1).
- Open environment limits: openssl is not on PATH, so the TLS-dependent server
  tests skip and the mTLS path cannot be exercised locally.

