"""Start a process on a private, invisible Windows desktop.

srcds -console opens its own console window (and Sys_Error message boxes)
whatever STARTUPINFO says. A window on another desktop can never appear on
the user's screen or take focus, so the server runs truly in the background.
"""
from __future__ import annotations

import ctypes
import subprocess
from ctypes import wintypes

DESKTOP_NAME = "csreplay_hidden"
GENERIC_ALL = 0x10000000
CREATE_NEW_CONSOLE = 0x00000010
STILL_ACTIVE = 259

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
u32 = ctypes.WinDLL("user32", use_last_error=True)


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
                ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
                ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
                ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
                ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
                ("lpReserved2", ctypes.c_void_p), ("hStdInput", wintypes.HANDLE),
                ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE)]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]


u32.CreateDesktopW.restype = wintypes.HANDLE
u32.CreateDesktopW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p,
                               wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
u32.CloseDesktop.argtypes = [wintypes.HANDLE]
k32.CreateProcessW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
                               wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
                               ctypes.POINTER(STARTUPINFOW), ctypes.POINTER(PROCESS_INFORMATION)]
k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
k32.CloseHandle.argtypes = [wintypes.HANDLE]


class HiddenProcess:
    """Minimal Popen-like handle: pid, poll(), wait(timeout)."""

    def __init__(self, args: list[str], cwd: str):
        self._desk = u32.CreateDesktopW(DESKTOP_NAME, None, None, 0, GENERIC_ALL, None)
        if not self._desk:
            raise OSError(ctypes.get_last_error(), "CreateDesktopW failed")
        si = STARTUPINFOW()
        si.cb = ctypes.sizeof(si)
        si.lpDesktop = DESKTOP_NAME
        pi = PROCESS_INFORMATION()
        cmd = ctypes.create_unicode_buffer(subprocess.list2cmdline(args))
        if not k32.CreateProcessW(None, cmd, None, None, False, CREATE_NEW_CONSOLE,
                                  None, str(cwd), ctypes.byref(si), ctypes.byref(pi)):
            err = ctypes.get_last_error()
            u32.CloseDesktop(self._desk)
            raise OSError(err, "CreateProcessW failed")
        k32.CloseHandle(pi.hThread)
        self._h = pi.hProcess
        self.pid = pi.dwProcessId
        self.returncode = None

    def poll(self):
        if self.returncode is None and k32.WaitForSingleObject(self._h, 0) == 0:
            code = wintypes.DWORD()
            k32.GetExitCodeProcess(self._h, ctypes.byref(code))
            self.returncode = code.value
            self._close()
        return self.returncode

    def wait(self, timeout: float | None = None):
        ms = 0xFFFFFFFF if timeout is None else int(timeout * 1000)
        if self.returncode is None and k32.WaitForSingleObject(self._h, ms) != 0:
            raise subprocess.TimeoutExpired("srcds", timeout)
        return self.poll()

    def _close(self):
        if self._h:
            k32.CloseHandle(self._h)
            self._h = None
        if self._desk:
            u32.CloseDesktop(self._desk)
            self._desk = None
