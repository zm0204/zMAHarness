"""Process-tree ownership for the trusted checker launcher."""

import ctypes
import os
from pathlib import Path
import subprocess
import sys
import time


CLEANUP_SECONDS = 5


if os.name == "nt":
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BasicLimits),
            ("IoCounters", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class Accounting(ctypes.Structure):
        _fields_ = [
            ("TotalUserTime", ctypes.c_int64),
            ("TotalKernelTime", ctypes.c_int64),
            ("ThisPeriodTotalUserTime", ctypes.c_int64),
            ("ThisPeriodTotalKernelTime", ctypes.c_int64),
            ("TotalPageFaultCount", wintypes.DWORD),
            ("TotalProcesses", wintypes.DWORD),
            ("ActiveProcesses", wintypes.DWORD),
            ("TotalTerminatedProcesses", wintypes.DWORD),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    def _api(name, result, *arguments):
        function = getattr(kernel32, name)
        function.restype = result
        function.argtypes = arguments
        return function

    _handle, _dword, _bool = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL
    _pointer = wintypes.LPVOID
    _create_job = _api("CreateJobObjectW", _handle, _pointer, wintypes.LPCWSTR)
    _set_job = _api("SetInformationJobObject", _bool, _handle, ctypes.c_int, _pointer, _dword)
    _query_job = _api("QueryInformationJobObject", _bool, _handle, ctypes.c_int, _pointer, _dword, _pointer)
    _assign_job = _api("AssignProcessToJobObject", _bool, _handle, _handle)
    _terminate_job = _api("TerminateJobObject", _bool, _handle, wintypes.UINT)
    _open_process = _api("OpenProcess", _handle, _dword, _bool, _dword)
    _close_handle = _api("CloseHandle", _bool, _handle)
    _windows_directory = _api("GetWindowsDirectoryW", wintypes.UINT, wintypes.LPWSTR, wintypes.UINT)

    def _checked(result):
        if not result:
            raise ctypes.WinError(ctypes.get_last_error())
        return result

    class WindowsJob:
        def __enter__(self):
            self.handle = _checked(_create_job(None, None))
            limits = ExtendedLimits()
            # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, with no breakaway flags.
            limits.BasicLimitInformation.LimitFlags = 0x2000
            try:
                _checked(_set_job(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)))
            except OSError:
                _close_handle(self.handle)
                raise
            return self

        def assign(self, pid):
            # PROCESS_TERMINATE | PROCESS_SET_QUOTA, required by AssignProcessToJobObject.
            process = _checked(_open_process(0x0101, False, pid))
            try:
                _checked(_assign_job(self.handle, process))
            finally:
                _close_handle(process)

        def stop(self):
            _checked(_terminate_job(self.handle, 1))
            until = time.monotonic() + CLEANUP_SECONDS
            accounting = Accounting()
            while True:
                _checked(_query_job(self.handle, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), None))
                if not accounting.ActiveProcesses:
                    return
                if time.monotonic() >= until:
                    raise TimeoutError("Windows job did not empty")
                time.sleep(0.01)

        def __exit__(self, *_exc):
            _checked(_close_handle(self.handle))

    def windows_directory():
        buffer = ctypes.create_unicode_buffer(1024)
        length = _checked(_windows_directory(buffer, len(buffer)))
        if length >= len(buffer):
            raise OSError("Windows directory too long")
        return Path(buffer.value)


def _linux_reap():
    """Kill adopted descendants, including those that created a separate session."""
    import signal

    children = Path(f"/proc/self/task/{os.getpid()}/children")
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if pid:
            continue
        # This is a single-threaded subreaper. Its direct children's PIDs cannot
        # be recycled until it reaps them, even if they exit before the signal.
        for entry in children.read_text(encoding="ascii").split():
            try:
                os.kill(int(entry), signal.SIGKILL)
            except ProcessLookupError:
                pass
        time.sleep(0.01)


def _linux_launch(argv, stdin=subprocess.DEVNULL, tree_empty_file=None):
    import select

    # PR_SET_CHILD_SUBREAPER. Orphan descendants are adopted here instead of by init.
    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
    if libc.prctl(36, 1, 0, 0, 0) != 0 or not Path(f"/proc/self/task/{os.getpid()}/children").is_file():
        raise OSError("Linux subreaper or procfs is unavailable")
    try:
        process = subprocess.Popen(argv, stdin=stdin, shell=False)
        # Closing the controller's end of stdin signals cancellation or controller exit.
        while process.poll() is None:
            if select.select([sys.stdin], [], [], 0.02)[0]:
                return 125
        return process.returncode
    finally:
        _linux_reap()
        if tree_empty_file is not None:
            tree_empty_file.touch(exist_ok=False)


def _launcher(argv):
    if sys.stdin.buffer.read(1) != b"1":
        return 125
    tree_empty_file = None
    if sys.platform == "linux" and argv[0] == "--tree-empty-file":
        tree_empty_file = Path(argv[1])
        argv = argv[2:]
    if argv[0] == "--prompt-file":
        # Keep the control pipe separate from the Worker's stdin, also on Linux.
        with Path(argv[1]).open("rb") as prompt:
            return _launch(argv[2:], prompt, tree_empty_file)
    return _launch(argv, subprocess.DEVNULL)


def _launch(argv, stdin, tree_empty_file=None):
    if os.name == "nt":
        return subprocess.run(argv, stdin=stdin, shell=False, check=False).returncode
    if sys.platform == "linux":
        return _linux_launch(argv, stdin, tree_empty_file)
    return 125


if __name__ == "__main__":
    raise SystemExit(_launcher(sys.argv[1:]))
