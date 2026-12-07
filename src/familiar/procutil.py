"""Subprocess flags shared by every child process we start, and what a task leaves running.

On Windows a process without a console of its own (the desktop window is started
with ``pythonw``) gives each child a brand-new console window. The UI polls git
every few seconds, so that means console windows flashing over the user's screen
forever. ``CREATE_NO_WINDOW`` prevents it, and costs nothing when a console
exists, so every call site passes these flags.
"""

import ctypes
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any

#: Hide the console of a child process (Windows only; 0 elsewhere).
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


def quiet(extra_flags: int = 0, **kwargs: Any) -> dict[str, Any]:
    """Keyword arguments for ``subprocess.run``/``Popen`` that keep children windowless.

    Args:
        extra_flags: Further Windows creation flags to combine, e.g.
            ``subprocess.CREATE_NEW_PROCESS_GROUP`` for a process tree we may kill.
    """
    if sys.platform == "win32":
        kwargs["creationflags"] = NO_WINDOW | extra_flags
    return kwargs


def new_group() -> dict[str, Any]:
    """Keyword arguments that start a child in its own process group, so ``kill_tree`` can end all of it."""
    if sys.platform == "win32":
        return quiet(subprocess.CREATE_NEW_PROCESS_GROUP)
    return {"start_new_session": True}


def kill_tree(process: subprocess.Popen) -> None:
    """Kill *process* and everything it started (it must have been started with ``new_group``)."""
    if process.poll() is not None:
        return
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True, **quiet())
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            process.kill()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


SETTLE_SECONDS = 0.5  # how long a command's processes may take to go after it returned, before they count as left running


@dataclass
class Running:
    """What one Bash command left running, numbered for the model to stop by (H34)."""

    number: int
    command: str
    handle: int  # Windows: its job object; elsewhere: its process group
    pids: list[int] = field(default_factory=list)  # as last seen (elsewhere: the group's id)


class Background:
    """What a task's commands started and left running, so the task can end them.

    A Bash call returns when bash exits, but whatever it launched with ``&`` or ``nohup`` keeps
    running -- deliberately, because the next step curls the dev server this one started. Nothing
    ended them afterwards, so a finished task left its server holding a port until the user noticed.
    Every command joins one of these; when the task is over, what is still alive is killed.

    Each command is kept on its own -- on Windows a job object, which owns every descendant however it
    was spawned; elsewhere the process group ``new_group`` gave it -- so one of them can be stopped
    while the others run on (``stop_one``, H34). The count ``stop`` returns is of processes on Windows,
    of groups elsewhere.
    """

    def __init__(self) -> None:
        self._handles: list[int] = []  # one job object (Windows) or process group (elsewhere) per command
        self._numbered: list[Running] = []
        self._count = 0
        self._lock = threading.Lock()
        # Environment variables every command of the task gets (FAMILIAR_TASK, ...). Children inherit them,
        # so processes.py finds what a task left running even after it left its group or Familiar exited.
        self.labels: dict[str, str] = {}

    def adopt(self, process: subprocess.Popen) -> int | None:
        """Take responsibility for *process* and its descendants (it must come from ``new_group``); return
        the handle ``settle`` takes, or None when Windows gave no job object."""
        if sys.platform != "win32":
            handle = process.pid  # start_new_session made it the group leader
        else:
            handle = _kernel32().CreateJobObjectW(None, None) or None
            if handle is None:
                return None
            _kill_on_close(handle)
            # A child started in the microseconds before this call escapes the job; bash has not
            # run its command by then, so what escapes is nothing.
            _kernel32().AssignProcessToJobObject(handle, int(process._handle))
        with self._lock:
            self._handles.append(handle)
        return handle

    def settle(self, handle: int | None, command: str, number: bool = False) -> Running | None:
        """The command of *handle* has returned. When nothing it started runs on, forget it; otherwise keep
        it, and with *number* give it the number the model stops it by."""
        if handle is None:
            return None
        # Measured on Windows: a job still lists the bash that just exited for some 50 ms after wait() returns.
        deadline = time.monotonic() + SETTLE_SECONDS
        pids = _alive(handle)
        while pids and time.monotonic() < deadline:
            time.sleep(0.05)
            pids = _alive(handle)
        if not pids:
            self._forget(handle)
            return None
        if not number:
            return None
        with self._lock:
            self._count += 1
            running = Running(self._count, command, handle, pids)
            self._numbered.append(running)
        return running

    def running(self) -> list[Running]:
        """The numbered commands whose processes still run, with their pids as they are now."""
        with self._lock:
            numbered = list(self._numbered)
        alive = []
        for entry in numbered:
            entry.pids = _alive(entry.handle)
            if entry.pids:
                alive.append(entry)
        return alive

    def stop_one(self, number: int) -> Running | None:
        """Stop what command *number* left running, all of it; None when there is no such command."""
        with self._lock:
            entry = next((e for e in self._numbered if e.number == number), None)
            if entry is None:
                return None
            self._numbered.remove(entry)
        entry.pids = _alive(entry.handle)
        _end([entry.handle])
        self._forget(entry.handle)
        return entry

    def stop(self) -> int:
        """Kill everything still running and return how much was left (0 when the task cleaned up)."""
        with self._lock:
            handles, self._handles, self._numbered = self._handles, [], []
        alive = sum(len(_alive(handle)) for handle in handles)  # processes on Windows, groups elsewhere
        _end(handles)
        if sys.platform == "win32":
            for handle in handles:
                _kernel32().CloseHandle(handle)
        return alive

    def _forget(self, handle: int) -> None:
        with self._lock:
            if handle not in self._handles:
                return
            self._handles.remove(handle)
        if sys.platform == "win32":
            _kernel32().CloseHandle(handle)


