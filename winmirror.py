"""Mirrors one window to the TV on Windows.

Windows' Miracast (Win+K) can only send a whole display to the TV, never a window. So the TV is connected
as an extended display, and the remote puts a borderless black window full screen on it that shows a live
copy of the chosen window: a DWM thumbnail, the same thing the taskbar previews and Alt+Tab use. The
compositor draws it on the GPU at the screen's refresh rate, so it works for browsers and video players
(which draw with the GPU and come out black in GDI captures) and nothing passes through Python. The copy
is of the whole window, frame and title bar included (fSourceClientAreaOnly off), like the taskbar's.

The copy is only as live as the window: Chromium browsers stop drawing a window that's completely covered
(their native occlusion tracking; --disable-features=CalculateNativeWinOcclusion turns it off), so the TV
freezes too until part of it shows again. What it can't do: show a minimized window live (DWM only has
its last frame, so the TV says to restore it), show the mouse pointer, or pick one browser tab (a tab is
part of its browser window; drag it out into its own window first). The TV's sound is all of the PC's
sound, as with whole-screen mirroring.

Plain ctypes, no Qt; nothing touches ctypes.windll at import time, so this imports (and its pure helpers
are tested) on Linux too. remote_qt.py has the window picker and the viewer.
"""

import ctypes
import functools
import os
import subprocess  # nosec B404 - runs DisplaySwitch.exe from System32, no shell, fixed arguments
from ctypes import wintypes as w
from pathlib import Path

MIRACAST = 15  # DISPLAYCONFIG_OUTPUT_TECHNOLOGY_MIRACAST
QDC_ONLY_ACTIVE_PATHS = 2
ERROR_INSUFFICIENT_BUFFER = 122  # the displays changed between the two QueryDisplayConfig calls
WS_EX_TOOLWINDOW, WS_EX_APPWINDOW = 0x80, 0x40000
GWL_EXSTYLE, GW_OWNER = -20, 4
DWMWA_CLOAKED = 14
# DWM_THUMBNAIL_PROPERTIES flags
DWM_TNP_RECTDESTINATION, DWM_TNP_OPACITY, DWM_TNP_VISIBLE, DWM_TNP_SOURCECLIENTAREAONLY = 0x1, 0x4, 0x8, 0x10
SKIP_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}


# -- pure helpers (tested everywhere)

def fit(src_w, src_h, dst_w, dst_h):
    """The largest rectangle with the source's shape that fits the destination, centred: (x, y, w, h).
    A wide window gets bars above and below, a tall one bars at the sides, as GNOME Network Displays
    does on Linux."""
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


def output_technology(reported, adapter_path):
    """What a display really is. A TV connected through the Cast panel can be reported as plain HDMI (seen
    with a Samsung TV on Windows 11), but its adapter is always Windows' Wi-Fi Direct Miracast one, whose
    device path reads like \\\\?\\SWD#WiFiDirect#<address>#Miracast#{...}: that makes it MIRACAST."""
    return MIRACAST if "#miracast#" in adapter_path.lower() else reported


def tv_state(paths):
    """From the active display paths [(gdi_name, output_technology, source)], where the TV is:
    ("extended", gdi_name) when it's a display of its own, ("cloned", None) when it shows the same picture
    as another display (Duplicate), or (None, None) when no Miracast display is connected."""
    for gdi, tech, source in paths:
        if tech != MIRACAST:
            continue
        shared = any(t != MIRACAST and (s == source or (gdi and g == gdi)) for g, t, s in paths)
        return ("cloned", None) if shared else ("extended", gdi)
    return None, None


def _check(hr, what):
    """Raises OSError for a failed HRESULT."""
    if hr < 0:
        raise OSError(f"Windows couldn't {what} (DWM error {hr & 0xFFFFFFFF:#x})")


def _enumerate(what, enum, callback_type, visit, *args):
    """Runs an Enum*Windows/Monitors call. An exception in the callback would otherwise only be printed
    by ctypes (nowhere, under pythonw) and end the enumeration early: it's raised here instead."""
    errors = []

    def guarded(*a):
        try:
            visit(*a)
        except Exception as e:  # noqa: BLE001 - re-raised below, after Windows' enumeration returns
            errors.append(e)
            return False
        return True
    enum(*args[:-1], callback_type(guarded), args[-1])
    if errors:
        raise OSError(f"Couldn't list the {what}: {errors[0]}") from errors[0]


