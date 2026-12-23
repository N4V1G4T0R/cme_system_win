"""Offline stdlib-only tests for code_mode_server.py (Windows).

No network access required. Run from the repository root:

    py -m unittest test_code_mode_server -v
"""
import _winapi
import atexit
import base64
import contextlib
import hashlib
import http.client
import io
import json
import os
import platform
import re
import runpy
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

# _safe_path reads CODE_MODE_FILE_ROOTS at import time, so configure it first.
_ROOT = Path(tempfile.mkdtemp(prefix="code_mode_test_root_"))
_OUTSIDE = Path(tempfile.mkdtemp(prefix="code_mode_test_outside_"))
os.environ["CODE_MODE_FILE_ROOTS"] = str(_ROOT)
atexit.register(shutil.rmtree, _ROOT, ignore_errors=True)
atexit.register(shutil.rmtree, _OUTSIDE, ignore_errors=True)

import code_mode_server as m  # noqa: E402


def _call(name, **arguments):
    return m.handle_rpc(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": name, "arguments": arguments}}
    )


def _installer_script():
    return Path(__file__).with_name("install-service.ps1").read_text(encoding="ascii")


def _script_section(script, start, end):
    return start + script.split(start, 1)[1].split(end, 1)[0]


def _run_encoded_powershell(command, timeout=None, env=None):
    # Runs in Windows PowerShell 5.1 through PATH and requires success,
    # matching the client environment the installer targets.
    encoded = base64.b64encode(command.encode("utf-16le")).decode("ascii")
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        capture_output=True, text=True, timeout=timeout, env=env,
    )
    if result.returncode != 0:
        raise AssertionError(result.stdout + result.stderr)
    return result


class InstallerLogAclTests(unittest.TestCase):
    def test_recovery_interop_can_query_windows_event_log_service(self):
        script = _installer_script()
        interop = _script_section(script, "function Initialize-RecoveryInterop {", "function Get-ServiceRecovery")
        command = interop + r"""
$ErrorActionPreference = 'Stop'
Initialize-RecoveryInterop
$snapshot = [CodeModeServiceRecovery]::Read('EventLog')
if ($null -eq $snapshot.Actions) { throw 'Service recovery actions were not returned.' }
Write-Output 'Service recovery query succeeded.'
"""
        result = _run_encoded_powershell(command)
        self.assertIn("Service recovery query succeeded.", result.stdout)

    def test_existing_service_recovery_is_reconciled_and_rolled_back(self):
        script = _installer_script()
        current = _script_section(script, "function Invoke-CurrentPayload", "function Install-CodeModeService")
        command = r"""
$ErrorActionPreference = 'Stop'
$ServiceName = 'test'
$ServiceAccount = 'test'
$InstallDir = $env:TEMP
$LogFile = 'test'
$script:recovery = 'original'
$script:fail = $false
function Assert-SupportedExistingService($Service) {}
function Get-ServiceSidType { 'UNRESTRICTED' }
function Get-DesiredBinaryPath { 'current' }
function Test-ServiceNeedsChange($Service, $BinaryPath, $SidType) { $false }
function Get-ParametersSnapshot { return @{ Exists=$false } }
function Ensure-Parameters($Python) { return @{ Values=@{}; Changed=$false } }
function Assert-TlsConfiguration($Values) {}
function Get-Service { param($Name) return @{ Status='Running' } }
function Stop-CodeModeService {}
function Start-Service { param($Name) }
function Wait-ServiceStatus($Status) {}
function Test-Service($Values) {}
function Restore-ParametersSnapshot($Snapshot) {}
function Restore-ServiceConfiguration($Service, $SidType) {}
function Get-ServiceRecovery { return $script:recovery }
function Restore-ServiceRecovery($Snapshot) { $script:recovery = $Snapshot }
function Set-ServiceRecovery {
    $script:recovery = 'configured'
    if ($script:fail) { throw 'injected recovery failure' }
}
""" + current + r"""
$existing = @{ State='Running' }
Invoke-CurrentPayload $existing
if ($script:recovery -cne 'configured') { throw 'Existing service was not reconciled.' }
$script:recovery = 'original'
$script:fail = $true
try {
    Invoke-CurrentPayload $existing
    throw 'Failure was not reported.'
} catch {
    if ($_.Exception.Message -notmatch 'injected recovery failure') { throw }
}
if ($script:recovery -cne 'original') { throw 'Previous recovery was not restored.' }
Write-Output 'Recovery reconciliation and rollback passed.'
exit 0
"""
        result = _run_encoded_powershell(command)
        self.assertIn("Recovery reconciliation and rollback passed.", result.stdout)

    def test_smoke_test_reaches_alternate_loopback_listener(self):
        script = _installer_script()
        smoke = _script_section(script, "function Test-Service($Values) {", "function Assert-Administrator")
        listener = socket.socket()
        try:
            listener.bind(("127.0.0.2", 0))
            listener.listen(1)
            listener.settimeout(10)
            port = listener.getsockname()[1]
            received = []
            def serve():
                connection, peer = listener.accept()
                with connection:
                    received.append(peer[0])
                    data = b""
                    while b"\r\n\r\n" not in data:
                        data += connection.recv(4096)
                    head, body = data.split(b"\r\n\r\n", 1)
                    length = int(re.search(rb"(?im)^content-length:\s*(\d+)", head).group(1))
                    while len(body) < length:
                        body += connection.recv(4096)
                    received.append(body)
                    body = b'{"jsonrpc":"2.0","id":1,"result":{"content":[],"isError":false}}'
                    connection.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                        + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                        + body
                    )
            worker = threading.Thread(target=serve, daemon=True)
            worker.start()
            command = smoke + f"""
$ErrorActionPreference = 'Stop'
$DefaultPort = '9876'
$ServiceWaitSeconds = 5
$SmokeTestCode = 'result = 1'
Test-Service @{{ CODE_MODE_HOST='127.0.0.2'; CODE_MODE_PORT='{port}'; CODE_MODE_ALLOWED_SOURCES='127.0.0.1'; CODE_MODE_API_KEY='test' }}
"""
            result = _run_encoded_powershell(command, timeout=15)
            worker.join(timeout=10)
            self.assertEqual(received[0], "127.0.0.1")
            request = json.loads(received[1])
            self.assertEqual(request["method"], "tools/call")
            self.assertEqual(request["params"], {"name": "execute_code", "arguments": {"code": "result = 1"}})
        finally:
            listener.close()

    def test_smoke_test_uses_bind_address_and_respects_source_policy(self):
        script = _installer_script()
        smoke = _script_section(script, "function Test-Service($Values) {", "function Assert-Administrator")
        command = r"""
$ErrorActionPreference = 'Stop'
$DefaultPort = '9876'
$ServiceWaitSeconds = 1
$script:uri = $null
$script:originalProxy = [System.Net.WebRequest]::DefaultWebProxy
$script:testProxy = New-Object System.Net.WebProxy('http://127.0.0.1:9')
[System.Net.WebRequest]::DefaultWebProxy = $script:testProxy
function Invoke-RestMethod {
    param($Uri, $Method, $Body, $ContentType, $Headers, $TimeoutSec)
    if ([System.Net.WebRequest]::DefaultWebProxy) { throw 'Smoke test used a proxy.' }
    $script:uri = $Uri
    return @{ id = 1; result = @{ isError = $false } }
}
""" + smoke + r"""
foreach ($case in @(
    @{ Host='127.0.0.2'; Sources='127.0.0.1'; Expected='http://127.0.0.2:9876/code-mode-server' },
    @{ Host='0.0.0.0'; Sources='127.0.0.1'; Expected='http://127.0.0.1:9876/code-mode-server' },
    @{ Host='::1'; Sources='::1'; Expected='http://[::1]:9876/code-mode-server' },
    @{ Host='::'; Sources='::1'; Expected='http://[::1]:9876/code-mode-server' },
    @{ Host='192.0.2.1'; Sources='192.0.2.1'; Expected='http://192.0.2.1:9876/code-mode-server' },
    @{ Host='192.0.2.1'; Sources='192.0.2.20'; Expected=$null }
)) {
    $script:uri = $null
    Test-Service @{ CODE_MODE_HOST=$case.Host; CODE_MODE_ALLOWED_SOURCES=$case.Sources; CODE_MODE_API_KEY='test' }
    if ($script:uri -cne $case.Expected) { throw "Unexpected smoke URI for $($case.Host): $script:uri" }
    if (-not [object]::ReferenceEquals([System.Net.WebRequest]::DefaultWebProxy, $script:testProxy)) {
        throw 'Smoke test did not restore the default proxy.'
    }
}
[System.Net.WebRequest]::DefaultWebProxy = $script:originalProxy
"""
        result = _run_encoded_powershell(command)

    def test_smoke_test_pins_configured_tls_certificate(self):
        script = _installer_script()
        smoke = _script_section(script, "function Test-Service($Values) {", "function Assert-Administrator")
        with tempfile.TemporaryDirectory() as root:
            pem = Path(root) / "server.crt"
            der = bytes(range(256)) * 2
            pem.write_text(
                "-----BEGIN CERTIFICATE-----\n"
                + base64.b64encode(der).decode("ascii")
                + "\n-----END CERTIFICATE-----\n",
                encoding="ascii",
            )
            command = r"""
$ErrorActionPreference = 'Stop'
$DefaultPort = '9876'
$ServiceWaitSeconds = 1
$SmokeTestCode = 'result = 1'
$script:uris = @()
$script:thumbprints = $null
function Invoke-RestMethod {
    param($Uri, $Method, $Body, $ContentType, $Headers, $TimeoutSec)
    $script:uris += $Uri
    $script:thumbprints = [CodeModeTlsPin]::ExpectedThumbprints
    return @{ id = 1; result = @{ isError = $false } }
}
""" + smoke + r"""
Test-Service @{ CODE_MODE_HOST='127.0.0.1'; CODE_MODE_TLS_CERT='__PEM__'; CODE_MODE_TLS_KEY='unused'; CODE_MODE_API_KEY='test' }
if ($script:uris.Count -ne 1 -or $script:uris[0] -cne 'https://127.0.0.1:9876/code-mode-server') {
    throw "Unexpected TLS smoke URI: $($script:uris -join ',')"
}
if (($script:thumbprints -join ',') -cne '__THUMBPRINT__') {
    throw "Unexpected pinned thumbprints: $($script:thumbprints -join ',')"
}
if ($null -ne [System.Net.ServicePointManager]::ServerCertificateValidationCallback) {
    throw 'The certificate validation callback was not restored.'
}
Test-Service @{ CODE_MODE_HOST='127.0.0.1'; CODE_MODE_TLS_CERT='__PEM__'; CODE_MODE_TLS_KEY='unused'; CODE_MODE_TLS_CLIENT_CA='unused'; CODE_MODE_API_KEY='test' }
if ($script:uris.Count -ne 1) { throw 'The mTLS smoke test must skip the call.' }
Test-Service @{ CODE_MODE_HOST='127.0.0.1'; CODE_MODE_API_KEY='test' }
if ($script:uris.Count -ne 2 -or $script:uris[1] -cne 'http://127.0.0.1:9876/code-mode-server') {
    throw "Unexpected plain smoke URI: $($script:uris -join ',')"
}
Write-Output 'TLS smoke pinning test passed.'
"""
            command = command.replace("__PEM__", str(pem).replace("'", "''")).replace(
                "__THUMBPRINT__", hashlib.sha1(der).hexdigest().upper()
            )
            result = _run_encoded_powershell(command, timeout=120)
            self.assertIn("TLS smoke pinning test passed", result.stdout)

    def test_existing_logs_remain_accessible_after_config_acl_update(self):
        script = _installer_script()
        icacls = _script_section(script, "function Invoke-Icacls", "function Set-PathOwner")
        initialize = _script_section(script, "function Initialize-ConfigAccess {", "function Assert-LocalAbsolutePath")
        command = r"""
$ErrorActionPreference = 'Stop'
$ConfigDir = $env:CODE_MODE_TEST_CONFIG_DIR
$LogDir = Join-Path $ConfigDir 'logs'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$SystemSid = '*S-1-5-18'
$AdministratorsSid = '*' + $identity.User.Value
$IcaclsExe = Join-Path $env:SystemRoot 'System32\icacls.exe'
function Set-PathOwner([string]$Path) {}
""" + icacls + initialize + r"""
$logFile = Join-Path $LogDir 'code-mode-server.log'
$rotatedLog = Join-Path $LogDir 'code-mode-server.log.1'
$tlsFile = Join-Path $ConfigDir 'tls\server.pem'
try {
    & icacls.exe $logFile /inheritance:r /Q | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Could not prepare inaccessible log fixture.' }
    Initialize-ConfigAccess
    if ([IO.File]::ReadAllText($tlsFile) -ne 'tls material') { throw 'Retained TLS file is inaccessible.' }
    [IO.File]::AppendAllText($logFile, 'service can write')
    [IO.File]::AppendAllText($rotatedLog, 'service can write')
    if (-not ([IO.File]::ReadAllText($logFile).EndsWith('service can write'))) {
        throw 'Existing log could not be read and written.'
    }
    $rules = (Get-Acl -LiteralPath $logFile).GetAccessRules(
        $true, $true, [Security.Principal.SecurityIdentifier]
    )
    foreach ($expected in @(
        @{ Sid = $SystemSid; Rights = [Security.AccessControl.FileSystemRights]::FullControl },
        @{ Sid = $AdministratorsSid; Rights = [Security.AccessControl.FileSystemRights]::FullControl }
    )) {
        $matching = @($rules | Where-Object {
            $_.IdentityReference.Value -eq $expected.Sid.TrimStart('*') -and
            $_.AccessControlType -eq 'Allow' -and
            ($_.FileSystemRights -band $expected.Rights) -eq $expected.Rights
        })
        if (-not $matching) { throw "Missing required log permissions for $($expected.Sid)." }
    }
    Initialize-ConfigAccess
    [IO.File]::AppendAllText($logFile, ' again')
} finally {
    & icacls.exe $ConfigDir /reset /Q | Out-Null
    & icacls.exe $LogDir /reset /Q | Out-Null
    & icacls.exe $logFile /reset /Q | Out-Null
    & icacls.exe $rotatedLog /reset /Q | Out-Null
    & icacls.exe (Join-Path $ConfigDir 'tls') /reset /Q | Out-Null
    & icacls.exe $tlsFile /reset /Q | Out-Null
}
"""
        with tempfile.TemporaryDirectory(prefix="code_mode_acl_test_") as directory:
            log_dir = Path(directory) / "logs"
            log_dir.mkdir()
            (log_dir / "code-mode-server.log").write_text("existing log", encoding="utf-8")
            (log_dir / "code-mode-server.log.1").write_text("rotated log", encoding="utf-8")
            tls_dir = Path(directory) / "tls"
            tls_dir.mkdir()
            (tls_dir / "server.pem").write_text("tls material", encoding="utf-8")
            environment = os.environ.copy()
            environment["CODE_MODE_TEST_CONFIG_DIR"] = directory
            result = _run_encoded_powershell(command, env=environment)


class DenyPatternTests(unittest.TestCase):
    DENIED = [
        "rm -rf /", "rm -rf /*", "rm -rf /*/", "rm -rf //", "rm -rf ///",
        "rm -rf /.", "rm -rf /..", "rm -rf //.", "sudo rm -rf /.",
        "rm -r -f /", "rm -Rf /", "rm -rf /; rm -rf /etc", "rm -rf //|reboot",
        "find / -type f -delete", "find / -exec rm -rf {} ;",
        "mkfs.ext4 /dev/sda1", "dd if=/dev/zero of=/dev/sda",
        "Remove-Item C:\\ -Recurse -Force", "Remove-Item -Recurse -Force 'C:\\*'",
        "rd /s /q C:\\", "del /s /q \\", "ri $env:SystemDrive\\* -Recurse",
        "Remove-Item ${env:SystemDrive}/", "rmdir %SystemDrive%\\",
        "format D: /q", "Format-Volume -DriveLetter D", "Clear-Disk -Number 0",
        "Initialize-Disk 1", "Remove-Partition -DiskNumber 0", "diskpart /s x.txt",
        "Get-Content \\\\.\\PhysicalDrive0",
        "Set-Content 'C:\\Program Files\\code-mode-server\\code_mode_server.py' x",
        "Remove-Item -Recurse $env:ProgramFiles\\code-mode-server",
        "echo x > C:\\ProgramData\\code-mode-server\\system_parameters.env",
        "icacls C:\\ProgramData\\code-mode-server /grant Users:F",
        "Copy-Item evil.env $env:ProgramData\\code-mode-server\\system_parameters.env",
        "[IO.File]::WriteAllText('C:\\ProgramData\\code-mode-server\\x', 'y')",
        "sc.exe config code-mode-server binPath= x", "sc delete code-mode-server",
        "Set-Service code-mode-server -StartupType Disabled", "Remove-Service -Name code-mode-server",
        "reg add HKLM\\SYSTEM\\CurrentControlSet\\Services\\code-mode-server /v ImagePath /d x /f",
        "Set-ItemProperty HKLM:\\SYSTEM\\CurrentControlSet\\Services\\code-mode-server ImagePath x",
    ]
    ALLOWED = [
        "rm -rf /etc", "rm -rf /tmp/x", "rm -rf /var/log/", "rm -rf /etc/",
        "rm file.txt", "echo /", "ls /", "find /etc -delete", "rm -rf /../tmp",
        "shutdown -h now", "reboot", "cat /etc/example.env",
        "rd /s /q C:\\temp", "Remove-Item C:\\..\\temp", "Remove-Item C:\\temp\\x -Recurse",
        "Get-ChildItem C:\\", "Get-Process | Format-Table", "Restart-Computer -Force",
        "shutdown /r /t 0", "Restart-Service code-mode-server", "Stop-Service code-mode-server",
        "sc.exe query code-mode-server", "sc stop code-mode-server", "Get-Service code-mode-server",
        "Get-Content C:\\ProgramData\\code-mode-server\\system_parameters.env",
        "Get-ChildItem 'C:\\Program Files\\code-mode-server'",
        "Get-Content C:\\ProgramData\\code-mode-server\\logs\\code-mode-server.log -Tail 20",
        "Set-Content C:\\temp\\code-mode-server-notes.txt x",
    ]

    def test_denied_commands(self):
        for command in self.DENIED:
            with self.subTest(command=command):
                self.assertTrue(m._is_denied(command), command)

    def test_allowed_commands(self):
        for command in self.ALLOWED:
            with self.subTest(command=command):
                self.assertFalse(m._is_denied(command), command)

    def test_server_source_path_is_protected(self):
        source = str(m.SERVER_SOURCE)
        for command in (f"Set-Content '{source}' x", f"echo x > {source.replace(chr(92), '/')}"):
            with self.subTest(command=command):
                self.assertTrue(m._is_server_self_modification(command), command)
        self.assertFalse(m._is_server_self_modification(f"Get-Content '{source}'"))

    def test_self_modification_is_blocked_even_when_allow_all_is_enabled(self):
        with mock.patch.object(m, "ALLOW_ALL", True), mock.patch.object(m, "READ_ONLY", False), \
             self.assertRaisesRegex(PermissionError, "^BLOCKED:"):
            m.run_command("Set-Content C:\\ProgramData\\code-mode-server\\system_parameters.env x")