def _alive(handle: int) -> list[int]:
    """The processes of a job (Windows) still running, or ``[group]`` while a process group lives."""
    if sys.platform != "win32":
        return [handle] if _group_alive(handle) else []
    ids = _ProcessIds()
    if not _kernel32().QueryInformationJobObject(handle, _JOB_PROCESS_IDS, ctypes.byref(ids), ctypes.sizeof(ids), None):
        info = _Accounting()  # more processes than the list holds: the count is still right
        if _kernel32().QueryInformationJobObject(handle, _JOB_ACCOUNTING, ctypes.byref(info), ctypes.sizeof(info), None):
            return [0] * int(info.ActiveProcesses)
        return []
    return [int(ids.ProcessIdList[i]) for i in range(min(ids.NumberOfProcessIdsInList, _MAX_IDS))]


def _end(handles: list[int]) -> None:
    """Kill what runs in *handles*: job objects at once; process groups by SIGTERM, SIGKILL if they linger."""
    if sys.platform == "win32":
        for handle in handles:
            if _alive(handle):
                _kernel32().TerminateJobObject(handle, 1)
        return
    alive = [group for group in handles if _group_alive(group)]
    for group in alive:
        _signal_group(group, signal.SIGTERM)
    for _ in range(20):  # a server usually closes its port in well under a second
        if not any(_group_alive(group) for group in alive):
            return
        time.sleep(0.1)
    for group in alive:
        _signal_group(group, signal.SIGKILL)


def _group_alive(group: int) -> bool:
    try:
        os.killpg(group, 0)
    except OSError:
        return False
    return True


def _signal_group(group: int, sig: int) -> None:
    try:
        os.killpg(group, sig)
    except OSError:
        pass  # it ended between the check and the signal


_JOB_ACCOUNTING = 1  # JobObjectBasicAccountingInformation
_JOB_PROCESS_IDS = 3  # JobObjectBasicProcessIdList
_MAX_IDS = 64
_JOB_EXTENDED_LIMITS = 9  # JobObjectExtendedLimitInformation
_KILL_ON_JOB_CLOSE = 0x2000


class _BasicLimits(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", ctypes.c_uint32), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", ctypes.c_uint32),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", ctypes.c_uint32), ("SchedulingClass", ctypes.c_uint32)]


class _IoCounters(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint64) for name in ("ReadOps", "WriteOps", "OtherOps", "ReadBytes", "WriteBytes",
                                                    "OtherBytes")]


class _ExtendedLimits(ctypes.Structure):
    """JOBOBJECT_EXTENDED_LIMIT_INFORMATION; only the basic limit flags are set."""

    _fields_ = [("Basic", _BasicLimits), ("Io", _IoCounters), ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t)]


def _kill_on_close(job: int) -> None:
    """End the job's processes when its last handle closes: if Familiar itself dies (a crash, the window
    killed), what its task left running goes with it instead of holding ports with nobody to stop it."""
    limits = _ExtendedLimits()
    limits.Basic.LimitFlags = _KILL_ON_JOB_CLOSE
    _kernel32().SetInformationJobObject(job, _JOB_EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits))


class _Accounting(ctypes.Structure):
    """JOBOBJECT_BASIC_ACCOUNTING_INFORMATION; only ActiveProcesses is read."""

    _fields_ = [("TotalUserTime", ctypes.c_int64), ("TotalKernelTime", ctypes.c_int64),
                ("ThisPeriodTotalUserTime", ctypes.c_int64), ("ThisPeriodTotalKernelTime", ctypes.c_int64),
                ("TotalPageFaultCount", ctypes.c_uint32), ("TotalProcesses", ctypes.c_uint32),
                ("ActiveProcesses", ctypes.c_uint32), ("TotalTerminatedProcesses", ctypes.c_uint32)]


class _ProcessIds(ctypes.Structure):
    """JOBOBJECT_BASIC_PROCESS_ID_LIST with room for ``_MAX_IDS`` ids."""

    _fields_ = [("NumberOfAssignedProcesses", ctypes.c_uint32), ("NumberOfProcessIdsInList", ctypes.c_uint32),
                ("ProcessIdList", ctypes.c_size_t * _MAX_IDS)]


def _kernel32() -> Any:
    """The Windows API calls used above, with return types the job handle needs."""
    global _KERNEL32
    if _KERNEL32 is None:
        _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
        _KERNEL32.CreateJobObjectW.restype = ctypes.c_void_p
        _KERNEL32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        _KERNEL32.QueryInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p,
                                                        ctypes.c_uint32, ctypes.c_void_p]
        _KERNEL32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        _KERNEL32.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        _KERNEL32.CloseHandle.argtypes = [ctypes.c_void_p]
    return _KERNEL32


_KERNEL32: Any = None
