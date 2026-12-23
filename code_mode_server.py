#!/usr/bin/env python3
r"""Code Mode Server: sandboxed code execution for Windows system access.
Windows and standard library only.

Version 1.0.20261222 MO CP

Transport: MCP streamable-HTTP (JSON-RPC 2.0) at /code-mode-server, so any MCP
client can connect. Implements POST (JSON-RPC, plain JSON preferred), GET (SSE
stream with heartbeats — stateless, nothing to push), DELETE (session
termination -> 200). System info is read from Win32 APIs via ctypes. Works
fully offline.

Code Mode: the server offers one tool, `execute_code`. The model writes a
Python program that calls typed functions (system_info, processes, network,
read_file, list_directory, and run_command and write_file unless the server is
read-only) and assigns its answer to `result`, so one round trip can gather,
filter, summarize and change. The program runs in a Less Privileged
AppContainer inside a job object (no file, registry, network or process access
of its own; memory, time and process limits); every function call is relayed
to this service, which applies the policy below and performs the work with the
service's own rights. The sandbox interpreter is a copy of the bundled Python
runtime prepared once with:

    python code_mode_server.py --prepare-sandbox-runtime SOURCE_DIR TARGET_DIR

The installer creates %ProgramFiles%\code-mode-server\sandbox-python this way.

Run: the generated offline installer registers the "Code Mode Server" Windows
service (LocalSystem), which runs this file with `--service` and loads
%ProgramData%\code-mode-server\system_parameters.env. A direct manual launch
reads only the process environment and must run from an elevated prompt.
Env:  CODE_MODE_HOST (default 0.0.0.0), CODE_MODE_PORT (default 9876; range 1-65535),
      CODE_MODE_ALLOWED_SOURCES (default loopback callers only; comma-separated
                  IPv4/IPv6 addresses or hostnames when set),
      CODE_MODE_READ_ONLY (default true). When true,
                  run_command and write_file are withheld so the server cannot
                  change the system. When false, both are available.
      CODE_MODE_ALLOW_ALL (default false — destructive-command guard; BEST-EFFORT ONLY,
                  the real controls are auth + source filtering — see Security below),
      CODE_MODE_MAX_OUTPUT (default 20000 chars; also bounds result and print output),
      CODE_MODE_MAX_CONCURRENT_COMMANDS (default 4 — max run_command calls at once),
      CODE_MODE_MAX_HTTP_CONNECTIONS (default 64 — max active HTTP handlers),
      CODE_MODE_CODE_TIMEOUT (default 30 seconds per execute_code call; max 300),
      CODE_MODE_CODE_MAX_MEMORY_MB (default 256 MB per sandbox; max 4096),
      CODE_MODE_CODE_MAX_TOOL_CALLS (default 200 function calls per execution),
      CODE_MODE_MAX_CONCURRENT_EXECUTIONS (default 4 sandboxes at once; max 64),
      CODE_MODE_FILE_ROOTS (default empty = unrestricted). Semicolon-separated
                  local roots that restrict read_file/write_file/list_directory.
                  UNC and mapped network-drive paths are always rejected.
                  Every path component is held open without delete sharing and
                  symlinks/junctions are rejected. run_command is not scoped.
      CODE_MODE_API_KEY. Auth is REQUIRED: every request to /code-mode-server must carry the
                  key in an `Authorization: Bearer <key>` header or an `X-API-Key:
                  <key>` header, else the server answers 401. The server REFUSES
                  to start with no key. CODE_MODE_REQUIRE_LOOPBACK defaults to false
                  for 0.0.0.0 and true for other hosts. Set it to true to bind
                  only to loopback, with or without TLS.
      CODE_MODE_TLS_CERT, CODE_MODE_TLS_KEY (optional; PEM server certificate chain and
                  unencrypted private key). When both are set the server speaks
                  HTTPS only (TLS 1.2+); when both are unset it speaks plain HTTP.
      CODE_MODE_TLS_CLIENT_CA (optional; PEM CA bundle). Requires TLS and makes a
                  client certificate signed by this CA mandatory (mTLS), in
                  addition to the API key.

Security: when CODE_MODE_READ_ONLY=false, any authenticated caller can run
PowerShell and write files with the service's rights — LocalSystem when
installed by the offline installer, i.e. full control of the computer. Treat
the API key as an administrator credential. Withheld functions do not exist
inside the sandbox and the relay rejects them. The destructive-command deny
list and the self-protection patterns are a best-effort prompt-injection guard,
NOT a security boundary. API-key authentication is always required; keep the
default loopback caller policy or restrict remote sources and use TLS.

Sandbox limits: code can read what LPAC may read by default (for example
%ProgramFiles% and %SystemRoot%) and can use CPU and memory up to its limits.
Preparing the runtime removes the Common Controls manifest from its DLLs, which
AppContainer processes cannot load, so those copies are no longer
Authenticode-signed; application-control policies must allow them.
"""
import sys

if sys.platform != "win32":
    sys.exit("REFUSING TO START: Windows is the only supported runtime.")
if sys.version_info < (3, 12):
    sys.exit("REFUSING TO START: Python 3.12 or newer is required.")

import codecs
import contextlib
import ctypes
import hmac
import inspect
import io
import ipaddress
import json
import logging
import logging.handlers
import math
import msvcrt
import os
import platform
import queue
import re
import shutil
import socket
import ssl
import stat
import subprocess
import tempfile
import threading
import time
import winreg
from ctypes import wintypes
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# --- Parameters ---------------------------------------------------------------
SERVICE_NAME = "code-mode-server"
SERVICE_ARGUMENT = "--service"
INSTALL_DIR = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / SERVICE_NAME
CONFIG_DIR = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / SERVICE_NAME
PARAMETERS_FILE = CONFIG_DIR / "system_parameters.env"
LOG_FILE = CONFIG_DIR / "logs" / "code-mode-server.log"
LOG_MAX_BYTES = 10 * 1024 * 1024
LOG_BACKUP_COUNT = 3
SERVICE_START_WAIT_MS = 30_000
SERVICE_DNS_TIMEOUT_SECONDS = 5
SERVICE_STOP_WAIT_MS = 30_000
ICACLS = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "icacls.exe"
POWERSHELL = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
# Prepended to every run_command script so PowerShell and native tools emit UTF-8.
POWERSHELL_PRELUDE = (
    "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); "
    "$OutputEncoding = [Console]::OutputEncoding; "
    "$ProgressPreference = 'SilentlyContinue'\n"
)
COMMAND_OUTPUT_ENCODING = "utf-8"
COMMAND_SCRIPT_PREFIX = "code-mode-command-"
ENDPOINT = "/code-mode-server"
EXECUTE_CODE_TOOL = "execute_code"
PROTOCOL_VERSION = "2025-06-18"
VERSION = "3.0.0"
MAX_OUTPUT_LIMIT = 1_048_576
MAX_CONCURRENT_COMMANDS_LIMIT = 256
MAX_HTTP_CONNECTIONS_LIMIT = 1024
MAX_REQUEST_BYTES = 1_048_576
MAX_BATCH_REQUESTS = 32
MAX_RESPONSE_BYTES = 1_048_576
DEFAULT_COMMAND_TIMEOUT = 60
MAX_COMMAND_TIMEOUT = 600
DEFAULT_PROCESS_LIST = 20
MAX_PROCESS_LIST = 200
MAX_DIR_ENTRIES = 500
MAX_CODE_BYTES = 100_000
MAX_CODE_TIMEOUT_LIMIT = 300
MAX_CODE_MEMORY_MB_LIMIT = 4096
MAX_CODE_TOOL_CALLS_LIMIT = 10_000
MAX_CONCURRENT_EXECUTIONS_LIMIT = 64
PREPARE_SANDBOX_ARGUMENT = "--prepare-sandbox-runtime"
SANDBOX_APPCONTAINER_NAME = "code-mode-server.sandbox"
SANDBOX_RUNTIME_DIR = INSTALL_DIR / "sandbox-python"
SANDBOX_MAX_FRAME_BYTES = 4 * 1_048_576
SANDBOX_SELF_TEST_TIMEOUT = 30
SANDBOX_EXIT_WAIT_MS = 1000
# Runs first in the sandboxed interpreter and receives the runtime source as a
# JSON string, so the command line never carries code.
SANDBOX_BOOTSTRAP = "import json,sys;exec(json.loads(sys.stdin.buffer.readline()))"
HTTP_SOCKET_TIMEOUT = 60
SSE_HEARTBEAT_SECONDS = 15
DRAIN_CHUNK_SIZE = 65536
KILL_GRACE_SECONDS = 5
CPU_SAMPLE_SECONDS = 0.5
TCP_TABLE_ATTEMPTS = 3
CPU_REGISTRY_KEY = r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
EXAMPLE_API_KEY = "PASTE-YOUR-GENERATED-KEY-HERE"
# Principals always allowed to access the parameters file and the TLS key, in
# addition to the account running the server.
PRIVATE_FILE_SIDS = ("S-1-5-18", "S-1-5-32-544")  # SYSTEM, Administrators

# --- Win32 bindings -----------------------------------------------------------
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
_iphlpapi = ctypes.WinDLL("iphlpapi")
_ntdll = ctypes.WinDLL("ntdll")

INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_LIST_DIRECTORY = 0x1
FILE_READ_ATTRIBUTES = 0x80
FILE_SHARE_READ = 0x1
FILE_SHARE_WRITE = 0x2
OPEN_EXISTING = 3
OPEN_ALWAYS = 4
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
FILE_ATTRIBUTE_DIRECTORY = 0x10
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
FILE_ATTRIBUTE_TAG_INFO_CLASS = 9
CREATE_SUSPENDED = 0x4
CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
PROCESS_TERMINATE = 0x1
PROCESS_SET_QUOTA = 0x100
PROCESS_SUSPEND_RESUME = 0x800
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TH32CS_SNAPPROCESS = 0x2
DRIVE_FIXED = 3
DRIVE_REMOTE = 4
MAX_PATH = 260
TOKEN_QUERY = 0x8
TOKEN_USER_CLASS = 1
SE_FILE_OBJECT = 1
OWNER_SECURITY_INFORMATION = 0x1
DACL_SECURITY_INFORMATION = 0x4
OWNER_RIGHTS_SID = "S-1-3-4"
INHERIT_ONLY_ACE = 0x8
ACCESS_ALLOWED_ACE_TYPES = (0x0, 0x9)  # ACCESS_ALLOWED, ACCESS_ALLOWED_CALLBACK
ACCESS_DENIED_ACE_TYPES = (0x1, 0x6, 0xA, 0xC)
ACE_SID_OFFSET = 8  # ACE_HEADER + ACCESS_MASK
ERROR_INSUFFICIENT_BUFFER = 122
ERROR_FAILED_SERVICE_CONTROLLER_CONNECT = 1063
ERROR_SERVICE_SPECIFIC_ERROR = 1066
ERROR_CALL_NOT_IMPLEMENTED = 120
AF_INET = 2
AF_INET6 = 23
TCP_TABLE_OWNER_PID_LISTENER = 3
IF_OPER_STATUS_UP = 1
IF_FLAG_FILTER_INTERFACE = 0x2
SERVICE_WIN32_OWN_PROCESS = 0x10
SERVICE_STOPPED = 1
SERVICE_START_PENDING = 2
SERVICE_STOP_PENDING = 3
SERVICE_RUNNING = 4
SERVICE_ACCEPT_STOP = 0x1
SERVICE_ACCEPT_SHUTDOWN = 0x4
SERVICE_CONTROL_STOP = 1
SERVICE_CONTROL_INTERROGATE = 4
SERVICE_CONTROL_SHUTDOWN = 5
EXTENDED_STARTUPINFO_PRESENT = 0x00080000
CREATE_UNICODE_ENVIRONMENT = 0x400
STARTF_USESTDHANDLES = 0x100
PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x20002
PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x20009
PROC_THREAD_ATTRIBUTE_CHILD_PROCESS_POLICY = 0x2000E
PROC_THREAD_ATTRIBUTE_ALL_APPLICATION_PACKAGES_POLICY = 0x2000F
PROCESS_CREATION_CHILD_PROCESS_RESTRICTED = 0x1
PROCESS_CREATION_ALL_APPLICATION_PACKAGES_OPT_OUT = 0x1
SANDBOX_PROCESS_ATTRIBUTE_COUNT = 4
JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x8
JOB_OBJECT_LIMIT_JOB_MEMORY = 0x200
JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION = 0x400
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JOB_OBJECT_BASIC_UI_RESTRICTIONS_CLASS = 4
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
JOB_OBJECT_UILIMIT_ALL = 0xFF
HRESULT_ALREADY_EXISTS = 0x800700B7
INFINITE = 0xFFFFFFFF
RT_MANIFEST = 24
ISOLATION_AWARE_MANIFEST_ID = 2
LOAD_LIBRARY_AS_DATAFILE = 0x2
LOAD_LIBRARY_AS_IMAGE_RESOURCE = 0x20
ERROR_RESOURCE_NAME_NOT_FOUND = 1814
ERROR_RESOURCE_TYPE_NOT_FOUND = 1813
ERROR_RESOURCE_DATA_NOT_FOUND = 1812


