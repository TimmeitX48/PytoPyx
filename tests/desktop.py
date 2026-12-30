"""Runs programs with windows on a desktop of their own.

Their windows neither appear on the screen nor take the focus away from what
the user is doing.
"""

from __future__ import annotations

import ctypes
import subprocess
import threading
import time
from ctypes import wintypes

_ALL_ACCESS = 0x10000000  # GENERIC_ALL
_WM_CLOSE = 0x10
_TIMEOUT = 0x102


class _StartupInfo(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
        *((n, wintypes.DWORD) for n in (
            "dwX", "dwY", "dwXSize", "dwYSize", "dwXCountChars", "dwYCountChars",
            "dwFillAttribute", "dwFlags")),
        ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.c_void_p), ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE),
    ]


class _ProcessInfo(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD),
    ]


class HiddenDesktop:
    """``with HiddenDesktop("name") as desktop: desktop.start([exe])``"""

    def __init__(self, name: str) -> None:
        self.name = name
        self.process = None
        self._user32 = u = ctypes.WinDLL("user32", use_last_error=True)
        self._kernel32 = k = ctypes.WinDLL("kernel32", use_last_error=True)
        u.CreateDesktopW.restype = wintypes.HANDLE
        u.CreateDesktopW.argtypes = [
            wintypes.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
            wintypes.DWORD, ctypes.c_void_p]
        u.SetThreadDesktop.argtypes = u.CloseDesktop.argtypes = [wintypes.HANDLE]
        u.FindWindowW.restype = wintypes.HWND
        u.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        u.PostMessageW.argtypes = [
            wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k.WaitForSingleObject.restype = wintypes.DWORD
        k.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        self._desktop = u.CreateDesktopW(name, None, None, 0, _ALL_ACCESS, None)
        if not self._desktop:
            raise ctypes.WinError(ctypes.get_last_error())

    def __enter__(self) -> "HiddenDesktop":
        return self

    def __exit__(self, *exc) -> None:
        if self.process is not None:
            if self.wait(0) is None:
                self._kernel32.TerminateProcess(self.process, 1)
                self.wait(10)
            self._kernel32.CloseHandle(self.process)
        self._user32.CloseDesktop(self._desktop)

    def start(self, cmd: "list[str]", flags: int = subprocess.DETACHED_PROCESS) -> None:
        startup, info = _StartupInfo(), _ProcessInfo()
        startup.cb = ctypes.sizeof(startup)
        startup.lpDesktop = self.name
        line = ctypes.create_unicode_buffer(subprocess.list2cmdline(cmd))
        if not self._kernel32.CreateProcessW(
            None, line, None, None, False, flags, None, None,
            ctypes.byref(startup), ctypes.byref(info),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        self._kernel32.CloseHandle(wintypes.HANDLE(info.hThread))
        self.process = info.hProcess

    def wait(self, seconds: float) -> "int | None":
        """The exit code, or None if the program is still running."""
        if self._kernel32.WaitForSingleObject(self.process, int(seconds * 1000)) == _TIMEOUT:
            return None
        code = wintypes.DWORD()
        self._kernel32.GetExitCodeProcess(self.process, ctypes.byref(code))
        return code.value

    def close_window(self, title: str, seconds: float = 10, kind: "str | None" = None) -> bool:
        """Wait for the window *title* and close it."""
        found = []

        def work() -> None:  # only a thread of the desktop reaches its windows
            if not self._user32.SetThreadDesktop(self._desktop):
                return
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                window = self._user32.FindWindowW(kind, title)
                if window:
                    found.append(self._user32.PostMessageW(window, _WM_CLOSE, 0, 0))
                    return
                time.sleep(0.1)

        thread = threading.Thread(target=work)
        thread.start()
        thread.join()
        return bool(found and found[0])