# -- Win32 (Windows only)

@functools.cache
def _user32():
    u = ctypes.windll.user32  # pyright: ignore[reportAttributeAccessIssue] - Windows only
    u.GetWindowTextLengthW.argtypes = [w.HWND]
    u.GetWindowTextW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
    u.GetClassNameW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
    u.IsWindowVisible.argtypes = u.IsWindow.argtypes = u.IsIconic.argtypes = [w.HWND]
    u.GetWindow.argtypes, u.GetWindow.restype = [w.HWND, w.UINT], w.HWND
    u.GetWindowThreadProcessId.argtypes = [w.HWND, ctypes.POINTER(w.DWORD)]
    u.GetClientRect.argtypes = [w.HWND, ctypes.POINTER(w.RECT)]
    u.GetMonitorInfoW.argtypes = [w.HMONITOR, ctypes.c_void_p]
    # 32-bit user32 has no GetWindowLongPtrW (it's a macro for GetWindowLongW there)
    long_ptr = getattr(u, "GetWindowLongPtrW", None) or u.GetWindowLongW
    long_ptr.argtypes, long_ptr.restype = [w.HWND, ctypes.c_int], ctypes.c_ssize_t
    return u


def _window_long(hwnd, index):
    u = _user32()
    return (getattr(u, "GetWindowLongPtrW", None) or u.GetWindowLongW)(hwnd, index)


@functools.cache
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


def window_pid(hwnd):
    """The process a window belongs to (0 once it's gone): tells a window from a later one given the same
    handle."""
    pid = w.DWORD(0)
    _user32().GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def list_windows():
    """[(hwnd, title)] of the windows that could be mirrored, in Z order (the one in front first)."""
    u, d = _user32(), _dwmapi()
    found = []

    def visit(hwnd, _):
        if not u.IsWindowVisible(hwnd):
            return
        cls = ctypes.create_unicode_buffer(256)
        u.GetClassNameW(hwnd, cls, 256)
        cloaked = ctypes.c_int(0)
        d.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
        title = window_title(hwnd)
        if pickable(title, cls.value, _window_long(hwnd, GWL_EXSTYLE), bool(u.GetWindow(hwnd, GW_OWNER)),
                    bool(cloaked.value), window_pid(hwnd) == os.getpid()):
            found.append((int(hwnd), title))
    _enumerate("windows", u.EnumWindows, ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM), visit, 0)
    return found


def is_window(hwnd):
    return bool(_user32().IsWindow(hwnd))


def is_minimized(hwnd):
    return bool(_user32().IsIconic(hwnd))


def client_size(hwnd):
    """The inside size of a window (the viewer) in physical pixels, which a thumbnail's destination
    rectangle is measured in. Qt makes the process per-monitor DPI aware, so these are real pixels."""
    r = w.RECT()
    _user32().GetClientRect(hwnd, ctypes.byref(r))
    return r.right - r.left, r.bottom - r.top


class ThumbnailProperties(ctypes.Structure):  # DWM_THUMBNAIL_PROPERTIES, naturally aligned (48 bytes)
    # Not packed: with _pack_ = 1, DWM read fVisible from the wrong bytes, and a copy hidden while its window
    # was minimized never showed again (tried on Windows 11).
    _fields_ = [("dwFlags", w.DWORD), ("rcDestination", w.RECT), ("rcSource", w.RECT),
                ("opacity", ctypes.c_ubyte), ("fVisible", w.BOOL), ("fSourceClientAreaOnly", w.BOOL)]


class Thumbnail:
    """A live copy of the window `source`, drawn by the compositor inside the window `dest`. Each call
    raises OSError if Windows refuses it, and after close() there's nothing left to call."""

    def __init__(self, dest, source):
        self.source, self.handle = source, ctypes.c_void_p()
        _check(_dwmapi().DwmRegisterThumbnail(dest, source, ctypes.byref(self.handle)), "show that window")

    def _live(self):
        if not self.handle.value:
            raise OSError("The window's copy was already closed")
        return self.handle

    def source_size(self):
        """The whole source window's size, frame included (what's copied), in physical pixels."""
        size, handle = w.SIZE(), self._live()
        _check(_dwmapi().DwmQueryThumbnailSourceSize(handle, ctypes.byref(size)), "measure that window")
        return size.cx, size.cy

    def place(self, x, y, width, height):
        """Draws it at that rectangle of the destination window (physical pixels)."""
        p = ThumbnailProperties(dwFlags=DWM_TNP_RECTDESTINATION | DWM_TNP_OPACITY | DWM_TNP_VISIBLE
                                | DWM_TNP_SOURCECLIENTAREAONLY,
                                rcDestination=w.RECT(x, y, x + width, y + height), opacity=255, fVisible=True,
                                fSourceClientAreaOnly=False)
        _check(_dwmapi().DwmUpdateThumbnailProperties(self._live(), ctypes.byref(p)), "draw that window")

    def hide(self):
        p = ThumbnailProperties(dwFlags=DWM_TNP_VISIBLE, fVisible=False)
        _check(_dwmapi().DwmUpdateThumbnailProperties(self._live(), ctypes.byref(p)), "hide that window")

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


