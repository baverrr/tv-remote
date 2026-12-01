"""Mirrors one window to the TV on Windows.

Windows' Miracast (Win+K) can only send a whole display to the TV, never a window. So the TV is connected
as an extended display, and the remote puts a borderless black window full screen on it that shows a live
copy of the chosen window: a DWM thumbnail, the same thing the taskbar previews and Alt+Tab use. The
compositor draws it on the GPU at the screen's refresh rate, so it works for browsers and video players
(which draw with the GPU and come out black in GDI captures) and nothing passes through Python.

The copy is only as live as the window: Chromium browsers stop drawing a window that's completely covered
(their native occlusion tracking; --disable-features=CalculateNativeWinOcclusion turns it off), so the TV
freezes too until part of it shows again. What it can't do: show a minimized window live (DWM only has its last frame, so the TV says to restore it),
show the mouse pointer, or pick one browser tab (a tab is part of its browser window; drag it out into its
own window first). The TV's sound is all of the PC's sound, as with whole-screen mirroring.

Plain ctypes, no Qt; nothing touches ctypes.windll at import time, so this imports (and its pure helpers
are tested) on Linux too. remote_qt.py has the window picker and the viewer.
"""

import ctypes
import os
import subprocess  # nosec B404: runs DisplaySwitch.exe from System32, no shell, fixed arguments
from ctypes import wintypes as w
from pathlib import Path

MIRACAST = 15  # DISPLAYCONFIG_OUTPUT_TECHNOLOGY_MIRACAST
QDC_ONLY_ACTIVE_PATHS = 2
WS_EX_TOOLWINDOW, WS_EX_APPWINDOW = 0x80, 0x40000
GWL_EXSTYLE, GW_OWNER = -20, 4
DWMWA_CLOAKED = 14
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
# DWM_THUMBNAIL_PROPERTIES flags
DWM_TNP_RECTDESTINATION, DWM_TNP_OPACITY, DWM_TNP_VISIBLE, DWM_TNP_SOURCECLIENTAREAONLY = 0x1, 0x4, 0x8, 0x10
SKIP_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}


# -- pure helpers (tested everywhere)

def fit(src_w, src_h, dst_w, dst_h):
    """The largest rectangle with the source's shape that fits the destination, centred: (x, y, w, h).
    A wide window gets bars above and below, a tall one bars at the sides (as on Linux)."""
    if src_w <= 0 or src_h <= 0 or dst_w <= 0 or dst_h <= 0:
        return 0, 0, 0, 0
    scale = min(dst_w / src_w, dst_h / src_h)
    out_w, out_h = round(src_w * scale), round(src_h * scale)
    return (dst_w - out_w) // 2, (dst_h - out_h) // 2, out_w, out_h


def pickable(title, class_name, ex_style, owned, cloaked, own_process):
    """Whether a visible top-level window belongs in the list: the ones the taskbar would show, less the
    remote's own windows."""
    if not title or cloaked or own_process or class_name in SKIP_CLASSES:
        return False
    if ex_style & WS_EX_APPWINDOW:
        return True
    return not (ex_style & WS_EX_TOOLWINDOW) and not owned


def tv_state(paths):
    """From the active display paths [(gdi_name, output_technology, source)], where the TV is:
    ("extended", gdi_name) when it's a display of its own, ("cloned", None) when it shows the same picture
    as another display (Duplicate), or (None, None) when no Miracast display is connected."""
    for gdi, tech, source in paths:
        if tech != MIRACAST:
            continue
        shared = any(s == source and t != MIRACAST for _, t, s in paths)
        return ("cloned", None) if shared else ("extended", gdi)
    return None, None


# -- Win32 (Windows only)

def _user32():
    u = ctypes.windll.user32  # pyright: ignore[reportAttributeAccessIssue] - Windows only
    u.GetWindowTextLengthW.argtypes = [w.HWND]
    u.GetWindowTextW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
    u.GetClassNameW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
    u.IsWindowVisible.argtypes = u.IsWindow.argtypes = u.IsIconic.argtypes = [w.HWND]
    u.GetWindow.argtypes, u.GetWindow.restype = [w.HWND, w.UINT], w.HWND
    u.GetWindowLongPtrW.argtypes, u.GetWindowLongPtrW.restype = [w.HWND, ctypes.c_int], ctypes.c_ssize_t
    u.GetWindowThreadProcessId.argtypes = [w.HWND, ctypes.POINTER(w.DWORD)]
    u.GetClientRect.argtypes = [w.HWND, ctypes.POINTER(w.RECT)]
    return u