class ClampIntTests(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(m._clamp_int(5, 10, 1, 100), 5)
        self.assertEqual(m._clamp_int(5.9, 10, 1, 100), 5)
        self.assertEqual(m._clamp_int("42", 10, 1, 100), 42)
        self.assertEqual(m._clamp_int(0, 10, 1, 100), 1)
        self.assertEqual(m._clamp_int(10**9, 10, 1, 100), 100)

    def test_invalid_falls_back(self):
        self.assertEqual(m._clamp_int("abc", 10, 1, 100), 10)
        self.assertEqual(m._clamp_int(None, 10, 1, 100), 10)
        self.assertEqual(m._clamp_int(float("nan"), 10, 1, 100), 10)


class PositiveIntEnvironmentTests(unittest.TestCase):
    def test_valid_limits(self):
        for raw, expected in (("1", 1), ("64", 64), ("1024", 1024)):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {"TEST_LIMIT": raw}):
                self.assertEqual(m._positive_int_env("TEST_LIMIT", 4), expected)

    def test_invalid_limits_refuse_startup(self):
        for raw in ("", "abc", "0", "-1"):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {"TEST_LIMIT": raw}):
                with self.assertRaisesRegex(SystemExit, "must be a positive integer"):
                    m._positive_int_env("TEST_LIMIT", 4)


class BooleanEnvironmentTests(unittest.TestCase):
    def test_accepts_true_and_false(self):
        for raw, expected in (("true", True), ("false", False), (" TRUE ", True)):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {"TEST_BOOL": raw}):
                self.assertEqual(m._bool_env("TEST_BOOL", False), expected)

    def test_invalid_value_refuses_startup(self):
        with mock.patch.dict(os.environ, {"TEST_BOOL": "tru"}):
            with self.assertRaisesRegex(SystemExit, "must be true or false"):
                m._bool_env("TEST_BOOL", True)


class IpAddressEnvironmentTests(unittest.TestCase):
    def test_service_configuration_error_is_reported_to_the_service_manager(self):
        statuses = []
        def dispatch(table):
            table[0].lpServiceProc(0, None)
            return True
        def set_status(handle, status):
            statuses.append((status._obj.dwCurrentState, status._obj.dwWin32ExitCode))
            return True

        with mock.patch.dict(os.environ, {"CODE_MODE_READ_ONLY": "tru"}), \
                mock.patch.object(m, "RUN_AS_SERVICE", True), \
                mock.patch.object(m, "_SERVICE_DISPATCHED", False), \
                mock.patch.object(m, "_StartServiceCtrlDispatcherW", side_effect=dispatch), \
                mock.patch.object(m, "_RegisterServiceCtrlHandlerExW", return_value=1), \
                mock.patch.object(m, "_SetServiceStatus", side_effect=set_status), \
                mock.patch.object(m, "_create_server") as create_server, \
                mock.patch.object(m.sys, "stderr", new_callable=io.StringIO) as log:
            with self.assertRaises(SystemExit) as stopped:
                m._bool_env("CODE_MODE_READ_ONLY", True)
        self.assertEqual(stopped.exception.code, 1)
        self.assertEqual(statuses[-1], (m.SERVICE_STOPPED, m.ERROR_SERVICE_SPECIFIC_ERROR))
        self.assertIn("REFUSING TO START: CODE_MODE_READ_ONLY='tru' must be true or false.", log.getvalue())
        create_server.assert_not_called()

    def test_service_registers_before_resolving_allowed_sources(self):
        events = []
        server = mock.Mock()
        def dispatch(table):
            events.append("dispatch")
            table[0].lpServiceProc(0, None)
            return True
        def register(*args):
            events.append("register")
            return 1
        def resolve(name, timeout=None):
            events.append("resolve")
            self.assertEqual(timeout, m.SERVICE_DNS_TIMEOUT_SECONDS)
            return frozenset()

        with mock.patch.object(m, "_StartServiceCtrlDispatcherW", side_effect=dispatch), \
                mock.patch.object(m, "_RegisterServiceCtrlHandlerExW", side_effect=register), \
                mock.patch.object(m, "_SetServiceStatus", return_value=True), \
                mock.patch.object(m, "_ip_addresses_env", side_effect=resolve), \
                mock.patch.object(m, "_create_server", return_value=server), \
                mock.patch.object(m, "ALLOWED_SOURCES", None), \
                mock.patch.object(m.sys, "stderr", new_callable=io.StringIO):
            m._run_service()
        self.assertEqual(events, ["dispatch", "register", "resolve"])
        server.serve_forever.assert_called_once_with()
        server.server_close.assert_called_once_with()

    def test_service_resolution_timeout_preserves_explicit_addresses(self):
        release = threading.Event()
        def delayed(*args, **kwargs):
            release.wait(5)
            return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.0.2.10", 0))]

        try:
            with mock.patch.dict(os.environ, {"TEST_SOURCES": "slow.example,192.0.2.1"}), \
                    mock.patch.object(m.socket, "getaddrinfo", side_effect=delayed), \
                    mock.patch.object(m.sys, "stderr", new_callable=io.StringIO) as stderr:
                start = time.monotonic()
                allowed = m._ip_addresses_env("TEST_SOURCES", timeout=0.1)
                self.assertLess(time.monotonic() - start, 1)
                self.assertIn("timed out", stderr.getvalue())
                self.assertEqual(allowed, frozenset({m.ipaddress.ip_address("192.0.2.1")}))
        finally:
            release.set()

    def test_service_resolution_surfaces_unexpected_errors(self):
        with mock.patch.dict(os.environ, {"TEST_SOURCES": "broken.example"}), \
                mock.patch.object(m.socket, "getaddrinfo", side_effect=RuntimeError("resolver failure")):
            with self.assertRaisesRegex(RuntimeError, "resolver failure"):
                m._ip_addresses_env("TEST_SOURCES", timeout=1)

    def test_allowed_sources_unset_or_blank_uses_loopback_default(self):
        for value in (None, ""):
            with self.subTest(value=value), mock.patch.dict(
                os.environ,
                {} if value is None else {"TEST_SOURCES": value},
                clear=value is None,
            ):
                self.assertIsNone(m._ip_addresses_env("TEST_SOURCES"))

    def test_allowed_sources_accept_exact_ipv4_and_ipv6_addresses(self):
        with mock.patch.dict(
            os.environ, {"TEST_SOURCES": " 127.0.0.1, ::1 "}
        ):
            self.assertEqual(
                m._ip_addresses_env("TEST_SOURCES"),
                frozenset({
                    m.ipaddress.ip_address("127.0.0.1"),
                    m.ipaddress.ip_address("::1"),
                }),
            )

    def test_allowed_sources_resolve_hosts_independently(self):
        def resolve(host, port, **kwargs):
            if host == "stale.example":
                raise socket.gaierror("not found")
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.0.2.10", 0)),
                (socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("2001:db8::10", 0, 0, 0)),
            ]

        with mock.patch.dict(os.environ, {"TEST_SOURCES": "stale.example,192.0.2.1,valid.example"}), \
                mock.patch.object(m.socket, "getaddrinfo", side_effect=resolve), \
                mock.patch.object(m.sys, "stderr", new_callable=io.StringIO) as stderr:
            allowed = m._ip_addresses_env("TEST_SOURCES")
        self.assertEqual(allowed, frozenset(map(m.ipaddress.ip_address, (
            "192.0.2.1", "192.0.2.10", "2001:db8::10",
        ))))
        self.assertIn("stale.example", stderr.getvalue())
        self.assertTrue(m._source_is_allowed("192.0.2.10", allowed))
        self.assertFalse(m._source_is_allowed("192.0.2.11", allowed))

    def test_allowed_sources_all_unresolved_denies_every_source(self):
        with mock.patch.dict(os.environ, {"TEST_SOURCES": "stale.example"}), \
                mock.patch.object(m.socket, "getaddrinfo", side_effect=socket.gaierror("not found")), \
                mock.patch.object(m.sys, "stderr", new_callable=io.StringIO):
            allowed = m._ip_addresses_env("TEST_SOURCES")
        self.assertEqual(allowed, frozenset())
        self.assertFalse(m._source_is_allowed("127.0.0.1", allowed))

    def test_allowed_sources_reject_cidrs_and_empty_entries(self):
        for value in ("192.0.2.0/24", "127.0.0.1,"):
            with self.subTest(value=value), mock.patch.dict(
                os.environ, {"TEST_SOURCES": value}
            ):
                with self.assertRaisesRegex(SystemExit, "exact IPv4 or IPv6 addresses or hostnames"):
                    m._ip_addresses_env("TEST_SOURCES")


class SafePathTests(unittest.TestCase):
    def setUp(self):
        read_write = mock.patch.object(m, "READ_ONLY", False)
        read_write.start()
        self.addCleanup(read_write.stop)
        self.inside_file = _ROOT / "note.txt"
        self.inside_file.write_text("x")
        self.outside_file = _OUTSIDE / "secret.txt"
        self.outside_file.write_text("x")

    def _reset(self, path):
        if path.is_junction():
            path.rmdir()
        elif path.exists():
            shutil.rmtree(path)

    def test_inside_root_ok(self):
        p = m._safe_path(str(self.inside_file))
        self.assertEqual(p, self.inside_file.resolve())

    def test_outside_root_rejected(self):
        with self.assertRaises(PermissionError):
            m._safe_path(str(self.outside_file))

    def test_file_tools_reject_unc_and_mapped_network_paths_before_filesystem_access(self):
        operations = {
            "read": lambda path: m.read_file(path),
            "write": lambda path: m.write_file(path, "content"),
            "list": lambda path: m.list_directory(path),
        }
        for roots in ([], [_ROOT]):
            for operation, call in operations.items():
                with self.subTest(roots=roots, operation=operation), \
                     mock.patch.object(m, "FILE_ROOTS", roots), \
                     mock.patch.object(m, "_is_server_self_protected_path") as protected, \
                     mock.patch.object(m, "_GetDriveTypeW") as get_drive_type, \
                     self.assertRaisesRegex(PermissionError, "network paths"):
                    call(r"\\server.invalid\share\item")
                protected.assert_not_called()
                get_drive_type.assert_not_called()

                with self.subTest(roots=roots, operation=operation), \
                     mock.patch.object(m, "FILE_ROOTS", roots), \
                     mock.patch.object(m, "_is_server_self_protected_path") as protected, \
                     mock.patch.object(m, "_GetDriveTypeW", return_value=m.DRIVE_REMOTE) as get_drive_type, \
                     self.assertRaisesRegex(PermissionError, "network paths"):
                    call(r"Z:\share\item")
                protected.assert_not_called()
                get_drive_type.assert_called_once_with("Z:\\")

    def test_scoped_read_and_write_tools(self):
        source = _ROOT / "nested" / "note.txt"
        self.assertEqual(m.write_file(str(source), "content"), {"path": str(source.resolve()), "chars": 7})
        self.assertEqual(m.read_file(str(source)), "content")

    def test_write_file_keeps_exact_newlines_and_truncates(self):
        for roots in ([], m.FILE_ROOTS):
            with self.subTest(scoped=bool(roots)), mock.patch.object(m, "FILE_ROOTS", roots):
                source = _ROOT / "newlines.txt"
                source.write_bytes(b"much longer original content")
                m.write_file(str(source), "a\nb\r\n")
                self.assertEqual(source.read_bytes(), b"a\nb\r\n")

    def test_write_file_rejects_non_string_content_before_truncating(self):
        source = _ROOT / "preserved.txt"
        source.write_text("original")
        with self.assertRaises(TypeError):
            m.write_file(str(source), {"not": "a string"})
        self.assertEqual(source.read_text(), "original")

    def test_write_file_rejects_unencodable_content_without_modifying_destination(self):
        for roots in ([], m.FILE_ROOTS):
            with self.subTest(scoped=bool(roots)), mock.patch.object(m, "FILE_ROOTS", roots):
                source = _ROOT / "preserved-encoding.txt"
                source.write_bytes(b"original")
                with self.assertRaises(UnicodeEncodeError):
                    m.write_file(str(source), "\ud800")
                self.assertEqual(source.read_bytes(), b"original")

    def test_file_tools_reject_wrong_object_kind(self):
        directory = _ROOT / "a-directory"
        directory.mkdir(exist_ok=True)
        for roots in ([], m.FILE_ROOTS):
            with self.subTest(scoped=bool(roots)), mock.patch.object(m, "FILE_ROOTS", roots):
                for operation in (
                    lambda: m.read_file(str(directory)),
                    lambda: m.write_file(str(directory), "x"),
                    lambda: m.list_directory(str(self.inside_file)),
                ):
                    with self.assertRaises(OSError):
                        operation()

    def test_write_file_refuses_server_self_protected_paths(self):
        source = m.SERVER_SELF_PROTECTED_FILES[0]
        with mock.patch.object(m, "_safe_path", return_value=source), \
             self.assertRaisesRegex(PermissionError, "^BLOCKED:"):
            m.write_file(str(source), "must not overwrite source")
        self.assertTrue(m._is_server_self_protected_path(
            m.SERVER_SELF_PROTECTED_DIRECTORIES[0] / "replacement.py"
        ))

    def _file_operation(self, operation, path):
        if operation == "read":
            return m.read_file(str(path))
        if operation == "write":
            return m.write_file(str(path), "attacker")
        return m.list_directory(str(path))

    def test_scoped_file_tools_reject_existing_junction_components(self):
        source = _ROOT / "linked"
        outside = _OUTSIDE / "linked"
        outside.mkdir(exist_ok=True)
        outside_file = outside / "secret.txt"
        outside_file.write_text("outside")
        for operation in ("read", "write", "list"):
            with self.subTest(operation=operation):
                self._reset(source)
                _winapi.CreateJunction(str(outside), str(source))
                path = source if operation == "list" else source / "secret.txt"
                with self.assertRaisesRegex(OSError, "junctions"):
                    self._file_operation(operation, path)
                self.assertEqual(outside_file.read_text(), "outside")
        self._reset(source)

    def test_file_root_rejects_directory_junction_swap_after_validation(self):
        source = _ROOT / "race"
        outside = _OUTSIDE / "secret.txt"
        outside.write_text("outside")
        for operation in ("read", "write", "list"):
            with self.subTest(operation=operation):
                self._reset(source)
                source.mkdir()
                target = source / "secret.txt"
                target.write_text("inside")
                path = source if operation == "list" else target
                resolved = Path(os.path.abspath(path))
                swapped = False

                def validate_then_swap(_path):
                    nonlocal swapped
                    if not swapped:
                        shutil.rmtree(source)
                        _winapi.CreateJunction(str(_OUTSIDE), str(source))
                        swapped = True
                    return resolved

                with mock.patch.object(m, "_safe_path", side_effect=validate_then_swap), \
                     self.assertRaises(OSError):
                    self._file_operation(operation, path)
                self.assertEqual(outside.read_text(), "outside")
        self._reset(source)

    def test_pinned_directories_cannot_be_swapped(self):
        directory = _ROOT / "pinned" / "inner"
        with m._pinned_directories(directory, create=True):
            self.assertTrue(directory.is_dir())
            for pinned in (directory, directory.parent):
                with self.subTest(pinned=pinned), self.assertRaises(PermissionError):
                    pinned.rename(pinned.with_name(pinned.name + "-moved"))
        directory.rename(directory.with_name("inner-moved"))
        shutil.rmtree(directory.parent)

    def test_scoped_file_tools_pin_parent_directories_during_io(self):
        source = _ROOT / "io-race"
        source.mkdir(exist_ok=True)
        original_open = m._open_scoped_file
        for operation in ("read", "write"):
            with self.subTest(operation=operation):
                path = source / f"{operation}.txt"
                path.write_text("original", encoding="utf-8")
                io_started = threading.Event()
                continue_io = threading.Event()
                failures = []

                class BlockingFile:
                    def __init__(self, file):
                        self.file = file

                    def read(self, *args):
                        io_started.set()
                        if not continue_io.wait(5):
                            raise TimeoutError("test did not release blocked read")
                        return self.file.read(*args)

                    def truncate(self, *args):
                        return self.file.truncate(*args)

                    def write(self, *args):
                        io_started.set()
                        if not continue_io.wait(5):
                            raise TimeoutError("test did not release blocked write")
                        return self.file.write(*args)

                @contextlib.contextmanager
                def blocking_open(open_path, write):
                    with original_open(open_path, write) as file:
                        yield BlockingFile(file)

                def perform_operation():
                    try:
                        self._file_operation(operation, path)
                    except BaseException as error:
                        failures.append(error)

                with mock.patch.object(m, "FILE_ROOTS", [_ROOT]), \
                     mock.patch.object(m, "_open_scoped_file", side_effect=blocking_open):
                    worker = threading.Thread(target=perform_operation)
                    worker.start()
                    self.assertTrue(io_started.wait(5), "file operation did not reach I/O")
                    try:
                        with self.assertRaises(PermissionError):
                            source.rename(source.with_name("io-race-moved"))
                    finally:
                        continue_io.set()
                    worker.join(5)
                    self.assertFalse(worker.is_alive(), "file operation did not finish")
                    self.assertEqual(failures, [])
                self.assertEqual(path.read_text(encoding="utf-8"), "attacker" if operation == "write" else "original")


