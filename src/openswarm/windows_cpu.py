"""Process-tree CPU times on Windows, for the watchdog.

Windows has no POSIX process groups to sum with ``ps``; a turn leads its
process tree, so sum every pid's descendants into it and the caller looks
up the turn's pid. Parent links come from a Toolhelp snapshot and CPU
times from GetProcessTimes (FILETIME counts 100 ns units).
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes


class _ProcessEntry(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def _ticks(time: wintypes.FILETIME) -> int:
    return (time.dwHighDateTime << 32) + time.dwLowDateTime


def _children(parents: dict[int, int],
              created: dict[int, int]) -> dict[int, list[int]]:
    """Child pids per parent, without links a reused pid faked.

    Windows reuses pids, and a process keeps its dead parent's pid, so
    that pid may now name a younger, unrelated process. A real child is
    created after its parent, so a supposed child older than the process
    now holding the parent pid is not its child.
    """
    children: dict[int, list[int]] = {}
    for pid, parent in parents.items():
        if pid in created and parent in created and created[pid] < created[parent]:
            continue
        children.setdefault(parent, []).append(pid)
    return children


def windows_group_cpu() -> dict[int, float]:
    """CPU seconds per process tree, keyed by each tree's root pid."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry)]
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry)]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    snapshot = kernel32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snapshot or snapshot == ctypes.c_void_p(-1).value:
        return {}
    parents: dict[int, int] = {}
    try:
        entry = _ProcessEntry()
        entry.dwSize = ctypes.sizeof(entry)
        found = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while found:
            parents[entry.th32ProcessID] = entry.th32ParentProcessID
            found = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    own: dict[int, float] = {}
    created_times: dict[int, int] = {}
    for pid in parents:
        handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            continue
        try:
            created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
            if kernel32.GetProcessTimes(
                handle,
                ctypes.byref(created),
                ctypes.byref(exited),
                ctypes.byref(kernel),
                ctypes.byref(user),
            ):
                created_times[pid] = _ticks(created)
                ticks = _ticks(kernel) + _ticks(user)
                own[pid] = ticks / 10_000_000
        finally:
            kernel32.CloseHandle(handle)
    children = _children(parents, created_times)
    totals: dict[int, float] = {}

    def total(pid: int, seen: set[int]) -> float:
        if pid in totals:
            return totals[pid]
        if pid in seen:  # a reused pid can make the parent links cyclic
            return 0.0
        seen.add(pid)
        totals[pid] = own.get(pid, 0.0) + sum(
            total(child, seen) for child in children.get(pid, [])
        )
        return totals[pid]

    return {pid: total(pid, set()) for pid in own}
