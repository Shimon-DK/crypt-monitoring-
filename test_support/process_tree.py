"""Управляет только группой процессов отдельного тестового worker."""

import ctypes
import os
import signal
import sys
import time
from collections.abc import Callable
from typing import cast


def _wait_for(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise RuntimeError("Дерево тестового worker не завершилось вовремя.")
        time.sleep(0.01)


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _JobLimits(ctypes.Structure):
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
        ("TotalPageFaultCount", ctypes.c_uint32),
        ("TotalProcesses", ctypes.c_uint32),
        ("ActiveProcesses", ctypes.c_uint32),
        ("TotalTerminatedProcesses", ctypes.c_uint32),
    ]


if sys.platform == "win32":

    class _WindowsJob:
        popen_options: dict[str, bool] = {}

        def __init__(self):
            self.assigned = False
            self._handle = None
            self._kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            handle, dword, boolean = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int
            signatures = {
                "CreateJobObjectW": ([handle, ctypes.c_wchar_p], handle),
                "SetInformationJobObject": (
                    [handle, ctypes.c_int, handle, dword],
                    boolean,
                ),
                "AssignProcessToJobObject": ([handle, handle], boolean),
                "QueryInformationJobObject": (
                    [handle, ctypes.c_int, handle, dword, handle],
                    boolean,
                ),
                "TerminateJobObject": ([handle, dword], boolean),
                "CloseHandle": ([handle], boolean),
            }
            for name, (arguments, result) in signatures.items():
                function = getattr(self._kernel, name)
                function.argtypes, function.restype = arguments, result
            self._handle = self._checked(self._kernel.CreateJobObjectW(None, None))
            try:
                limits = _JobLimits()
                # Последний закрытый handle завершает всех участников Job Object.
                limits.BasicLimitInformation.LimitFlags = 0x2000
                self._checked(
                    self._kernel.SetInformationJobObject(
                        self._handle,
                        9,
                        ctypes.byref(limits),
                        ctypes.sizeof(limits),
                    )
                )
            except BaseException:
                self._kernel.CloseHandle(self._handle)
                self._handle = None
                raise

        @staticmethod
        def _checked(result):
            if not result:
                raise OSError(
                    ctypes.get_last_error(), "Не выполнена операция Windows Job Object."
                )
            return result

        def attach(self, process):
            self._checked(
                self._kernel.AssignProcessToJobObject(
                    self._handle,
                    int(process._handle),
                )
            )
            self.assigned = True

        def terminate(self):
            self._checked(self._kernel.TerminateJobObject(self._handle, 1))

        kill = terminate

        def _empty(self):
            accounting = _Accounting()
            self._checked(
                self._kernel.QueryInformationJobObject(
                    self._handle,
                    1,
                    ctypes.byref(accounting),
                    ctypes.sizeof(accounting),
                    None,
                )
            )
            return accounting.ActiveProcesses == 0

        def close(self):
            if self._handle is None:
                return
            try:
                self.terminate()
                _wait_for(self._empty)
            finally:
                handle, self._handle = self._handle, None
                self._checked(self._kernel.CloseHandle(handle))


class _PosixGroup:
    # POSIX API загружается при вызове; тесты подменяют его на Windows.
    popen_options = {"start_new_session": True}

    def __init__(self):
        self.assigned = False
        self._group = None

    def attach(self, process):
        getpgid: Callable[[int], int] = getattr(os, "getpgid")
        if getpgid(process.pid) != process.pid:
            raise RuntimeError("Тестовый worker не получил отдельную группу.")
        self._group = process.pid
        self.assigned = True

    def _signal(self, value):
        if self._group is not None:
            try:
                killpg: Callable[[int, int], None] = getattr(os, "killpg")
                killpg(self._group, value)
            except ProcessLookupError:
                pass

    def terminate(self):
        self._signal(signal.SIGTERM)

    def kill(self):
        self._signal(getattr(signal, "SIGKILL"))

    def _empty(self):
        try:
            killpg: Callable[[int, int], None] = getattr(os, "killpg")
            # _empty вызывается close только для уже привязанной группы.
            killpg(cast(int, self._group), 0)
        except ProcessLookupError:
            return True
        return False

    def close(self):
        if self._group is not None:
            try:
                self.kill()
                _wait_for(self._empty)
            finally:
                self._group = None


def process_tree():
    if sys.platform == "win32":
        return _WindowsJob()
    return _PosixGroup()
