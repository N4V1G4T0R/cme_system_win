# Production Code Review Todo

## Iteration 1

### Standards

No findings.

### Spec

No findings.

### Verification

- `python -m unittest test_code_mode_server -q` — passed: 140 tests, 1 skipped.
- `python -m py_compile code_mode_server.py test_code_mode_server.py` — passed.
- `tests\test-build-installer.ps1` — passed build, validation, and signature-verification gates.
- `install-service.ps1` PowerShell parser — passed.
- `git diff --check` — passed.
- Iteration 1: complete-repository Standards and Spec reviews found no actionable findings.

## Iteration 2

### Standards

- [x] `install-service.ps1:82-85` — Remove legacy installer migration support
  - Axis: Standards
  - Category: Maintainability
  - Severity: Low
  - Evidence: `.github/AGENTS.md` says “no legacy handling” and “no legacy support.” The installer imports old product settings, stops/restores the old service, deletes its service/program folder, and retains migration-specific documentation and tests.
  - Risk: Compatibility and cleanup code adds lifecycle behavior outside the current product and may remove an independently managed installation.
  - Required change: Remove old-product configuration import, old-service stop/restore/delete and old-folder cleanup; remove migration-only docs and tests while preserving installation, upgrade and rollback for `code-mode-server`.
  - Implemented: Removed legacy settings import and old-service stop/restore/delete paths; removed migration instructions and converted the migration test into current-configuration default/validation coverage. Existing current-service transaction and rollback code remains unchanged.
  - Verified: Targeted migration-removal and current-upgrade rollback tests pass; the full server suite, installer build gates, parser and diff check pass.

### Spec

No findings.

### Verification

- Standards review: one actionable legacy-handling finding.
- Spec review: no findings.
- Cycle-two local validation passed: 140 tests (1 skipped), Python compilation, installer harness, PowerShell parser, and diff check. Review agents reported execution-policy/module failures in their isolated shells; these were not reproduced with the configured local validation command.
- `python -m unittest test_code_mode_server -q` — passed after implementation: 141 tests, 1 skipped.
- `python -m py_compile code_mode_server.py test_code_mode_server.py` — passed.
- `tests\test-build-installer.ps1` — passed build, payload-validation and signature-verification gates.
- Signed installer rebuild — passed embedded payload validation and native ARM64 sandbox self-test; AMD64 archive/hash verified, not executed.
- `install-service.ps1` PowerShell parser — passed.
- `git diff --check` — passed.
- Iteration 2: removed legacy compatibility/cleanup; no findings remain open.

## Iteration 3

### Standards

- [x] `code_mode_server.py:1035` — Keep scoped-path ancestors pinned during file I/O
  - Axis: Standards
  - Category: Security
  - Severity: Medium
  - Evidence: `_open_scoped_file()` returns a descriptor after releasing the pinned directory handles, while `read_file()`/`write_file()` perform I/O afterward. The guide promises path components cannot be renamed while a file operation runs.
  - Risk: Concurrent path renames may move the opened target outside `CODE_MODE_FILE_ROOTS` during the operation.
  - Required change: Retain ancestor handles until the read/write completes and add a regression test for a concurrent rename during I/O.
  - Implemented: Made `_open_scoped_file()` a context manager that keeps pinned directories open until its file object closes; scoped reads and writes now complete inside that context.
  - Verified: A threaded regression pauses actual read/write calls and confirms the parent directory cannot be renamed until each operation finishes.

### Spec

- [x] `install-service.ps1:9534` — Verify transformed sandbox modules before the idempotent fast path
  - Axis: Spec
  - Category: Reliability
  - Severity: Medium
  - Evidence: `Test-InstalledPayload` skips hashes for every `.dll` and `.pyd` in `sandbox-python`; the deployment spec requires an idempotent fast path only when the installed payload is current.
  - Risk: A corrupted sandbox runtime can be treated as current and remain unrepaired on reinstall.
  - Required change: Validate transformed modules against expected hashes or otherwise verify the complete installed sandbox runtime before reporting it current; add a corruption regression test.
  - Implemented: Installer staging now writes a sidecar containing the architecture, source payload identity, and hashes for every prepared DLL/PYD. The fast path checks the identity, exact module set, each transformed file hash, and the complete installed file set before returning current.
  - Verified: A deterministic PowerShell harness accepts the valid fixture and rejects changed DLLs, changed PYDs, missing sidecars, and malformed sidecars.

