"""Pure-ctypes Windows Job Object process runner for R15 M2.

No third-party dependencies. Spawns a suspended console process with
CREATE_NO_WINDOW, assigns it to a kill-on-close Job Object, resumes it, and
terminates the entire process tree on timeout or cancellation.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from daemon.proc_utils import hidden_subprocess_kwargs

# Public constants (tests verify flags explicitly)
CREATE_NO_WINDOW = 0x08000000
CREATE_SUSPENDED = 0x00000004
DETACHED_PROCESS = 0x00000008
CREATE_NEW_CONSOLE = 0x00000010
CREATE_UNICODE_ENVIRONMENT = 0x00000400
STARTF_USESHOWWINDOW = 0x00000001
STARTF_USESTDHANDLES = 0x00000100
SW_HIDE = 0
HANDLE_FLAG_INHERIT = 0x00000001
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JobObjectExtendedLimitInformation = 9
WAIT_OBJECT_0 = 0x00000000
WAIT_TIMEOUT = 0x00000102
INFINITE = 0xFFFFFFFF


def _creation_flags() -> int:
    return CREATE_NO_WINDOW | CREATE_SUSPENDED


@dataclass
class WinJobHandle:
    exit_code: int | None = None
    timed_out: bool = False
    cancelled: bool = False
    stdout: str = ""
    stderr: str = ""
    stdout_bytes: int = 0
    stderr_bytes: int = 0
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    duration_ms: int = 0
    error: str | None = None
    error_code: str | None = None
    pid: int | None = None


WinJobResult = WinJobHandle


if os.name == "nt":
    from ctypes import wintypes

    LARGE_INTEGER = ctypes.c_longlong
    SIZE_T = ctypes.c_size_t
    ULONG_PTR = ctypes.c_size_t
    DWORD = wintypes.DWORD
    BOOL = wintypes.BOOL
    HANDLE = wintypes.HANDLE
    HANDLE_PTR = ctypes.POINTER(HANDLE)

    class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", LARGE_INTEGER),
            ("PerJobUserTimeLimit", LARGE_INTEGER),
            ("LimitFlags", DWORD),
            ("MinimumWorkingSetSize", SIZE_T),
            ("MaximumWorkingSetSize", SIZE_T),
            ("ActiveProcessLimit", DWORD),
            ("Affinity", ULONG_PTR),
            ("PriorityClass", DWORD),
            ("SchedulingClass", DWORD),
        ]

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", IO_COUNTERS),
            ("ProcessMemoryLimit", SIZE_T),
            ("JobMemoryLimit", SIZE_T),
            ("PeakProcessMemoryUsed", SIZE_T),
            ("PeakJobMemoryUsed", SIZE_T),
        ]

    class STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", DWORD),
            ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR),
            ("dwX", DWORD),
            ("dwY", DWORD),
            ("dwXSize", DWORD),
            ("dwYSize", DWORD),
            ("dwXCountChars", DWORD),
            ("dwYCountChars", DWORD),
            ("dwFillAttribute", DWORD),
            ("dwFlags", DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.POINTER(wintypes.BYTE)),
            ("hStdInput", HANDLE),
            ("hStdOutput", HANDLE),
            ("hStdError", HANDLE),
        ]

    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", HANDLE),
            ("hThread", HANDLE),
            ("dwProcessId", DWORD),
            ("dwThreadId", DWORD),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = HANDLE
    _kernel32.SetInformationJobObject.argtypes = [HANDLE, ctypes.c_int, ctypes.c_void_p, DWORD]
    _kernel32.SetInformationJobObject.restype = BOOL
    _kernel32.AssignProcessToJobObject.argtypes = [HANDLE, HANDLE]
    _kernel32.AssignProcessToJobObject.restype = BOOL
    _kernel32.TerminateJobObject.argtypes = [HANDLE, wintypes.UINT]
    _kernel32.TerminateJobObject.restype = BOOL
    _kernel32.TerminateProcess.argtypes = [HANDLE, wintypes.UINT]
    _kernel32.TerminateProcess.restype = BOOL
    _kernel32.CreatePipe.argtypes = [HANDLE_PTR, HANDLE_PTR, ctypes.c_void_p, DWORD]
    _kernel32.CreatePipe.restype = BOOL
    _kernel32.SetHandleInformation.argtypes = [HANDLE, DWORD, DWORD]
    _kernel32.SetHandleInformation.restype = BOOL
    _kernel32.CreateProcessW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        BOOL,
        DWORD,
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.POINTER(STARTUPINFOW),
        ctypes.POINTER(PROCESS_INFORMATION),
    ]
    _kernel32.CreateProcessW.restype = BOOL
    _kernel32.ResumeThread.argtypes = [HANDLE]
    _kernel32.ResumeThread.restype = DWORD
    _kernel32.WaitForSingleObject.argtypes = [HANDLE, DWORD]
    _kernel32.WaitForSingleObject.restype = DWORD
    _kernel32.GetExitCodeProcess.argtypes = [HANDLE, ctypes.POINTER(DWORD)]
    _kernel32.GetExitCodeProcess.restype = BOOL
    _kernel32.CloseHandle.argtypes = [HANDLE]
    _kernel32.CloseHandle.restype = BOOL
    _kernel32.ReadFile.argtypes = [HANDLE, ctypes.c_void_p, DWORD, ctypes.POINTER(DWORD), ctypes.c_void_p]
    _kernel32.ReadFile.restype = BOOL
    _kernel32.WriteFile.argtypes = [HANDLE, ctypes.c_void_p, DWORD, ctypes.POINTER(DWORD), ctypes.c_void_p]
    _kernel32.WriteFile.restype = BOOL


def _truncate_bytes(data: bytes, max_bytes: int) -> tuple[bytes, bool, int]:
    total = len(data)
    if max_bytes <= 0 or total <= max_bytes:
        return data, False, total
    head_limit = min(16384, max_bytes)
    tail_limit = max(0, max_bytes - head_limit)
    head = data[:head_limit]
    tail = data[-tail_limit:] if tail_limit else b""
    omitted = max(0, total - len(head) - len(tail))
    marker = f"\n...[truncated {omitted} bytes]...\n".encode("utf-8")
    return head + marker + tail, True, total


def _read_pipe_bounded(handle: Any, max_output_bytes: int) -> tuple[bytes, bool, int]:
    """Read a pipe while bounding memory to head + tail + max_bytes."""
    max_bytes = max(1024, int(max_output_bytes))
    head_limit = min(16384, max_bytes)
    tail_limit = max(0, max_bytes - head_limit)
    full = bytearray()
    head = bytearray()
    tail = bytearray()
    truncated = False
    total = 0
    buf = ctypes.create_string_buffer(8192)
    read = DWORD(0)
    try:
        while True:
            ok = _kernel32.ReadFile(handle, buf, len(buf), ctypes.byref(read), None)
            if not ok or read.value == 0:
                break
            chunk = buf.raw[: read.value]
            total += len(chunk)
            if not truncated:
                full.extend(chunk)
                if len(full) > max_bytes:
                    truncated = True
                    head = bytearray(full[:head_limit])
                    tail = bytearray(full[-tail_limit:]) if tail_limit else bytearray()
                    full = bytearray()
            else:
                if len(head) < head_limit:
                    need = head_limit - len(head)
                    head.extend(chunk[:need])
                if tail_limit:
                    tail.extend(chunk)
                    if len(tail) > tail_limit:
                        del tail[:-tail_limit]
    except OSError:
        pass
    finally:
        try:
            _kernel32.CloseHandle(handle)
        except Exception:
            pass
    if not truncated:
        return bytes(full), False, total
    omitted = max(0, total - len(head) - len(tail))
    marker = f"\n...[truncated {omitted} bytes]...\n".encode("utf-8")
    return bytes(head) + marker + bytes(tail), True, total


def _write_all(handle: Any, data: bytes) -> None:
    try:
        offset = 0
        written = DWORD(0)
        while offset < len(data):
            chunk = data[offset : offset + 65536]
            buf = ctypes.create_string_buffer(chunk, len(chunk))
            ok = _kernel32.WriteFile(
                handle, buf, len(chunk), ctypes.byref(written), None
            )
            if not ok or written.value == 0:
                break
            offset += written.value
    except OSError:
        pass
    finally:
        try:
            _kernel32.CloseHandle(handle)
        except Exception:
            pass


def _build_env_block(env: Mapping[str, str] | None) -> str:
    source = dict(os.environ if env is None else env)
    items: list[str] = []
    for key, value in source.items():
        if not isinstance(key, str) or not key or "=" in key or "\x00" in key:
            continue
        text = "" if value is None else str(value)
        if "\x00" in text:
            continue
        items.append(f"{key}={text}")
    items.sort(key=lambda item: item.split("=", 1)[0].upper())
    return "\x00".join(items) + ("\x00\x00" if items else "\x00\x00")


def _close_handle(handle: Any) -> None:
    if handle:
        try:
            _kernel32.CloseHandle(handle)
        except Exception:
            pass


def _spawn_windows(
    argv: Sequence[str],
    cwd: str | None,
    env: Mapping[str, str] | None,
    stdin_bytes: bytes | None,
    timeout_s: float | None,
    cancel_event: threading.Event | None,
    max_output_bytes: int,
) -> WinJobHandle:
    start = time.monotonic()
    stdin_read = HANDLE()
    stdin_write = HANDLE()
    stdout_read = HANDLE()
    stdout_write = HANDLE()
    stderr_read = HANDLE()
    stderr_write = HANDLE()
    h_job = HANDLE()
    pi = PROCESS_INFORMATION()
    handles_to_close: list[HANDLE] = []

    def fail(code: str, message: str) -> WinJobHandle:
        for h in handles_to_close:
            _close_handle(h)
        return WinJobHandle(
            error=message,
            error_code=code,
            duration_ms=int((time.monotonic() - start) * 1000),
        )

    try:
        h_job = _kernel32.CreateJobObjectW(None, None)
        if not h_job:
            return fail("JOB_OBJECT_CREATE_FAILED", f"CreateJobObjectW failed: {ctypes.get_last_error()}")
        handles_to_close.append(h_job)
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not _kernel32.SetInformationJobObject(
            h_job,
            JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            return fail("JOB_OBJECT_CONFIG_FAILED", f"SetInformationJobObject failed: {ctypes.get_last_error()}")

        if not _kernel32.CreatePipe(ctypes.byref(stdin_read), ctypes.byref(stdin_write), None, 0):
            return fail("WIN_JOB_PIPE_FAILED", f"CreatePipe(stdin) failed: {ctypes.get_last_error()}")
        handles_to_close.extend([stdin_read, stdin_write])
        if not _kernel32.CreatePipe(ctypes.byref(stdout_read), ctypes.byref(stdout_write), None, 0):
            return fail("WIN_JOB_PIPE_FAILED", f"CreatePipe(stdout) failed: {ctypes.get_last_error()}")
        handles_to_close.extend([stdout_read, stdout_write])
        if not _kernel32.CreatePipe(ctypes.byref(stderr_read), ctypes.byref(stderr_write), None, 0):
            return fail("WIN_JOB_PIPE_FAILED", f"CreatePipe(stderr) failed: {ctypes.get_last_error()}")
        handles_to_close.extend([stderr_read, stderr_write])

        # Child ends inheritable, parent ends not inheritable.
        _kernel32.SetHandleInformation(stdin_read, HANDLE_FLAG_INHERIT, HANDLE_FLAG_INHERIT)
        _kernel32.SetHandleInformation(stdin_write, HANDLE_FLAG_INHERIT, 0)
        _kernel32.SetHandleInformation(stdout_read, HANDLE_FLAG_INHERIT, 0)
        _kernel32.SetHandleInformation(stdout_write, HANDLE_FLAG_INHERIT, HANDLE_FLAG_INHERIT)
        _kernel32.SetHandleInformation(stderr_read, HANDLE_FLAG_INHERIT, 0)
        _kernel32.SetHandleInformation(stderr_write, HANDLE_FLAG_INHERIT, HANDLE_FLAG_INHERIT)

        startup = STARTUPINFOW()
        startup.cb = ctypes.sizeof(STARTUPINFOW)
        startup.dwFlags = STARTF_USESHOWWINDOW | STARTF_USESTDHANDLES
        startup.wShowWindow = SW_HIDE
        startup.hStdInput = stdin_read
        startup.hStdOutput = stdout_write
        startup.hStdError = stderr_write

        cmdline = subprocess.list2cmdline([str(a) for a in argv])
        cmd_buf = ctypes.create_unicode_buffer(cmdline)
        env_block = _build_env_block(env)
        env_buf = ctypes.create_unicode_buffer(env_block, len(env_block))
        flags = _creation_flags() | CREATE_UNICODE_ENVIRONMENT
        ok = _kernel32.CreateProcessW(
            None,
            cmd_buf,
            None,
            None,
            True,
            flags,
            ctypes.cast(env_buf, ctypes.c_void_p),
            cwd,
            ctypes.byref(startup),
            ctypes.byref(pi),
        )
        if not ok:
            return fail("WIN_JOB_CREATE_PROCESS_FAILED", f"CreateProcessW failed: {ctypes.get_last_error()}")
        handles_to_close.append(pi.hProcess)
        handles_to_close.append(pi.hThread)
        pid = int(pi.dwProcessId)

        if not _kernel32.AssignProcessToJobObject(h_job, pi.hProcess):
            _kernel32.TerminateProcess(pi.hProcess, 1)
            return fail(
                "JOB_OBJECT_ASSIGN_FAILED",
                f"AssignProcessToJobObject failed: {ctypes.get_last_error()}",
            )

        # Close child-side handles now owned by the child.
        _close_handle(stdin_read)
        _close_handle(stdout_write)
        _close_handle(stderr_write)
        for h in (stdin_read, stdout_write, stderr_write):
            if h in handles_to_close:
                handles_to_close.remove(h)

        if _kernel32.ResumeThread(pi.hThread) == 0xFFFFFFFF:
            _kernel32.TerminateJobObject(h_job, 1)
            return fail("WIN_JOB_RESUME_FAILED", f"ResumeThread failed: {ctypes.get_last_error()}")

        stdout_result: list[tuple[bytes, bool, int]] = []
        stderr_result: list[tuple[bytes, bool, int]] = []

        def _out_reader() -> None:
            stdout_result.append(_read_pipe_bounded(stdout_read, max_output_bytes))

        def _err_reader() -> None:
            stderr_result.append(_read_pipe_bounded(stderr_read, max_output_bytes))

        def _in_writer() -> None:
            _write_all(stdin_write, stdin_bytes or b"")

        t_out = threading.Thread(target=_out_reader, name="win_job_stdout", daemon=True)
        t_err = threading.Thread(target=_err_reader, name="win_job_stderr", daemon=True)
        t_in = threading.Thread(target=_in_writer, name="win_job_stdin", daemon=True)
        t_out.start()
        t_err.start()
        t_in.start()

        timed_out = False
        cancelled = False
        deadline = None if timeout_s is None else start + max(0.0, float(timeout_s))
        while True:
            wait_ms = 100
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                wait_ms = max(1, min(100, int(remaining * 1000)))
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break
            rc = _kernel32.WaitForSingleObject(pi.hProcess, wait_ms)
            if rc == WAIT_OBJECT_0:
                break

        if timed_out or cancelled:
            _kernel32.TerminateJobObject(h_job, 1)
            _kernel32.WaitForSingleObject(pi.hProcess, 2000)

        # Closing the job with KILL_ON_JOB_CLOSE also terminates any surviving descendants,
        # allowing pipe reader threads to reach EOF.
        _close_handle(h_job)
        if h_job in handles_to_close:
            handles_to_close.remove(h_job)
        h_job = HANDLE()

        t_out.join(timeout=3.0)
        t_err.join(timeout=3.0)
        t_in.join(timeout=3.0)

        exit_code = DWORD(0)
        got_exit = bool(_kernel32.GetExitCodeProcess(pi.hProcess, ctypes.byref(exit_code)))
        exit_val = int(exit_code.value) if got_exit else None
        out_bytes, out_trunc, out_total = stdout_result[0] if stdout_result else (b"", False, 0)
        err_bytes, err_trunc, err_total = stderr_result[0] if stderr_result else (b"", False, 0)
        return WinJobHandle(
            exit_code=exit_val,
            timed_out=timed_out,
            cancelled=cancelled,
            stdout=out_bytes.decode("utf-8", errors="replace"),
            stderr=err_bytes.decode("utf-8", errors="replace"),
            stdout_bytes=out_total,
            stderr_bytes=err_total,
            stdout_truncated=out_trunc,
            stderr_truncated=err_trunc,
            duration_ms=int((time.monotonic() - start) * 1000),
            error=None,
            error_code=None,
            pid=pid,
        )
    finally:
        for h in handles_to_close:
            _close_handle(h)


def _spawn_fallback(
    argv: Sequence[str],
    cwd: str | None,
    env: Mapping[str, str] | None,
    stdin_bytes: bytes | None,
    timeout_s: float | None,
    cancel_event: threading.Event | None,
    max_output_bytes: int,
) -> WinJobHandle:
    """Portable fallback for non-Windows hosts (tests on Windows use Job Objects)."""
    start = time.monotonic()
    try:
        proc = subprocess.Popen(
            [str(a) for a in argv],
            cwd=cwd,
            env=dict(os.environ if env is None else env),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
            **hidden_subprocess_kwargs(),
        )
    except OSError as exc:
        return WinJobHandle(error=str(exc), error_code="WIN_JOB_CREATE_PROCESS_FAILED")
    timed_out = False
    cancelled = False
    try:
        out, err = proc.communicate(
            input=stdin_bytes,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            proc.kill()
        except OSError:
            pass
        out, err = proc.communicate()
    out_b, out_trunc, out_total = _truncate_bytes(out or b"", int(max_output_bytes))
    err_b, err_trunc, err_total = _truncate_bytes(err or b"", int(max_output_bytes))
    return WinJobHandle(
        exit_code=proc.returncode,
        timed_out=timed_out,
        cancelled=cancelled,
        stdout=out_b.decode("utf-8", errors="replace"),
        stderr=err_b.decode("utf-8", errors="replace"),
        stdout_bytes=out_total,
        stderr_bytes=err_total,
        stdout_truncated=out_trunc,
        stderr_truncated=err_trunc,
        duration_ms=int((time.monotonic() - start) * 1000),
        pid=proc.pid,
    )


def spawn_in_job(
    argv: Sequence[str],
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    stdin_bytes: bytes | None = None,
    timeout_s: float | None = None,
    cancel_event: threading.Event | None = None,
    max_output_bytes: int = 65536,
) -> WinJobHandle:
    if os.name == "nt" and _kernel32 is not None:
        return _spawn_windows(
            argv,
            str(cwd) if cwd is not None else None,
            env,
            stdin_bytes,
            timeout_s,
            cancel_event,
            int(max_output_bytes),
        )
    return _spawn_fallback(
        argv,
        str(cwd) if cwd is not None else None,
        env,
        stdin_bytes,
        timeout_s,
        cancel_event,
        int(max_output_bytes),
    )