class _FILE_ATTRIBUTE_TAG_INFO(ctypes.Structure):
    _fields_ = [("FileAttributes", wintypes.DWORD), ("ReparseTag", wintypes.DWORD)]


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD)] + [
        (name, ctypes.c_uint64) for name in (
            "ullTotalPhys", "ullAvailPhys", "ullTotalPageFile", "ullAvailPageFile",
            "ullTotalVirtual", "ullAvailVirtual", "ullAvailExtendedVirtual",
        )
    ]


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * MAX_PATH),
    ]


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
        (name, ctypes.c_size_t) for name in (
            "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
            "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage",
            "PagefileUsage", "PeakPagefileUsage",
        )
    ]


class _MIB_IF_ROW2(ctypes.Structure):
    _fields_ = [
        ("InterfaceLuid", ctypes.c_uint64), ("InterfaceIndex", wintypes.ULONG),
        ("InterfaceGuid", wintypes.DWORD * 4),
        ("Alias", wintypes.WCHAR * 257), ("Description", wintypes.WCHAR * 257),
        ("PhysicalAddressLength", wintypes.ULONG),
        ("PhysicalAddress", ctypes.c_ubyte * 32), ("PermanentPhysicalAddress", ctypes.c_ubyte * 32),
        ("Mtu", wintypes.ULONG), ("Type", wintypes.ULONG), ("TunnelType", ctypes.c_int),
        ("MediaType", ctypes.c_int), ("PhysicalMediumType", ctypes.c_int),
        ("AccessType", ctypes.c_int), ("DirectionType", ctypes.c_int),
        ("InterfaceAndOperStatusFlags", ctypes.c_ubyte),
        ("OperStatus", ctypes.c_int), ("AdminStatus", ctypes.c_int),
        ("MediaConnectState", ctypes.c_int), ("NetworkGuid", wintypes.DWORD * 4),
        ("ConnectionType", ctypes.c_int),
    ] + [
        (name, ctypes.c_uint64) for name in (
            "TransmitLinkSpeed", "ReceiveLinkSpeed", "InOctets", "InUcastPkts",
            "InNUcastPkts", "InDiscards", "InErrors", "InUnknownProtos", "InUcastOctets",
            "InMulticastOctets", "InBroadcastOctets", "OutOctets", "OutUcastPkts",
            "OutNUcastPkts", "OutDiscards", "OutErrors", "OutUcastOctets",
            "OutMulticastOctets", "OutBroadcastOctets", "OutQLen",
        )
    ]


class _MIB_IF_TABLE2(ctypes.Structure):
    _fields_ = [("NumEntries", wintypes.ULONG), ("Table", _MIB_IF_ROW2 * 1)]


class _MIB_TCPROW_OWNER_PID(ctypes.Structure):
    _fields_ = [(name, wintypes.DWORD) for name in (
        "dwState", "dwLocalAddr", "dwLocalPort", "dwRemoteAddr", "dwRemotePort", "dwOwningPid",
    )]


class _MIB_TCPTABLE_OWNER_PID(ctypes.Structure):
    _fields_ = [("dwNumEntries", wintypes.DWORD), ("Table", _MIB_TCPROW_OWNER_PID * 1)]


class _MIB_TCP6ROW_OWNER_PID(ctypes.Structure):
    _fields_ = [
        ("ucLocalAddr", ctypes.c_ubyte * 16), ("dwLocalScopeId", wintypes.DWORD),
        ("dwLocalPort", wintypes.DWORD), ("ucRemoteAddr", ctypes.c_ubyte * 16),
        ("dwRemoteScopeId", wintypes.DWORD), ("dwRemotePort", wintypes.DWORD),
        ("dwState", wintypes.DWORD), ("dwOwningPid", wintypes.DWORD),
    ]


class _MIB_TCP6TABLE_OWNER_PID(ctypes.Structure):
    _fields_ = [("dwNumEntries", wintypes.DWORD), ("Table", _MIB_TCP6ROW_OWNER_PID * 1)]


class _ACL(ctypes.Structure):
    _fields_ = [
        ("AclRevision", ctypes.c_ubyte), ("Sbz1", ctypes.c_ubyte), ("AclSize", wintypes.WORD),
        ("AceCount", wintypes.WORD), ("Sbz2", wintypes.WORD),
    ]


class _ACE_HEADER(ctypes.Structure):
    _fields_ = [("AceType", ctypes.c_ubyte), ("AceFlags", ctypes.c_ubyte), ("AceSize", wintypes.WORD)]


class _SERVICE_STATUS(ctypes.Structure):
    _fields_ = [(name, wintypes.DWORD) for name in (
        "dwServiceType", "dwCurrentState", "dwControlsAccepted", "dwWin32ExitCode",
        "dwServiceSpecificExitCode", "dwCheckPoint", "dwWaitHint",
    )]


_SERVICE_MAIN_FUNCTION = ctypes.WINFUNCTYPE(None, wintypes.DWORD, ctypes.POINTER(wintypes.LPWSTR))
_SERVICE_HANDLER_FUNCTION = ctypes.WINFUNCTYPE(
    wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID
)


class _SERVICE_TABLE_ENTRYW(ctypes.Structure):
    _fields_ = [("lpServiceName", wintypes.LPWSTR), ("lpServiceProc", _SERVICE_MAIN_FUNCTION)]


class _SECURITY_CAPABILITIES(ctypes.Structure):
    _fields_ = [
        ("AppContainerSid", ctypes.c_void_p), ("Capabilities", ctypes.c_void_p),
        ("CapabilityCount", wintypes.DWORD), ("Reserved", wintypes.DWORD),
    ]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
    ] + [(name, wintypes.DWORD) for name in (
        "dwX", "dwY", "dwXSize", "dwYSize", "dwXCountChars", "dwYCountChars", "dwFillAttribute", "dwFlags",
    )] + [
        ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD), ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE),
    ]


class _STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [("StartupInfo", _STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", ctypes.c_uint64 * 6),
    ] + [(name, ctypes.c_size_t) for name in (
        "ProcessMemoryLimit", "JobMemoryLimit", "PeakProcessMemoryUsed", "PeakJobMemoryUsed",
    )]


_ENUMRESLANGPROCW = ctypes.WINFUNCTYPE(
    wintypes.BOOL, wintypes.HMODULE, wintypes.LPVOID, wintypes.LPVOID, wintypes.WORD, ctypes.c_ssize_t
)


def _win_function(library, name, restype, *argtypes):
    function = getattr(library, name)
    function.restype = restype
    function.argtypes = argtypes
    return function


_PVOID = ctypes.POINTER(ctypes.c_void_p)
_CloseHandle = _win_function(_kernel32, "CloseHandle", wintypes.BOOL, wintypes.HANDLE)
_CreateFileW = _win_function(
    _kernel32, "CreateFileW", wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD,
    wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
)
_GetFileInformationByHandleEx = _win_function(
    _kernel32, "GetFileInformationByHandleEx", wintypes.BOOL, wintypes.HANDLE,
    ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
)
_CreateJobObjectW = _win_function(_kernel32, "CreateJobObjectW", wintypes.HANDLE, wintypes.LPVOID, wintypes.LPCWSTR)
_AssignProcessToJobObject = _win_function(
    _kernel32, "AssignProcessToJobObject", wintypes.BOOL, wintypes.HANDLE, wintypes.HANDLE
)
_TerminateJobObject = _win_function(_kernel32, "TerminateJobObject", wintypes.BOOL, wintypes.HANDLE, wintypes.UINT)
_OpenProcess = _win_function(_kernel32, "OpenProcess", wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
_GetCurrentProcess = _win_function(_kernel32, "GetCurrentProcess", wintypes.HANDLE)
_NtResumeProcess = _win_function(_ntdll, "NtResumeProcess", wintypes.LONG, wintypes.HANDLE)
_GlobalMemoryStatusEx = _win_function(
    _kernel32, "GlobalMemoryStatusEx", wintypes.BOOL, ctypes.POINTER(_MEMORYSTATUSEX)
)
_GetSystemTimes = _win_function(
    _kernel32, "GetSystemTimes", wintypes.BOOL,
    ctypes.POINTER(ctypes.c_uint64), ctypes.POINTER(ctypes.c_uint64), ctypes.POINTER(ctypes.c_uint64),
)
_GetTickCount64 = _win_function(_kernel32, "GetTickCount64", ctypes.c_uint64)
_GetLogicalDriveStringsW = _win_function(
    _kernel32, "GetLogicalDriveStringsW", wintypes.DWORD, wintypes.DWORD, wintypes.LPWSTR
)
_GetDriveTypeW = _win_function(_kernel32, "GetDriveTypeW", wintypes.UINT, wintypes.LPCWSTR)
_GetVolumeInformationW = _win_function(
    _kernel32, "GetVolumeInformationW", wintypes.BOOL, wintypes.LPCWSTR, wintypes.LPWSTR,
    wintypes.DWORD, wintypes.LPDWORD, wintypes.LPDWORD, wintypes.LPDWORD, wintypes.LPWSTR, wintypes.DWORD,
)
_CreateToolhelp32Snapshot = _win_function(
    _kernel32, "CreateToolhelp32Snapshot", wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD
)
_Process32FirstW = _win_function(
    _kernel32, "Process32FirstW", wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)
)
_Process32NextW = _win_function(
    _kernel32, "Process32NextW", wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)
)
_GetProcessMemoryInfo = _win_function(
    _kernel32, "K32GetProcessMemoryInfo", wintypes.BOOL, wintypes.HANDLE,
    ctypes.POINTER(_PROCESS_MEMORY_COUNTERS), wintypes.DWORD,
)
_LocalFree = _win_function(_kernel32, "LocalFree", wintypes.HLOCAL, wintypes.HLOCAL)
_GetNamedSecurityInfoW = _win_function(
    _advapi32, "GetNamedSecurityInfoW", wintypes.DWORD, wintypes.LPCWSTR, ctypes.c_int,
    wintypes.DWORD, _PVOID, _PVOID, _PVOID, _PVOID, _PVOID,
)
_GetAce = _win_function(_advapi32, "GetAce", wintypes.BOOL, wintypes.LPVOID, wintypes.DWORD, _PVOID)
_ConvertSidToStringSidW = _win_function(
    _advapi32, "ConvertSidToStringSidW", wintypes.BOOL, wintypes.LPVOID, _PVOID
)
_OpenProcessToken = _win_function(
    _advapi32, "OpenProcessToken", wintypes.BOOL, wintypes.HANDLE, wintypes.DWORD,
    ctypes.POINTER(wintypes.HANDLE),
)
_GetTokenInformation = _win_function(
    _advapi32, "GetTokenInformation", wintypes.BOOL, wintypes.HANDLE, ctypes.c_int,
    wintypes.LPVOID, wintypes.DWORD, wintypes.LPDWORD,
)
_StartServiceCtrlDispatcherW = _win_function(
    _advapi32, "StartServiceCtrlDispatcherW", wintypes.BOOL, ctypes.POINTER(_SERVICE_TABLE_ENTRYW)
)
_RegisterServiceCtrlHandlerExW = _win_function(
    _advapi32, "RegisterServiceCtrlHandlerExW", wintypes.HANDLE, wintypes.LPCWSTR,
    _SERVICE_HANDLER_FUNCTION, wintypes.LPVOID,
)
_SetServiceStatus = _win_function(
    _advapi32, "SetServiceStatus", wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(_SERVICE_STATUS)
)
_GetIfTable2 = _win_function(_iphlpapi, "GetIfTable2", wintypes.DWORD, _PVOID)
_FreeMibTable = _win_function(_iphlpapi, "FreeMibTable", None, wintypes.LPVOID)
_GetExtendedTcpTable = _win_function(
    _iphlpapi, "GetExtendedTcpTable", wintypes.DWORD, wintypes.LPVOID, wintypes.PDWORD,
    wintypes.BOOL, wintypes.ULONG, ctypes.c_int, wintypes.ULONG,
)
_userenv = ctypes.WinDLL("userenv")
_CreateAppContainerProfile = _win_function(
    _userenv, "CreateAppContainerProfile", ctypes.c_long, wintypes.LPCWSTR, wintypes.LPCWSTR,
    wintypes.LPCWSTR, wintypes.LPVOID, wintypes.DWORD, _PVOID,
)
_DeriveAppContainerSidFromAppContainerName = _win_function(
    _userenv, "DeriveAppContainerSidFromAppContainerName", ctypes.c_long, wintypes.LPCWSTR, _PVOID
)
_InitializeProcThreadAttributeList = _win_function(
    _kernel32, "InitializeProcThreadAttributeList", wintypes.BOOL, wintypes.LPVOID, wintypes.DWORD,
    wintypes.DWORD, ctypes.POINTER(ctypes.c_size_t),
)
_UpdateProcThreadAttribute = _win_function(
    _kernel32, "UpdateProcThreadAttribute", wintypes.BOOL, wintypes.LPVOID, wintypes.DWORD,
    ctypes.c_size_t, wintypes.LPVOID, ctypes.c_size_t, wintypes.LPVOID, wintypes.LPVOID,
)
_DeleteProcThreadAttributeList = _win_function(
    _kernel32, "DeleteProcThreadAttributeList", None, wintypes.LPVOID
)
_CreateProcessW = _win_function(
    _kernel32, "CreateProcessW", wintypes.BOOL, wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.LPVOID,
    wintypes.LPVOID, wintypes.BOOL, wintypes.DWORD, wintypes.LPVOID, wintypes.LPCWSTR,
    ctypes.POINTER(_STARTUPINFOEXW), ctypes.POINTER(_PROCESS_INFORMATION),
)
_ResumeThread = _win_function(_kernel32, "ResumeThread", wintypes.DWORD, wintypes.HANDLE)
_TerminateProcess = _win_function(_kernel32, "TerminateProcess", wintypes.BOOL, wintypes.HANDLE, wintypes.UINT)
_WaitForSingleObject = _win_function(
    _kernel32, "WaitForSingleObject", wintypes.DWORD, wintypes.HANDLE, wintypes.DWORD
)
_GetExitCodeProcess = _win_function(
    _kernel32, "GetExitCodeProcess", wintypes.BOOL, wintypes.HANDLE, wintypes.LPDWORD
)
_SetInformationJobObject = _win_function(
    _kernel32, "SetInformationJobObject", wintypes.BOOL, wintypes.HANDLE, ctypes.c_int,
    wintypes.LPVOID, wintypes.DWORD,
)
_LoadLibraryExW = _win_function(
    _kernel32, "LoadLibraryExW", wintypes.HMODULE, wintypes.LPCWSTR, wintypes.HANDLE, wintypes.DWORD
)
_FreeLibrary = _win_function(_kernel32, "FreeLibrary", wintypes.BOOL, wintypes.HMODULE)
_EnumResourceLanguagesW = _win_function(
    _kernel32, "EnumResourceLanguagesW", wintypes.BOOL, wintypes.HMODULE, wintypes.LPVOID,
    wintypes.LPVOID, _ENUMRESLANGPROCW, ctypes.c_ssize_t,
)
_BeginUpdateResourceW = _win_function(
    _kernel32, "BeginUpdateResourceW", wintypes.HANDLE, wintypes.LPCWSTR, wintypes.BOOL
)
_UpdateResourceW = _win_function(
    _kernel32, "UpdateResourceW", wintypes.BOOL, wintypes.HANDLE, wintypes.LPVOID, wintypes.LPVOID,
    wintypes.WORD, wintypes.LPVOID, wintypes.DWORD,
)
_EndUpdateResourceW = _win_function(
    _kernel32, "EndUpdateResourceW", wintypes.BOOL, wintypes.HANDLE, wintypes.BOOL
)