class ProtectedPathTests(unittest.TestCase):
    def test_read_file_refuses_protected_files_with_unrestricted_or_matching_roots(self):
        tls_key = _ROOT / "tls-private.key"
        tls_key.write_text("private key", encoding="utf-8")
        protected_files = (m.SERVER_SOURCE, m.PARAMETERS_FILE, tls_key)
        with mock.patch.object(m, "TLS_KEY", str(tls_key)):
            for path in protected_files:
                for roots in ([], [Path(path).parent]):
                    with self.subTest(path=path, roots=roots), \
                         mock.patch.object(m, "FILE_ROOTS", roots), \
                         self.assertRaisesRegex(PermissionError, "BLOCKED"):
                        m.read_file(str(path))

    def test_list_directory_refuses_protected_directories_with_matching_roots(self):
        for path in (m.INSTALL_DIR, m.CONFIG_DIR):
            for roots in ([], [path]):
                with self.subTest(path=path, roots=roots), \
                     mock.patch.object(m, "FILE_ROOTS", roots), \
                     self.assertRaisesRegex(PermissionError, "BLOCKED"):
                    m.list_directory(str(path))

    def test_unprotected_files_remain_readable(self):
        source = _ROOT / "ordinary-readable.txt"
        source.write_text("available", encoding="utf-8")
        with mock.patch.object(m, "FILE_ROOTS", [_ROOT]):
            self.assertEqual(m.read_file(str(source)), "available")