### Verification

- Standards review: one actionable scoped-file race finding; prior legacy-handling finding is resolved.
- Spec review: one actionable installed-runtime fast-path finding.
- Cycle-three validation after fixes: `python -m unittest test_code_mode_server -q` — passed, 143 tests (1 skipped); `python -m py_compile code_mode_server.py test_code_mode_server.py` — passed; `tests\test-build-installer.ps1` — passed; signed installer rebuild and native ARM64 payload validation — passed; PowerShell parser — passed; `git diff --check` — passed.

## Iteration 4

### Standards

No findings.

### Spec

- [x] `Code Mode Server.md:193` — Preserve JSON quotes in the PowerShell TLS smoke test
  - Axis: Spec
  - Category: Correctness
  - Severity: Medium
  - Evidence: The guide requires “Windows PowerShell 5.1” for local commands, but its TLS example passed JSON as a native argument whose embedded quotes PowerShell 5.1 strips.
  - Risk: The smoke test sends malformed JSON and reports a false TLS/API failure.
  - Required change: Pass the request body in a way that preserves valid JSON under Windows PowerShell 5.1 and verify the documented ping result.
  - Implemented: Changed the example to pipe the JSON body to `curl.exe --data-binary '@-'`, avoiding native-argument quote handling.
  - Verified: A PowerShell 5.1 regression test extracts the documented body, pipes it through stdin, parses the resulting JSON, and confirms the server returns the documented ping response.

### Verification

- Standards review: no findings.
- Spec review: one TLS smoke-test quoting issue, now resolved.
- `python -m unittest test_code_mode_server -q` — passed, 144 tests (1 skipped).
- `python -m py_compile code_mode_server.py test_code_mode_server.py` — passed.
- `install-service.ps1` PowerShell parser — passed.
- `git diff --check` — passed.

## Iteration 5

### Standards

No findings.

### Spec

- [x] `code_mode_server.py:957` — Reject network-backed paths in file tools
  - Axis: Spec
  - Category: Security
  - Severity: Medium
  - Evidence: The guide limits `read_file` and `list_directory` to “any local path,” but `_safe_path()` accepted UNC paths when roots were unrestricted and did not identify mapped network drives.
  - Risk: File operations could access remote shares using the service account's rights, contrary to the local-path contract.
  - Required change: Reject UNC and mapped network-drive paths in `read_file`, `write_file`, and `list_directory`, both with and without `CODE_MODE_FILE_ROOTS`, before filesystem access.
  - Implemented: `_safe_path()` rejects UNC/device paths lexically and rejects mapped drives identified by `GetDriveTypeW` before applying root checks.
  - Verified: Regression tests cover all three file APIs, both root configurations, UNC paths and mocked remote drive types; protected-path/filesystem handling is not reached. Full suite and signed installer regeneration pass.

### Verification

- Standards review: no findings. Its isolated default test invocation encountered PowerShell execution-policy/module-load errors; these were not reproduced by the configured local validation command.
- `python -m unittest test_code_mode_server -q` — passed after path hardening, 145 tests (1 skipped).
- `python -m py_compile code_mode_server.py test_code_mode_server.py` — passed.
- `tests\test-build-installer.ps1` — passed; signed installer rebuild validates native ARM64 and verifies non-native AMD64 archive/hash.
- PowerShell parser and `git diff --check` — passed.
- Spec review: one local-path contract violation, now resolved.

## Iteration 6

### Standards

No findings.

### Spec

