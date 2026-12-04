"""Per-command Windows process ownership, independent of the Agent's job.

The shell starts suspended and cannot create children before assignment. A
failed assignment fails the command before it runs; it never silently falls
back to an unowned process tree. Safe to import on non-Windows platforms.
"""

from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes


class _BasicLimits(ctypes.Structure):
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


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimits),
        ("IoInfo", ctypes.c_uint64 * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _Accounting(ctypes.Structure):
    _fields_ = [
        ("Times", ctypes.c_int64 * 4),
        ("TotalPageFaultCount", wintypes.DWORD),
        ("TotalProcesses", wintypes.DWORD),
        ("ActiveProcesses", wintypes.DWORD),
        ("TotalTerminatedProcesses", wintypes.DWORD),
    ]


class _ThreadEntry(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
        ("th32ThreadID", wintypes.DWORD), ("th32OwnerProcessID", wintypes.DWORD),
        ("tpBasePri", wintypes.LONG), ("tpDeltaPri", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
    ]


class WindowsCommandJob:
    """Own only one shell and its descendants, including orphaned children."""

    def __init__(self) -> None:
        self.handle = None
        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        signatures = {
            "CreateJobObjectW": ([ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE),
            "SetInformationJobObject": ([wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD], wintypes.BOOL),
            "QueryInformationJobObject": ([wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p], wintypes.BOOL),
            "OpenProcess": ([wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
            "AssignProcessToJobObject": ([wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
            "TerminateJobObject": ([wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
            "IsProcessInJob": ([wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)], wintypes.BOOL),
            "WaitForSingleObject": ([wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
            "CreateToolhelp32Snapshot": ([wintypes.DWORD, wintypes.DWORD], wintypes.HANDLE),
            "Thread32First": ([wintypes.HANDLE, ctypes.POINTER(_ThreadEntry)], wintypes.BOOL),
            "Thread32Next": ([wintypes.HANDLE, ctypes.POINTER(_ThreadEntry)], wintypes.BOOL),
            "OpenThread": ([wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
            "ResumeThread": ([wintypes.HANDLE], wintypes.DWORD),
            "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
        }
        for name, (args, result) in signatures.items():
            function = getattr(self.api, name)
            function.argtypes, function.restype = args, result
        self.handle = self.api.CreateJobObjectW(None, None)
        if not self.handle:
            self._raise("CreateJobObjectW")
        try:
            limits = _ExtendedLimits()
            limits.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE; no breakaway.
            if not self.api.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                self._raise("SetInformationJobObject")
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _raise(operation: str) -> None:
        error = ctypes.get_last_error()
        raise OSError(error, f"Bash {operation} failed: {ctypes.FormatError(error).strip()}")

    def assign(self, pid: int) -> None:
        process = self.api.OpenProcess(0x0100 | 0x0001, False, pid)  # SET_QUOTA | TERMINATE
        if not process:
            self._raise("OpenProcess")
        try:
            if not self.api.AssignProcessToJobObject(self.handle, process):
                self._raise("AssignProcessToJobObject")
        finally:
            self.api.CloseHandle(process)

    def resume(self, pid: int) -> None:
        # CPython closes CreateProcess's initial thread handle. Recover that
        # handle while the initial thread is still suspended, using public APIs.
        snapshot = self.api.CreateToolhelp32Snapshot(0x00000004, 0)  # SNAPTHREAD
        if snapshot == ctypes.c_void_p(-1).value:
            self._raise("CreateToolhelp32Snapshot")
        try:
            entry = _ThreadEntry()
            entry.dwSize = ctypes.sizeof(entry)
            found = self.api.Thread32First(snapshot, ctypes.byref(entry))
            while found:
                if entry.th32OwnerProcessID == pid:
                    thread = self.api.OpenThread(0x0002, False, entry.th32ThreadID)  # SUSPEND_RESUME
                    if not thread:
                        self._raise("OpenThread")
                    try:
                        if self.api.ResumeThread(thread) == 0xFFFFFFFF:
                            self._raise("ResumeThread")
                        return
                    finally:
                        self.api.CloseHandle(thread)
                found = self.api.Thread32Next(snapshot, ctypes.byref(entry))
            raise OSError(f"Bash suspended shell thread not found for PID {pid}")
        finally:
            self.api.CloseHandle(snapshot)

    def active_processes(self) -> int:
        if self.handle is None:
            return 0
        accounting = _Accounting()
        if not self.api.QueryInformationJobObject(self.handle, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), None):
            self._raise("QueryInformationJobObject")
        return accounting.ActiveProcesses

    async def terminate(self, timeout: float = 2.0) -> None:
        if self.handle is None:
            return
        deadline = asyncio.get_running_loop().time() + timeout
        handles = self._retain_members()
        try:
            if not self.api.TerminateJobObject(self.handle, 1):
                self._raise("TerminateJobObject")
            # Windows can report ActiveProcesses=0 before its process handles
            # signal exit. Confirm both, including children of a dead shell.
            while self.active_processes() or any(
                self.api.WaitForSingleObject(handle, 0) != 0 for handle in handles
            ):
                if asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError("Bash Job Object did not finish termination")
                await asyncio.sleep(0.02)
        finally:
            for handle in handles:
                self.api.CloseHandle(handle)

    def _retain_members(self) -> list[int]:
        # A retained handle identifies the original process even if its PID is
        # reused. Never wait for or operate on a process outside this job.
        capacity = max(16, self.active_processes() * 2)
        for _ in range(8):
            class ProcessList(ctypes.Structure):
                _fields_ = [("assigned", wintypes.DWORD), ("count", wintypes.DWORD),
                            ("pids", ctypes.c_size_t * capacity)]

            listing = ProcessList()
            if self.api.QueryInformationJobObject(self.handle, 3, ctypes.byref(listing), ctypes.sizeof(listing), None):
                break
            if ctypes.get_last_error() != 234:  # ERROR_MORE_DATA
                self._raise("QueryInformationJobObject process list")
            capacity = max(capacity * 2, listing.assigned)
        else:
            raise OSError("Bash process tree changed too quickly to enumerate")
        handles = []
        try:
            for pid in listing.pids[:listing.count]:
                handle = self.api.OpenProcess(0x100000 | 0x1000, False, pid)
                if not handle:
                    if ctypes.get_last_error() == 87:  # Process already gone.
                        continue
                    self._raise("OpenProcess for cleanup")
                handles.append(handle)
                member = wintypes.BOOL()
                if not self.api.IsProcessInJob(handle, self.handle, ctypes.byref(member)):
                    self._raise("IsProcessInJob")
                if not member.value:
                    self.api.CloseHandle(handles.pop())
            return handles
        except BaseException:
            for handle in handles:
                self.api.CloseHandle(handle)
            raise

    def close(self) -> None:
        if self.handle is not None:
            self.api.CloseHandle(self.handle)
            self.handle = None


async def create_owned_windows_subprocess(*args, **kwargs) -> asyncio.subprocess.Process:
    """Launch an owned command, or fail before any command code can run."""
    job = WindowsCommandJob()
    process = None
    try:
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | 0x00000004  # CREATE_SUSPENDED
        launch = asyncio.create_task(asyncio.create_subprocess_exec(*args, **kwargs))
        try:
            process = await asyncio.shield(launch)
        except asyncio.CancelledError:
            while not launch.done():
                try:
                    await asyncio.shield(launch)
                except asyncio.CancelledError:
                    pass
            process = launch.result()
            raise
        process._box_agent_windows_job = job
        job.assign(process.pid)
        job.resume(process.pid)
        return process
    except BaseException:
        # Assignment/resume failed: the shell must never run without ownership.
        # If assignment succeeded, close also kills any already-started children.
        job.close()
        if process is not None:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            try:
                await asyncio.wait_for(process.wait(), timeout=2.0)
            except (TimeoutError, OSError):
                pass
        raise