def _win_error(path=None, code=None):
    """OSError for a failed Win32 call; errno and subclass derive from `code`."""
    code = ctypes.get_last_error() if code is None else code
    return OSError(0, ctypes.FormatError(code).strip(), None if path is None else str(path), code)


def _sid_string(sid):
    text = ctypes.c_void_p()
    if not _ConvertSidToStringSidW(sid, ctypes.byref(text)):
        raise _win_error()
    try:
        return ctypes.wstring_at(text.value)
    finally:
        _LocalFree(text)


def _current_user_sid():
    token = wintypes.HANDLE()
    if not _OpenProcessToken(_GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
        raise _win_error()
    try:
        size = wintypes.DWORD()
        _GetTokenInformation(token, TOKEN_USER_CLASS, None, 0, ctypes.byref(size))
        buffer = ctypes.create_string_buffer(size.value)
        if not _GetTokenInformation(token, TOKEN_USER_CLASS, buffer, size, ctypes.byref(size)):
            raise _win_error()
        # TOKEN_USER starts with SID_AND_ATTRIBUTES, whose first member is the SID pointer.
        return _sid_string(ctypes.c_void_p.from_buffer(buffer).value)
    finally:
        _CloseHandle(token)


def _file_access_sids(path):
    """Return the owner SID plus the SIDs granted access by `path`'s DACL, or
    None for a NULL DACL. The owner can always rewrite the DACL, so it counts
    as having access; OWNER RIGHTS ACEs therefore add nothing new."""
    owner = ctypes.c_void_p()
    dacl = ctypes.c_void_p()
    descriptor = ctypes.c_void_p()
    error = _GetNamedSecurityInfoW(
        str(path), SE_FILE_OBJECT, OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
        ctypes.byref(owner), None, ctypes.byref(dacl), None, ctypes.byref(descriptor),
    )
    if error:
        raise _win_error(path, error)
    try:
        if not dacl.value:
            return None
        sids = {_sid_string(owner.value)}
        for index in range(_ACL.from_address(dacl.value).AceCount):
            ace = ctypes.c_void_p()
            if not _GetAce(dacl, index, ctypes.byref(ace)):
                raise _win_error(path)
            header = _ACE_HEADER.from_address(ace.value)
            if header.AceFlags & INHERIT_ONLY_ACE or header.AceType in ACCESS_DENIED_ACE_TYPES:
                continue
            if header.AceType in ACCESS_ALLOWED_ACE_TYPES:
                sid = _sid_string(ace.value + ACE_SID_OFFSET)
                if sid != OWNER_RIGHTS_SID:
                    sids.add(sid)
            else:
                sids.add(f"<unsupported ACE type {header.AceType}>")
        return sids
    finally:
        _LocalFree(descriptor)


def _require_private_file(path, name):
    """Refuse startup unless only SYSTEM, Administrators and this process's
    account own or can access `path`."""
    try:
        sids = _file_access_sids(path)
        allowed = {*PRIVATE_FILE_SIDS, _current_user_sid()}
    except OSError as e:
        sys.exit(f"REFUSING TO START: cannot read the access control list of {name} {path}: {e}")
    if sids is None:
        sys.exit(f"REFUSING TO START: {name} {path} grants everyone access (NULL DACL); "
                 "restrict it to SYSTEM and Administrators.")
    extra = sorted(sids - allowed)
    if extra:
        sys.exit(
            f"REFUSING TO START: {name} {path} must be accessible only to SYSTEM, Administrators "
            f"and the service account; also accessible to: {', '.join(extra)}."
        )


# --- Service log and parameters file -----------------------------------------
class _ServiceLog(io.TextIOBase):
    """Line-oriented stdout/stderr replacement writing to a rotating log file."""

    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._handler = logging.handlers.RotatingFileHandler(
            path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT, encoding="utf-8"
        )
        self._handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        self._pending = ""
        self._lock = threading.Lock()

    def writable(self):
        return True

    def write(self, text):
        with self._lock:
            *lines, self._pending = (self._pending + text).split("\n")
            for line in lines:
                self._handler.emit(logging.makeLogRecord({"msg": line}))
        return len(text)


def _load_parameters_file(path):
    """Load NAME=VALUE lines into os.environ (no variable expansion)."""
    _require_private_file(path, "parameters file")
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as e:
        sys.exit(f"REFUSING TO START: cannot read parameters file {path}: {e}")
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        name, separator, value = line.partition("=")
        name = name.strip()
        if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            sys.exit(f"REFUSING TO START: {path}:{number}: expected NAME=VALUE.")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ[name] = value


RUN_AS_SERVICE = __name__ == "__main__" and sys.argv[1:] == [SERVICE_ARGUMENT]
if RUN_AS_SERVICE:
    sys.stdout = sys.stderr = _ServiceLog(LOG_FILE)
    # Only the protected parameters file can opt the service into writes.
    os.environ.pop("CODE_MODE_READ_ONLY", None)
    _load_parameters_file(PARAMETERS_FILE)


# --- Environment-derived configuration ----------------------------------------
def _positive_int_env(name, default, maximum=None):
    raw = os.environ.get(name, str(default))
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        sys.exit(f"REFUSING TO START: {name}={raw!r} must be a positive integer.")
    if maximum is not None and value > maximum:
        sys.exit(
            f"REFUSING TO START: {name}={value} must be between 1 and {maximum}."
        )
    return value


def _bool_env(name, default):
    raw = os.environ.get(name, str(default)).strip().lower()
    if raw not in ("true", "false"):
        sys.exit(f"REFUSING TO START: {name}={raw!r} must be true or false.")
    return raw == "true"


def _ip_addresses_env(name, timeout=None):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    addresses = set()
    hostnames = []
    for entry in raw.split(","):
        entry = entry.strip()
        try:
            addresses.add(ipaddress.ip_address(entry))
        except ValueError:
            labels = entry.removesuffix(".").split(".")
            if len(entry) > 253 or not all(
                re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                for label in labels
            ):
                sys.exit(
                    f"REFUSING TO START: {name}={entry!r} must contain exact IPv4 or IPv6 addresses or hostnames."
                )
            hostnames.append(entry)
    def resolve():
        for hostname in hostnames:
            try:
                results = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
                resolved.put((hostname, results, None))
            except Exception as error:
                resolved.put((hostname, None, error))

    resolved = queue.Queue()
    if timeout is None:
        resolve()
    elif hostnames:
        threading.Thread(target=resolve, daemon=True).start()
    deadline = None if timeout is None else time.monotonic() + timeout
    for hostname in hostnames:
        try:
            wait = None if deadline is None else max(0, deadline - time.monotonic())
            hostname, results, error = resolved.get(timeout=wait)
        except queue.Empty:
            sys.stderr.write(f"WARNING: {name} hostname resolution timed out; unresolved entries were skipped.\n")
            break
        if error is not None:
            if not isinstance(error, OSError):
                raise error
            sys.stderr.write(f"WARNING: {name} hostname {hostname!r} could not be resolved: {error}\n")
            continue
        addresses.update(ipaddress.ip_address(result[4][0]) for result in results)
    return frozenset(addresses)


HOST = os.environ.get("CODE_MODE_HOST", "0.0.0.0")
REQUIRE_LOOPBACK = _bool_env("CODE_MODE_REQUIRE_LOOPBACK", HOST != "0.0.0.0")
if REQUIRE_LOOPBACK and "CODE_MODE_HOST" not in os.environ:
    HOST = "127.0.0.1"
PORT = _positive_int_env("CODE_MODE_PORT", 9876, 65535)
ALLOWED_SOURCES = None if RUN_AS_SERVICE else _ip_addresses_env("CODE_MODE_ALLOWED_SOURCES")
MAX_OUTPUT = _positive_int_env("CODE_MODE_MAX_OUTPUT", 20000, MAX_OUTPUT_LIMIT)
# Safeguard: true withholds every function that can change the system.
READ_ONLY = _bool_env("CODE_MODE_READ_ONLY", True)
ALLOW_ALL = _bool_env("CODE_MODE_ALLOW_ALL", False)
MAX_CONCURRENT_COMMANDS = _positive_int_env(
    "CODE_MODE_MAX_CONCURRENT_COMMANDS", 4, MAX_CONCURRENT_COMMANDS_LIMIT
)
COMMAND_SEM = threading.BoundedSemaphore(MAX_CONCURRENT_COMMANDS)
MAX_HTTP_CONNECTIONS = _positive_int_env(
    "CODE_MODE_MAX_HTTP_CONNECTIONS", 64, MAX_HTTP_CONNECTIONS_LIMIT
)
CODE_TIMEOUT = _positive_int_env("CODE_MODE_CODE_TIMEOUT", 30, MAX_CODE_TIMEOUT_LIMIT)
CODE_MAX_MEMORY_MB = _positive_int_env("CODE_MODE_CODE_MAX_MEMORY_MB", 256, MAX_CODE_MEMORY_MB_LIMIT)
CODE_MAX_TOOL_CALLS = _positive_int_env("CODE_MODE_CODE_MAX_TOOL_CALLS", 200, MAX_CODE_TOOL_CALLS_LIMIT)
MAX_CONCURRENT_EXECUTIONS = _positive_int_env(
    "CODE_MODE_MAX_CONCURRENT_EXECUTIONS", 4, MAX_CONCURRENT_EXECUTIONS_LIMIT
)
EXECUTION_SEM = threading.BoundedSemaphore(MAX_CONCURRENT_EXECUTIONS)
# Optional path scoping for the file tools. Empty = unrestricted.
FILE_ROOTS = [Path(x).expanduser().resolve() for x in os.environ.get("CODE_MODE_FILE_ROOTS", "").split(os.pathsep) if x.strip()]

SERVER_SOURCE = Path(__file__).resolve()
SERVER_SELF_PROTECTED_FILES = (SERVER_SOURCE, PARAMETERS_FILE.resolve())
SERVER_SELF_PROTECTED_DIRECTORIES = (INSTALL_DIR.resolve(), CONFIG_DIR.resolve())

API_KEY = os.environ.get("CODE_MODE_API_KEY", "").strip()
# A non-empty API key is required for startup.
if API_KEY == EXAMPLE_API_KEY:
    sys.exit("REFUSING TO START: CODE_MODE_API_KEY is still the example placeholder.")

# Optional TLS. HTTPS is served when both CODE_MODE_TLS_CERT and CODE_MODE_TLS_KEY are set;
# CODE_MODE_TLS_CLIENT_CA additionally requires a client certificate (mTLS). TLS is
# independent of CODE_MODE_REQUIRE_LOOPBACK.
TLS_CERT = os.environ.get("CODE_MODE_TLS_CERT", "").strip()
TLS_KEY = os.environ.get("CODE_MODE_TLS_KEY", "").strip()
TLS_CLIENT_CA = os.environ.get("CODE_MODE_TLS_CLIENT_CA", "").strip()


def _refuse_encrypted_tls_key():
    raise ValueError("encrypted private keys are not supported; CODE_MODE_TLS_KEY must be unencrypted")


def _build_tls_context(cert, key, client_ca):
    """Return a server SSLContext, or None when TLS is not configured."""
    if not cert and not key:
        if client_ca:
            sys.exit("REFUSING TO START: CODE_MODE_TLS_CLIENT_CA requires CODE_MODE_TLS_CERT and CODE_MODE_TLS_KEY.")
        return None
    if not cert or not key:
        sys.exit("REFUSING TO START: CODE_MODE_TLS_CERT and CODE_MODE_TLS_KEY must both be set to enable TLS.")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        if not os.path.isfile(key):
            raise FileNotFoundError(f"CODE_MODE_TLS_KEY {key!r} is not a file")
        _require_private_file(key, "CODE_MODE_TLS_KEY")
        context.load_cert_chain(cert, key, password=_refuse_encrypted_tls_key)
        if client_ca:
            context.load_verify_locations(cafile=client_ca)
            context.verify_mode = ssl.CERT_REQUIRED
    except (OSError, ValueError) as e:
        sys.exit(f"REFUSING TO START: cannot load TLS certificate material: {e}")
    return context


# Best-effort destructive-command guard (prompt-injection friction, NOT a
# security boundary — the real controls are auth + source filtering). Fail-closed
# on the catastrophic cases; over-blocking a benign command is acceptable.
# Raw deny patterns, precompiled once.
_PATH_END = r"(?=$|[\\/\s;&|\"'<>)`,])"
_SERVER_SELF_PATH_PATTERN = (
    r"(?:[\\/]" + re.escape(INSTALL_DIR.name) + _PATH_END
    + r"|programdata[%}]?[\\/]+" + re.escape(CONFIG_DIR.name) + _PATH_END
    + r"|" + r"[\\/]+".join(re.escape(part) for part in SERVER_SOURCE.parts[1:]) + _PATH_END
    + r")"
)
_SERVER_SELF_WRITE_TOOLS = (
    r"(?:\b(?:set-content|add-content|clear-content|out-file|tee-object|copy-item|move-item|"
    r"remove-item|rename-item|new-item|set-item|clear-item|set-acl|invoke-webrequest|"
    r"invoke-restmethod|expand-archive|sc|ac|clc|cpi|copy|cp|mi|move|mv|ri|rm|rmdir|rd|del|"
    r"erase|rni|ren|rename|ni|md|mkdir|si|cli|tee|iwr|irm|curl|wget|xcopy|robocopy|icacls|"
    r"cacls|takeown|attrib|fsutil|mklink|replace|notepad|python(?:\d+(?:\.\d+)*)?|pythonw|py)\b"
    r"|\[(?:system\.)?io\.(?:file|directory)\]::)[^;&|]*"
)
_SERVER_SELF_DENY_SOURCES = [
    # Block ordinary file-write commands aimed at this server's deployed paths.
    # Lifecycle operations such as reboot and service restart remain allowed.
    _SERVER_SELF_WRITE_TOOLS + _SERVER_SELF_PATH_PATTERN,
    r">[^;&|]*" + _SERVER_SELF_PATH_PATTERN,
    r"\bsc(?:\.exe)?\s+(?:\\\\\S+\s+)?(?:config|delete|create|failure|failureflag|sidtype|privs|"
    r"sdset|description|triggerinfo|managedaccount)\s+['\"]?" + re.escape(SERVICE_NAME) + r"\b",
    r"\b(?:set-service|remove-service|new-service)\b[^;&|]*\b" + re.escape(SERVICE_NAME) + r"\b",
    r"\b(?:reg(?:\.exe)?\s+(?:add|delete|import|copy|restore|load)|set-itemproperty|"
    r"new-itemproperty|remove-itemproperty|rename-itemproperty|clear-itemproperty|remove-item|"
    r"set-item|new-item|set-acl|sp|rp|ri|rm|si|ni)\b[^;&|]*services[\\/]+"
    + re.escape(SERVICE_NAME) + r"\b",
]
_WINDOWS_ROOT_TARGET = (
    r"['\"]?(?:[a-z]:|\$env:systemdrive|\$\{env:systemdrive\}|%systemdrive%)?"
    r"[\\/][\\/*.]*['\"]?(?=\s|$|[;&|])"
)
_DENY_SOURCES = [
    # rm targeting a Unix-style filesystem root: any flag arrangement,
    # optional `--`, target made only of `/`, `*` and `.` after the leading
    # slash — `/`, `//`, `/*`, `/.`, `/..` all resolve to root.
    r"\brm\s+(?:-\S+\s+)*(?:--\S+\s+)*\/[\*\/.]*(?:\s|$|[;&|])",
    # find against the root that deletes.
    r"\bfind\s+/\s+.*-delete\b",
    r"\bfind\s+/\s+.*-exec\s+rm\b",
    r"\bmkfs(?:\.\w+)?\b",
    r"\bdd\s+.*of=/dev/",
    # Windows: deleting a drive root (`C:\`, `C:\*`, `\`, `$env:SystemDrive\`).
    r"\b(?:remove-item|ri|rm|rmdir|rd|del|erase)\b(?:\s+[-/]\S+)*\s+" + _WINDOWS_ROOT_TARGET,
    r"\bformat(?:\.com)?\s+['\"]?[a-z]:",
    r"\b(?:format-volume|clear-disk|initialize-disk|remove-partition|diskpart)\b",
    r"\\\\[.?]\\physicaldrive\d",
] + _SERVER_SELF_DENY_SOURCES
DENY_PATTERNS = [re.compile(p, re.IGNORECASE) for p in _DENY_SOURCES]
SERVER_SELF_DENY_PATTERNS = [
    re.compile(pattern, re.IGNORECASE)
    for pattern in _SERVER_SELF_DENY_SOURCES
]

def _changes_enabled():
    return not READ_ONLY


def _clamp_int(value, default, low, high):
    """Coerce `value` to an int clamped to [low, high]; fall back to `default`
    when it is not an integer at all."""
    try:
        return min(max(int(value), low), high)
    except (TypeError, ValueError, OverflowError):
        return default


def _is_denied(command):
    return any(p.search(command) for p in DENY_PATTERNS)


def _is_server_self_modification(command):
    return any(p.search(command) for p in SERVER_SELF_DENY_PATTERNS)


def _blocked_command(command):
    """Return the shared guard message, or None when the command is allowed."""
    if _is_server_self_modification(command):
        return "BLOCKED: commands that modify the Code Mode Server itself are not allowed."
    if not ALLOW_ALL and _is_denied(command):
        return "BLOCKED: command matches a deny pattern. Set CODE_MODE_ALLOW_ALL=true to override."
    return None


def _is_server_self_protected_path(path):
    candidate = Path(os.path.expandvars(os.path.expanduser(os.fspath(path)))).resolve()
    if candidate in SERVER_SELF_PROTECTED_FILES:
        return True
    if TLS_KEY and candidate == Path(
        os.path.expandvars(os.path.expanduser(TLS_KEY))
    ).resolve():
        return True
    return any(
        candidate == directory or directory in candidate.parents
        for directory in SERVER_SELF_PROTECTED_DIRECTORIES
    )


def _safe_path(raw):
    """Resolve `raw`, restricting to CODE_MODE_FILE_ROOTS when configured.

    Scoped file operations additionally pin every path component and reject
    symlinks and junctions. UNC and mapped network-drive paths are not local.
    """
    p = Path(os.path.expandvars(os.path.expanduser(raw)))
    normalized = Path(os.path.abspath(p))
    if normalized.anchor.startswith("\\\\"):
        raise PermissionError(f"network paths are not allowed for file tools: {raw!r}")
    if normalized.anchor and _GetDriveTypeW(normalized.anchor) == DRIVE_REMOTE:
        raise PermissionError(f"network paths are not allowed for file tools: {raw!r}")
    if FILE_ROOTS:
        if not any(normalized == root or root in normalized.parents for root in FILE_ROOTS):
            raise PermissionError(f"path {raw!r} is outside allowed roots (CODE_MODE_FILE_ROOTS)")
        return normalized
    return p


def _open_plain(path, access, disposition, flags, directory):
    """Open `path` without following reparse points and return its handle.

    The handle does not share delete access, so the object cannot be renamed,
    deleted or replaced while it is open. Symlinks, junctions and the wrong
    kind of object are rejected."""
    handle = _CreateFileW(
        str(path), access, FILE_SHARE_READ | FILE_SHARE_WRITE, None, disposition,
        flags | FILE_FLAG_OPEN_REPARSE_POINT, None,
    )
    if handle == INVALID_HANDLE_VALUE:
        raise _win_error(path)
    try:
        info = _FILE_ATTRIBUTE_TAG_INFO()
        if not _GetFileInformationByHandleEx(
            handle, FILE_ATTRIBUTE_TAG_INFO_CLASS, ctypes.byref(info), ctypes.sizeof(info)
        ):
            raise _win_error(path)
        if info.FileAttributes & FILE_ATTRIBUTE_REPARSE_POINT:
            raise PermissionError(f"symlinks and junctions are not allowed under CODE_MODE_FILE_ROOTS: {path}")
        if bool(info.FileAttributes & FILE_ATTRIBUTE_DIRECTORY) != directory:
            if directory:
                raise NotADirectoryError(f"not a directory: {path}")
            raise IsADirectoryError(f"not a regular file: {path}")
        return handle
    except BaseException:
        _CloseHandle(handle)
        raise


def _pin_directory(path, create):
    def open_directory():
        return _open_plain(
            path, FILE_LIST_DIRECTORY | FILE_READ_ATTRIBUTES, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, True
        )

    try:
        return open_directory()
    except FileNotFoundError:
        if not create:
            raise
    with contextlib.suppress(FileExistsError):
        os.mkdir(path)
    return open_directory()


@contextlib.contextmanager
def _pinned_directories(directory, create=False):
    """Hold every directory from the drive root down to `directory` open
    without delete sharing, so no component can be swapped for a symlink or
    junction while the caller uses paths beneath it."""
    handles = []
    try:
        current = Path(directory.anchor)
        handles.append(_pin_directory(current, False))
        for part in directory.parts[1:]:
            current = current / part
            handles.append(_pin_directory(current, create))
        yield
    finally:
        for handle in reversed(handles):
            _CloseHandle(handle)


@contextlib.contextmanager
def _open_scoped_file(path, write):
    """Open a regular file under CODE_MODE_FILE_ROOTS while pinning its path."""
    with _pinned_directories(path.parent, create=write):
        if write:
            handle = _open_plain(path, GENERIC_WRITE, OPEN_ALWAYS, 0, False)
        else:
            handle = _open_plain(path, GENERIC_READ, OPEN_EXISTING, 0, False)
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_WRONLY if write else os.O_RDONLY)
        except OSError:
            _CloseHandle(handle)
            raise
        try:
            file = os.fdopen(fd, "wb") if write else os.fdopen(
                fd, "r", encoding="utf-8", errors="replace"
            )
        except BaseException:
            os.close(fd)
            raise
        with file:
            yield file