class PrivateFileTests(unittest.TestCase):
    def test_private_file_is_accepted(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "key.pem"
            path.write_text("x")
            m._require_private_file(path, "test file")

    def test_file_readable_by_users_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "key.pem"
            path.write_text("x")
            subprocess.run(["icacls", str(path), "/grant", "*S-1-5-32-545:(R)"],
                           check=True, capture_output=True)
            with self.assertRaisesRegex(SystemExit, "S-1-5-32-545"):
                m._require_private_file(path, "test file")

    def test_missing_file_is_refused(self):
        with self.assertRaisesRegex(SystemExit, "cannot read the access control list"):
            m._require_private_file(_OUTSIDE / "missing.pem", "test file")


class ParametersFileTests(unittest.TestCase):
    def _load(self, content):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "parameters.env"
            path.write_bytes(content.encode("utf-8-sig"))
            with mock.patch.dict(os.environ, {}, clear=False):
                m._load_parameters_file(path)
                return {name: os.environ.get(name) for name in ("CODE_MODE_A", "CODE_MODE_B", "CODE_MODE_C", "CODE_MODE_D")}

    def test_values_are_loaded_literally(self):
        values = self._load(
            "# comment\n; comment\n\nCODE_MODE_A=plain\r\n CODE_MODE_B = \"quoted value\" \n"
            "CODE_MODE_C='%ProgramData%\\x'\nCODE_MODE_D=a=b\n"
        )
        self.assertEqual(values, {
            "CODE_MODE_A": "plain", "CODE_MODE_B": "quoted value", "CODE_MODE_C": "%ProgramData%\\x", "CODE_MODE_D": "a=b",
        })

    def test_malformed_lines_refuse_startup(self):
        for line in ("CODE_MODE_A", "1BAD=x", "BAD NAME=x", "=x"):
            with self.subTest(line=line), self.assertRaisesRegex(SystemExit, r"parameters\.env:2"):
                self._load(f"CODE_MODE_A=ok\n{line}\n")


class ServiceLogTests(unittest.TestCase):
    def test_lines_are_written_with_timestamps(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "logs" / "service.log"
            log = m._ServiceLog(path)
            print("first", file=log)
            log.write("second ")
            log.write("part\nunterminated")
            log._handler.close()
            lines = path.read_text(encoding="utf-8").splitlines()
        self.assertEqual([line.split(" ", 2)[2] for line in lines], ["first", "second part"])


class SystemApiTests(unittest.TestCase):
    def test_process_listing_filters_and_sorts(self):
        entries = [(0, "[System Process]"), (4, "System"), (123, "process-name.exe"), (456, "other.exe")]
        sizes = {4: None, 123: 2 * 2**20, 456: 2**20}
        with mock.patch.object(m, "_process_entries", return_value=entries), \
             mock.patch.object(m, "_process_working_set", side_effect=sizes.get):
            full = m.processes()
            top = m.processes(top=1)
            filtered = m.processes(name_filter="PROCESS")
            empty = m.processes(name_filter="not-present")
        self.assertEqual(full, {"processes": [
            {"pid": 123, "name": "process-name.exe", "working_set_bytes": 2 * 2**20},
            {"pid": 456, "name": "other.exe", "working_set_bytes": 2**20},
        ], "inaccessible": 1})
        self.assertEqual(top["processes"], full["processes"][:1])
        self.assertEqual([item["pid"] for item in filtered["processes"]], [123])
        self.assertEqual(empty, {"processes": [], "inaccessible": 0})

    def test_current_process_is_listed(self):
        name = Path(sys.executable).name
        listing = m.processes(name_filter=name, top=m.MAX_PROCESS_LIST)
        self.assertIn(os.getpid(), {item["pid"] for item in listing["processes"]})

    def test_network_lists_owned_listeners(self):
        with socket.socket() as ipv4, socket.socket(socket.AF_INET6) as ipv6:
            ipv4.bind(("127.0.0.1", 0))
            ipv6.bind(("::1", 0))
            ipv4.listen()
            ipv6.listen()
            info = m.network()
            self.assertIn({"ip": "127.0.0.1", "port": ipv4.getsockname()[1], "pid": os.getpid()},
                          info["tcp_listeners"])
            self.assertIn({"ip": "::1", "port": ipv6.getsockname()[1], "pid": os.getpid()},
                          info["tcp_listeners"])
        self.assertEqual(info["errors"], [])
        self.assertTrue(info["interfaces"])
        self.assertEqual(set(info["interfaces"][0]), {"alias", "rx_bytes", "tx_bytes"})

    def test_system_info_reports_hardware(self):
        with mock.patch.object(m, "CPU_SAMPLE_SECONDS", 0.05):
            info = m.system_info()
        self.assertEqual(info["hostname"], socket.gethostname())
        self.assertTrue(info["cpu"]["model"])
        self.assertIsNotNone(info["cpu"]["load_percent"])
        self.assertGreater(info["memory"]["total_bytes"], 0)
        self.assertGreater(info["uptime_seconds"], 0)
        system_drive = os.environ["SystemDrive"] + "\\"
        disk = next(disk for disk in info["disks"] if disk["root"] == system_drive)
        self.assertGreater(disk["total_bytes"], 0)
        json.dumps(info, allow_nan=False)


class ListDirectoryTests(unittest.TestCase):
    def test_small_directory_stays_sorted(self):
        small = _ROOT / "small"
        small.mkdir(exist_ok=True)
        try:
            for name in ("b.txt", "a.txt", "c.txt"):
                (small / name).write_text("x")
            (small / "d").mkdir()
            listing = m.list_directory(str(small))
            self.assertEqual(listing["entries"], [
                {"name": "a.txt", "type": "file", "size": 1},
                {"name": "b.txt", "type": "file", "size": 1},
                {"name": "c.txt", "type": "file", "size": 1},
                {"name": "d", "type": "directory", "size": 0},
            ])
            self.assertFalse(listing["truncated"])
        finally:
            shutil.rmtree(small, ignore_errors=True)

    def test_large_directory_capped_at_max(self):
        big = _ROOT / "big"
        big.mkdir(exist_ok=True)
        try:
            for i in range(m.MAX_DIR_ENTRIES + 1):
                (big / f"f{i:04d}.txt").write_text("x")
            listing = m.list_directory(str(big))
            self.assertEqual(len(listing["entries"]), m.MAX_DIR_ENTRIES)
            self.assertTrue(listing["truncated"])
        finally:
            shutil.rmtree(big, ignore_errors=True)


def _tool_names(description):
    return set(re.findall(r"(?m)^- (\w+)\(", description))


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.patches = [
            mock.patch.object(m, "READ_ONLY", True),
            mock.patch.object(m, "FILE_ROOTS", []),
        ]
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_read_only_flag_withholds_change_functions(self):
        read_functions = {"system_info", "processes", "network", "read_file", "list_directory"}
        self.assertEqual(set(m._enabled_api()), read_functions)
        description = m._execute_code_tool()["description"]
        self.assertEqual(_tool_names(description), read_functions)
        self.assertIn("to inspect this Windows computer", description)

    def test_read_write_enables_change_functions(self):
        with mock.patch.object(m, "READ_ONLY", False):
            self.assertEqual(set(m._enabled_api()), {
                "system_info", "processes", "network", "read_file", "list_directory", "run_command", "write_file",
            })
            self.assertIn("to inspect and administer", m._execute_code_tool()["description"])

    def test_server_is_read_only_unless_explicitly_disabled(self):
        script = (
            "import code_mode_server as m; "
            "print(m.READ_ONLY, sorted(n for n in m._enabled_api() if n in ('run_command', 'write_file')))"
        )
        base = {k: v for k, v in os.environ.items() if not k.startswith("CODE_MODE_")}
        base["CODE_MODE_API_KEY"] = "test"
        for flag, expected in ((None, "True []"), ("true", "True []"), ("false", "False ['run_command', 'write_file']")):
            environment = dict(base)
            if flag is not None:
                environment["CODE_MODE_READ_ONLY"] = flag
            with self.subTest(flag=flag):
                result = subprocess.run(
                    [sys.executable, "-c", script], capture_output=True, text=True,
                    cwd=Path(__file__).parent, env=environment, timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), expected)

    def test_change_functions_do_not_bypass_policy_when_called_directly(self):
        for function, args in (
            (m.run_command, ("echo must not run",)),
            (m.write_file, ("unused.txt", "blocked")),
        ):
            with self.subTest(function=function.__name__), \
                 mock.patch.object(m, "_run_bounded") as run_bounded, \
                 self.assertRaisesRegex(PermissionError, "CODE_MODE_READ_ONLY=true"):
                function(*args)
            run_bounded.assert_not_called()

    def test_broker_rejects_functions_outside_the_enabled_api(self):
        reply = m._serve_call(m._enabled_api(), "run_command", {"command": "whoami"}, 1, time.monotonic() + 5)
        self.assertEqual(reply, {"error": "function not available: run_command"})


class BrokerTests(unittest.TestCase):
    def test_arguments_are_bound_to_the_signature(self):
        api = {"processes": m.processes}
        deadline = time.monotonic() + 5
        self.assertIn("bad arguments", m._serve_call(api, "processes", {"bogus": 1}, 1, deadline)["error"])
        with mock.patch.object(m, "processes", wraps=m.processes):
            with mock.patch.object(m, "_process_entries", return_value=[]):
                self.assertEqual(m._serve_call(api, "processes", {"top": 3}, 1, deadline),
                                 {"ok": {"processes": [], "inaccessible": 0}})

    def test_function_errors_are_returned_to_the_sandbox(self):
        reply = m._serve_call({"read_file": m.read_file}, "read_file", {"path": str(_OUTSIDE / "x")}, 1,
                              time.monotonic() + 5)
        self.assertTrue(reply["error"].startswith("PermissionError: "), reply)

    def test_call_budget_is_enforced(self):
        with mock.patch.object(m, "CODE_MAX_TOOL_CALLS", 2):
            reply = m._serve_call({"network": m.network}, "network", {}, 3, time.monotonic() + 5)
        self.assertIn("budget of 2 calls", reply["error"])

    def test_command_timeout_is_clamped_to_the_execution_deadline(self):
        with mock.patch.object(m, "run_command", autospec=True, return_value={}) as run:
            m._serve_call({"run_command": m.run_command}, "run_command",
                          {"command": "x", "timeout": 600}, 1, time.monotonic() + 10)
        self.assertLessEqual(run.call_args.args[1], 10)


class RpcTests(unittest.TestCase):
    def test_nonfinite_request_id_is_invalid(self):
        resp = m.handle_rpc({"jsonrpc": "2.0", "id": float("inf"), "method": "ping"})
        self.assertEqual(resp["error"]["code"], -32600)

    def test_unknown_method_with_explicit_null_id_returns_error(self):
        resp = m.handle_rpc({"jsonrpc": "2.0", "id": None, "method": "unknown"})
        self.assertEqual(resp["error"]["code"], -32601)

    def test_notification_with_invalid_params_returns_none(self):
        resp = m.handle_rpc({"jsonrpc": "2.0", "method": "notifications/invalid", "params": "bad"})
        self.assertIsNone(resp)

    def test_initialize(self):
        resp = m.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(resp["result"]["protocolVersion"], m.PROTOCOL_VERSION)
        self.assertIn("capabilities", resp["result"])
        # build-installer.ps1 stamps the installer from the same release line.
        release = re.search(
            r"^Version ([0-9]+\.[0-9]+\.[0-9]{8} [A-Z]+ [A-Z]+)$",
            Path(m.__file__).read_text(encoding="utf-8"),
            re.MULTILINE,
        ).group(1)
        self.assertEqual(resp["result"]["serverInfo"], {"name": m.SERVICE_NAME, "version": release})

    def test_tools_list_offers_only_execute_code(self):
        resp = m.handle_rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tools = resp["result"]["tools"]
        self.assertEqual([tool["name"] for tool in tools], ["execute_code"])
        self.assertEqual(tools[0]["inputSchema"]["required"], ["code"])

    def test_unknown_tool(self):
        for name in ("nope", "run_command", "system_info"):
            with self.subTest(name=name):
                self.assertEqual(_call(name)["error"]["code"], -32602)

    def test_invalid_code_arguments_are_rejected(self):
        with mock.patch.object(m, "execute_code") as execute:
            for arguments in ({}, {"code": ""}, {"code": "  "}, {"code": 1}, {"code": "x", "extra": 1},
                              {"code": "x" * (m.MAX_CODE_BYTES + 1)}):
                with self.subTest(arguments=str(arguments)[:40]):
                    self.assertEqual(_call("execute_code", **arguments)["error"]["code"], -32602)
            execute.assert_not_called()

    def test_execution_payload_is_returned_as_json_text(self):
        with mock.patch.object(m, "execute_code", return_value=({"result": [1, "\u00e9"]}, False)) as execute:
            resp = _call("execute_code", code="result = 1")
        execute.assert_called_once_with("result = 1")
        self.assertFalse(resp["result"]["isError"])
        self.assertEqual(json.loads(resp["result"]["content"][0]["text"]), {"result": [1, "\u00e9"]})
        with mock.patch.object(m, "execute_code", return_value=({"error": "boom"}, True)):
            self.assertTrue(_call("execute_code", code="x")["result"]["isError"])

    def test_concurrent_execution_limit(self):
        with mock.patch.object(m, "EXECUTION_SEM", threading.BoundedSemaphore(1)) as semaphore:
            semaphore.acquire()
            payload, is_error = m.execute_code("result = 1")
        self.assertTrue(is_error)
        self.assertIn("too many concurrent executions", payload["error"])

    def test_missing_sandbox_runtime_is_reported(self):
        with mock.patch.object(m, "SANDBOX_RUNTIME_DIR", _OUTSIDE / "missing"):
            payload, is_error = m.execute_code("result = 1")
        self.assertTrue(is_error)
        self.assertIn("sandbox unavailable", payload["error"])

    def test_notification_returns_none(self):
        self.assertIsNone(m.handle_rpc({"jsonrpc": "2.0", "method": "notifications/initialized"}))


def _vendored_runtime_zip():
    arch = "arm64" if platform.machine().upper() == "ARM64" else "amd64"
    return next((Path(__file__).parent / "vendor" / "python").glob(f"python-*-embed-{arch}.zip"))


class SandboxTests(unittest.TestCase):
    """End-to-end tests against a real AppContainer sandbox runtime."""

    @classmethod
    def setUpClass(cls):
        cls.directory = Path(tempfile.mkdtemp(prefix="code_mode_test_sandbox_"))
        cls.addClassCleanup(shutil.rmtree, cls.directory, ignore_errors=True)
        source = cls.directory / "python"
        cls.source = source
        with zipfile.ZipFile(_vendored_runtime_zip()) as archive:
            archive.extractall(source)
        cls.runtime = cls.directory / "sandbox-python"
        m.prepare_sandbox_runtime(source, cls.runtime)

    def setUp(self):
        for patcher in (
            mock.patch.object(m, "SANDBOX_RUNTIME_DIR", self.runtime),
            mock.patch.object(m, "READ_ONLY", True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_code(self, code):
        return m.execute_code(code)

    def assertSandboxError(self, code, pattern):
        payload, is_error = self.run_code(code)
        self.assertTrue(is_error, payload)
        self.assertRegex(payload["error"], pattern)
        return payload

    def test_prepared_runtime_has_no_isolation_manifests(self):
        modules = [path for path in self.runtime.rglob("*") if path.suffix.lower() in (".dll", ".pyd")]
        self.assertTrue(modules)
        for path in modules:
            self.assertEqual(m._isolation_manifest_languages(path), [], path)

    def test_startup_stderr_does_not_corrupt_protocol(self):
        bootstrap = (
            "import sys;sys.stderr.write('Failed to find real location of python.exe\\n');"
            "sys.stderr.flush();" + m.SANDBOX_BOOTSTRAP
        )
        with mock.patch.object(m, "SANDBOX_BOOTSTRAP", bootstrap):
            payload, is_error = self.run_code("result = 42")
        self.assertFalse(is_error, payload)
        self.assertEqual(payload["result"], 42)

    def test_result_output_and_relayed_calls(self):
        payload, is_error = self.run_code(
            "print('h\u00e9llo')\n"
            "info = system_info()\n"
            "result = {'hostname': info['hostname'], 'count': len(processes(top=2)['processes'])}"
        )
        self.assertFalse(is_error, payload)
        self.assertEqual(payload, {
            "result": {"hostname": socket.gethostname(), "count": 2},
            "stdout": "h\u00e9llo\n", "stdout_truncated": False, "api_calls": 2,
        })

    def test_user_exceptions_and_function_errors_are_reported(self):
        payload = self.assertSandboxError("1 / 0", "ZeroDivisionError")
        self.assertIn('File "<code>", line 1', payload["error"])
        self.assertSandboxError("processes(bogus=1)", "ToolError: bad arguments")
        self.assertSandboxError("processes(name_filter=1)", "ToolError: TypeError: name_filter must be a string")
        self.assertSandboxError("syntax error here", "SyntaxError")

    def test_policy_disabled_functions_do_not_exist(self):
        self.assertSandboxError("run_command('whoami')", "NameError: name 'run_command'")
        self.assertSandboxError("write_file('C:/x.txt', 'x')", "NameError: name 'write_file'")

    def test_sandbox_cannot_read_protected_settings_through_broker(self):
        with mock.patch.object(m, "FILE_ROOTS", []):
            self.assertSandboxError(
                f"read_file({str(m.PARAMETERS_FILE)!r})",
                "PermissionError: BLOCKED",
            )

    def test_read_write_server_relays_changes(self):
        target = _ROOT / "sandbox-written.txt"
        with mock.patch.object(m, "READ_ONLY", False):
            payload, is_error = self.run_code(
                f"write_file({str(target)!r}, 'changed')\n"
                "result = run_command('Write-Output 42')['output'].strip()"
            )
        self.assertFalse(is_error, payload)
        self.assertEqual(payload["result"], "42")
        self.assertEqual(target.read_text(encoding="utf-8"), "changed")

    def test_relayed_command_uses_bundled_python_before_path_stub(self):
        stub = self.directory / "store-stub"
        stub.mkdir(exist_ok=True)
        (stub / "python.exe").write_bytes(b"not a Python executable")
        runtime_python = self.source / "python.exe"
        path = str(stub) + os.pathsep + os.environ.get("PATH", "")
        with (
            mock.patch.object(m, "READ_ONLY", False),
            mock.patch.object(sys, "executable", str(runtime_python)),
            mock.patch.dict(os.environ, {"PATH": path}),
        ):
            payload, is_error = self.run_code(
                "result = [run_command('python -c \"import sys; print(sys.executable)\"'), "
                "run_command('Write-Output $env:PATH')]"
            )
            self.assertEqual(os.environ["PATH"], path)
        self.assertFalse(is_error, payload)
        python_result, path_result = payload["result"]
        self.assertEqual(python_result["exit_code"], 0, payload)
        self.assertEqual(Path(python_result["output"].strip()), runtime_python)
        self.assertEqual(path_result["exit_code"], 0, payload)
        self.assertEqual(path_result["output"].strip(), str(self.source) + os.pathsep + path)

    def test_result_must_be_json_serializable_and_bounded(self):
        self.assertSandboxError("result = object()", "not JSON-serializable")
        self.assertSandboxError("result = float('nan')", "not JSON-serializable")
        with mock.patch.object(m, "MAX_OUTPUT", 100):
            self.assertSandboxError("result = 'x' * 200", "exceeds 100 characters")
            payload, is_error = self.run_code("print('y' * 200)")
        self.assertFalse(is_error, payload)
        self.assertEqual(payload["stdout"], "y" * 100)
        self.assertTrue(payload["stdout_truncated"])

    def test_sandbox_cannot_read_private_files(self):
        secret = _OUTSIDE / "sandbox-secret.txt"
        secret.write_text("secret")
        payload = self.assertSandboxError(f"result = open({str(secret)!r}).read()", "PermissionError")
        self.assertNotIn("secret\"", json.dumps(payload))

    def test_sandbox_cannot_write_files(self):
        target = Path(tempfile.gettempdir()) / "code-mode-sandbox-write-test.txt"
        self.assertSandboxError(f"open({str(target)!r}, 'w').write('x')", "PermissionError")
        self.assertFalse(target.exists())

    def test_sandbox_has_no_network_or_child_processes(self):
        self.assertSandboxError("import socket; socket.create_connection(('127.0.0.1', 1))",
                                "ImportError|OSError")
        self.assertSandboxError("import subprocess; subprocess.run(['cmd', '/c', 'echo'])", "OSError")

    def test_sandbox_cannot_open_the_service_process(self):
        code = (
            "import ctypes\n"
            f"handle = ctypes.windll.kernel32.OpenProcess(0x1F0FFF, False, {os.getpid()})\n"
            "result = handle"
        )
        payload, is_error = self.run_code(code)
        self.assertFalse(is_error, payload)
        self.assertEqual(payload["result"], 0)

    def test_sandbox_environment_has_no_secrets(self):
        with mock.patch.dict(os.environ, {"CODE_MODE_API_KEY": "sandbox-must-not-see-this"}):
            payload, is_error = self.run_code("import os; result = sorted(os.environ)")
        self.assertFalse(is_error, payload)
        self.assertNotIn("CODE_MODE_API_KEY", payload["result"])

    def test_timeout_terminates_the_sandbox(self):
        with mock.patch.object(m, "CODE_TIMEOUT", 2):
            start = time.monotonic()
            self.assertSandboxError("while True: pass", "exceeded 2s and was terminated")
        self.assertLess(time.monotonic() - start, 10)

    def test_memory_limit(self):
        with mock.patch.object(m, "CODE_MAX_MEMORY_MB", 64):
            self.assertSandboxError("x = bytearray(256 * 1024 * 1024)", "MemoryError")

    def test_call_budget(self):
        with mock.patch.object(m, "CODE_MAX_TOOL_CALLS", 3):
            self.assertSandboxError("for _ in range(5): network()", "budget of 3 calls")

    def test_protocol_violation_fails_closed(self):
        self.assertSandboxError(
            "import sys; sys.__stdout__.write('junk\\n'); sys.__stdout__.flush()",
            "^sandbox protocol violation: junk$",
        )
        self.assertSandboxError("import os; os._exit(3)", r"exit code 0x00000003")

    def test_execute_code_over_rpc(self):
        resp = _call("execute_code", code="result = network()['errors']")
        self.assertFalse(resp["result"]["isError"], resp)
        self.assertEqual(json.loads(resp["result"]["content"][0]["text"])["result"], [])


PROCESS_SYNCHRONIZE_TERMINATE = 0x00100001
WAIT_TIMEOUT = 0x102


def _pid_alive(pid):
    try:
        handle = _winapi.OpenProcess(PROCESS_SYNCHRONIZE_TERMINATE, False, pid)
    except OSError:
        return False
    try:
        return _winapi.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT
    finally:
        _winapi.CloseHandle(handle)


def _kill_pid(pid):
    try:
        handle = _winapi.OpenProcess(PROCESS_SYNCHRONIZE_TERMINATE, False, pid)
    except OSError:
        return
    try:
        with contextlib.suppress(OSError):
            _winapi.TerminateProcess(handle, 1)
        _winapi.WaitForSingleObject(handle, 2000)
    finally:
        _winapi.CloseHandle(handle)


class CommandJobTests(unittest.TestCase):
    def _spawn_descendant_command(self, child_code, pid_file):
        return (
            "import pathlib, subprocess, sys; "
            f"child = subprocess.Popen([sys.executable, '-c', {child_code!r}]); "
            f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid)); "
            "print(child.pid, flush=True)"
        )

    def test_continuously_writing_descendant_cannot_block_drainer(self):
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "child.pid"
            command = self._spawn_descendant_command(
                "import os\nwhile True: os.write(1, b'x' * 4096)", pid_file
            )
            result = []
            runner = threading.Thread(
                target=lambda: result.append(m._run_bounded_argv([sys.executable, "-c", command], 5))
            )
            try:
                runner.start()
                runner.join(timeout=3)
                returned = not runner.is_alive()
            finally:
                if pid_file.exists():
                    _kill_pid(int(pid_file.read_text()))
                runner.join(timeout=2)
        self.assertTrue(returned, "runner blocked while a descendant kept stdout readable")
        rc, text, timed_out, truncated = result[0]
        self.assertEqual((rc, timed_out), (0, False))
        self.assertTrue(text)
        self.assertLessEqual(len(text), m.MAX_OUTPUT)
        self.assertIsInstance(truncated, bool)
        self.assertFalse(any(
            thread.is_alive() and thread.name == "code-mode-command-output-drainer"
            for thread in threading.enumerate()
        ))

    def test_descendant_survives_normal_exit_without_holding_drainer(self):
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "child.pid"
            command = self._spawn_descendant_command("import time; time.sleep(60)", pid_file)
            descendant_pid = None
            try:
                start = time.monotonic()
                rc, text, timed_out, truncated = m._run_bounded_argv([sys.executable, "-c", command], 5)
                descendant_pid = int(text.strip())
                self.assertLess(time.monotonic() - start, 3)
                self.assertEqual((rc, timed_out, truncated), (0, False, False))
                self.assertTrue(_pid_alive(descendant_pid))
            finally:
                if descendant_pid is None and pid_file.exists():
                    descendant_pid = int(pid_file.read_text())
                if descendant_pid is not None:
                    _kill_pid(descendant_pid)

    def test_excess_output_is_drained_before_child_exits(self):
        command = "import sys, time; sys.stdout.write('abcdef'); sys.stdout.flush(); time.sleep(8)"
        with mock.patch.object(m, "MAX_OUTPUT", 5):
            start = time.monotonic()
            _, text, timed_out, truncated = m._run_bounded_argv(
                [sys.executable, "-c", command], 6
            )
        self.assertLess(time.monotonic() - start, 4)
        self.assertEqual(text, "abcde")
        self.assertFalse(timed_out)
        self.assertTrue(truncated)

    def test_output_at_exact_limit_is_not_truncated(self):
        with mock.patch.object(m, "MAX_OUTPUT", 5):
            rc, text, timed_out, truncated = m._run_bounded_argv(
                [sys.executable, "-c", "print('abcde', end='')"], 5
            )
        self.assertEqual((rc, text, timed_out, truncated), (0, "abcde", False, False))

    def test_incremental_output_preserves_split_utf8_and_newlines(self):
        command = (
            "import sys, time; "
            "[(sys.stdout.buffer.write(bytes([b])), sys.stdout.buffer.flush(), time.sleep(.02)) "
            "for b in (195, 169, 13, 10, 120)]"
        )
        rc, text, timed_out, truncated = m._run_bounded_argv([sys.executable, "-c", command], 5)
        self.assertEqual((rc, text, timed_out, truncated), (0, "\u00e9\nx", False, False))

    def test_stdin_bytes_are_passed_unchanged(self):
        command = "import sys; print(sys.stdin.buffer.read().hex(), end='')"
        rc, text, _, _ = m._run_bounded_argv([sys.executable, "-c", command], 5, input_text="pw\u00e9\n")
        self.assertEqual((rc, text), (0, "pw\u00e9\n".encode("utf-8").hex()))

    def test_run_command_uses_powershell_with_utf8_and_plain_text_errors(self):
        with mock.patch.object(m, "READ_ONLY", False):
            result = m.run_command(
                "Write-Output 'h\u00e9llo \u4e2d'; Write-Error boom; "
                "$PSVersionTable.PSVersion.Major; exit 3"
            )
        self.assertEqual((result["exit_code"], result["timed_out"], result["truncated"]), (3, False, False))
        output = result["output"]
        self.assertTrue(output.startswith("h\u00e9llo \u4e2d\n"), output)
        self.assertIn(": boom\n", output)
        self.assertNotIn("CLIXML", output)
        self.assertTrue(output.rstrip().endswith("\n5"), output)
        self.assertFalse(any(
            name.startswith(m.COMMAND_SCRIPT_PREFIX) for name in os.listdir(tempfile.gettempdir())
        ))

    def _background_marker_command(self, directory, tail):
        marker = Path(directory) / "survived"
        script = Path(directory) / "background.py"
        script.write_text(
            f"import pathlib, time; time.sleep(1.5); pathlib.Path({str(marker)!r}).write_text('x')"
        )
        command = (
            f"Start-Process -WindowStyle Hidden -FilePath '{sys.executable}' "
            f"-ArgumentList '\"{script}\"'; {tail}"
        )
        return marker, command

    def test_timeout_kills_background_descendant(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(m, "READ_ONLY", False):
            marker, command = self._background_marker_command(directory, "Start-Sleep 30")
            result = m.run_command(command, timeout=1)
            self.assertEqual((result["exit_code"], result["timed_out"]), (None, True))
            time.sleep(2)
            self.assertFalse(marker.exists())

    def test_output_truncation_kills_background_descendant(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(m, "READ_ONLY", False):
            marker, command = self._background_marker_command(
                directory, "while ($true) { 'x' * 100 }"
            )
            with mock.patch.object(m, "MAX_OUTPUT", 1024):
                result = m.run_command(command, timeout=10)
            self.assertTrue(result["truncated"])
            self.assertEqual(len(result["output"]), 1024)
            time.sleep(2)
            self.assertFalse(marker.exists())


class HttpHandlerTests(unittest.TestCase):
    def setUp(self):
        self.api_key_patch = mock.patch.object(m, "API_KEY", "test-secret")
        self.api_key_patch.start()
        self.allowed_sources_patch = mock.patch.object(m, "ALLOWED_SOURCES", None)
        self.allowed_sources_patch.start()
        self.server = m.BoundedThreadingHTTPServer(
            ("127.0.0.1", 0), m.Handler, max_connections=1
        )
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()
        self.host, self.port = self.server.server_address

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.server_thread.join(timeout=2)
        self.api_key_patch.stop()
        self.allowed_sources_patch.stop()

    def test_default_source_filter_accepts_only_loopback(self):
        self.assertTrue(m._source_is_allowed("127.0.0.1", None))
        self.assertTrue(m._source_is_allowed("::1", None))
        self.assertFalse(m._source_is_allowed("192.0.2.1", None))

    def test_configured_source_filter_matches_exact_addresses(self):
        allowed = frozenset({m.ipaddress.ip_address("192.0.2.10")})
        self.assertTrue(m._source_is_allowed("192.0.2.10", allowed))
        self.assertFalse(m._source_is_allowed("192.0.2.11", allowed))

    def test_disallowed_client_is_closed_before_http_handling(self):
        allowed = frozenset({m.ipaddress.ip_address("192.0.2.10")})
        connection = http.client.HTTPConnection(self.host, self.port, timeout=2)
        try:
            with mock.patch.object(m, "ALLOWED_SOURCES", allowed), \
                 mock.patch("sys.stderr", new_callable=io.StringIO), \
                 self.assertRaises((http.client.HTTPException, OSError)):
                connection.request(
                    "POST",
                    m.ENDPOINT,
                    body='{"jsonrpc":"2.0","id":1,"method":"ping"}',
                    headers={"Authorization": "Bearer test-secret"},
                )
                connection.getresponse()
        finally:
            connection.close()

    def _post(self, headers=None, body=None):
        deadline = time.monotonic() + 2
        while True:
            connection = http.client.HTTPConnection(self.host, self.port, timeout=2)
            try:
                connection.request(
                    "POST",
                    m.ENDPOINT,
                    body=body if body is not None else json.dumps(
                        {"jsonrpc": "2.0", "id": 1, "method": "ping"}
                    ),
                    headers=headers or {"Authorization": "Bearer test-secret"},
                )
                response = connection.getresponse()
                payload = response.read()
                if response.status != 503:
                    return response.status, payload
            except (ConnectionAbortedError, ConnectionResetError):
                pass
            finally:
                connection.close()
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)

    def _raw_connection_status(self):
        connection = socket.create_connection((self.host, self.port), timeout=2)
        try:
            response = connection.recv(4096)
            return int(response.split(b" ", 2)[1])
        finally:
            connection.close()

    def test_authorization_and_api_key_headers_authenticate(self):
        for headers in (
            {"Authorization": "Bearer test-secret"},
            {"X-API-Key": "test-secret"},
        ):
            with self.subTest(headers=headers):
                status, payload = self._post(headers)
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(payload)["result"], {})

    def test_bare_authorization_value_is_rejected(self):
        status, payload = self._post({"Authorization": "test-secret"})
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(payload)["error"], "unauthorized")

    def test_valid_api_key_is_accepted_when_other_header_is_invalid(self):
        status, payload = self._post(
            {"Authorization": "wrong", "X-API-Key": "test-secret"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload)["result"], {})

    def test_unauthorized_request_is_rejected(self):
        status, payload = self._post({"Authorization": "wrong"})
        self.assertEqual(status, 401)
        body = json.loads(payload)
        self.assertEqual(body["error"], "unauthorized")
        self.assertIn("Authorization: Bearer", body["message"])
        self.assertIn("X-API-Key: <key>", body["message"])
        self.assertNotIn("******", body["message"])

    def test_json_decoder_recursion_error_is_a_parse_error(self):
        body = "[" * 10000 + "0" + "]" * 10000
        with mock.patch.object(m.json, "loads", side_effect=RecursionError("nested JSON")):
            status, payload = self._post(
                {"Authorization": "Bearer test-secret"},
                body=body,
            )
        self.assertEqual(status, 200)
        parsed = json.loads(payload)
        self.assertEqual(parsed["error"]["code"], -32700)

    def test_malformed_and_oversized_requests_are_rejected(self):
        status, payload = self._post(
            {"Authorization": "Bearer test-secret"}, body="{"
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload)["error"]["code"], -32700)

        status, _ = self._post(
            {
                "Authorization": "Bearer test-secret",
                "Content-Length": str(m.MAX_REQUEST_BYTES + 1),
            },
            body=b"",
        )
        self.assertEqual(status, 413)

    def test_json_rpc_batch_and_response_limits(self):
        def request(index):
            return {
                "jsonrpc": "2.0", "id": index, "method": "tools/call",
                "params": {"name": "execute_code", "arguments": {"code": "result = 1"}},
            }

        with mock.patch.object(m, "execute_code", return_value=({"result": 1}, False)) as execute:
            status, payload = self._post(body=json.dumps([request(i) for i in range(m.MAX_BATCH_REQUESTS + 1)]))
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload)["error"]["code"], -32600)
        execute.assert_not_called()

        large = mock.patch.object(m, "execute_code", return_value=({"result": "x" * 1024}, False))
        with large, mock.patch.object(m, "MAX_RESPONSE_BYTES", 512):
            status, payload = self._post(body=json.dumps([request(1)]))
        self.assertEqual(status, 200)
        overflow = json.loads(payload)
        self.assertIsInstance(overflow, list)
        self.assertEqual(overflow[0]["id"], 1)
        self.assertEqual(overflow[0]["error"]["code"], -32000)

        with large, mock.patch.object(m, "MAX_RESPONSE_BYTES", 512):
            status, payload = self._post(body=json.dumps(request(1)))
        single_overflow = json.loads(payload)
        self.assertEqual(status, 200)
        self.assertEqual(single_overflow["id"], 1)
        self.assertEqual(single_overflow["error"]["code"], -32000)
        self.assertLessEqual(len(payload), 512)

        with large, mock.patch.object(m, "MAX_RESPONSE_BYTES", 512):
            status, payload = self._post(
                {"Authorization": "Bearer test-secret", "Accept": "text/event-stream"},
                body=json.dumps([request(1)]),
            )
        self.assertEqual(status, 200)
        self.assertLessEqual(len(payload), 512)
        self.assertTrue(payload.startswith(b"event: message\n"))
        self.assertIn("response exceeds 512 bytes", payload.decode("utf-8"))

    def test_handle_one_request_cancels_previous_request_timer(self):
        handler = object.__new__(m.Handler)
        previous_timer = mock.Mock()
        next_timer = mock.Mock()
        handler._request_timer = previous_timer

        with (
            mock.patch.object(
                m.BaseHTTPRequestHandler,
                "handle_one_request",
            ),
            mock.patch.object(
                m.threading,
                "Timer",
                return_value=next_timer,
            ),
        ):
            handler.handle_one_request()

        previous_timer.cancel.assert_called_once_with()
        next_timer.start.assert_called_once_with()

    def test_slow_request_line_is_closed_at_absolute_deadline(self):
        with mock.patch.object(m, "HTTP_SOCKET_TIMEOUT", 0.4):
            slow = socket.create_connection((self.host, self.port), timeout=2)
            try:
                slow.sendall(b"G")
                deadline = time.monotonic() + 2
                while self.server._request_slots.acquire(blocking=False):
                    self.server._request_slots.release()
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
                while True:
                    time.sleep(0.1)
                    try:
                        slow.sendall(b"E")
                    except OSError:
                        pass
                    if self.server._request_slots.acquire(blocking=False):
                        self.server._request_slots.release()
                        break
                    self.assertLess(time.monotonic(), deadline)
                status, _ = self._post({"Authorization": "Bearer test-secret"})
                self.assertEqual(status, 200)
            finally:
                slow.close()

    def test_active_sse_connection_limit_and_recovery(self):
        with mock.patch.object(m, "SSE_HEARTBEAT_SECONDS", 0.01):
            stream = socket.create_connection((self.host, self.port), timeout=2)
            try:
                stream.settimeout(2)
                stream.sendall(
                    f"GET {m.ENDPOINT} HTTP/1.1\r\n"
                    f"Host: {self.host}:{self.port}\r\n"
                    "Authorization: Bearer test-secret\r\n"
                    "Connection: keep-alive\r\n\r\n".encode("ascii")
                )
                received = b""
                while b": connected" not in received:
                    received += stream.recv(4096)
                self.assertIn(b"200 OK", received)

                status = self._raw_connection_status()
                self.assertEqual(status, 503)
            finally:
                stream.close()

            deadline = time.monotonic() + 2
            while True:
                status, _ = self._post({"Authorization": "Bearer test-secret"}, body=b"")
                if status == 200:
                    break
                self.assertEqual(status, 503)
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)

    def test_slow_header_read_consumes_connection_slot_and_recovers(self):
        slow = socket.create_connection((self.host, self.port), timeout=2)
        try:
            slow.sendall(
                f"POST {m.ENDPOINT} HTTP/1.1\r\n"
                f"Host: {self.host}:{self.port}\r\n"
                "Authorization: Bearer test-secret\r\n".encode("ascii")
            )
            deadline = time.monotonic() + 2
            while self.server._request_slots.acquire(blocking=False):
                self.server._request_slots.release()
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.01)

            self.assertEqual(self._raw_connection_status(), 503)
        finally:
            slow.close()

        deadline = time.monotonic() + 2
        while not self.server._request_slots.acquire(blocking=False):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        self.server._request_slots.release()
        status, _ = self._post({"Authorization": "Bearer test-secret"})
        self.assertEqual(status, 200)