def _dwmapi():
    d = ctypes.windll.dwmapi  # pyright: ignore[reportAttributeAccessIssue] - Windows only
    d.DwmGetWindowAttribute.argtypes = [w.HWND, w.DWORD, ctypes.c_void_p, w.DWORD]
    d.DwmRegisterThumbnail.argtypes = [w.HWND, w.HWND, ctypes.POINTER(ctypes.c_void_p)]
    d.DwmUnregisterThumbnail.argtypes = [ctypes.c_void_p]
    d.DwmUpdateThumbnailProperties.argtypes = [ctypes.c_void_p, ctypes.POINTER(ThumbnailProperties)]
    d.DwmQueryThumbnailSourceSize.argtypes = [ctypes.c_void_p, ctypes.POINTER(w.SIZE)]
    for f in (d.DwmGetWindowAttribute, d.DwmRegisterThumbnail, d.DwmUnregisterThumbnail,
              d.DwmUpdateThumbnailProperties, d.DwmQueryThumbnailSourceSize):
        f.restype = ctypes.c_long  # HRESULT
    return d


def window_title(hwnd):
    u = _user32()
    n = u.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 1)
    u.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def list_windows():
    """[(hwnd, title)] of the windows that could be mirrored, in Z order (the one in front first)."""
    u, d = _user32(), _dwmapi()
    found = []

    @ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def visit(hwnd, _):
        if not u.IsWindowVisible(hwnd):
            return True
        cls = ctypes.create_unicode_buffer(256)
        u.GetClassNameW(hwnd, cls, 256)
        cloaked = ctypes.c_int(0)
        d.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
        pid = w.DWORD(0)
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        title = window_title(hwnd)
        if pickable(title, cls.value, u.GetWindowLongPtrW(hwnd, GWL_EXSTYLE), bool(u.GetWindow(hwnd, GW_OWNER)),
                    bool(cloaked.value), pid.value == os.getpid()):
            found.append((int(hwnd), title))
        return True
    u.EnumWindows(visit, 0)
    return found


def is_window(hwnd):
    return bool(_user32().IsWindow(hwnd))


def is_minimized(hwnd):
    return bool(_user32().IsIconic(hwnd))


def client_size(hwnd):
    """A window's inside size in physical pixels (what a thumbnail's rectangles are measured in)."""
    r = w.RECT()
    _user32().GetClientRect(hwnd, ctypes.byref(r))
    return r.right - r.left, r.bottom - r.top


class ThumbnailProperties(ctypes.Structure):  # DWM_THUMBNAIL_PROPERTIES
    _fields_ = [("dwFlags", w.DWORD), ("rcDestination", w.RECT), ("rcSource", w.RECT),
                ("opacity", ctypes.c_ubyte), ("fVisible", w.BOOL), ("fSourceClientAreaOnly", w.BOOL)]


class Thumbnail:
    """A live copy of the window `source`, drawn by the compositor inside the window `dest`."""

    def __init__(self, dest, source):
        self.source, self.handle = source, ctypes.c_void_p()
        hr = _dwmapi().DwmRegisterThumbnail(dest, source, ctypes.byref(self.handle))
        if hr < 0:
            raise OSError(f"Windows couldn't show that window (DWM error {hr & 0xFFFFFFFF:#x})")

    def source_size(self):
        size = w.SIZE()
        _dwmapi().DwmQueryThumbnailSourceSize(self.handle, ctypes.byref(size))
        return size.cx, size.cy

    def place(self, x, y, width, height):
        """Draws it at that rectangle of the destination window (physical pixels)."""
        p = ThumbnailProperties(dwFlags=DWM_TNP_RECTDESTINATION | DWM_TNP_OPACITY | DWM_TNP_VISIBLE
                                | DWM_TNP_SOURCECLIENTAREAONLY,
                                rcDestination=w.RECT(x, y, x + width, y + height), opacity=255, fVisible=True,
                                fSourceClientAreaOnly=False)
        _dwmapi().DwmUpdateThumbnailProperties(self.handle, ctypes.byref(p))

    def hide(self):
        p = ThumbnailProperties(dwFlags=DWM_TNP_VISIBLE, fVisible=False)
        _dwmapi().DwmUpdateThumbnailProperties(self.handle, ctypes.byref(p))

    def close(self):
        if self.handle.value:
            _dwmapi().DwmUnregisterThumbnail(self.handle)
            self.handle = ctypes.c_void_p()


# QueryDisplayConfig's structures (wingdi.h)
class _LUID(ctypes.Structure):
    _fields_ = [("LowPart", w.DWORD), ("HighPart", w.LONG)]