def _run_bounded(command, timeout):
    """Run `command` with Windows PowerShell in its own job object; cap output
    at MAX_OUTPUT and terminate the whole job on timeout or truncation
    (children spawned by the command cannot survive the guard).

    Returns (returncode, text, timed_out, truncated)."""
    # A script file (not -Command/-EncodedCommand) keeps errors as plain text
    # instead of CLIXML and has no command-line length limit.
    fd, script = tempfile.mkstemp(prefix=COMMAND_SCRIPT_PREFIX, suffix=".ps1")
    try:
        with os.fdopen(fd, "w", encoding="utf-8-sig") as file:
            file.write(POWERSHELL_PRELUDE + command)
        argv = [
            str(POWERSHELL), "-NoLogo", "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-File", script,
        ]
        env = os.environ.copy()
        env["PATH"] = os.pathsep.join(filter(None, (str(Path(sys.executable).parent), env.get("PATH", ""))))
        return _run_bounded_argv(argv, timeout, env=env)
    finally:
        with contextlib.suppress(OSError):
            os.remove(script)


def _start_in_job(argv, popen_kwargs):
    """Start `argv` suspended, place it in a new job object, then resume it, so
    every descendant belongs to the job. Returns (process, job_handle)."""
    job = _CreateJobObjectW(None, None)
    if not job:
        raise _win_error()
    try:
        p = subprocess.Popen(argv, creationflags=CREATE_SUSPENDED | CREATE_NO_WINDOW, **popen_kwargs)
    except BaseException:
        _CloseHandle(job)
        raise
    process = _OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE | PROCESS_SUSPEND_RESUME, False, p.pid)
    error = None
    if not process or not _AssignProcessToJobObject(job, process):
        error = _win_error()
    elif _NtResumeProcess(process) != 0:
        error = OSError("cannot resume the command process")
    if process:
        _CloseHandle(process)
    if error is not None:
        p.kill()
        p.wait()
        for pipe in (p.stdin, p.stdout):
            if pipe is not None:
                pipe.close()
        _CloseHandle(job)
        raise error
    return p, job


