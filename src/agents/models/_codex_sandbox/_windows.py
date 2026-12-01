"""Own a Windows executor and its descendants for the lifetime of one sandbox."""

from __future__ import annotations

import asyncio
import ctypes
import sys
from ctypes import byref, c_size_t, sizeof, wintypes

if sys.platform == "win32":
    CREATE_SUSPENDED = 0x00000004
    _PROCESS_SET_QUOTA = 0x0100
    _PROCESS_TERMINATE = 0x0001
    _TH32CS_SNAPTHREAD = 0x00000004
    _THREAD_SUSPEND_RESUME = 0x0002
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _JobObjectExtendedLimitInformation = 9
    _JobObjectBasicAccountingInformation = 1

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel.OpenProcess.restype = wintypes.HANDLE
    _kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel.OpenThread.restype = wintypes.HANDLE

    class _BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", c_size_t),
            ("MaximumWorkingSetSize", c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimits),
            ("IoInfo", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", c_size_t),
            ("JobMemoryLimit", c_size_t),
            ("PeakProcessMemoryUsed", c_size_t),
            ("PeakJobMemoryUsed", c_size_t),
        ]

    class _Accounting(ctypes.Structure):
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

    class _ThreadEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ThreadID", wintypes.DWORD),
            ("th32OwnerProcessID", wintypes.DWORD),
            ("tpBasePri", wintypes.LONG),
            ("tpDeltaPri", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
        ]

    def _resume(pid: int) -> None:
        # Popen closes the initial thread handle. Find the suspended process's only thread.
        snapshot = wintypes.HANDLE(_kernel.CreateToolhelp32Snapshot(_TH32CS_SNAPTHREAD, 0))
        if snapshot.value == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            entry = _ThreadEntry()
            entry.dwSize = sizeof(entry)
            found = _kernel.Thread32First(snapshot, byref(entry))
            while found:
                if entry.th32OwnerProcessID == pid:
                    thread = wintypes.HANDLE(
                        _kernel.OpenThread(_THREAD_SUSPEND_RESUME, 0, entry.th32ThreadID)
                    )
                    if not thread:
                        raise ctypes.WinError(ctypes.get_last_error())
                    try:
                        if _kernel.ResumeThread(thread) == -1:
                            raise ctypes.WinError(ctypes.get_last_error())
                    finally:
                        _kernel.CloseHandle(thread)
                    return
                found = _kernel.Thread32Next(snapshot, byref(entry))
            raise OSError("Could not find the suspended executor thread.")
        finally:
            _kernel.CloseHandle(snapshot)

    class Job:
        def __init__(self) -> None:
            self.handle = wintypes.HANDLE(_kernel.CreateJobObjectW(None, None))
            if not self.handle:
                raise ctypes.WinError(ctypes.get_last_error())
            limits = _ExtendedLimits()
            limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not _kernel.SetInformationJobObject(
                self.handle, _JobObjectExtendedLimitInformation, byref(limits), sizeof(limits)
            ):
                error = ctypes.get_last_error()
                _kernel.CloseHandle(self.handle)
                raise ctypes.WinError(error)

        def start(self, pid: int) -> None:
            process = wintypes.HANDLE(
                _kernel.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, 0, pid)
            )
            if not process:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                if not _kernel.AssignProcessToJobObject(self.handle, process):
                    raise ctypes.WinError(ctypes.get_last_error())
                _resume(pid)
            finally:
                _kernel.CloseHandle(process)

        async def close(self) -> None:
            try:
                if not _kernel.TerminateJobObject(self.handle, 1):
                    raise ctypes.WinError(ctypes.get_last_error())
                # Termination is asynchronous. The last descendant may still own the home.
                info = _Accounting()
                while True:
                    if not _kernel.QueryInformationJobObject(
                        self.handle,
                        _JobObjectBasicAccountingInformation,
                        byref(info),
                        sizeof(info),
                        None,
                    ):
                        raise ctypes.WinError(ctypes.get_last_error())
                    if not info.ActiveProcesses:
                        return
                    await asyncio.sleep(0.01)
            finally:
                _kernel.CloseHandle(self.handle)