class TlsConfigurationTests(unittest.TestCase):
    def test_incomplete_tls_configuration_refuses_startup(self):
        for cert, key, client_ca, message in (
            ("server.crt", "", "", "must both be set"),
            ("", "server.key", "", "must both be set"),
            ("", "", "ca.crt", "requires CODE_MODE_TLS_CERT"),
            (str(_OUTSIDE / "missing.crt"), str(_OUTSIDE / "missing.key"), "", "cannot load"),
        ):
            with self.subTest(cert=cert, key=key, client_ca=client_ca):
                with self.assertRaisesRegex(SystemExit, message):
                    m._build_tls_context(cert, key, client_ca)

    def test_tls_is_disabled_when_unconfigured(self):
        self.assertIsNone(m._build_tls_context("", "", ""))


def _openssl(*args, cwd):
    subprocess.run(["openssl", *args], cwd=cwd, check=True, capture_output=True, timeout=60)


def _issue_test_certificate(directory, name, extended_key_usage, extra_extensions=""):
    _openssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
             "-keyout", f"{name}.key", "-out", f"{name}.csr", "-subj", f"/CN={name}", cwd=directory)
    (directory / f"{name}.ext").write_text(
        "basicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature\n"
        f"extendedKeyUsage={extended_key_usage}\n"
        "subjectKeyIdentifier=hash\n"
        "authorityKeyIdentifier=keyid\n"
        + extra_extensions
    )
    _openssl("x509", "-req", "-in", f"{name}.csr", "-CA", "ca.crt", "-CAkey", "ca.key",
             "-CAcreateserial", "-days", "2", "-extfile", f"{name}.ext",
             "-out", f"{name}.crt", cwd=directory)


class TlsServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if shutil.which("openssl") is None:
            raise unittest.SkipTest("openssl CLI is unavailable")
        cls.tmp = Path(tempfile.mkdtemp(prefix="code_mode_test_tls_"))
        _openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                 "-nodes", "-keyout", "ca.key", "-out", "ca.crt", "-days", "2",
                 "-subj", "/CN=code-mode-test-ca",
                 "-addext", "basicConstraints=critical,CA:TRUE",
                 "-addext", "keyUsage=critical,keyCertSign,cRLSign", cwd=cls.tmp)
        _issue_test_certificate(cls.tmp, "server", "serverAuth",
                                "subjectAltName=IP:127.0.0.1,DNS:localhost\n")
        _issue_test_certificate(cls.tmp, "client", "clientAuth")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        api_key_patch = mock.patch.object(m, "API_KEY", "test-secret")
        api_key_patch.start()
        self.addCleanup(api_key_patch.stop)

    def test_tls_private_key_accessible_to_other_users_is_refused(self):
        key = self.tmp / "users-readable.key"
        shutil.copyfile(self.tmp / "server.key", key)
        subprocess.run(["icacls", str(key), "/grant", "*S-1-5-32-545:(R)"],
                       check=True, capture_output=True)
        with self.assertRaisesRegex(SystemExit, "CODE_MODE_TLS_KEY .* also accessible to: S-1-5-32-545"):
            m._build_tls_context(str(self.tmp / "server.crt"), str(key), "")

    def _start(self, client_ca="", max_connections=4):
        context = m._build_tls_context(
            str(self.tmp / "server.crt"), str(self.tmp / "server.key"), client_ca
        )
        server = m.BoundedThreadingHTTPServer(
            ("127.0.0.1", 0), m.Handler, max_connections=max_connections, ssl_context=context
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.addCleanup(stop)
        return server.server_address[1]

    def _client_context(self, with_client_cert=False):
        context = ssl.create_default_context(cafile=str(self.tmp / "ca.crt"))
        if with_client_cert:
            context.load_cert_chain(str(self.tmp / "client.crt"), str(self.tmp / "client.key"))
        return context

    def _https_ping(self, port, context):
        connection = http.client.HTTPSConnection("127.0.0.1", port, timeout=2, context=context)
        try:
            connection.request("POST", m.ENDPOINT, body='{"jsonrpc":"2.0","id":1,"method":"ping"}',
                               headers={"Authorization": "Bearer test-secret"})
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def test_https_request_succeeds_and_cleartext_is_rejected(self):
        port = self._start()
        status, payload = self._https_ping(port, self._client_context())
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload)["result"], {})

        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        try:
            with self.assertRaises((http.client.HTTPException, OSError)):
                connection.request("POST", m.ENDPOINT, body="{}",
                                   headers={"Authorization": "Bearer test-secret"})
                connection.getresponse().read()
        finally:
            connection.close()

    def test_client_certificate_is_required_when_client_ca_is_set(self):
        port = self._start(client_ca=str(self.tmp / "ca.crt"))
        with self.assertRaises((http.client.HTTPException, OSError)):
            self._https_ping(port, self._client_context())
        status, _ = self._https_ping(port, self._client_context(with_client_cert=True))
        self.assertEqual(status, 200)

    def test_stalled_handshake_releases_connection_slot(self):
        with mock.patch.object(m, "HTTP_SOCKET_TIMEOUT", 0.2):
            port = self._start(max_connections=1)
            stalled = socket.create_connection(("127.0.0.1", port), timeout=2)
            self.addCleanup(stalled.close)
            deadline = time.monotonic() + 3
            while True:
                try:
                    status, _ = self._https_ping(port, self._client_context())
                    break
                except (http.client.HTTPException, OSError):
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.05)
        self.assertEqual(status, 200)

    def test_loopback_requirement_is_independent_of_tls(self):
        tls_env = {
            "CODE_MODE_API_KEY": "test-secret", "CODE_MODE_HOST": "192.0.2.1", "CODE_MODE_FILE_ROOTS": "",
            "CODE_MODE_TLS_CERT": str(self.tmp / "server.crt"),
            "CODE_MODE_TLS_KEY": str(self.tmp / "server.key"),
        }
        with mock.patch.dict(os.environ, {**tls_env, "CODE_MODE_REQUIRE_LOOPBACK": "true"}), \
             mock.patch.object(m.ThreadingHTTPServer, "serve_forever") as serve, \
             mock.patch("sys.stderr", new_callable=io.StringIO):
            with self.assertRaisesRegex(SystemExit, "non-loopback"):
                runpy.run_path(str(Path(m.__file__).resolve()), run_name="__main__")
        serve.assert_not_called()

        servers = []

        def fake_bind(server):
            servers.append(server)
            self.addCleanup(server.server_close)

        with mock.patch.dict(os.environ, {**tls_env, "CODE_MODE_REQUIRE_LOOPBACK": "false"}), \
             mock.patch.object(m.ThreadingHTTPServer, "server_bind", fake_bind), \
             mock.patch.object(m.ThreadingHTTPServer, "server_activate"), \
             mock.patch.object(m.ThreadingHTTPServer, "serve_forever") as serve, \
             mock.patch("sys.stdout", new_callable=io.StringIO) as stdout, \
             mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            runpy.run_path(str(Path(m.__file__).resolve()), run_name="__main__")
        serve.assert_called_once()
        self.assertIsNotNone(servers[0].ssl_context)
        self.assertIn("protected by TLS", stderr.getvalue())
        self.assertNotIn("cleartext", stderr.getvalue())
        self.assertIn("https://", stdout.getvalue())


