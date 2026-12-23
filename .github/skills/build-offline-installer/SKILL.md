---
name: build-offline-installer
description: 'Build and validate the offline Windows installer and standalone uninstaller for Code Mode Server. Always sign and verify both deployment copies.'
argument-hint: 'Optional approved signer thumbprint (default: OEKO Code Signing)'
user-invocable: true
disable-model-invocation: true
---

# Build Offline Code Mode Server Installer

Every invocation must produce freshly signed and verified
`dist\install-service.ps1` and `dist\_deinstallation_old_mcp_service.ps1`, or
report a failed build. Never deliver the unsigned inputs or present a previous
build as the result.

## Required boundaries

- The delivered installer must be the only file needed on a client. It must
  contain the current server source and both supported bundled Python runtimes.
  It must not read source files, archives, templates, or configuration from
  `$PSScriptRoot` or the network during installation.
- Build the Code Mode Server service. Its only tool is `execute_code`, which
  runs model-written Python in the AppContainer sandbox and relays calls to the
  API functions. The service runs as LocalSystem and is read-only by default.
  Unless the parameters file sets `CODE_MODE_READ_ONLY=false`, `run_command` and
  `write_file` must be absent from the sandbox and from the `execute_code`
  description, and the service must reject relayed calls to them.
- File functions are unrestricted unless `CODE_MODE_FILE_ROOTS` is set; the
  server's own program, configuration and keys stay protected.
- Keep authentication mandatory, generate a unique API key on each client,
  and preserve the default `0.0.0.0:9876` listener with loopback-only callers.
  Do not weaken ACLs or firewall settings, embed credentials or reuse a shared API key.
- Keep remote callers opt-in through an explicit allowlist. Support per-device PEM TLS
  paths without embedding private keys; if AD CS material is available only in
  the Windows certificate store and there is no approved local PEM conversion
  process, stop and report that blocker.
- Make repeated startup-script runs idempotent: if the installed payload
  already matches the embedded payload, exit successfully without reinstalling.
- Do not add functions beyond the server's API or network exposure beyond the
  configured listener. Model-written code may run only through
  `execute_code` inside the prepared AppContainer runtime, under its job-object
  limits, never in the service process. If the current source cannot satisfy
  these boundaries, stop and explain the blocker rather than producing a
  permissive installer.

## Workflow

1. Inspect the current worktree and read the installer, server, relevant tests,
   parameter example, deployment documentation, and every bundled runtime.
   Treat the current repository as the source of truth; do not copy an older
   generated installer or infer version numbers and hashes.
2. Preserve unrelated and uncommitted changes. If rebuilding would overwrite
   uncommitted edits to `install-service.ps1`, inspect and integrate them; ask
   before replacing any conflicting user work.
3. Keep the tracked `install-service.ps1` as the unsigned ASCII template. Retain
   its architecture/version policy and update its runtime manifest if bundled
   archive contents change. Keep its embedded payloads and hashes in sync when
   the sources change, as the repository tests check the tracked copy. Use only
   repository payloads; do not download dependencies or runtimes.
4. Keep installation transactional: extract to a unique staging directory,
   validate the embedded runtime and server, and prepare the sandbox runtime
   with `--prepare-sandbox-runtime` (including its AppContainer self-test),
   before switching the installed files or service, and roll back on failure.
   After starting the service, require an authenticated `execute_code` smoke
   call to succeed. Preserve an existing API key and
   TLS configuration and the operator's `CODE_MODE_READ_ONLY` setting. Restrict
   configuration, logs and private TLS keys to SYSTEM and Administrators.
   The signed standalone uninstaller is the only removal path. It deletes both
   current and legacy installations, including configuration, keys and logs.
5. Run the existing focused server tests and `git diff --check`. Add or update
   tests for the `CODE_MODE_READ_ONLY` gate, the sandbox, and any installer behavior changed.
   Never perform a live service install as part of skill validation.
6. **Always build and sign**, even for a payload-only refresh. Run the following
   as one script from the repository root. The local OEKO public certificate
   identifies the signer; the builder needs the matching current code-signing
   certificate with its private key in `Cert:\CurrentUser\My`. Only replace the
   `$thumbprint` assignment if the user explicitly supplies an approved thumbprint.
   Pass `-CertificateStore LocalMachine` or `-TimestampServer` to the builder
   only if requested or required by signing policy.

   ```powershell
   $ErrorActionPreference = 'Stop'
   $thumbprint = (Get-PfxCertificate -FilePath '.\_cert\OEKO-CodeSigning.cer').Thumbprint
   .\build-installer.ps1 -CertificateThumbprint $thumbprint
   foreach ($path in '.\dist\install-service.ps1', '.\dist\_deinstallation_old_mcp_service.ps1') {
       $signature = Get-AuthenticodeSignature -LiteralPath $path
       if ($signature.Status -ne 'Valid' -or $signature.SignatureType -ne 'Authenticode' -or
           $signature.SignerCertificate.Thumbprint -ne $thumbprint) {
           throw "Invalid signature for ${path}: $($signature.Status); expected $thumbprint, got $($signature.SignerCertificate.Thumbprint)."
       }
   }
   ```

   The builder runs `-ValidatePayload` in isolation, checks both runtime archives,
   syntax-checks the server and runs the native AppContainer self-test before
   signing with SHA-256. It syntax-checks the uninstaller without running it and
   verifies both staged scripts before publishing. The final check above verifies
   the actual deployment copies. Stop on any error, including
   a missing signer or key. Never substitute an unapproved signer, change trust
   or execution policy, or edit a signed file. Rebuild and re-sign after any change.
7. Report the signed files, their sizes, verified signer thumbprint, signature status,
   validation performed and any architecture or environment limitation. Do not
   claim a test passed unless its command completed successfully.