- [x] `install-service.ps1:9827` — Reject mapped drives for TLS files before installation changes
  - Axis: Spec
  - Category: Reliability
  - Severity: Medium
  - Evidence: The guide says TLS files must be at “local drive paths” and the installer checks for an “existing local file,” but drive-letter paths were not checked for mapped-network drive type.
  - Risk: The installer may accept a TLS file visible to the interactive installer but unavailable to the LocalSystem service, causing startup failure after installation begins.
  - Required change: Reject TLS paths on mapped network drives before payload/service/configuration changes, and add a deterministic mapped-drive regression test.
  - Implemented: TLS path validation now checks `DriveInfo.DriveType`; `Assert-ConfiguredTlsFiles` preflights existing settings at the start of installation, before the idempotent check or payload switch.
  - Verified: A PowerShell harness simulates a network drive, confirms it is rejected before the TLS file existence check, accepts the local-drive path control, and asserts preflight ordering.

### Verification

- Standards review: no findings. Its isolated default test invocation encountered PowerShell execution-policy/module-load errors; these were not reproduced by the configured local validation command.
- Spec review: one mapped-drive TLS path issue, now resolved.
- `python -m unittest test_code_mode_server -q` — passed, 146 tests (1 skipped).
- `python -m py_compile code_mode_server.py test_code_mode_server.py` — passed.
- `tests\test-build-installer.ps1` — passed; signed installer rebuild validates native ARM64 and verifies non-native AMD64 archive/hash.
- PowerShell parser and `git diff --check` — passed.

## Iteration 7

### Standards

- [x] `install-service.ps1:9867` — Validate all installer-managed settings before changing service state
  - Axis: Standards
  - Category: Reliability
  - Severity: Medium
  - Evidence: The preflight previously checked only TLS paths; `CODE_MODE_PORT` and boolean settings were validated later by `Ensure-Parameters`, after the idempotent branch or payload switch.
  - Risk: Invalid settings could stop a running service or leave a replaced payload unable to restart.
  - Required change: Validate existing network, boolean, and TLS settings before either installation path; add tests confirming invalid settings are rejected before service/payload changes.
  - Implemented: Preflight now validates the existing network settings and non-empty read-only/destructive-guard booleans before the current-payload branch or transactional switch.
  - Verified: PowerShell harness rejects invalid port/read-only and incomplete TLS values, rejects mapped TLS drives before file checks, and confirms preflight runs before the fast path and payload switch.

### Spec

- [x] `install-service.ps1:9851` — Do not trust parameters read under an insecure ACL
  - Axis: Spec
  - Category: Security
  - Severity: High
  - Evidence: README requires the installer to restrict the parameters-file owner and access before reading. The prior TLS preflight parsed the existing file before ACL repair, allowing untrusted settings to be applied to the LocalSystem service.
  - Risk: A known API key and `CODE_MODE_READ_ONLY=false` written by another account could be installed as trusted configuration.
  - Required change: Check the existing file's owner and allow ACEs, secure its ACL before parsing, and refuse to consume settings from a file previously accessible to other identities; add regression coverage.
  - Implemented: Preflight checks the file ACL before and after securing the configuration directory; it repairs the file ACL and aborts without reading settings if any allowed identity other than SYSTEM or Administrators was present.
  - Verified: A PowerShell harness simulates an unauthorized Users ACE and confirms the file ACL is restricted but no content is read; the secure ACL case confirms repair precedes parsing.

### Verification

- Cycle-seven reviews: one Standards and one Spec finding, both addressed.
- `python -m unittest test_code_mode_server -q` — passed, 146 tests (1 skipped).
- `python -m py_compile code_mode_server.py test_code_mode_server.py` — passed.
- `tests\test-build-installer.ps1` — passed; signed installer rebuild validates native ARM64 and verifies non-native AMD64 archive/hash.
- PowerShell parser and `git diff --check` — passed.

## Iteration 8

### Standards

No findings.

### Spec

No findings.

### Verification

- `python -m unittest test_code_mode_server -q` — passed, 146 tests (1 skipped).
- `python -m py_compile code_mode_server.py test_code_mode_server.py` — passed.
- Final `dist\install-service.ps1` Authenticode signature — valid; signer thumbprint matches `169B8F04E6AA8592E1A8B92E1A2ECF6564B8C68F`.
- `git diff --check` — passed.
- Installer build-gate harness, PowerShell parse, and signed offline rebuild — passed in cycle seven; no installer changes since that validation.