def _run_bounded_argv(argv, timeout, input_text=None, env=None):
    """Run `argv` in its own job object; cap output at MAX_OUTPUT and terminate
    the whole job on timeout or truncation (children cannot survive the
    guard). When `input_text` is not None it is written to the child's stdin
    and the pipe is then closed (EOF); otherwise stdin is the null device.
    Returns (returncode, text, timed_out, truncated)."""
    popen_kwargs = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "stdin": subprocess.DEVNULL if input_text is None else subprocess.PIPE,
        "env": env,
    }
    p, job = _start_in_job(argv, popen_kwargs)
    try:
        stdout = p.stdout
        stdout_fd = stdout.fileno()
        os.set_blocking(stdout_fd, False)
        if input_text is not None:
            try:
                p.stdin.write(input_text.encode(COMMAND_OUTPUT_ENCODING))
            except (OSError, ValueError):
                pass
            finally:
                try:
                    p.stdin.close()
                except (OSError, ValueError):
                    pass
        state = {"chunks": [], "truncated": False}

        def _kill_job():
            _TerminateJobObject(job, 1)

        def _drain():
            total = 0
            decoder = io.IncrementalNewlineDecoder(
                codecs.getincrementaldecoder(COMMAND_OUTPUT_ENCODING)(errors="replace"),
                translate=True,
            )
            try:
                while True:
                    try:
                        data = os.read(stdout_fd, DRAIN_CHUNK_SIZE)
                    except BlockingIOError:
                        if drain_stop.is_set():
                            break
                        drain_stop.wait(0.05)
                        continue
                    except OSError:
                        break
                    chunk = decoder.decode(data, final=not data)
                    if chunk:
                        state["chunks"].append(chunk)
                        total += len(chunk)
                    if total > MAX_OUTPUT:
                        state["truncated"] = True
                        _kill_job()
                        break
                    if not data:
                        break
                    if drain_stop.is_set():
                        break
            except (OSError, ValueError):
                pass
            finally:
                stdout.close()

        drain_stop = threading.Event()
        drainer = threading.Thread(target=_drain, name="code-mode-command-output-drainer", daemon=True)
        drainer.start()
        timed_out = False
        try:
            rc = p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_job()
            try:
                rc = p.wait(timeout=KILL_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                rc = -1
            timed_out = True
        drain_stop.set()
        drainer.join()
    finally:
        _CloseHandle(job)
    return rc, "".join(state["chunks"])[:MAX_OUTPUT], timed_out, state["truncated"]


def _is_loopback(host):
    name = (host or "").strip().strip("[]")
    if name in ("127.0.0.1", "::1", "localhost"):
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def _source_is_allowed(source_ip, allowed_sources):
    try:
        address = ipaddress.ip_address(source_ip)
    except ValueError:
        return False
    if allowed_sources is None:
        return address.is_loopback
    return address in allowed_sources


def run_command(command, timeout=DEFAULT_COMMAND_TIMEOUT):
    """Run a Windows PowerShell 5.1 command (timeout in seconds, max 600) with the
    server's rights (LocalSystem when installed as a service). The server's Python
    directory is first on the command's PATH. Returns {exit_code, output, truncated, timed_out}; output is
    combined stdout and stderr."""
    if not _changes_enabled():
        raise PermissionError("command execution is disabled by CODE_MODE_READ_ONLY=true")
    if not isinstance(command, str):
        raise TypeError("command must be a string")
    blocked = _blocked_command(command)
    if blocked:
        raise PermissionError(blocked)
    # Clamp both ends so a client cannot pin a semaphore slot.
    timeout = _clamp_int(timeout, DEFAULT_COMMAND_TIMEOUT, 1, MAX_COMMAND_TIMEOUT)
    if not COMMAND_SEM.acquire(timeout=0):
        raise RuntimeError(f"too many concurrent commands (max {MAX_CONCURRENT_COMMANDS}); retry shortly")
    try:
        rc, text, timed_out, truncated = _run_bounded(command, timeout)
    finally:
        COMMAND_SEM.release()
    return {
        "exit_code": None if timed_out else rc,
        "output": text,
        "truncated": truncated,
        "timed_out": timed_out,
    }


def _cpu_model():
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, CPU_REGISTRY_KEY) as key:
        return str(winreg.QueryValueEx(key, "ProcessorNameString")[0]).strip()


def _system_times():
    idle, kernel, user = ctypes.c_uint64(), ctypes.c_uint64(), ctypes.c_uint64()
    if not _GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        raise _win_error()
    # Kernel time includes idle time.
    return idle.value, kernel.value + user.value


def _cpu_load_percent():
    idle_before, total_before = _system_times()
    time.sleep(CPU_SAMPLE_SECONDS)
    idle_after, total_after = _system_times()
    total = total_after - total_before
    if total <= 0:
        return None
    return 100 * (1 - (idle_after - idle_before) / total)


def _fixed_drives():
    size = _GetLogicalDriveStringsW(0, None)
    buffer = ctypes.create_unicode_buffer(size + 1)
    length = _GetLogicalDriveStringsW(size, buffer)
    if not length:
        raise _win_error()
    return [root for root in buffer[:length].split("\0") if root and _GetDriveTypeW(root) == DRIVE_FIXED]


def _filesystem_name(root):
    name = ctypes.create_unicode_buffer(MAX_PATH + 1)
    if not _GetVolumeInformationW(root, None, 0, None, None, None, name, len(name)):
        return "unknown"
    return name.value


def system_info():
    """Return hostname, os, cpu {model, logical_processors, load_percent},
    memory {total_bytes, available_bytes}, uptime_seconds, boot_time and
    disks [{root, filesystem, total_bytes, free_bytes} or {root, error}].
    Unavailable values are None."""
    try:
        model = _cpu_model() or None
    except OSError:
        model = None
    try:
        load = _cpu_load_percent()
    except OSError:
        load = None
    memory = _MEMORYSTATUSEX(dwLength=ctypes.sizeof(_MEMORYSTATUSEX))
    if _GlobalMemoryStatusEx(ctypes.byref(memory)) and memory.ullTotalPhys:
        memory_info = {"total_bytes": memory.ullTotalPhys, "available_bytes": memory.ullAvailPhys}
    else:
        memory_info = None
    uptime = timedelta(milliseconds=_GetTickCount64())
    try:
        drives = _fixed_drives()
    except OSError:
        drives = []
    disks = []
    for root in drives:
        try:
            usage = shutil.disk_usage(root)
            disks.append({
                "root": root, "filesystem": _filesystem_name(root),
                "total_bytes": usage.total, "free_bytes": usage.free,
            })
        except OSError as e:
            disks.append({"root": root, "error": str(e)})
    return {
        "hostname": socket.gethostname(),
        "os": f"{platform.system()} {platform.release()} {platform.win32_edition() or ''}".rstrip()
        + f" ({platform.version()}, {platform.machine()})",
        "cpu": {
            "model": model,
            "logical_processors": os.cpu_count(),
            "load_percent": None if load is None else round(load, 1),
        },
        "memory": memory_info,
        "uptime_seconds": int(uptime.total_seconds()),
        "boot_time": (datetime.now() - uptime).isoformat(timespec="seconds"),
        "disks": disks,
    }


def _process_entries():
    """Return (pid, executable name) for every process."""
    snapshot = _CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snapshot == INVALID_HANDLE_VALUE:
        raise _win_error()
    try:
        entry = _PROCESSENTRY32W(dwSize=ctypes.sizeof(_PROCESSENTRY32W))
        entries = []
        more = _Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            entries.append((entry.th32ProcessID, entry.szExeFile))
            more = _Process32NextW(snapshot, ctypes.byref(entry))
        return entries
    finally:
        _CloseHandle(snapshot)


def _process_working_set(pid):
    """Working-set bytes of `pid`, or None when inaccessible or gone."""
    process = _OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not process:
        return None
    try:
        counters = _PROCESS_MEMORY_COUNTERS(cb=ctypes.sizeof(_PROCESS_MEMORY_COUNTERS))
        if not _GetProcessMemoryInfo(process, ctypes.byref(counters), counters.cb):
            return None
        return counters.WorkingSetSize
    finally:
        _CloseHandle(process)


def processes(name_filter="", top=DEFAULT_PROCESS_LIST):
    """Return the top processes by working-set memory (top max 200), optionally
    filtered by a case-insensitive name substring, as {processes: [{pid, name,
    working_set_bytes}], inaccessible: count of skipped processes}."""
    if not isinstance(name_filter, str):
        raise TypeError("name_filter must be a string")
    top = _clamp_int(top, DEFAULT_PROCESS_LIST, 1, MAX_PROCESS_LIST)
    found = []
    inaccessible = 0
    for pid, name in _process_entries():
        if pid == 0:  # System Idle Process pseudo-entry
            continue
        if name_filter and name_filter.lower() not in name.lower():
            continue
        rss = _process_working_set(pid)
        if rss is None:
            inaccessible += 1
            continue
        found.append({"pid": pid, "name": name, "working_set_bytes": rss})
    found.sort(key=lambda item: -item["working_set_bytes"])
    return {"processes": found[:top], "inaccessible": inaccessible}


def _directory_entries(items, follow_symlinks):
    """Return up to MAX_DIR_ENTRIES sorted entries and whether more exist."""
    entries = []
    truncated = False
    for item in items:
        if len(entries) >= MAX_DIR_ENTRIES:
            truncated = True
            break
        try:
            info = item.stat(follow_symlinks=follow_symlinks)
            is_directory = stat.S_ISDIR(info.st_mode)
            entries.append({
                "name": item.name,
                "type": "directory" if is_directory else "file",
                "size": 0 if is_directory else info.st_size,
            })
        except OSError:
            entries.append({"name": item.name, "type": "unknown", "size": None})
    entries.sort(key=lambda entry: entry["name"])
    return {"entries": entries, "truncated": truncated}


def read_file(path, max_chars=MAX_OUTPUT):
    """Return up to max_chars characters of a UTF-8 text file."""
    p = _safe_path(path)
    if _is_server_self_protected_path(p):
        raise PermissionError(f"BLOCKED: reading Code Mode Server files or settings is not allowed: {p}")
    max_chars = _clamp_int(max_chars, MAX_OUTPUT, 1, MAX_OUTPUT)
    if FILE_ROOTS:
        with _open_scoped_file(p, write=False) as file:
            return file.read(max_chars)
    if not p.is_file():
        raise FileNotFoundError(f"not a file: {p}")
    with p.open("r", encoding="utf-8", errors="replace") as file:
        return file.read(max_chars)


def write_file(path, content):
    """Create or overwrite a UTF-8 text file with the exact content (no newline
    translation), creating parent directories. Returns {path, chars}."""
    if not _changes_enabled():
        raise PermissionError("file writes are disabled by CODE_MODE_READ_ONLY=true")
    if not isinstance(content, str):
        raise TypeError("content must be a string")
    p = _safe_path(path)
    if _is_server_self_protected_path(p):
        raise PermissionError(f"BLOCKED: writing Code Mode Server files or settings is not allowed: {p}")
    data = content.encode("utf-8")
    if FILE_ROOTS:
        with _open_scoped_file(p, write=True) as file:
            file.truncate(0)
            file.write(data)
    else:
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists() and not p.is_file():
            raise IsADirectoryError(f"not a regular file: {p}")
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_BINARY)
        with os.fdopen(fd, "wb") as file:
            file.write(data)
    return {"path": str(p), "chars": len(content)}


def list_directory(path="."):
    """Return {entries: [{name, type, size}], truncated} for a directory, sorted
    by name and capped at 500 entries; type is file, directory or unknown."""
    p = _safe_path(path)
    if _is_server_self_protected_path(p):
        raise PermissionError(f"BLOCKED: listing Code Mode Server files or settings is not allowed: {p}")
    if FILE_ROOTS:
        with _pinned_directories(p), os.scandir(p) as items:
            return _directory_entries(items, follow_symlinks=False)
    if not p.is_dir():
        raise NotADirectoryError(f"not a directory: {p}")
    with os.scandir(p) as items:
        return _directory_entries(items, follow_symlinks=True)


def _local_ipv4_addresses():
    results = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    return sorted({sockaddr[0] for *_, sockaddr in results}, key=ipaddress.IPv4Address)


def _interface_counters():
    """Return (alias, rx_bytes, tx_bytes) for operational, non-filter interfaces."""
    table = ctypes.c_void_p()
    error = _GetIfTable2(ctypes.byref(table))
    if error:
        raise _win_error(code=error)
    try:
        count = wintypes.ULONG.from_address(table.value).value
        rows = (_MIB_IF_ROW2 * count).from_address(table.value + _MIB_IF_TABLE2.Table.offset)
        return [
            (row.Alias, row.InOctets, row.OutOctets)
            for row in rows
            if row.OperStatus == IF_OPER_STATUS_UP
            and not row.InterfaceAndOperStatusFlags & IF_FLAG_FILTER_INTERFACE
        ]
    finally:
        _FreeMibTable(table)


