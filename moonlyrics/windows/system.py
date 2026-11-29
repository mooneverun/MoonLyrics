"""Windows API bindings, application paths, and system appearance."""

import ctypes as C
from ctypes import wintypes as W
import logging
import os
from pathlib import Path
import winreg

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication

from .. import windows
from ..windows_capture import api


APP_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.cwd()))) / "MoonLyrics"
PREFERRED_APP_DIR = APP_DIR
LEGACY_DIR = APP_DIR.parent / "LyricFloatGlassSample"
LOG = logging.getLogger("moonlyrics")
user32, kernel32, psapi = (C.WinDLL(n, use_last_error=True) for n in ("user32", "kernel32", "psapi"))


set_affinity = api(user32, "SetWindowDisplayAffinity", W.BOOL, W.HWND, W.DWORD)
get_affinity = api(user32, "GetWindowDisplayAffinity", W.BOOL, W.HWND, C.POINTER(W.DWORD))
get_window_long = api(user32, "GetWindowLongPtrW", C.c_ssize_t, W.HWND, C.c_int)
get_window = api(user32, "GetWindow", W.HWND, W.HWND, W.UINT)
window_attribute = api(C.WinDLL("dwmapi"), "DwmGetWindowAttribute", C.c_long,
                       W.HWND, W.DWORD, C.c_void_p, W.DWORD)
set_window_pos = api(user32, "SetWindowPos", W.BOOL, W.HWND, W.HWND,
                     C.c_int, C.c_int, C.c_int, C.c_int, W.UINT)


class MemoryCounters(C.Structure):
    _fields_ = [("cb", W.DWORD), ("page_faults", W.DWORD)] + [
        (key, C.c_size_t) for key in ("peak_working_set", "working_set", "peak_paged",
                                     "paged", "peak_nonpaged", "nonpaged", "pagefile",
                                     "peak_pagefile", "private")]


process_handle = api(kernel32, "GetCurrentProcess", W.HANDLE)()
process_times = api(kernel32, "GetProcessTimes", W.BOOL, W.HANDLE,
                    *([C.POINTER(W.FILETIME)] * 4))
memory_info = api(psapi, "GetProcessMemoryInfo", W.BOOL, W.HANDLE,
                  C.POINTER(MemoryCounters), W.DWORD)


class Usage:
    def __init__(self):
        self.last_wall = windows.time.perf_counter()
        self.last_cpu = self.cpu_time()

    @staticmethod
    def cpu_time():
        values = [W.FILETIME() for _ in range(4)]
        if not windows.process_times(windows.process_handle, *(C.byref(v) for v in values)):
            raise C.WinError(C.get_last_error())
        return sum((v.dwHighDateTime << 32) | v.dwLowDateTime for v in values[2:]) / 1e7

    def read(self):
        now, cpu = windows.time.perf_counter(), self.cpu_time()
        percent = (cpu - self.last_cpu) / max(.001, now - self.last_wall) * 100 / (os.cpu_count() or 1)
        self.last_wall, self.last_cpu = now, cpu
        mem = MemoryCounters()
        mem.cb = C.sizeof(mem)
        if not windows.memory_info(windows.process_handle, C.byref(mem), mem.cb):
            raise C.WinError(C.get_last_error())
        return percent, mem.working_set / (1024 ** 2)


def system_is_dark():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            return not bool(winreg.QueryValueEx(key, "AppsUseLightTheme")[0])
    except OSError:
        return QApplication.styleHints().colorScheme() == Qt.ColorScheme.Dark