class StartupAndDeploymentTests(unittest.TestCase):
    def test_documented_tls_smoke_payload_survives_windows_powershell_stdin_pipeline(self):
        guide = Path(__file__).with_name("Code Mode Server.md").read_text(encoding="utf-8")
        match = re.search(r"(?m)^\s*'([^']+)'\s*\|\s*curl\.exe", guide)
        self.assertIsNotNone(match, "TLS smoke-test curl payload not found")
        payload = match.group(1)
        python_path = str(Path(sys.executable)).replace("'", "''")
        command = (
            f"$python = '{python_path}'\n"
            f"'{payload}' | & $python -c \"import json,sys; print(json.dumps(json.loads(sys.stdin.read())))\"\n"
            "if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }\n"
        )
        encoded = base64.b64encode(command.encode("utf-16le")).decode("ascii")
        result = subprocess.run(
            [str(m.POWERSHELL), "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        request = json.loads(result.stdout)
        self.assertEqual(request, {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(m.handle_rpc(request), {"jsonrpc": "2.0", "id": 1, "result": {}})

    def test_installer_embeds_current_server(self):
        script = _installer_script()
        payload = re.search(r"\$ServerPayloadBase64 = @'\s*(.*?)\s*'@", script, re.DOTALL)
        digest = re.search(r"\$ServerSha256 = '([0-9a-f]{64})'", script)
        self.assertIsNotNone(payload)
        self.assertIsNotNone(digest)
        server = Path(m.__file__).read_bytes()
        self.assertEqual(base64.b64decode(payload.group(1)), server)
        self.assertEqual(digest.group(1), hashlib.sha256(server).hexdigest())

    def test_server_accepts_ipv6_loopback_requests(self):
        if not socket.has_ipv6:
            self.skipTest("IPv6 is unavailable")
        try:
            with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
                probe.bind(("::1", 0))
        except OSError:
            self.skipTest("IPv6 loopback is unavailable")

        with mock.patch.object(m, "API_KEY", "test-secret"):
            server = m.BoundedThreadingHTTPServer(("::1", 0), m.Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                conn = http.client.HTTPConnection("::1", server.server_address[1], timeout=2)
                try:
                    conn.request("POST", m.ENDPOINT, body='{"jsonrpc":"2.0","id":1,"method":"ping"}',
                                 headers={"Authorization": "Bearer test-secret"})
                    response = conn.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(json.loads(response.read())["result"], {})
                finally:
                    conn.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_server_binds_default_or_configured_listener(self):
        for settings, expected in (
            ({}, ("0.0.0.0", 9876)),
            ({"CODE_MODE_PORT": "8766"}, ("0.0.0.0", 8766)),
            ({"CODE_MODE_HOST": "127.0.0.2"}, ("127.0.0.2", 9876)),
            ({"CODE_MODE_REQUIRE_LOOPBACK": "true"}, ("127.0.0.1", 9876)),
        ):
            with (
                self.subTest(settings=settings),
                mock.patch.dict(os.environ, {"CODE_MODE_API_KEY": "test-secret", **settings}, clear=True),
                mock.patch.object(m.ThreadingHTTPServer, "server_bind", autospec=True) as bind,
                mock.patch.object(m.ThreadingHTTPServer, "server_activate"),
                mock.patch.object(m.ThreadingHTTPServer, "serve_forever"),
                mock.patch("sys.stdout", new_callable=io.StringIO),
                mock.patch("sys.stderr", new_callable=io.StringIO),
            ):
                config = runpy.run_path(m.__file__, run_name="__main__")
                with bind.call_args.args[0] as server:
                    self.assertEqual(server.server_address, expected)
                    self.assertTrue(m._source_is_allowed("127.0.0.1", config["ALLOWED_SOURCES"]))
                    self.assertFalse(m._source_is_allowed("192.0.2.1", config["ALLOWED_SOURCES"]))

    def test_resolved_non_loopback_bind_is_refused_before_serving(self):
        servers = []

        def fake_bind(server):
            servers.append(server)
            server.server_address = ("192.0.2.1", server.server_address[1])

        with mock.patch.dict(os.environ, {
                 "CODE_MODE_API_KEY": "test-secret", "CODE_MODE_HOST": "localhost",
                 "CODE_MODE_REQUIRE_LOOPBACK": "true", "CODE_MODE_FILE_ROOTS": "",
             }), \
             mock.patch.object(m.ThreadingHTTPServer, "server_bind", fake_bind), \
             mock.patch.object(m.ThreadingHTTPServer, "server_activate"), \
             mock.patch.object(m.ThreadingHTTPServer, "serve_forever") as serve, \
             mock.patch("sys.stderr", new_callable=io.StringIO):
            with self.assertRaisesRegex(SystemExit, "non-loopback"):
                runpy.run_path(str(Path(m.__file__).resolve()), run_name="__main__")
        serve.assert_not_called()
        self.assertEqual(servers[0].socket.fileno(), -1)

    def test_resolved_non_loopback_bind_warns_when_allowed(self):
        servers = []

        def fake_bind(server):
            servers.append(server)
            self.addCleanup(server.server_close)
            server.server_address = ("192.0.2.1", server.server_address[1])

        with mock.patch.dict(os.environ, {
                 "CODE_MODE_API_KEY": "test-secret", "CODE_MODE_HOST": "localhost",
                 "CODE_MODE_REQUIRE_LOOPBACK": "false", "CODE_MODE_FILE_ROOTS": "",
             }), \
             mock.patch.object(m.ThreadingHTTPServer, "server_bind", fake_bind), \
             mock.patch.object(m.ThreadingHTTPServer, "server_activate"), \
             mock.patch.object(m.ThreadingHTTPServer, "serve_forever") as serve, \
             mock.patch("sys.stdout", new_callable=io.StringIO), \
             mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            runpy.run_path(str(Path(m.__file__).resolve()), run_name="__main__")
        serve.assert_called_once()
        self.assertIn("non-loopback", stderr.getvalue())

    def _run_server(self, **overrides):
        env = os.environ.copy()
        for name in (
            "CODE_MODE_API_KEY",
            "CODE_MODE_ALLOW_INSECURE",
            "CODE_MODE_HOST",
            "CODE_MODE_REQUIRE_LOOPBACK",
            "CODE_MODE_PORT",
            "CODE_MODE_ALLOWED_SOURCES",
            "CODE_MODE_MAX_OUTPUT",
            "CODE_MODE_MAX_CONCURRENT_COMMANDS",
            "CODE_MODE_MAX_HTTP_CONNECTIONS",
            "CODE_MODE_FILE_ROOTS",
            "CODE_MODE_TLS_CERT",
            "CODE_MODE_TLS_KEY",
            "CODE_MODE_TLS_CLIENT_CA",
        ):
            env.pop(name, None)
        env.update(overrides)
        return subprocess.run(
            [sys.executable, str(Path(m.__file__).resolve())],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )

    def test_environment_example_does_not_contain_a_reusable_key(self):
        example = Path(__file__).with_name("system_parameters.env.example").read_text()
        key_line = next(
            (line for line in example.splitlines() if line.startswith("CODE_MODE_API_KEY=")),
            None,
        )
        self.assertEqual(key_line, "CODE_MODE_API_KEY=")

    def test_environment_example_has_no_ssh_configuration(self):
        example = Path(__file__).with_name("system_parameters.env.example").read_text()
        self.assertIn("variables such as $USER are not expanded", example)
        self.assertNotIn("CODE_MODE_SSH_", example)
        self.assertNotIn("ssh_command", example)

    def test_server_refuses_start_without_api_key(self):
        for allow_insecure in ("false", "true"):
            with self.subTest(allow_insecure=allow_insecure):
                result = self._run_server(
                    CODE_MODE_API_KEY="",
                    CODE_MODE_ALLOW_INSECURE=allow_insecure,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("REFUSING TO START: no CODE_MODE_API_KEY set", result.stderr)

    def test_server_refuses_example_api_key(self):
        result = self._run_server(CODE_MODE_API_KEY="PASTE-YOUR-GENERATED-KEY-HERE")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CODE_MODE_API_KEY is still the example placeholder", result.stderr)

    def test_server_refuses_invalid_capacity_limits(self):
        for name in ("CODE_MODE_MAX_OUTPUT", "CODE_MODE_MAX_CONCURRENT_COMMANDS", "CODE_MODE_MAX_HTTP_CONNECTIONS"):
            for value in ("not-an-integer", "0", "-1"):
                with self.subTest(name=name, value=value):
                    result = self._run_server(CODE_MODE_API_KEY="test-secret", **{name: value})
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(f"{name}=", result.stderr)
                    self.assertIn("must be a positive integer", result.stderr)

    def test_server_refuses_excessive_capacity_limits(self):
        limits = {
            "CODE_MODE_MAX_OUTPUT": m.MAX_OUTPUT_LIMIT,
            "CODE_MODE_MAX_CONCURRENT_COMMANDS": m.MAX_CONCURRENT_COMMANDS_LIMIT,
            "CODE_MODE_MAX_HTTP_CONNECTIONS": m.MAX_HTTP_CONNECTIONS_LIMIT,
        }
        for name, maximum in limits.items():
            with self.subTest(name=name):
                result = self._run_server(
                    CODE_MODE_API_KEY="test-secret",
                    **{name: str(maximum + 1)},
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"{name}=", result.stderr)
                self.assertIn(f"between 1 and {maximum}", result.stderr)

    def test_server_refuses_invalid_ports(self):
        for value in ("not-an-integer", "0", "-1", "65536"):
            with self.subTest(value=value):
                result = self._run_server(CODE_MODE_API_KEY="test-secret", CODE_MODE_PORT=value)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("CODE_MODE_PORT=", result.stderr)
                if value == "65536":
                    self.assertIn("between 1 and 65535", result.stderr)
                else:
                    self.assertIn("must be a positive integer", result.stderr)

    def test_server_refuses_invalid_allowed_sources(self):
        for value in ("192.0.2.0/24", "127.0.0.1,"):
            with self.subTest(value=value):
                result = self._run_server(
                    CODE_MODE_API_KEY="test-secret", CODE_MODE_ALLOWED_SOURCES=value
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("CODE_MODE_ALLOWED_SOURCES=", result.stderr)
                self.assertIn("exact IPv4 or IPv6 addresses", result.stderr)

    def test_documentation_auth_examples_do_not_use_redaction_marker(self):
        documentation = Path(__file__).with_name("Code Mode Server.md").read_text(encoding="utf-8")
        self.assertNotIn("Authorization: ******", documentation)
        self.assertNotIn('"Authorization":"******"', documentation)
        self.assertNotIn("CODE_MODE_ALLOW_INSECURE", documentation)
        self.assertIn("there is no unauthenticated override", documentation)

    def test_allowed_source_configuration_is_documented(self):
        documentation = Path(__file__).with_name("Code Mode Server.md").read_text(encoding="utf-8")
        example = Path(__file__).with_name("system_parameters.env.example").read_text(encoding="utf-8")
        self.assertIn("CODE_MODE_ALLOWED_SOURCES", documentation)
        self.assertIn("#CODE_MODE_ALLOWED_SOURCES=127.0.0.1,::1", example)
        self.assertIn("preserves existing network settings unless explicit network options are supplied", documentation)
        self.assertNotIn("forces loopback-only binding", documentation)

    def test_server_refuses_specific_non_loopback_address_without_opt_in(self):
        result = self._run_server(CODE_MODE_API_KEY="test-secret", CODE_MODE_HOST="192.0.2.1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CODE_MODE_REQUIRE_LOOPBACK", result.stderr)

    def test_server_refuses_non_loopback_when_required(self):
        result = self._run_server(
            CODE_MODE_API_KEY="test-secret",
            CODE_MODE_HOST="0.0.0.0",
            CODE_MODE_REQUIRE_LOOPBACK="true",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CODE_MODE_HOST is non-loopback", result.stderr)

    def test_server_refuses_unsupported_runtime(self):
        with mock.patch.object(sys, "platform", "linux"):
            with self.assertRaisesRegex(SystemExit, "Windows is the only supported runtime"):
                runpy.run_path(str(Path(m.__file__).resolve()), run_name="__main__")

    def test_service_has_an_explicit_startup_argument(self):
        self.assertEqual(m.SERVICE_ARGUMENT, "--service")
        self.assertFalse(m.RUN_AS_SERVICE)

    def test_installer_has_no_legacy_product_migration(self):
        script = _installer_script()
        for legacy_path in (
            "$LegacyServiceName",
            "$LegacyInstallDir",
            "$LegacyParametersFile",
            "Read-LegacyParameters",
            "Stop-LegacyService",
            "Restore-LegacyService",
            "Remove-LegacyInstallation",
        ):
            with self.subTest(legacy_path=legacy_path):
                self.assertNotIn(legacy_path, script)

    def test_install_script_embeds_a_service_with_scoped_access(self):
        script = _installer_script()
        self.assertIn("#Requires -Version 5.1", script)
        self.assertNotIn("#Requires -RunAsAdministrator", script)
        self.assertIn("$ServiceName = 'code-mode-server'", script)
        self.assertIn("$ServiceAccount = 'LocalSystem'", script)
        self.assertNotIn("'password=', ''", script)
        self.assertIn("function ConvertTo-NativeCommandLineArgument", script)
        self.assertIn("$startInfo.Arguments = $serializedArguments", script)
        self.assertNotIn("& sc.exe @Arguments", script)
        self.assertIn("function Initialize-ConfigAccess", script)
        self.assertIn("function Set-ParametersFileAccess", script)
        self.assertIn("function Get-ConfiguredNetworkSettings", script)
        self.assertIn("$acl.SetAccessRuleProtection($true, $false)", script)
        self.assertIn("$acl.SetOwner($administratorsIdentity)", script)
        config_access = _script_section(script, "function Initialize-ConfigAccess {", "function Assert-LocalAbsolutePath")
        self.assertIn("Set-PathOwner $LogDir", config_access)
        self.assertIn(
            "Get-ChildItem -LiteralPath $LogDir -Force -File -ErrorAction Stop",
            config_access,
        )
        self.assertIn(
            "Invoke-Icacls @($logFile.FullName, '/reset', '/Q')",
            config_access,
        )
        self.assertIn("& $TakeownExe /F $Path /A | Out-Null", script)
        self.assertNotIn("/D Y", script)
        self.assertLess(
            config_access.index("Set-PathOwner $LogDir"),
            config_access.index("'/setowner'"),
        )
        self.assertLess(
            config_access.index("restricting log access"),
            config_access.index("'/reset'"),
        )
        self.assertLess(
            config_access.index("restricting configuration access"),
            config_access.index("restricting log access"),
        )
        self.assertLess(
            config_access.index("restricting log access"),
            config_access.index("'/reset'"),
        )
        ensure_parameters = _script_section(script, "function Ensure-Parameters", "function Invoke-Icacls")
        self.assertLess(
            ensure_parameters.index("Initialize-ConfigAccess"),
            ensure_parameters.index("$values = Read-Parameters $ParametersFile"),
        )
        self.assertLess(
            ensure_parameters.index("Set-PathOwner $ParametersFile"),
            ensure_parameters.index("Set-ParametersFileAccess"),
        )
        self.assertLess(
            ensure_parameters.index("Set-ParametersFileAccess"),
            ensure_parameters.index("$values = Read-Parameters $ParametersFile"),
        )
        self.assertLess(
            ensure_parameters.index("[IO.File]::WriteAllText"),
            ensure_parameters.rindex("Set-ParametersFileAccess"),
        )
        self.assertIn("""-I -B "{1}" --service' -f $python, $server""", script)
        self.assertNotIn("--read-only", script)
        self.assertNotIn("CODE_MODE_ALLOW_CHANGES", script)
        self.assertNotIn("$values['CODE_MODE_FILE_ROOTS']", script)
        self.assertIn("$values['CODE_MODE_HOST'] = $DefaultHost", script)
        self.assertIn("$values['CODE_MODE_PORT'] = $DefaultPort", script)
        self.assertIn("$values['CODE_MODE_ALLOWED_SOURCES'] = $ConfiguredAllowedSources -join ','", script)
        self.assertIn("[switch]$EnableRemoteAccess", script)
        self.assertIn("[ValidateSet('127.0.0.1', '0.0.0.0')]", script)
        self.assertIn("[ValidateRange(1, 65535)]", script)
        self.assertIn("$DefaultHost = $ListenAddress", script)
        self.assertIn("$DefaultPort = [string]$ListenPort", script)
        self.assertIn("requires -EnableRemoteAccess.", script)
        self.assertIn("function Test-PayloadOnly", script)
        self.assertIn("[switch]$ValidatePayload", script)
        self.assertIn("Test-InstalledPayload", script)
        self.assertIn("$ServiceName.stage.$([guid]::NewGuid().ToString('N'))", script)
        self.assertIn("$ServiceName.backup.$([guid]::NewGuid().ToString('N'))", script)
        self.assertIn("$RestartDelayMs = 5000", script)
        self.assertIn("$RestartAttempts = 5", script)
        self.assertIn("$FailureResetSeconds = 60", script)
        self.assertIn("/inheritance:r", script)
        self.assertIn("secrets.token_urlsafe", script)
        self.assertNotIn("$PSScriptRoot", script)
        self.assertNotIn("Invoke-WebRequest", script)
        self.assertNotIn("DownloadFile", script)
        self.assertIn("[switch]$EnableRemoteAccess", script)
        self.assertIn("[ValidateSet('127.0.0.1', '0.0.0.0')]", script)
        self.assertIn("[ValidateRange(1, 65535)]", script)
        self.assertIn("$DefaultHost = $ListenAddress", script)
        self.assertIn("$DefaultPort = [string]$ListenPort", script)
        self.assertIn("$values['CODE_MODE_PORT'] = $DefaultPort", script)
        self.assertIn("$values['CODE_MODE_ALLOWED_SOURCES'] = $ConfiguredAllowedSources -join ','", script)
        self.assertIn("requires -EnableRemoteAccess.", script)
        self.assertRegex(script, r"\$ServerSha256 = '[0-9a-f]{64}'")
        self.assertRegex(script, r"AMD64 = '[0-9a-f]{64}'")
        self.assertRegex(script, r"ARM64 = '[0-9a-f]{64}'")
        self.assertNotIn("ApprovedRoots", script)
        self.assertNotIn("-Credential", script)
        guide = next(Path(__file__).parent.glob("Code Mode Server*.md")).read_text(encoding="utf-8")
        self.assertIn(".\\install-service.ps1", guide)
        self.assertIn("CODE_MODE_READ_ONLY=true", guide)
        self.assertIn("LocalSystem", guide)
        deployment_guide = Path(__file__).parent.joinpath(
            "docs", "gpo-client-deployment.md"
        ).read_text(encoding="utf-8")
        self.assertIn("system_parameters.env", deployment_guide)
        self.assertIn("CODE_MODE_PORT=8766", deployment_guide)
        self.assertNotIn(".\\install-service.ps1 -EnableRemoteAccess", deployment_guide)
        self.assertIn("10.193.29.9", deployment_guide)
        self.assertIn("0.0.0.0:9876", deployment_guide)
        self.assertFalse(Path(__file__).with_name("code-mode-server.service").exists())

    def test_installer_preflights_acl_and_valid_configuration_before_switch(self):
        installer = Path(__file__).with_name("install-service.ps1").resolve()
        script = r"""
$ErrorActionPreference = 'Stop'
$installerPath = '__INSTALLER__'
$tokens = $null
$parseErrors = $null
$sourceAst = [System.Management.Automation.Language.Parser]::ParseFile(
    $installerPath, [ref]$tokens, [ref]$parseErrors
)
if ($parseErrors.Count) { throw "Installer parse failed: $($parseErrors -join '; ')" }
foreach ($name in 'Read-Parameters', 'Get-ConfiguredNetworkSettings', 'Assert-BooleanSetting',
    'Assert-LocalAbsolutePath', 'Assert-TlsFile', 'Assert-TlsConfiguration',
    'Test-ParametersFileAcl', 'Assert-ExistingConfiguration',
    'Resolve-SourceEntries') {
    $functionNode = $sourceAst.FindAll({
        param($candidate)
        $candidate -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
            $candidate.Name -eq $name
    }, $true) | Select-Object -First 1
    if (-not $functionNode) { throw "Function not found: $name" }
    Invoke-Expression $functionNode.Extent.Text
}

$ParametersFile = Join-Path '__TEST_ROOT__' 'system_parameters.env'
$DefaultHost = '127.0.0.1'
$DefaultPort = '9876'
$NetworkSettingsFromFile = $true
$SystemSid = '*S-1-5-18'
$AdministratorsSid = '*S-1-5-32-544'
$script:DriveType = [IO.DriveType]::Network
$script:checkedPaths = @()
$script:operations = @()
function New-TestAcl([bool]$AllowUsers) {
    $acl = [System.Security.AccessControl.FileSecurity]::new()
    $allow = [System.Security.AccessControl.AccessControlType]::Allow
    $system = [Security.Principal.SecurityIdentifier]::new('S-1-5-18')
    $administrators = [Security.Principal.SecurityIdentifier]::new('S-1-5-32-544')
    $acl.SetOwner($administrators)
    [void]$acl.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new(
        $system, [System.Security.AccessControl.FileSystemRights]::FullControl, $allow
    ))
    [void]$acl.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new(
        $administrators, [System.Security.AccessControl.FileSystemRights]::FullControl, $allow
    ))
    if ($AllowUsers) {
        $users = [Security.Principal.SecurityIdentifier]::new('S-1-5-32-545')
        [void]$acl.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new(
            $users, [System.Security.AccessControl.FileSystemRights]::Read, $allow
        ))
    }
    return $acl
}
function Get-Acl {
    param([string]$LiteralPath)
    $script:operations += 'inspect-acl'
    return $script:acl
}
function Get-LocalDriveType([string]$Path) { return $script:DriveType }
function Initialize-ConfigAccess { $script:operations += 'directory-acl' }
function Set-PathOwner([string]$Path) { $script:operations += 'owner' }
function Set-ParametersFileAccess {
    $script:operations += 'file-acl'
    $script:acl = New-TestAcl $false
}
function Test-Path {
    param([string]$LiteralPath, [string]$PathType)
    $script:checkedPaths += $LiteralPath
    if ($LiteralPath -eq $ParametersFile) { return [IO.File]::Exists($LiteralPath) }
    return $true
}
function Get-Content {
    param([string]$LiteralPath, [string]$Encoding)
    $script:operations += 'read'
    return [IO.File]::ReadAllLines($LiteralPath, [Text.Encoding]::UTF8)
}

$script:acl = New-TestAcl $false
[IO.File]::WriteAllText($ParametersFile, "CODE_MODE_API_KEY=known`nCODE_MODE_PORT=70000`nCODE_MODE_READ_ONLY=false`n")
try {
    Assert-ExistingConfiguration
    throw 'Invalid port was accepted.'
} catch {
    if ($_.Exception.Message -notmatch 'CODE_MODE_PORT must be an integer') { throw }
}
if ([array]::IndexOf($script:operations, 'directory-acl') -lt 0 -or
    [array]::IndexOf($script:operations, 'file-acl') -lt 0 -or
    [array]::IndexOf($script:operations, 'file-acl') -gt [array]::IndexOf($script:operations, 'read')) {
    throw "Configuration ACL was not secured before parsing: $($script:operations -join ',')"
}

$script:acl = New-TestAcl $true
$script:operations = @()
[IO.File]::WriteAllText($ParametersFile,
    "CODE_MODE_API_KEY=attacker-known`nCODE_MODE_PORT=9876`nCODE_MODE_READ_ONLY=false`n")
try {
    Assert-ExistingConfiguration
    throw 'Configuration with an unauthorized ACL was accepted.'
} catch {
    if ($_.Exception.Message -notmatch 'accessible outside SYSTEM and Administrators') { throw }
}
if ($script:operations -contains 'read') {
    throw 'Settings from an insecurely accessible configuration were read.'
}
if ($script:operations -notcontains 'file-acl') {
    throw 'The insecure parameters file ACL was not restricted before aborting.'
}

$script:acl = New-TestAcl $false
$script:operations = @()
[IO.File]::WriteAllText($ParametersFile,
    "CODE_MODE_API_KEY=known`nCODE_MODE_PORT=9876`nCODE_MODE_READ_ONLY=invalid`n")
try {
    Assert-ExistingConfiguration
    throw 'Invalid read-only setting was accepted.'
} catch {
    if ($_.Exception.Message -notmatch 'CODE_MODE_READ_ONLY must be true or false') { throw }
}

$script:DriveType = [IO.DriveType]::Fixed
$script:checkedPaths = @()
[IO.File]::WriteAllText($ParametersFile, "CODE_MODE_TLS_CERT=C:\server.crt`n")
try {
    Assert-ExistingConfiguration
    throw 'Incomplete TLS configuration was accepted.'
} catch {
    if ($_.Exception.Message -notmatch 'CODE_MODE_TLS_CERT and CODE_MODE_TLS_KEY must both be set') { throw }
}
if ($script:checkedPaths -contains 'C:\server.crt') {
    throw 'The installer checked a TLS file before validating the certificate/key pair.'
}

$script:DriveType = [IO.DriveType]::Network
$script:checkedPaths = @()
[IO.File]::WriteAllText($ParametersFile, "CODE_MODE_TLS_CERT=Z:\server.crt`n")
[IO.File]::AppendAllText($ParametersFile, "CODE_MODE_TLS_KEY=Z:\server.key`n")
try {
    Assert-ExistingConfiguration
    throw 'Mapped TLS path was accepted.'
} catch {
    if ($_.Exception.Message -notmatch 'mapped network drives are not supported') { throw }
}
if ($script:checkedPaths -contains 'Z:\server.crt') {
    throw 'The installer checked a mapped TLS path before rejecting it.'
}

$script:DriveType = [IO.DriveType]::Fixed
$script:checkedPaths = @()
$script:operations = @()
[IO.File]::WriteAllText($ParametersFile,
    "CODE_MODE_TLS_CERT=C:\server.crt`nCODE_MODE_TLS_KEY=C:\server.key`n")
Assert-ExistingConfiguration
if ($script:checkedPaths -notcontains 'C:\server.crt' -or
    $script:checkedPaths -notcontains 'C:\server.key') {
    throw 'Local TLS paths were not checked for existence.'
}
if ([array]::IndexOf($script:operations, 'file-acl') -gt [array]::IndexOf($script:operations, 'read')) {
    throw 'Configuration was parsed before its ACL was secured.'
}
Write-Output 'Secure configuration preflight tests passed.'
"""
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            harness = root_path / "mapped-tls-path-test.ps1"
            harness.write_text(
                script.replace("__INSTALLER__", str(installer).replace("'", "''"))
                .replace("__TEST_ROOT__", str(root_path).replace("'", "''")),
                encoding="utf-8-sig",
            )
            result = subprocess.run(
                [str(m.POWERSHELL), "-NoProfile", "-NonInteractive", "-File", str(harness)],
                capture_output=True, text=True, timeout=60,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Secure configuration preflight tests passed", result.stdout)
        installer_source = installer.read_text(encoding="ascii")
        install = installer_source.split("function Install-CodeModeService", 1)[1]
        self.assertLess(install.index("Assert-ExistingConfiguration"), install.index("Test-InstalledPayload"))
        self.assertLess(install.index("Assert-ExistingConfiguration"), install.index("$switchAttempted = $true"))

    def test_installer_remote_mode_writes_scoped_configuration(self):
        installer = Path(__file__).with_name("install-service.ps1").resolve()
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            harness = root_path / "remote-config-test.ps1"
            script = r"""
$ErrorActionPreference = 'Stop'
$installerPath = '__INSTALLER__'
$tokens = $null
$parseErrors = $null
$sourceAst = [System.Management.Automation.Language.Parser]::ParseFile(
    $installerPath, [ref]$tokens, [ref]$parseErrors
)
if ($parseErrors.Count) { throw "Installer parse failed: $($parseErrors -join '; ')" }
$functionNames = @('Read-Parameters', 'Get-ConfiguredNetworkSettings', 'Assert-BooleanSetting', 'Ensure-Parameters', 'Resolve-SourceEntries')
foreach ($node in $sourceAst.FindAll({
    param($candidate)
    $candidate -is [System.Management.Automation.Language.FunctionDefinitionAst]
}, $true)) {
    if ($functionNames -contains $node.Name) {
        Invoke-Expression $node.Extent.Text
    }
}
function Initialize-ConfigAccess {}
function Set-PathOwner([string]$Path) {}
function Set-ParametersFileAccess {}

$testRoot = '__TEST_ROOT__'
$ConfigDir = $testRoot
$LogDir = Join-Path $testRoot 'logs'
$ParametersFile = Join-Path $testRoot 'remote.env'
$ApiKeyBytes = 32
$NetworkSettingsFromFile = $false
$EnableRemoteAccess = $true
$DefaultHost = '0.0.0.0'
$DefaultPort = '8766'
$ConfiguredAllowedSources = @('127.0.0.1', '::1', '10.193.29.9')
[IO.File]::WriteAllText($ParametersFile, "CODE_MODE_API_KEY=test-key`r`n", [Text.UTF8Encoding]::new($false))
$remoteConfiguration = Ensure-Parameters 'unused'
$remoteValues = $remoteConfiguration.Values
if ($remoteValues['CODE_MODE_HOST'] -cne '0.0.0.0' -or
    $remoteValues['CODE_MODE_PORT'] -cne '8766' -or
    $remoteValues['CODE_MODE_REQUIRE_LOOPBACK'] -cne 'false') {
    throw 'Remote listen settings were not written to the parameters file.'
}
$remoteSources = @(([string]$remoteValues['CODE_MODE_ALLOWED_SOURCES']) -split ',')
if ($remoteSources -notcontains '10.193.29.9' -or
    $remoteSources -notcontains '127.0.0.1' -or
    $remoteSources -notcontains '::1') {
    throw 'Remote allowlist omitted the approved source or loopback smoke-test addresses.'
}

$ParametersFile = Join-Path $testRoot 'port-only.env'
$EnableRemoteAccess = $false
$ConfiguredAllowedSources = @()
[IO.File]::WriteAllText($ParametersFile, "CODE_MODE_API_KEY=test-key`r`n", [Text.UTF8Encoding]::new($false))
$portOnly = (Ensure-Parameters 'unused').Values
if ($portOnly['CODE_MODE_HOST'] -cne '0.0.0.0' -or $portOnly['CODE_MODE_PORT'] -cne '8766' -or
    $portOnly['CODE_MODE_REQUIRE_LOOPBACK'] -cne 'false' -or $portOnly['CODE_MODE_ALLOWED_SOURCES']) {
    throw 'A port override must retain the wildcard bind and local-only caller policy.'
}

$ParametersFile = Join-Path $testRoot 'loopback.env'
$DefaultHost = '127.0.0.1'
$DefaultPort = '9876'
[IO.File]::WriteAllText($ParametersFile, "CODE_MODE_API_KEY=test-key`r`n", [Text.UTF8Encoding]::new($false))
$localConfiguration = Ensure-Parameters 'unused'
$localValues = $localConfiguration.Values
if ($localValues['CODE_MODE_HOST'] -cne '127.0.0.1' -or
    $localValues['CODE_MODE_PORT'] -cne '9876' -or
    $localValues['CODE_MODE_REQUIRE_LOOPBACK'] -cne 'true' -or
    $localValues['CODE_MODE_ALLOWED_SOURCES']) {
    throw 'Explicit loopback binding was not preserved.'
}
Write-Output 'Remote and loopback configuration tests passed.'
"""
            script = script.replace(
                "__INSTALLER__", str(installer).replace("'", "''")
            ).replace("__TEST_ROOT__", str(root_path).replace("'", "''"))
            harness.write_text(script, encoding="utf-8-sig")
            result = subprocess.run(
                [
                    str(m.POWERSHELL), "-NoProfile", "-NonInteractive", "-File",
                    str(harness),
                ],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Remote and loopback configuration tests passed", result.stdout)

    def test_installer_uses_network_settings_from_env_without_cli_options(self):
        installer = Path(__file__).with_name("install-service.ps1").resolve()
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            harness = root_path / "env-config-test.ps1"
            script = r"""
$ErrorActionPreference = 'Stop'
$installerPath = '__INSTALLER__'
$tokens = $null
$parseErrors = $null
$sourceAst = [System.Management.Automation.Language.Parser]::ParseFile(
    $installerPath, [ref]$tokens, [ref]$parseErrors
)
if ($parseErrors.Count) { throw "Installer parse failed: $($parseErrors -join '; ')" }
$functionNames = @('Read-Parameters', 'Get-ConfiguredNetworkSettings', 'Assert-BooleanSetting', 'Ensure-Parameters', 'Resolve-SourceEntries')
foreach ($node in $sourceAst.FindAll({
    param($candidate)
    $candidate -is [System.Management.Automation.Language.FunctionDefinitionAst]
}, $true)) {
    if ($functionNames -contains $node.Name) {
        Invoke-Expression $node.Extent.Text
    }
}
function Initialize-ConfigAccess {}
function Set-PathOwner([string]$Path) {}
function Set-ParametersFileAccess {}

$testRoot = '__TEST_ROOT__'
$ConfigDir = $testRoot
$LogDir = Join-Path $testRoot 'logs'
$ParametersFile = Join-Path $testRoot 'remote.env'
$ApiKeyBytes = 32
$hostParameter = $sourceAst.ParamBlock.Parameters | Where-Object { $_.Name.VariablePath.UserPath -eq 'ListenAddress' }
$DefaultHost = $hostParameter.DefaultValue.Value
$portParameter = $sourceAst.ParamBlock.Parameters | Where-Object { $_.Name.VariablePath.UserPath -eq 'ListenPort' }
$DefaultPort = [string]$portParameter.DefaultValue.Value
$NetworkSettingsFromFile = $true
$EnableRemoteAccess = $false
[IO.File]::WriteAllText($ParametersFile, @'
CODE_MODE_API_KEY=test-key
CODE_MODE_HOST=0.0.0.0
CODE_MODE_PORT=8766
CODE_MODE_REQUIRE_LOOPBACK=false
CODE_MODE_ALLOWED_SOURCES=10.193.29.1,10.193.29.9,stale.example
'@, [Text.Encoding]::UTF8)
$remoteConfiguration = Ensure-Parameters 'unused'
$remoteValues = $remoteConfiguration.Values
if ($remoteValues['CODE_MODE_HOST'] -cne '0.0.0.0' -or
    $remoteValues['CODE_MODE_PORT'] -cne '8766' -or
    $remoteValues['CODE_MODE_REQUIRE_LOOPBACK'] -cne 'false') {
    throw 'Remote settings from the parameters file were not preserved.'
}
$remoteSources = @(([string]$remoteValues['CODE_MODE_ALLOWED_SOURCES']) -split ',')
foreach ($source in @('10.193.29.1', '10.193.29.9', 'stale.example', '127.0.0.1', '::1')) {
    if ($remoteSources -notcontains $source) {
        throw "The configured source allowlist omitted $source."
    }
}

$ParametersFile = Join-Path $testRoot 'defaults.env'
[IO.File]::WriteAllText($ParametersFile, "CODE_MODE_API_KEY=test-key`r`n", [Text.Encoding]::UTF8)
$defaultConfiguration = Ensure-Parameters 'unused'
$defaultValues = $defaultConfiguration.Values
if ($defaultValues['CODE_MODE_HOST'] -cne '0.0.0.0' -or
    $defaultValues['CODE_MODE_PORT'] -cne '9876' -or
    $defaultValues['CODE_MODE_REQUIRE_LOOPBACK'] -cne 'false' -or
    $defaultValues['CODE_MODE_ALLOWED_SOURCES']) {
    throw 'Expected the wildcard listener with loopback-only callers.'
}
if ((Ensure-Parameters 'unused').Changed) { throw 'Default network settings changed on a second run.' }

[IO.File]::WriteAllText($ParametersFile, "CODE_MODE_API_KEY=test-key`nCODE_MODE_REQUIRE_LOOPBACK=true`n")
if ((Ensure-Parameters 'unused').Values['CODE_MODE_HOST'] -cne '127.0.0.1') {
    throw 'An explicit loopback requirement must select a loopback listener.'
}
[IO.File]::WriteAllText($ParametersFile, "CODE_MODE_API_KEY=test-key`nCODE_MODE_HOST=127.0.0.2`n")
if ((Ensure-Parameters 'unused').Values['CODE_MODE_HOST'] -cne '127.0.0.2') {
    throw 'An existing loopback listener was overwritten.'
}

$ParametersFile = Join-Path $testRoot 'unsafe.env'
[IO.File]::WriteAllText($ParametersFile, @'
CODE_MODE_API_KEY=test-key
CODE_MODE_HOST=0.0.0.0
CODE_MODE_PORT=8766
CODE_MODE_REQUIRE_LOOPBACK=true
CODE_MODE_ALLOWED_SOURCES=10.193.29.9
'@, [Text.Encoding]::UTF8)
$unsafeRejected = $false
try {
    Ensure-Parameters 'unused'
} catch {
    if ($_.Exception.Message -match 'CODE_MODE_REQUIRE_LOOPBACK=false') { $unsafeRejected = $true }
    else { throw }
}
if (-not $unsafeRejected) { throw 'Unsafe remote settings were not rejected.' }
Write-Output 'Environment network configuration tests passed.'
"""
            script = script.replace(
                "__INSTALLER__", str(installer).replace("'", "''")
            ).replace("__TEST_ROOT__", str(root_path).replace("'", "''"))
            harness.write_text(script, encoding="utf-8-sig")
            result = subprocess.run(
                [
                    str(m.POWERSHELL), "-NoProfile", "-NonInteractive", "-File",
                    str(harness),
                ],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Environment network configuration tests passed", result.stdout)

    def test_installer_remote_mode_requires_exact_source_addresses(self):
        installer = Path(__file__).with_name("install-service.ps1").resolve()
        common_arguments = [
            str(m.POWERSHELL), "-NoProfile", "-NonInteractive", "-File",
            str(installer), "-ValidatePayload", "-EnableRemoteAccess",
            "-ListenAddress", "0.0.0.0", "-ListenPort", "8766",
        ]
        cases = (
            ([], "requires at least one -AllowedSourceIPs address"),
            (["-AllowedSourceIPs", "10.193.29.0/24"], "must contain exact IPv4 or IPv6 addresses"),
        )
        for extra_arguments, expected_message in cases:
            with self.subTest(extra_arguments=extra_arguments):
                result = subprocess.run(
                    common_arguments + extra_arguments,
                    capture_output=True, text=True, timeout=30,
                )
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(expected_message, result.stdout + result.stderr)

    def test_installer_defaults_read_only_and_validates_opt_in(self):
        installer = Path(__file__).with_name("install-service.ps1").resolve()
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            harness = root_path / "read-only-config-test.ps1"
            script = r"""
$ErrorActionPreference = 'Stop'
$installerPath = '__INSTALLER__'
$tokens = $null
$parseErrors = $null
$sourceAst = [System.Management.Automation.Language.Parser]::ParseFile(
    $installerPath, [ref]$tokens, [ref]$parseErrors
)
if ($parseErrors.Count) { throw "Installer parse failed: $($parseErrors -join '; ')" }
$functionNames = @(
    'Read-Parameters', 'Get-ConfiguredNetworkSettings', 'Assert-BooleanSetting',
    'Ensure-Parameters',
    'Resolve-SourceEntries'
)
foreach ($node in $sourceAst.FindAll({
    param($candidate)
    $candidate -is [System.Management.Automation.Language.FunctionDefinitionAst]
}, $true)) {
    if ($functionNames -contains $node.Name) {
        Invoke-Expression $node.Extent.Text
    }
}
function Initialize-ConfigAccess {}
function Set-PathOwner([string]$Path) {}
function Set-ParametersFileAccess {}

$testRoot = '__TEST_ROOT__'
$ConfigDir = $testRoot
$LogDir = Join-Path $testRoot 'logs'
$ParametersFile = Join-Path $testRoot 'system_parameters.env'
$ApiKeyBytes = 32
$ApiKeyPlaceholder = 'PASTE-YOUR-GENERATED-KEY-HERE'
$BooleanDefaults = [ordered]@{ CODE_MODE_READ_ONLY = 'true'; CODE_MODE_ALLOW_ALL = 'false' }
$DefaultHost = '127.0.0.1'
$DefaultPort = '9876'
$NetworkSettingsFromFile = $true
$EnableRemoteAccess = $false
[IO.File]::WriteAllText($ParametersFile, "CODE_MODE_API_KEY=test-key`r`n")
$values = (Ensure-Parameters 'unused').Values
if ($values['CODE_MODE_API_KEY'] -cne 'test-key') {
    throw 'The current configuration file was not preserved.'
}
if ($values['CODE_MODE_READ_ONLY'] -cne 'true') { throw 'The read-only flag must default to true.' }

[IO.File]::WriteAllText($ParametersFile, "CODE_MODE_API_KEY=k`r`nCODE_MODE_READ_ONLY= FALSE `r`n")
if ((Ensure-Parameters 'unused').Values['CODE_MODE_READ_ONLY'] -cne 'false') {
    throw 'An explicit write opt-in was not preserved.'
}
[IO.File]::WriteAllText($ParametersFile, "CODE_MODE_API_KEY=k`r`nCODE_MODE_READ_ONLY=maybe`r`n")
$rejected = $false
try { Ensure-Parameters 'unused' | Out-Null } catch {
    if ($_.Exception.Message -notmatch 'CODE_MODE_READ_ONLY must be true or false') { throw }
    $rejected = $true
}
if (-not $rejected) { throw 'An invalid read-only flag was accepted.' }
Write-Output 'Read-only default and opt-in tests passed.'
"""
            script = script.replace(
                "__INSTALLER__", str(installer).replace("'", "''")
            ).replace("__TEST_ROOT__", str(root_path).replace("'", "''"))
            harness.write_text(script, encoding="utf-8-sig")
            result = subprocess.run(
                [
                    str(m.POWERSHELL), "-NoProfile", "-NonInteractive", "-File",
                    str(harness),
                ],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Read-only default and opt-in tests passed", result.stdout)

    def test_installer_acl_policy_is_scoped(self):
        script = _installer_script()
        self.assertIn("$ConfigDir, '/inheritance:r', '/grant:r'", script)
        self.assertIn("$ConfigDir, '/setowner', $AdministratorsSid", script)
        self.assertNotIn("$serviceModifyGrant", script)
        self.assertNotIn("function Grant-ApprovedRoot", script)
        self.assertNotIn("function Grant-TlsFile", script)

    def test_parameters_file_acl_repair_normalizes_icacls_sid_literals(self):
        installer = Path(__file__).with_name("install-service.ps1").resolve()
        harness = r"""
$ErrorActionPreference = 'Stop'
$installerPath = '__INSTALLER__'
$tokens = $null
$parseErrors = $null
$sourceAst = [System.Management.Automation.Language.Parser]::ParseFile(
    $installerPath, [ref]$tokens, [ref]$parseErrors
)
if ($parseErrors.Count) { throw "Installer parse failed: $($parseErrors -join '; ')" }
$functionNode = $sourceAst.FindAll({
    param($candidate)
    $candidate -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
        $candidate.Name -eq 'Set-ParametersFileAccess'
}, $true) | Select-Object -First 1
if (-not $functionNode) { throw 'Set-ParametersFileAccess was not found.' }
Invoke-Expression $functionNode.Extent.Text

$SystemSid = '*S-1-5-18'
$AdministratorsSid = '*S-1-5-32-544'
$ParametersFile = 'unused'
$script:CapturedAcl = $null
function Set-Acl {
    param($LiteralPath, $AclObject)
    $script:CapturedAcl = $AclObject
}
Set-ParametersFileAccess
if (-not $script:CapturedAcl) { throw 'The ACL was not passed to Set-Acl.' }
$ownerSid = $script:CapturedAcl.GetOwner([Security.Principal.SecurityIdentifier]).Value
if ($ownerSid -ne 'S-1-5-32-544') { throw "Unexpected ACL owner: $ownerSid" }
$actualSids = @(
    $script:CapturedAcl.GetAccessRules($true, $false, [Security.Principal.SecurityIdentifier]) |
        ForEach-Object { $_.IdentityReference.Value } |
        Sort-Object -Unique
)
$expectedSids = @('S-1-5-18', 'S-1-5-32-544') | Sort-Object
if (($actualSids -join ',') -cne ($expectedSids -join ',')) {
    throw "Unexpected ACL identities: $($actualSids -join ', ')"
}
Write-Output 'Parameters ACL SID normalization test passed.'
"""
        harness = harness.replace(
            "__INSTALLER__", str(installer).replace("'", "''")
        )
        with tempfile.TemporaryDirectory() as root:
            harness_path = Path(root) / "parameters-acl-test.ps1"
            harness_path.write_text(harness, encoding="utf-8-sig")
            result = subprocess.run(
                [
                    str(m.POWERSHELL), "-NoProfile", "-NonInteractive", "-File",
                    str(harness_path),
                ],
                capture_output=True, text=True, timeout=60,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Parameters ACL SID normalization test passed", result.stdout)

    def test_bundled_runtime_selection_and_validation(self):
        installer = Path(__file__).with_name("install-service.ps1")
        architecture = (
            os.environ.get("PROCESSOR_ARCHITEW6432")
            or os.environ.get("PROCESSOR_ARCHITECTURE", "")
        ).upper()
        native_architecture = {"AMD64": "AMD64", "ARM64": "ARM64"}.get(architecture)
        self.assertIsNotNone(native_architecture, f"Unsupported test host architecture: {architecture}")
        other_architecture = "ARM64" if native_architecture == "AMD64" else "AMD64"
        with tempfile.TemporaryDirectory() as root:
            standalone = Path(root) / "install-service.ps1"
            shutil.copy2(installer, standalone)
            result = subprocess.run(
                [
                    str(m.POWERSHELL), "-NoProfile", "-NonInteractive", "-File",
                    str(standalone), "-ValidatePayload",
                ],
                capture_output=True, text=True, timeout=180,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Payload validation succeeded", result.stdout)
            self.assertIn(f"Executed native {native_architecture} Python 3.14.10", result.stdout)
            self.assertIn(
                f"Prepared the {native_architecture} sandbox runtime and passed its AppContainer self-test",
                result.stdout,
            )
            self.assertIn(
                f"Verified non-native {other_architecture} archive hash and contents; it was not executed",
                result.stdout,
            )
            self.assertEqual([path.name for path in Path(root).iterdir()], ["install-service.ps1"])

    def test_installer_stages_validates_and_rolls_back_payload_updates(self):
        script = _installer_script()
        self.assertIn("Test-StagedRuntime", script)
        install = script.split("function Install-CodeModeService", 1)[1]
        self.assertLess(install.index("Test-StagedRuntime"), install.index("Initialize-SandboxRuntime"))
        self.assertLess(install.index("Initialize-SandboxRuntime"), install.index("$switchAttempted = $true"))
        self.assertLess(install.index("New-SandboxRuntimeManifest"), install.index("$switchAttempted = $true"))
        self.assertIn("--prepare-sandbox-runtime", script)
        self.assertIn('"$SandboxRuntimeDir\\$($_.Name)"', script)
        smoke_test = _script_section(script, "function Test-Service", "function Assert-Administrator")
        self.assertIn("name = 'execute_code'", smoke_test)
        self.assertIn("$response.result.isError -ne $false", smoke_test)
        self.assertIn("$ServiceName.stage.$([guid]::NewGuid().ToString('N'))", script)
        self.assertIn("$ServiceName.backup.$([guid]::NewGuid().ToString('N'))", script)
        self.assertIn("Restoring the previous payload", script)
        self.assertIn("Rollback errors", script)
        self.assertIn("if (Test-InstalledPayload $InstallDir", script)
        self.assertIn("Payload is current.", script)

    def test_installer_detects_corrupt_transformed_sandbox_modules(self):
        installer = Path(__file__).with_name("install-service.ps1").resolve()
        script = r"""
$ErrorActionPreference = 'Stop'
$installerPath = '__INSTALLER__'
$tokens = $null
$parseErrors = $null
$sourceAst = [System.Management.Automation.Language.Parser]::ParseFile(
    $installerPath, [ref]$tokens, [ref]$parseErrors
)
if ($parseErrors.Count) { throw "Installer parse failed: $($parseErrors -join '; ')" }
foreach ($name in 'New-SandboxRuntimeManifest', 'Test-InstalledPayload') {
    $functionNode = $sourceAst.FindAll({
        param($candidate)
        $candidate -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
            $candidate.Name -eq $name
    }, $true) | Select-Object -First 1
    if (-not $functionNode) { throw "Function not found: $name" }
    Invoke-Expression $functionNode.Extent.Text
}

$SandboxRuntimeDir = 'sandbox-python'
$SandboxRuntimeManifestFile = 'sandbox-runtime.sha256.json'
$SandboxModifiedExtensions = @('.dll', '.pyd')
$ServerFile = 'code_mode_server.py'
$ServerSha256 = '1111111111111111111111111111111111111111111111111111111111111111'
$RuntimeHashes = @{ AMD64 = '2222222222222222222222222222222222222222222222222222222222222222' }
$root = Join-Path '__TEST_ROOT__' 'installed'
[void][IO.Directory]::CreateDirectory($root)
[void][IO.Directory]::CreateDirectory((Join-Path $root 'python'))
[void][IO.Directory]::CreateDirectory((Join-Path $root $SandboxRuntimeDir))
[IO.File]::WriteAllText((Join-Path $root $ServerFile), 'server')
$serverBytes = [IO.File]::ReadAllBytes((Join-Path $root $ServerFile))
$ServerSha256 = (Get-FileHash -LiteralPath (Join-Path $root $ServerFile) -Algorithm SHA256).Hash.ToLowerInvariant()
foreach ($name in 'python.exe', 'python314.dll', '_test.pyd') {
    [IO.File]::WriteAllText((Join-Path (Join-Path $root 'python') $name), "source-$name")
    $prepared = if ([IO.Path]::GetExtension($name).ToLowerInvariant() -in $SandboxModifiedExtensions) {
        "prepared-$name"
    } else {
        "source-$name"
    }
    [IO.File]::WriteAllText((Join-Path (Join-Path $root $SandboxRuntimeDir) $name), $prepared)
}
$manifest = @(
    foreach ($name in 'python.exe', 'python314.dll', '_test.pyd') {
        [pscustomobject]@{
            Name = $name
            Hash = (Get-FileHash -LiteralPath (Join-Path (Join-Path $root 'python') $name) -Algorithm SHA256).Hash.ToLowerInvariant()
        }
    }
)
New-SandboxRuntimeManifest $root $manifest 'AMD64'
if (-not (Test-InstalledPayload $root $manifest 'AMD64')) { throw 'Valid payload was rejected.' }

$dll = Join-Path (Join-Path $root $SandboxRuntimeDir) 'python314.dll'
[IO.File]::AppendAllText($dll, 'tampered')
if (Test-InstalledPayload $root $manifest 'AMD64') { throw 'Corrupt sandbox DLL was accepted.' }
[IO.File]::WriteAllText($dll, 'prepared-python314.dll')

$pyd = Join-Path (Join-Path $root $SandboxRuntimeDir) '_test.pyd'
[IO.File]::AppendAllText($pyd, 'tampered')
if (Test-InstalledPayload $root $manifest 'AMD64') { throw 'Corrupt sandbox PYD was accepted.' }
[IO.File]::WriteAllText($pyd, 'prepared-_test.pyd')
New-SandboxRuntimeManifest $root $manifest 'AMD64'

$sidecar = Join-Path $root $SandboxRuntimeManifestFile
Remove-Item -LiteralPath $sidecar
if (Test-InstalledPayload $root $manifest 'AMD64') { throw 'Missing sandbox manifest was accepted.' }
[IO.File]::WriteAllText($sidecar, '{')
if (Test-InstalledPayload $root $manifest 'AMD64') { throw 'Malformed sandbox manifest was accepted.' }
Write-Output 'Sandbox runtime integrity fast-path tests passed.'
"""
        with tempfile.TemporaryDirectory() as root:
            harness = Path(root) / "sandbox-runtime-integrity-test.ps1"
            harness.write_text(
                script.replace("__INSTALLER__", str(installer).replace("'", "''"))
                .replace("__TEST_ROOT__", root.replace("'", "''")),
                encoding="utf-8-sig",
            )
            result = subprocess.run(
                [str(m.POWERSHELL), "-NoProfile", "-NonInteractive", "-File", str(harness)],
                capture_output=True, text=True, timeout=60,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Sandbox runtime integrity fast-path tests passed", result.stdout)

    def test_installer_repairs_parameters_access_before_snapshot(self):
        installer = Path(__file__).with_name("install-service.ps1").resolve()
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            harness = root_path / "snapshot-access-test.ps1"
            script = r"""
$ErrorActionPreference = 'Stop'
$tokens = $null
$parseErrors = $null
$sourceAst = [System.Management.Automation.Language.Parser]::ParseFile(
    '__INSTALLER__', [ref]$tokens, [ref]$parseErrors
)
if ($parseErrors.Count) { throw "Installer parse failed: $($parseErrors -join '; ')" }
$snapshotFunction = $sourceAst.Find({
    param($candidate)
    $candidate -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
        $candidate.Name -eq 'Get-ParametersSnapshot'
}, $true)
if (-not $snapshotFunction) { throw 'Snapshot function not found.' }
Invoke-Expression $snapshotFunction.Extent.Text

$ParametersFile = Join-Path '__TEST_ROOT__' 'system_parameters.env'
$script:operations = @()
function Set-PathOwner([string]$Path) {
    $script:operations += 'owner'
}
function Set-ParametersFileAccess {
    $script:operations += 'acl'
    Set-Acl -LiteralPath $ParametersFile -AclObject $originalAcl
}

$missing = Get-ParametersSnapshot
if ($missing.Exists -or $script:operations.Count) {
    throw 'A missing file should not trigger permission changes.'
}
$originalBytes = [Text.Encoding]::UTF8.GetBytes("CODE_MODE_API_KEY=original-key`r`n")
[IO.File]::WriteAllBytes($ParametersFile, $originalBytes)
$originalAcl = Get-Acl -LiteralPath $ParametersFile
try {
    $restrictedAcl = Get-Acl -LiteralPath $ParametersFile
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent().User
    $denyRead = [Security.AccessControl.FileSystemAccessRule]::new(
        $identity, [Security.AccessControl.FileSystemRights]::ReadData,
        [Security.AccessControl.AccessControlType]::Deny
    )
    $restrictedAcl.AddAccessRule($denyRead)
    Set-Acl -LiteralPath $ParametersFile -AclObject $restrictedAcl
    $readDenied = $false
    try { [void][IO.File]::ReadAllBytes($ParametersFile) } catch {
        if ($_.Exception.InnerException -isnot [UnauthorizedAccessException]) { throw }
        $readDenied = $true
    }
    if (-not $readDenied) { throw 'The test file was unexpectedly readable.' }

    $snapshot = Get-ParametersSnapshot
    if (($script:operations -join ',') -ne 'owner,acl') {
        throw "Unexpected access repair order: $($script:operations -join ',')"
    }
    if (-not $snapshot.Exists -or
        [Convert]::ToBase64String($snapshot.Bytes) -cne [Convert]::ToBase64String($originalBytes)) {
        throw 'The snapshot did not preserve the original bytes.'
    }
} finally {
    Set-Acl -LiteralPath $ParametersFile -AclObject $originalAcl
}
$script:operations = @()
function Set-PathOwner([string]$Path) { throw 'Injected ownership failure.' }
$failureObserved = $false
try { Get-ParametersSnapshot } catch {
    if ($_.Exception.Message -notmatch 'Injected ownership failure') { throw }
    $failureObserved = $true
}
if (-not $failureObserved -or $script:operations.Count) {
    throw 'An ownership failure must abort the snapshot before changing the ACL.'
}
if ([Convert]::ToBase64String([IO.File]::ReadAllBytes($ParametersFile)) -cne
    [Convert]::ToBase64String($originalBytes)) {
    throw 'A failed access repair changed the parameters file.'
}
Write-Output 'Restricted configuration snapshot test passed.'
"""
            script = script.replace(
                "__INSTALLER__", str(installer).replace("'", "''")
            ).replace("__TEST_ROOT__", str(root_path).replace("'", "''"))
            harness.write_text(script, encoding="utf-8-sig")
            result = subprocess.run(
                [str(m.POWERSHELL), "-NoProfile", "-NonInteractive", "-File", str(harness)],
                capture_output=True, text=True, timeout=90,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Restricted configuration snapshot test passed", result.stdout)

    def test_installer_restores_parameters_after_post_write_failure(self):
        installer = Path(__file__).with_name("install-service.ps1").resolve()
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            harness = root_path / "rollback-test.ps1"
            script = r"""
$ErrorActionPreference = 'Stop'
$installerPath = '__INSTALLER__'
$tokens = $null
$parseErrors = $null
$sourceAst = [System.Management.Automation.Language.Parser]::ParseFile(
    $installerPath, [ref]$tokens, [ref]$parseErrors
)
if ($parseErrors.Count) { throw "Installer parse failed: $($parseErrors -join '; ')" }
$functionNames = @(
    'Get-ParametersSnapshot',
    'Restore-ParametersSnapshot',
    'Read-Parameters',
    'Get-ConfiguredNetworkSettings',
    'Assert-BooleanSetting',
    'Ensure-Parameters',
    'Resolve-SourceEntries',
    'Assert-SupportedExistingService',
    'Invoke-CurrentPayload'
)
foreach ($node in $sourceAst.FindAll({
    param($candidate)
    $candidate -is [System.Management.Automation.Language.FunctionDefinitionAst]
}, $true)) {
    if ($functionNames -contains $node.Name) {
        Invoke-Expression $node.Extent.Text
    }
}

$testRoot = '__TEST_ROOT__'
$ParametersFile = Join-Path $testRoot 'system_parameters.env'
$ConfigDir = $testRoot
$InstallDir = Join-Path $testRoot 'install'
$ServiceName = 'code-mode-server'
$ServiceAccount = 'LocalSystem'
$SystemAccountNames = @('LocalSystem', 'NT AUTHORITY\SYSTEM')
$DefaultHost = '127.0.0.1'
$DefaultPort = '9876'
$NetworkSettingsFromFile = $true
$ApiKeyBytes = 32
$ApiKeyPlaceholder = 'PASTE-YOUR-GENERATED-KEY-HERE'
$BooleanDefaults = [ordered]@{ CODE_MODE_READ_ONLY = 'true'; CODE_MODE_ALLOW_ALL = 'false' }
$originalBytes = [Text.Encoding]::UTF8.GetBytes("CODE_MODE_API_KEY=original-key`r`n# preserve this comment`r`n")
[IO.File]::WriteAllBytes($ParametersFile, $originalBytes)

function Initialize-ConfigAccess {}
function Set-PathOwner([string]$Path) {}
function Set-ParametersFileAccess {}
function Assert-TlsConfiguration($Values) {}
function Get-ServiceSidType { return 'UNRESTRICTED' }
function Get-DesiredBinaryPath { return 'current-binary-path' }
function Test-ServiceNeedsChange($Service, [string]$BinaryPath, [string]$SidType) { return $false }
function Get-Service {
    [CmdletBinding()]
    param([string]$Name)
    return [pscustomobject]@{ Status = 'Running' }
}
function Stop-CodeModeService {}
function Start-Service {
    [CmdletBinding()]
    param([string]$Name)
}
function Wait-ServiceStatus([string]$Status) {}
function Test-Service($Values) { throw 'Injected post-write failure.' }
function Restore-ServiceConfiguration($PreviousService, [string]$PreviousSidType) {}

$existingService = [pscustomobject]@{
    State = 'Running'
    StartName = $ServiceAccount
    StartMode = 'Auto'
    PathName = 'previous-binary-path'
}
$failedAsExpected = $false
try {
    Invoke-CurrentPayload $existingService
} catch {
    if ($_.Exception.Message -notmatch 'Injected post-write failure') { throw }
    $failedAsExpected = $true
}
if (-not $failedAsExpected) { throw 'The injected post-write failure was not observed.' }
$restoredBytes = [IO.File]::ReadAllBytes($ParametersFile)
if ([Convert]::ToBase64String($restoredBytes) -cne [Convert]::ToBase64String($originalBytes)) {
    throw 'The parameters file was not restored byte-for-byte.'
}
Write-Output 'Configuration rollback byte-restoration test passed.'
"""
            script = script.replace(
                "__INSTALLER__", str(installer).replace("'", "''")
            ).replace("__TEST_ROOT__", str(root_path).replace("'", "''"))
            harness.write_text(script, encoding="utf-8-sig")
            result = subprocess.run(
                [
                    str(m.POWERSHELL), "-NoProfile", "-NonInteractive", "-File",
                    str(harness),
                ],
                capture_output=True, text=True, timeout=90,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Configuration rollback byte-restoration test passed", result.stdout)


if __name__ == "__main__":
    unittest.main()