def _tcp_listeners(family):
    """Return (ip, port, pid) for listening TCP sockets of `family`."""
    if family == AF_INET:
        table_type, row_type = _MIB_TCPTABLE_OWNER_PID, _MIB_TCPROW_OWNER_PID
    else:
        table_type, row_type = _MIB_TCP6TABLE_OWNER_PID, _MIB_TCP6ROW_OWNER_PID
    size = wintypes.DWORD(0)
    buffer = None
    for _ in range(TCP_TABLE_ATTEMPTS):
        error = _GetExtendedTcpTable(buffer, ctypes.byref(size), False, family, TCP_TABLE_OWNER_PID_LISTENER, 0)
        if error == ERROR_INSUFFICIENT_BUFFER:
            buffer = ctypes.create_string_buffer(size.value)
            continue
        if error:
            raise _win_error(code=error)
        break
    else:
        raise OSError("TCP listener table kept changing size")
    count = wintypes.DWORD.from_buffer(buffer).value
    rows = (row_type * count).from_buffer(buffer, table_type.Table.offset)
    listeners = []
    for row in rows:
        port = socket.ntohs(row.dwLocalPort & 0xFFFF)
        if family == AF_INET:
            ip = socket.inet_ntoa(row.dwLocalAddr.to_bytes(4, "little"))
        else:
            ip = socket.inet_ntop(socket.AF_INET6, bytes(row.ucLocalAddr))
            if row.dwLocalScopeId:
                ip += f"%{row.dwLocalScopeId}"
        listeners.append((ip, port, row.dwOwningPid))
    return listeners


def network():
    """Return {ipv4_addresses, interfaces: [{alias, rx_bytes, tx_bytes}],
    tcp_listeners: [{ip, port, pid}], errors} for operational interfaces and
    listening TCP sockets; errors lists sections that could not be read."""
    errors = []
    try:
        addresses = _local_ipv4_addresses()
    except OSError as e:
        addresses = []
        errors.append(f"IPv4 addresses: {e}")
    try:
        interfaces = [
            {"alias": alias, "rx_bytes": rx, "tx_bytes": tx}
            for alias, rx, tx in _interface_counters()
        ]
    except OSError as e:
        interfaces = []
        errors.append(f"interface counters: {e}")
    listeners = []
    seen = set()
    for family, label in ((AF_INET, "IPv4"), (AF_INET6, "IPv6")):
        try:
            rows = _tcp_listeners(family)
        except OSError as e:
            errors.append(f"{label} TCP listeners: {e}")
            continue
        for ip, port, pid in rows:
            if (ip, port) not in seen:
                seen.add((ip, port))
                listeners.append({"ip": ip, "port": port, "pid": pid})
    return {
        "ipv4_addresses": addresses,
        "interfaces": interfaces,
        "tcp_listeners": listeners,
        "errors": errors,
    }


# --- Code execution sandbox ---------------------------------------------------
# execute_code runs model-written Python in a Less Privileged AppContainer
# (no file, registry, network or process access of its own) inside a job object.
# The sandboxed code reaches the system only through the functions below, which
# run here in the service and are relayed over the child's stdin/stdout as JSON
# lines. The broker is the policy gate: it serves only _enabled_api().
READ_API = (system_info, processes, network, read_file, list_directory)
CHANGE_API = (run_command, write_file)


def _enabled_api():
    functions = list(READ_API)
    if _changes_enabled():
        functions += CHANGE_API
    return {function.__name__: function for function in functions}


SANDBOX_RUNTIME_SOURCE = r"""
import builtins, io, json, sys, traceback

_protocol_in = sys.stdin.buffer
_protocol_out = sys.stdout.buffer


def _send(frame):
    _protocol_out.write(json.dumps(frame, allow_nan=False).encode("utf-8") + b"\n")
    _protocol_out.flush()


def _receive():
    line = _protocol_in.readline()
    if not line:
        raise SystemExit(1)
    return json.loads(line)


class ToolError(Exception):
    pass


class _BoundedText(io.TextIOBase):
    def __init__(self, limit):
        self.limit = limit
        self.parts = []
        self.size = 0
        self.truncated = False

    def writable(self):
        return True

    def write(self, text):
        if not isinstance(text, str):
            raise TypeError("write() argument must be str")
        kept = text[:max(self.limit - self.size, 0)]
        self.truncated = self.truncated or len(kept) < len(text)
        self.parts.append(kept)
        self.size += len(kept)
        return len(text)


def _function(name, parameters):
    def call(*args, **kwargs):
        if len(args) > len(parameters):
            raise TypeError(f"{name}() takes at most {len(parameters)} positional arguments")
        for parameter, value in zip(parameters, args):
            if parameter in kwargs:
                raise TypeError(f"{name}() got multiple values for argument {parameter!r}")
            kwargs[parameter] = value
        _send({"call": name, "args": kwargs})
        reply = _receive()
        if "error" in reply:
            raise ToolError(reply["error"])
        return reply["ok"]

    call.__name__ = call.__qualname__ = name
    return call


def _main():
    setup = _receive()
    limit = setup["max_output"]
    output = _BoundedText(limit)
    sys.stdout = sys.stderr = output
    namespace = {"__name__": "__main__", "__builtins__": builtins, "ToolError": ToolError}
    for name, parameters in setup["functions"].items():
        namespace[name] = _function(name, parameters)
    result = error = None
    try:
        exec(compile(setup["code"], "<code>", "exec"), namespace)
    except BaseException as exc:
        error = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__.tb_next))
    else:
        result = namespace.get("result")
        try:
            size = len(json.dumps(result, allow_nan=False))
        except (TypeError, ValueError, RecursionError) as exc:
            result, error = None, f"result is not JSON-serializable: {exc}"
        else:
            if size > limit:
                result, error = None, f"result exceeds {limit} characters as JSON; return less data"
    _send({
        "done": True, "result": result, "error": error,
        "stdout": "".join(output.parts), "stdout_truncated": output.truncated,
    })


_main()
"""


class _SandboxFailure(Exception):
    """The sandbox ended without returning a result."""


_sandbox_sid_lock = threading.Lock()
_sandbox_sid = None


def _appcontainer_sid():
    """Return the sandbox AppContainer SID, creating the profile for the current
    account on first use; process creation fails without the profile."""
    global _sandbox_sid
    with _sandbox_sid_lock:
        if _sandbox_sid is None:
            sid = ctypes.c_void_p()
            result = _CreateAppContainerProfile(
                SANDBOX_APPCONTAINER_NAME, SANDBOX_APPCONTAINER_NAME, "Code Mode Server sandbox",
                None, 0, ctypes.byref(sid),
            )
            if result & 0xFFFFFFFF == HRESULT_ALREADY_EXISTS:
                result = _DeriveAppContainerSidFromAppContainerName(SANDBOX_APPCONTAINER_NAME, ctypes.byref(sid))
            if result:
                raise OSError(f"cannot create the sandbox AppContainer profile (HRESULT 0x{result & 0xFFFFFFFF:08X})")
            _sandbox_sid = sid.value
        return _sandbox_sid


def _sandbox_job():
    """Return a job that kills its process on close and allows one process
    within CODE_MAX_MEMORY_MB and no desktop or clipboard access."""
    job = _CreateJobObjectW(None, None)
    if not job:
        raise _win_error()
    limits = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    limits.BasicLimitInformation.LimitFlags = (
        JOB_OBJECT_LIMIT_ACTIVE_PROCESS | JOB_OBJECT_LIMIT_JOB_MEMORY
        | JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION | JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    )
    limits.BasicLimitInformation.ActiveProcessLimit = 1
    limits.JobMemoryLimit = CODE_MAX_MEMORY_MB * 1_048_576
    ui_restrictions = wintypes.DWORD(JOB_OBJECT_UILIMIT_ALL)
    if not (
        _SetInformationJobObject(
            job, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS, ctypes.byref(limits), ctypes.sizeof(limits)
        )
        and _SetInformationJobObject(
            job, JOB_OBJECT_BASIC_UI_RESTRICTIONS_CLASS, ctypes.byref(ui_restrictions),
            ctypes.sizeof(ui_restrictions),
        )
    ):
        error = _win_error()
        _CloseHandle(job)
        raise error
    return job


def _create_sandbox_process(python, runtime_dir, child_handles):
    """Create `python` suspended in the Less Privileged AppContainer, inheriting
    only `child_handles` (stdin, stdout, stderr) and an environment without secrets."""
    size = ctypes.c_size_t()
    _InitializeProcThreadAttributeList(None, SANDBOX_PROCESS_ATTRIBUTE_COUNT, 0, ctypes.byref(size))
    attributes = ctypes.create_string_buffer(size.value)
    if not _InitializeProcThreadAttributeList(attributes, SANDBOX_PROCESS_ATTRIBUTE_COUNT, 0, ctypes.byref(size)):
        raise _win_error()
    try:
        capabilities = _SECURITY_CAPABILITIES(AppContainerSid=_appcontainer_sid())
        less_privileged = wintypes.DWORD(PROCESS_CREATION_ALL_APPLICATION_PACKAGES_OPT_OUT)
        child_policy = wintypes.DWORD(PROCESS_CREATION_CHILD_PROCESS_RESTRICTED)
        for attribute, value in (
            (PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES, capabilities),
            (PROC_THREAD_ATTRIBUTE_ALL_APPLICATION_PACKAGES_POLICY, less_privileged),
            (PROC_THREAD_ATTRIBUTE_CHILD_PROCESS_POLICY, child_policy),
            (PROC_THREAD_ATTRIBUTE_HANDLE_LIST, child_handles),
        ):
            if not _UpdateProcThreadAttribute(
                attributes, 0, attribute, ctypes.byref(value), ctypes.sizeof(value), None, None
            ):
                raise _win_error()
        startup = _STARTUPINFOEXW(lpAttributeList=ctypes.cast(attributes, ctypes.c_void_p))
        startup.StartupInfo.cb = ctypes.sizeof(startup)
        startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES
        startup.StartupInfo.hStdInput = child_handles[0]
        startup.StartupInfo.hStdOutput = child_handles[1]
        startup.StartupInfo.hStdError = child_handles[2]
        # The service environment holds CODE_MODE_API_KEY, so pass only what the
        # loader needs; CreateProcessW rejects an AppContainer environment
        # without LOCALAPPDATA (it redirects it to the container folder).
        variables = {
            "SystemRoot": os.environ.get("SystemRoot", r"C:\Windows"),
            "LOCALAPPDATA": os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local"),
        }
        block = "".join(f"{name}={value}\0" for name, value in variables.items()) + "\0"
        environment = (ctypes.c_wchar * len(block)).from_buffer_copy(block.encode("utf-16-le"))
        # pathconfig_warnings=0: a CPython start-up warning (for example, an
        # executable path security software briefly holds open cannot resolve)
        # would otherwise reach the JSON protocol channel and fail the run.
        command_line = ctypes.create_unicode_buffer(
            subprocess.list2cmdline(
                [str(python), "-I", "-S", "-B", "-X", "pathconfig_warnings=0", "-c", SANDBOX_BOOTSTRAP]
            )
        )
        process_info = _PROCESS_INFORMATION()
        if not _CreateProcessW(
            str(python), command_line, None, None, True,
            # DETACHED_PROCESS: a console would need a conhost child process,
            # which the child process policy blocks (STATUS_DLL_INIT_FAILED).
            CREATE_SUSPENDED | DETACHED_PROCESS | EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT,
            environment, str(runtime_dir), ctypes.byref(startup), ctypes.byref(process_info),
        ):
            raise _win_error(python)
        return process_info
    finally:
        _DeleteProcThreadAttributeList(attributes)


def _start_sandbox(runtime_dir):
    """Start the sandbox interpreter in a fresh job and return (process, job,
    writer, reader); the caller owns and closes all four."""
    python = Path(runtime_dir) / "python.exe"
    if not python.is_file():
        raise FileNotFoundError(
            f"sandbox runtime not found: {python}; create it with {PREPARE_SANDBOX_ARGUMENT}"
        )
    child_in, parent_out = os.pipe()
    parent_in, child_out = os.pipe()
    job = process_info = None
    try:
        child_error = os.open(os.devnull, os.O_WRONLY)
    except BaseException:
        for fd in (child_in, parent_out, parent_in, child_out):
            os.close(fd)
        raise
    try:
        child_handles = (wintypes.HANDLE * 3)(
            msvcrt.get_osfhandle(child_in), msvcrt.get_osfhandle(child_out), msvcrt.get_osfhandle(child_error)
        )
        for handle in child_handles:
            os.set_handle_inheritable(handle, True)
        job = _sandbox_job()
        process_info = _create_sandbox_process(python, runtime_dir, child_handles)
        if (not _AssignProcessToJobObject(job, process_info.hProcess)
                or _ResumeThread(process_info.hThread) == INFINITE):
            raise _win_error()
    except BaseException:
        if process_info is not None:
            _TerminateProcess(process_info.hProcess, 1)
            _CloseHandle(process_info.hProcess)
        if job is not None:
            _CloseHandle(job)
        for fd in (parent_out, parent_in):
            os.close(fd)
        raise
    finally:
        if process_info is not None:
            _CloseHandle(process_info.hThread)
        os.close(child_in)
        os.close(child_out)
        os.close(child_error)
    return process_info.hProcess, job, os.fdopen(parent_out, "wb"), os.fdopen(parent_in, "rb")


def _sandbox_failure_message(process, output):
    """Describe a sandbox that stopped following the protocol: `output` is
    either an invalid message line or whatever it wrote before it exited."""
    text = output.decode("utf-8", errors="replace").strip()[:MAX_OUTPUT]
    if output.endswith(b"\n"):
        return f"sandbox protocol violation: {text}"
    code = wintypes.DWORD()
    if _WaitForSingleObject(process, SANDBOX_EXIT_WAIT_MS) == 0 and _GetExitCodeProcess(process, ctypes.byref(code)):
        message = f"sandbox exited unexpectedly (exit code 0x{code.value:08X})"
    else:
        message = "sandbox stopped responding"
    return f"{message}: {text}" if text else message