class _AdapterName(ctypes.Structure):  # DISPLAYCONFIG_ADAPTER_NAME
    _fields_ = [("type", ctypes.c_uint32), ("size", ctypes.c_uint32), ("adapterId", _LUID),
                ("id", ctypes.c_uint32), ("adapterDevicePath", ctypes.c_wchar * 128)]


def _adapter_path(u, adapter_id):
    """The device path of the graphics adapter driving a display, or "" if Windows won't say."""
    name = _AdapterName(type=4, size=ctypes.sizeof(_AdapterName), adapterId=adapter_id)  # ..._GET_ADAPTER_NAME
    return name.adapterDevicePath if not u.DisplayConfigGetDeviceInfo(ctypes.byref(name)) else ""


def display_paths():
    """The active display paths as [(gdi_name, output_technology, source)]: gdi_name is like
    \\\\.\\DISPLAY3 ("" if Windows wouldn't name it), and paths with the same source show the same
    picture. Raises OSError if Windows won't say."""
    u = ctypes.windll.user32  # pyright: ignore[reportAttributeAccessIssue] - Windows only
    for _ in range(3):  # the displays can change between the two calls (a TV connecting, say): ask again
        n_paths, n_modes = ctypes.c_uint32(), ctypes.c_uint32()
        err = u.GetDisplayConfigBufferSizes(QDC_ONLY_ACTIVE_PATHS, ctypes.byref(n_paths), ctypes.byref(n_modes))
        if err:
            raise OSError(f"Windows couldn't list the displays (error {err})")
        paths, modes = (_Path * n_paths.value)(), (_Mode * n_modes.value)()
        err = u.QueryDisplayConfig(QDC_ONLY_ACTIVE_PATHS, ctypes.byref(n_paths), paths, ctypes.byref(n_modes),
                                   modes, None)
        if err != ERROR_INSUFFICIENT_BUFFER:
            break
    if err:
        raise OSError(f"Windows couldn't list the displays (error {err})")
    out = []
    for p in paths[:n_paths.value]:
        src = p.sourceInfo
        name = _SourceName(type=1, size=ctypes.sizeof(_SourceName), adapterId=src.adapterId, id=src.id)
        gdi = name.viewGdiDeviceName if not u.DisplayConfigGetDeviceInfo(ctypes.byref(name)) else ""
        tech = output_technology(p.targetInfo.outputTechnology, _adapter_path(u, p.targetInfo.adapterId))
        out.append((gdi, tech, (src.adapterId.LowPart, src.adapterId.HighPart, src.id)))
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
    u = _user32()
    found = []

    def visit(mon, _dc, _rect, _):
        info = _MonitorInfo(cbSize=ctypes.sizeof(_MonitorInfo))
        if u.GetMonitorInfoW(mon, ctypes.byref(info)) and info.szDevice == gdi_name:
            found.append((info.rcMonitor.left, info.rcMonitor.top))
    _enumerate("displays", u.EnumDisplayMonitors, ctypes.WINFUNCTYPE(w.BOOL, w.HMONITOR, w.HDC, ctypes.POINTER(w.RECT),
                                                         w.LPARAM), visit, None, None, 0)
    return found[0] if found else None


def extend_displays():
    """Switches Windows to Extend (Win+P), so the TV becomes a display of its own instead of a copy of
    this screen. The other displays are left as they are when they already extend the desktop. Raises
    OSError if DisplaySwitch.exe can't be started."""
    exe = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "DisplaySwitch.exe"
    subprocess.Popen([str(exe), "/extend"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))  # nosec B603