class _PathSource(ctypes.Structure):
    _fields_ = [("adapterId", _LUID), ("id", ctypes.c_uint32), ("modeInfoIdx", ctypes.c_uint32),
                ("statusFlags", ctypes.c_uint32)]


class _PathTarget(ctypes.Structure):
    _fields_ = [("adapterId", _LUID), ("id", ctypes.c_uint32), ("modeInfoIdx", ctypes.c_uint32),
                ("outputTechnology", ctypes.c_uint32), ("rotation", ctypes.c_uint32),
                ("scaling", ctypes.c_uint32), ("refreshRate", ctypes.c_uint32 * 2),
                ("scanLineOrdering", ctypes.c_uint32), ("targetAvailable", w.BOOL),
                ("statusFlags", ctypes.c_uint32)]


class _Path(ctypes.Structure):
    _fields_ = [("sourceInfo", _PathSource), ("targetInfo", _PathTarget), ("flags", ctypes.c_uint32)]


class _Mode(ctypes.Structure):
    _fields_ = [("infoType", ctypes.c_uint32), ("id", ctypes.c_uint32), ("adapterId", _LUID),
                ("info", ctypes.c_byte * 48)]


class _SourceName(ctypes.Structure):  # DISPLAYCONFIG_SOURCE_DEVICE_NAME
    _fields_ = [("type", ctypes.c_uint32), ("size", ctypes.c_uint32), ("adapterId", _LUID),
                ("id", ctypes.c_uint32), ("viewGdiDeviceName", ctypes.c_wchar * 32)]


def display_paths():
    """The active display paths as [(gdi_name, output_technology, source)]: gdi_name is like
    \\\\.\\DISPLAY3, and paths with the same source show the same picture."""
    u = ctypes.windll.user32  # pyright: ignore[reportAttributeAccessIssue] - Windows only
    n_paths, n_modes = ctypes.c_uint32(), ctypes.c_uint32()
    if u.GetDisplayConfigBufferSizes(QDC_ONLY_ACTIVE_PATHS, ctypes.byref(n_paths), ctypes.byref(n_modes)):
        return []
    paths, modes = (_Path * n_paths.value)(), (_Mode * n_modes.value)()
    if u.QueryDisplayConfig(QDC_ONLY_ACTIVE_PATHS, ctypes.byref(n_paths), paths, ctypes.byref(n_modes), modes,
                            None):
        return []  # the displays changed between the two calls; the next poll asks again
    out = []
    for p in paths[:n_paths.value]:
        src = p.sourceInfo
        name = _SourceName(type=1, size=ctypes.sizeof(_SourceName), adapterId=src.adapterId, id=src.id)
        gdi = name.viewGdiDeviceName if not u.DisplayConfigGetDeviceInfo(ctypes.byref(name)) else ""
        out.append((gdi, p.targetInfo.outputTechnology, (src.adapterId.LowPart, src.adapterId.HighPart, src.id)))
    return out


def tv_display():
    """tv_state() of the displays connected now."""
    return tv_state(display_paths())


class _MonitorInfo(ctypes.Structure):  # MONITORINFOEXW
    _fields_ = [("cbSize", w.DWORD), ("rcMonitor", w.RECT), ("rcWork", w.RECT), ("dwFlags", w.DWORD),
                ("szDevice", ctypes.c_wchar * 32)]


def monitor_origin(gdi_name):
    """The top-left corner of the display named gdi_name, in desktop pixels, or None. Qt places each
    screen at that same point (only its size is scaled), which is how the viewer finds the TV's screen."""
    u = ctypes.windll.user32  # pyright: ignore[reportAttributeAccessIssue] - Windows only
    u.GetMonitorInfoW.argtypes = [w.HMONITOR, ctypes.c_void_p]
    found = []

    @ctypes.WINFUNCTYPE(w.BOOL, w.HMONITOR, w.HDC, ctypes.POINTER(w.RECT), w.LPARAM)
    def visit(mon, _dc, _rect, _):
        info = _MonitorInfo(cbSize=ctypes.sizeof(_MonitorInfo))
        if u.GetMonitorInfoW(mon, ctypes.byref(info)) and info.szDevice == gdi_name:
            found.append((info.rcMonitor.left, info.rcMonitor.top))
        return True
    u.EnumDisplayMonitors(None, None, visit, 0)
    return found[0] if found else None


def extend_displays():
    """Switches Windows to Extend (Win+P), so the TV becomes a display of its own instead of a copy of
    this screen. The other displays are left as they are when they already extend the desktop."""
    exe = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "DisplaySwitch.exe"
    subprocess.Popen([str(exe), "/extend"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))  # nosec B603