def _serve_call(api, name, args, calls, deadline):
    """Run one relayed function call and return the reply frame."""
    if calls > CODE_MAX_TOOL_CALLS:
        return {"error": f"function call budget of {CODE_MAX_TOOL_CALLS} calls is exhausted"}
    function = api.get(name)
    if function is None:
        return {"error": f"function not available: {name}"}
    try:
        bound = inspect.signature(function).bind(**args)
    except TypeError as e:
        return {"error": f"bad arguments: {e}"}
    if function is run_command:
        timeout = _clamp_int(
            bound.arguments.get("timeout", DEFAULT_COMMAND_TIMEOUT), DEFAULT_COMMAND_TIMEOUT, 1, MAX_COMMAND_TIMEOUT
        )
        bound.arguments["timeout"] = max(1, min(timeout, int(deadline - time.monotonic())))
    try:
        return {"ok": function(*bound.args, **bound.kwargs)}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


def _run_sandboxed(code, api, runtime_dir, timeout):
    """Run `code` in a new sandbox, serving calls to the functions in `api`,
    and return (final frame, number of function calls)."""
    process, job, writer, reader = _start_sandbox(runtime_dir)
    deadline = time.monotonic() + timeout
    expired = threading.Event()

    def expire():
        expired.set()
        _TerminateJobObject(job, 1)

    def send(frame):
        writer.write(json.dumps(frame, allow_nan=False).encode("utf-8") + b"\n")
        writer.flush()

    timer = threading.Timer(timeout, expire)
    timer.daemon = True
    timer.start()
    calls = 0
    line = b""
    try:
        try:
            send(SANDBOX_RUNTIME_SOURCE)
            send({
                "code": code, "max_output": MAX_OUTPUT,
                "functions": {name: list(inspect.signature(fn).parameters) for name, fn in api.items()},
            })
            while True:
                line = reader.readline(SANDBOX_MAX_FRAME_BYTES)
                if not line.endswith(b"\n"):
                    break
                try:
                    frame = json.loads(line, parse_constant=_reject_json_constant)
                except ValueError:
                    break
                if not isinstance(frame, dict):
                    break
                if frame.get("done") is True:
                    return frame, calls
                name, args = frame.get("call"), frame.get("args")
                if not isinstance(name, str) or not isinstance(args, dict):
                    break
                calls += 1
                send(_serve_call(api, name, args, calls, deadline))
        except OSError:
            line = b""
        if expired.is_set():
            raise _SandboxFailure(f"execution exceeded {timeout}s and was terminated")
        if len(line) >= SANDBOX_MAX_FRAME_BYTES:
            raise _SandboxFailure(f"sandbox message exceeds {SANDBOX_MAX_FRAME_BYTES} bytes")
        raise _SandboxFailure(_sandbox_failure_message(process, line))
    finally:
        timer.cancel()
        _TerminateJobObject(job, 1)
        for stream in (writer, reader):
            with contextlib.suppress(OSError):
                stream.close()
        _CloseHandle(job)
        _CloseHandle(process)


def execute_code(code):
    """Run `code` under the current policy; return (payload, is_error)."""
    if not EXECUTION_SEM.acquire(timeout=0):
        return {"error": f"too many concurrent executions (max {MAX_CONCURRENT_EXECUTIONS}); retry shortly"}, True
    try:
        frame, calls = _run_sandboxed(code, _enabled_api(), SANDBOX_RUNTIME_DIR, CODE_TIMEOUT)
    except _SandboxFailure as e:
        return {"error": str(e)}, True
    except OSError as e:
        return {"error": f"sandbox unavailable: {e}"}, True
    finally:
        EXECUTION_SEM.release()
    error = frame.get("error")
    payload = {"error": str(error)} if error is not None else {"result": frame.get("result")}
    payload["stdout"] = str(frame.get("stdout", ""))
    payload["stdout_truncated"] = frame.get("stdout_truncated") is True
    payload["api_calls"] = calls
    return payload, error is not None


def _purpose():
    return "inspect" if READ_ONLY else "inspect and administer"


def _execute_code_tool():
    """The single tool, described for the functions enabled by policy."""
    functions = "\n".join(
        f"- {name}{inspect.signature(fn)}: {' '.join(inspect.getdoc(fn).split())}"
        for name, fn in _enabled_api().items()
    )
    return {
        "name": EXECUTE_CODE_TOOL,
        "description": (
            f"Run Python 3 code in an isolated sandbox to {_purpose()} this Windows computer. The code "
            "has no file, registry, network or process access of its own; it reaches the system only "
            "through these predefined functions, which run with the server's rights:\n"
            f"{functions}\n"
            "Assign the final JSON-serializable answer to the variable `result`; print() output is "
            "returned as well. A failed function call raises ToolError. Gather, filter and summarize in "
            "one execution instead of many small ones. Only the Python standard library is available. "
            f"Limits per execution: {CODE_TIMEOUT} seconds, {CODE_MAX_MEMORY_MB} MB of memory, "
            f"{CODE_MAX_TOOL_CALLS} function calls and {MAX_OUTPUT} characters each for result and output."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"code": {"type": "string", "description": "Python source code to run"}},
            "required": ["code"],
            "additionalProperties": False,
        },
    }


def _isolation_manifest_languages(path):
    module = _LoadLibraryExW(str(path), None, LOAD_LIBRARY_AS_DATAFILE | LOAD_LIBRARY_AS_IMAGE_RESOURCE)
    if not module:
        raise _win_error(path)
    languages = []
    callback = _ENUMRESLANGPROCW(lambda module, kind, name, language, context: languages.append(language) or True)
    try:
        if not _EnumResourceLanguagesW(module, RT_MANIFEST, ISOLATION_AWARE_MANIFEST_ID, callback, 0):
            error = ctypes.get_last_error()
            if error not in (ERROR_RESOURCE_DATA_NOT_FOUND, ERROR_RESOURCE_TYPE_NOT_FOUND, ERROR_RESOURCE_NAME_NOT_FOUND):
                raise _win_error(path, error)
    finally:
        _FreeLibrary(module)
    return languages


def _remove_isolation_manifest(path):
    """Delete the ISOLATIONAWARE manifest from a DLL. Inside an AppContainer the
    loader cannot activate its Common Controls dependency and the process fails
    with STATUS_SXS_CANT_GEN_ACTCTX. This invalidates the file's signature."""
    languages = _isolation_manifest_languages(path)
    if not languages:
        return
    update = _BeginUpdateResourceW(str(path), False)
    if not update:
        raise _win_error(path)
    for language in languages:
        if not _UpdateResourceW(update, RT_MANIFEST, ISOLATION_AWARE_MANIFEST_ID, language, None, 0):
            error = _win_error(path)
            _EndUpdateResourceW(update, True)
            raise error
    if not _EndUpdateResourceW(update, False):
        raise _win_error(path)


def prepare_sandbox_runtime(source, target):
    """Copy the Python runtime in `source` to the new directory `target`, make
    it loadable in the AppContainer, grant the sandbox read and execute access
    and verify it with a sandboxed self-test."""
    source, target = Path(source).resolve(), Path(target).resolve()
    if not (source / "python.exe").is_file():
        raise FileNotFoundError(f"no python.exe in {source}")
    shutil.copytree(source, target)
    try:
        for path in sorted(target.rglob("*")):
            if path.suffix.lower() in (".dll", ".pyd"):
                _remove_isolation_manifest(path)
        sid = _sid_string(_appcontainer_sid())
        subprocess.run(
            [str(ICACLS), str(target), "/grant", f"*{sid}:(OI)(CI)RX", "/Q"],
            check=True, capture_output=True,
        )
        frame, _ = _run_sandboxed("result = 6 * 7", {}, target, SANDBOX_SELF_TEST_TIMEOUT)
        if frame.get("result") != 42:
            raise RuntimeError(f"sandbox self-test failed: {frame.get('error') or frame.get('result')!r}")
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        raise


def _rpc_result(rid, result):
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def _rpc_error(rid, code, message):
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


def _reject_json_constant(value):
    raise ValueError(f"invalid JSON constant: {value}")


def _sse_frame(payload):
    return f"event: message\ndata: {payload}\n\n"


def _bounded_overflow_response(reqs, is_batch, wants_sse):
    message = f"JSON-RPC response exceeds {MAX_RESPONSE_BYTES} bytes"
    if is_batch:
        response = [
            _rpc_error(req.get("id"), -32000, message)
            for req in reqs
            if isinstance(req, dict) and "id" in req
        ]
    else:
        request = reqs[0] if isinstance(reqs[0], dict) else {}
        response = _rpc_error(request.get("id"), -32000, message)

    payload = json.dumps(response)
    if wants_sse:
        payload = _sse_frame(payload)
    if len(payload.encode("utf-8")) > MAX_RESPONSE_BYTES:
        bounded = _rpc_error(None, -32000, message)
        response = [bounded] if is_batch else bounded
    return response


def handle_rpc(req):
    if not isinstance(req, dict) or req.get("jsonrpc") != "2.0" or not isinstance(req.get("method"), str):
        return _rpc_error(None, -32600, "invalid request")
    rid = req.get("id")
    if "id" in req and (isinstance(rid, bool) or not isinstance(rid, (str, int, float, type(None)))):
        return _rpc_error(None, -32600, "invalid request")
    if isinstance(rid, float) and not math.isfinite(rid):
        return _rpc_error(None, -32600, "invalid request")
    if "id" not in req:
        return None
    if "params" in req and not isinstance(req["params"], dict):
        return _rpc_error(rid, -32602, "invalid params: expected an object")
    method, params = req["method"], req.get("params", {})
    if method == "initialize":
        return _rpc_result(rid, {
            "protocolVersion": PROTOCOL_VERSION,
            "serverInfo": {"name": "code-mode-server", "version": VERSION},
            "capabilities": {"tools": {}},
        })
    if method == "notifications/initialized":
        return None
    if method == "ping":
        return _rpc_result(rid, {})
    if method == "tools/list":
        return _rpc_result(rid, {"tools": [_execute_code_tool()]})
    if method == "tools/call":
        name = params.get("name")
        if name != EXECUTE_CODE_TOOL:
            return _rpc_error(rid, -32602, f"unknown tool: {name}")
        args = params.get("arguments")
        code = args.get("code") if isinstance(args, dict) and set(args) == {"code"} else None
        if not isinstance(code, str) or not code.strip():
            return _rpc_error(rid, -32602, 'invalid params: arguments must be {"code": "<non-empty string>"}')
        if len(code.encode("utf-8", errors="surrogatepass")) > MAX_CODE_BYTES:
            return _rpc_error(rid, -32602, f"invalid params: code exceeds {MAX_CODE_BYTES} bytes")
        payload, is_error = execute_code(code)
        return _rpc_result(rid, {"content": [{"type": "text", "text": json.dumps(payload)}], "isError": is_error})
    return _rpc_error(rid, -32601, f"method not found: {method}")


def _shutdown_socket(sock):
    # socket.socket.shutdown also works on an SSLSocket without discarding its
    # TLS state from another thread.
    try:
        socket.socket.shutdown(sock, socket.SHUT_RDWR)
    except OSError:
        pass


class Handler(BaseHTTPRequestHandler):
    # Per-operation socket timeout prevents silent/idle connections from
    # pinning a thread forever. The GET SSE stream stays alive via heartbeats.
    timeout = HTTP_SOCKET_TIMEOUT

    def handle_one_request(self):
        self._cancel_request_timer()
        self._request_timer = threading.Timer(
            HTTP_SOCKET_TIMEOUT,
            self._close_timed_out_request,
        )
        self._request_timer.daemon = True
        self._request_timer.start()
        try:
            super().handle_one_request()
        except (ConnectionAbortedError, ConnectionResetError, ssl.SSLError) as e:
            self.close_connection = True
            self.log_error("Connection closed while handling request: %s", e)

    def parse_request(self):
        parsed = super().parse_request()
        if parsed and getattr(self, "command", None) == "GET":
            self._cancel_request_timer()
        return parsed

    def _close_timed_out_request(self):
        _shutdown_socket(self.connection)

    def _cancel_request_timer(self):
        timer = getattr(self, "_request_timer", None)
        if timer is not None:
            timer.cancel()

    def finish(self):
        self._cancel_request_timer()
        super().finish()

    def send_error(self, code, message=None, explain=None):
        # Return JSON errors instead of HTML pages.
        reason = message or self.responses.get(code, ("error",))[0]
        body = json.dumps({"error": reason}).encode("utf-8")
        try:
            self.send_response(code, reason)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            if getattr(self, "command", None) != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _sse_headers(self):
        """Common 200 SSE response headers; the caller adds
        Content-Length when needed, then calls end_headers()."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")

    def _respond(self, obj, wants_sse):
        if obj is None:
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        payload = json.dumps(obj)
        if wants_sse:
            body = _sse_frame(payload).encode("utf-8")
            self._sse_headers()
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            data = payload.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    def _present_api_key(self):
        """Return the caller's key from `Authorization: Bearer <key>` or `X-API-Key`."""
        auth = self.headers.get("Authorization", "")
        bearer_key = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
        return [bearer_key, self.headers.get("X-API-Key", "").strip()]

    def _check_auth(self):
        if not API_KEY:
            return False
        matches = [
            hmac.compare_digest(key.encode("utf-8"), API_KEY.encode("utf-8"))
            for key in self._present_api_key()
            if key
        ]
        return any(matches)

    def _reject_unauthorized(self):
        self.send_response(401)
        self.send_header("Content-Type", "application/json")
        self.send_header("WWW-Authenticate", 'Bearer realm="code-mode-server"')
        body = json.dumps(
            {"error": "unauthorized",
             "message": "a valid API key is required; send it as "
                        "'Authorization: Bearer <key>' or 'X-API-Key: <key>'"}
        ).encode("utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _gate(self):
        """Shared endpoint and API-key gate for POST/GET/DELETE."""
        if self.path.split("?")[0] != ENDPOINT:
            self.send_error(404)
            return False
        if not self._check_auth():
            self._reject_unauthorized()
            return False
        return True

    def do_POST(self):
        if not self._gate():
            return
        content_length = self.headers.get("Content-Length")
        if content_length is None:
            self.send_error(411, "Content-Length required")
            return
        try:
            length = int(content_length)
        except ValueError:
            length = -1
        if length < 0:
            self.send_error(400, "Invalid Content-Length")
            return
        if length > MAX_REQUEST_BYTES:
            self.send_error(413, "Request body too large")
            return
        try:
            deadline = time.monotonic() + HTTP_SOCKET_TIMEOUT
            body = bytearray()
            remaining = length
            while remaining:
                remaining_time = deadline - time.monotonic()
                if remaining_time <= 0:
                    self.send_error(408, "Request body timeout")
                    return
                self.connection.settimeout(min(HTTP_SOCKET_TIMEOUT, remaining_time))
                chunk = self.rfile.read(min(DRAIN_CHUNK_SIZE, remaining))
                if not chunk:
                    break
                body.extend(chunk)
                remaining -= len(chunk)
            body = bytes(body)
            if len(body) != length:
                self.send_error(400, "Incomplete request body")
                return
            self._cancel_request_timer()
            reqs = json.loads(body or b"{}", parse_constant=_reject_json_constant)
            is_batch = isinstance(reqs, list)
            if is_batch and not reqs:
                self._respond(_rpc_error(None, -32600, "invalid request: empty batch"), False)
                return
            reqs = reqs if is_batch else [reqs]
            if is_batch and len(reqs) > MAX_BATCH_REQUESTS:
                self._respond(
                    _rpc_error(
                        None,
                        -32600,
                        f"batch request exceeds maximum of {MAX_BATCH_REQUESTS} items",
                    ),
                    False,
                )
                return
            # Prefer plain JSON. Only answer SSE if the client refuses JSON —
            # an SSE answer makes the client open a GET stream as well.
            accept = self.headers.get("Accept", "").lower()
            wants_sse = "text/event-stream" in accept and "application/json" not in accept
            results = [r for r in (handle_rpc(q) for q in reqs) if r is not None]
            if not results:
                self._respond(None, wants_sse)
            else:
                response = results[0] if not is_batch else results
                response_payload = json.dumps(response)
                if wants_sse:
                    response_payload = _sse_frame(response_payload)
                response_bytes = response_payload.encode("utf-8")
                if len(response_bytes) > MAX_RESPONSE_BYTES:
                    overflow_response = _bounded_overflow_response(reqs, is_batch, wants_sse)
                    self._respond(overflow_response, wants_sse)
                    return
                self._respond(response, wants_sse)
        except (json.JSONDecodeError, UnicodeDecodeError, socket.timeout, TimeoutError, ValueError, RecursionError) as e:
            if isinstance(e, (socket.timeout, TimeoutError)):
                self.send_error(408, "Request body timeout")
                return
            self._respond(_rpc_error(None, -32700, f"parse error: {e}"), False)

    def do_DELETE(self):
        # MCP streamable-HTTP: client sends DELETE to terminate the session -> 200.
        if not self._gate():
            return
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        if not self._gate():
            return
        # MCP streamable-HTTP: GET opens the server->client SSE stream.
        # This server is stateless (nothing to push), so just hold the
        # stream open with heartbeats until the client disconnects.
        try:
            self._sse_headers()
            self.end_headers()
            self.wfile.write(b": connected\n\n")
            while True:
                time.sleep(SSE_HEARTBEAT_SECONDS)
                self.wfile.write(b": ping\n\n")
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def log_message(self, fmt, *args):
        sys.stderr.write(f"{datetime.now():%H:%M:%S} {self.address_string()} {fmt % args}\n")


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    def __init__(self, server_address, request_handler_class, max_connections=MAX_HTTP_CONNECTIONS,
                 ssl_context=None):
        self._request_slots = threading.BoundedSemaphore(max_connections)
        self.ssl_context = ssl_context
        try:
            if ipaddress.ip_address(server_address[0]).version == 6:
                self.address_family = socket.AF_INET6
        except ValueError:
            pass
        super().__init__(server_address, request_handler_class)

    def process_request(self, request, client_address):
        if not _source_is_allowed(client_address[0], ALLOWED_SOURCES):
            sys.stderr.write(
                f"{datetime.now():%H:%M:%S} {client_address[0]} "
                "connection rejected by CODE_MODE_ALLOWED_SOURCES\n"
            )
            self.shutdown_request(request)
            return
        if not self._request_slots.acquire(blocking=False):
            # A plaintext 503 is meaningless to a TLS client; just close.
            if self.ssl_context is None:
                try:
                    request.sendall(
                        b"HTTP/1.1 503 Service Unavailable\r\n"
                        b"Connection: close\r\n"
                        b"Content-Length: 0\r\n\r\n"
                    )
                except OSError:
                    pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._request_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            if self.ssl_context is not None:
                request = self._tls_handshake(request, client_address)
                if request is None:
                    return
            super().process_request_thread(request, client_address)
        finally:
            self._request_slots.release()

    def _tls_handshake(self, request, client_address):
        """Complete the handshake in the worker thread, bounded by HTTP_SOCKET_TIMEOUT."""
        try:
            tls = self.ssl_context.wrap_socket(
                request, server_side=True, do_handshake_on_connect=False
            )
        except (OSError, ValueError) as e:
            sys.stderr.write(f"{datetime.now():%H:%M:%S} {client_address[0]} TLS setup failed: {e}\n")
            self.shutdown_request(request)
            return None
        timer = threading.Timer(HTTP_SOCKET_TIMEOUT, _shutdown_socket, (tls,))
        timer.daemon = True
        timer.start()
        try:
            tls.settimeout(HTTP_SOCKET_TIMEOUT)
            tls.do_handshake()
            return tls
        except (OSError, ValueError) as e:
            sys.stderr.write(f"{datetime.now():%H:%M:%S} {client_address[0]} TLS handshake failed: {e}\n")
            self.shutdown_request(tls)
            return None
        finally:
            timer.cancel()


def _create_server():
    """Validate the startup configuration and return a bound server."""
    if not API_KEY:
        sys.exit(
            "REFUSING TO START: no CODE_MODE_API_KEY set.\n"
            f"  - set CODE_MODE_API_KEY to a non-empty secret in {PARAMETERS_FILE} before starting the service."
        )
    tls_context = _build_tls_context(TLS_CERT, TLS_KEY, TLS_CLIENT_CA)

    def _warn_non_loopback(detail):
        if tls_context is None:
            print(
                f"WARNING: {detail} and TLS is off (CODE_MODE_TLS_CERT/CODE_MODE_TLS_KEY unset) — the API key "
                "and all command output travel in cleartext.",
                file=sys.stderr, flush=True,
            )
        else:
            print(f"NOTICE: {detail}; traffic is protected by TLS.", file=sys.stderr, flush=True)

    # CODE_MODE_REQUIRE_LOOPBACK is enforced independently of TLS.
    if not _is_loopback(HOST):
        _warn_non_loopback(f"CODE_MODE_HOST={HOST} is NOT loopback")
        if REQUIRE_LOOPBACK:
            sys.exit("REFUSING TO START: CODE_MODE_HOST is non-loopback and CODE_MODE_REQUIRE_LOOPBACK=true.")
    try:
        srv = BoundedThreadingHTTPServer((HOST, PORT), Handler, ssl_context=tls_context)
    except OSError as e:
        sys.exit(f"cannot bind {HOST}:{PORT}: {e}")
    if _is_loopback(HOST) and not _is_loopback(srv.server_address[0]):
        _warn_non_loopback(f"CODE_MODE_HOST={HOST} bound to non-loopback address {srv.server_address[0]}")
        if REQUIRE_LOOPBACK:
            srv.server_close()
            sys.exit("REFUSING TO START: bound address is non-loopback and CODE_MODE_REQUIRE_LOOPBACK=true.")
    display_host = f"[{HOST}]" if srv.address_family == socket.AF_INET6 else HOST
    scheme = "https" if tls_context is not None else "http"
    transport = (
        "TLS + client certificate REQUIRED" if TLS_CLIENT_CA
        else "TLS" if tls_context is not None
        else "cleartext"
    )
    print(
        f"Code Mode Server v{VERSION} (stdlib-only) listening on "
        f"{scheme}://{display_host}:{PORT}{ENDPOINT} ({transport}) — API-key auth REQUIRED",
        flush=True,
    )
    return srv


def _run_service():
    """Run under the Windows Service Control Manager until stopped."""
    status = _SERVICE_STATUS(dwServiceType=SERVICE_WIN32_OWN_PROCESS)
    state = {"handle": None, "server": None}

    def report(current_state, accepted=0, wait_hint=0, failed=False):
        status.dwCurrentState = current_state
        status.dwControlsAccepted = accepted
        status.dwWaitHint = wait_hint
        status.dwWin32ExitCode = ERROR_SERVICE_SPECIFIC_ERROR if failed else 0
        status.dwServiceSpecificExitCode = 1 if failed else 0
        status.dwCheckPoint = 0 if current_state in (SERVICE_RUNNING, SERVICE_STOPPED) else status.dwCheckPoint + 1
        _SetServiceStatus(state["handle"], ctypes.byref(status))

    def handler(control, event_type, event_data, context):
        if control in (SERVICE_CONTROL_STOP, SERVICE_CONTROL_SHUTDOWN):
            report(SERVICE_STOP_PENDING, wait_hint=SERVICE_STOP_WAIT_MS)
            threading.Thread(target=state["server"].shutdown, daemon=True).start()
            return 0
        if control == SERVICE_CONTROL_INTERROGATE:
            return 0
        return ERROR_CALL_NOT_IMPLEMENTED

    def service_main(argc, argv):
        global ALLOWED_SOURCES
        state["handle"] = _RegisterServiceCtrlHandlerExW(SERVICE_NAME, handler_callback, None)
        if not state["handle"]:
            print(f"cannot register the service control handler: {_win_error()}", file=sys.stderr)
            return
        report(SERVICE_START_PENDING, wait_hint=SERVICE_START_WAIT_MS)
        failed = False
        try:
            ALLOWED_SOURCES = _ip_addresses_env(
                "CODE_MODE_ALLOWED_SOURCES", timeout=SERVICE_DNS_TIMEOUT_SECONDS
            )
            state["server"] = _create_server()
            report(SERVICE_RUNNING, accepted=SERVICE_ACCEPT_STOP | SERVICE_ACCEPT_SHUTDOWN)
            state["server"].serve_forever()
            print("service stopped", file=sys.stderr)
        except SystemExit as e:
            print(e.code, file=sys.stderr)
            failed = True
        except BaseException:
            import traceback
            traceback.print_exc()
            failed = True
        finally:
            if state["server"] is not None:
                state["server"].server_close()
            report(SERVICE_STOPPED, failed=failed)

    handler_callback = _SERVICE_HANDLER_FUNCTION(handler)
    main_callback = _SERVICE_MAIN_FUNCTION(service_main)
    table = (_SERVICE_TABLE_ENTRYW * 2)(_SERVICE_TABLE_ENTRYW(SERVICE_NAME, main_callback))
    if not _StartServiceCtrlDispatcherW(table):
        error = ctypes.get_last_error()
        if error == ERROR_FAILED_SERVICE_CONTROLLER_CONNECT:
            sys.exit(f"REFUSING TO START: {SERVICE_ARGUMENT} is only valid when started by the "
                     "Windows Service Control Manager; use install-service.ps1.")
        sys.exit(f"cannot start the service dispatcher: {_win_error(code=error)}")


if __name__ == "__main__":
    if sys.argv[1:2] == [PREPARE_SANDBOX_ARGUMENT]:
        if len(sys.argv) != 4:
            sys.exit(f"usage: {Path(__file__).name} {PREPARE_SANDBOX_ARGUMENT} SOURCE_RUNTIME_DIR TARGET_DIR")
        try:
            prepare_sandbox_runtime(sys.argv[2], sys.argv[3])
        except (OSError, RuntimeError, subprocess.CalledProcessError, _SandboxFailure) as e:
            sys.exit(f"cannot prepare the sandbox runtime: {e}")
        print(f"Prepared and verified the sandbox runtime at {sys.argv[3]}.")
    elif RUN_AS_SERVICE:
        _run_service()
    else:
        _create_server().serve_forever()
