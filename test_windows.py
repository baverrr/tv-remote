"""Tests for the Windows code paths: the config folder, mirroring through Windows' Cast panel, the error
message box, saving while Windows holds the file, revoking a cast file that's still being sent, and the
two helpers install.ps1 runs (tools/patch_pyatv.py and tools/make_icon.py). They run everywhere: the
Windows APIs are faked, so Linux CI checks these paths too, and the Windows job checks them for real
where it can (the instance pipe, in test_gui.py).
"""

import ctypes
import json
import shutil
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import cast
import tv_remote as core
import winmirror

TOOLS = Path(__file__).resolve().parent / "tools"
sys.path.insert(0, str(TOOLS))


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(core, "WINDOWS", True)


@pytest.fixture
def user32(monkeypatch):
    """ctypes.windll.user32, recording each call as (name, args)."""
    calls = []

    class User32:
        def __getattr__(self, name):
            return lambda *args: calls.append((name, args))
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=User32()), raising=False)
    return calls


def test_the_config_lives_in_appdata_on_windows(windows, monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    assert core.config_dir() == tmp_path / "Roaming" / "tv-remote"


def test_the_config_follows_xdg_elsewhere(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "WINDOWS", False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert core.config_dir() == tmp_path / "tv-remote"
    monkeypatch.setenv("XDG_CONFIG_HOME", "")  # empty counts as unset (XDG spec)
    assert core.config_dir() == Path.home() / ".config" / "tv-remote"


def test_mirroring_on_windows_opens_the_cast_panel(windows, user32):
    core.start_mirroring()
    win, k, up = 0x5B, 0x4B, 0x0002
    assert user32 == [("keybd_event", (win, 0, 0, 0)), ("keybd_event", (k, 0, 0, 0)),
                      ("keybd_event", (k, 0, up, 0)), ("keybd_event", (win, 0, up, 0))]  # Win+K


def test_a_fatal_error_on_windows_is_a_message_box(windows, user32):
    with pytest.raises(SystemExit, match="broken"):
        core.fatal("broken")
    assert user32 == [("MessageBoxW", (None, "broken", core.APP_NAME, 0x10))]


def test_saving_waits_out_windows_holding_the_file(windows, monkeypatch, tmp_path):
    monkeypatch.setattr(core, "CONFIG", tmp_path / "config.json")
    monkeypatch.setattr(core.time, "sleep", lambda s: None)
    real, tries = Path.replace, []

    def busy(self, target):
        tries.append(target)
        if len(tries) < 3:
            raise PermissionError("in use by another process")
        return real(self, target)
    monkeypatch.setattr(Path, "replace", busy)
    core.save_config({"token": "secret"})
    assert len(tries) == 3 and json.loads(core.CONFIG.read_text(encoding="utf-8")) == {"token": "secret"}


def test_saving_gives_up_if_the_file_stays_held(windows, monkeypatch, tmp_path):
    monkeypatch.setattr(core, "CONFIG", tmp_path / "config.json")
    monkeypatch.setattr(core.time, "sleep", lambda s: None)

    def busy(self, target):
        raise PermissionError("in use by another process")
    monkeypatch.setattr(Path, "replace", busy)
    with pytest.raises(PermissionError):
        core.save_config({})


def test_a_converted_photo_still_being_sent_is_deleted_later(tmp_path, monkeypatch):
    jpg = tmp_path / "abc.jpg"
    jpg.write_bytes(b"x")
    server: Any = SimpleNamespace(lock=threading.Lock(), files={"t": (jpg, "image/jpeg")}, read_error="old",
                             leftovers=[], tmp=tmp_path)
    real = Path.unlink

    def held(self, missing_ok=False):
        raise PermissionError("being sent")
    monkeypatch.setattr(Path, "unlink", held)
    cast.MediaServer.revoke(server)  # Windows won't delete it while the TV downloads it
    assert server.files == {} and server.read_error is None and server.leftovers == [jpg] and jpg.exists()
    monkeypatch.setattr(Path, "unlink", real)
    cast.MediaServer.revoke(server)
    assert server.leftovers == [] and not jpg.exists()


# -- install.ps1's helpers


@pytest.fixture
def site(tmp_path):
    """A copy of the installed (unpatched) pyatv, to patch."""
    pyatv = pytest.importorskip("pyatv")
    src = Path(pyatv.__file__).parent
    shutil.copytree(src, tmp_path / "pyatv", ignore=shutil.ignore_patterns("__pycache__"))
    if (tmp_path / "pyatv" / "support" / "http.py").read_text(encoding="utf-8").count("def decode_plist_body"):
        pytest.skip("this pyatv already has the AirPlay fix")
    return tmp_path


def test_the_pyatv_patch_applies_once(site, capsys):
    pytest.importorskip("patch_ng")
    import patch_pyatv
    assert patch_pyatv.main([str(site)]) == 0
    assert "patched for AirPlay casting" in capsys.readouterr().out
    assert patch_pyatv.is_patched(site)
    assert patch_pyatv.apply(site) == "already"
    assert not list(site.rglob("*.orig"))


def test_a_pyatv_the_patch_doesnt_fit_is_left_as_it_was(site, capsys):
    pytest.importorskip("patch_ng")
    import patch_pyatv
    drifted = site / "pyatv" / "protocols" / "raop" / "protocols" / "airplayv2.py"
    drifted.write_text(drifted.read_text(encoding="utf-8").replace("import", "imp0rt"), encoding="utf-8")
    before = {p: p.read_bytes() for p in site.rglob("*.py")}
    assert patch_pyatv.main([str(site)]) == 1
    assert "casting to an Apple TV stays off" in capsys.readouterr().err
    assert {p: p.read_bytes() for p in site.rglob("*.py")} == before  # every file put back


def test_the_icon_has_every_windows_size(tmp_path):
    pytest.importorskip("PySide6.QtSvg")
    import make_icon
    from PySide6.QtWidgets import QApplication

    out = tmp_path / "tv-remote.ico"
    app = QApplication.instance()
    if app is None:
        make_icon.main([str(out)])
    else:  # pytest-qt's QApplication is already running: render with it
        out.write_bytes(make_icon.ico([make_icon.render(s) for s in make_icon.SIZES]))
    data = out.read_bytes()
    assert data[:4] == b"\0\0\1\0" and int.from_bytes(data[4:6], "little") == len(make_icon.SIZES)
    sides = [data[6 + 16 * i] or 256 for i in range(len(make_icon.SIZES))]
    assert sides == list(make_icon.SIZES)
    first = int.from_bytes(data[6 + 12:6 + 16], "little")
    assert data[first:first + 8] == b"\x89PNG\r\n\x1a\n"


def test_stylesheet_icon_paths_survive_windows_backslashes(monkeypatch):
    pytest.importorskip("PySide6.QtWidgets")
    from pathlib import PureWindowsPath

    import remote_qt as rq
    monkeypatch.setattr(rq, "ICONS", PureWindowsPath(r"C:\Users\someone\tv-remote\icons"))
    urls = [u for u in rq.stylesheet().split("url(")[1:]]
    assert urls and all(u.startswith("C:/Users/someone/tv-remote/icons/") for u in urls)  # QSS eats "\"


# -- one window to the TV: winmirror.py's pure parts (test_gui.py runs the flow with its Win32 calls faked)


def test_a_window_is_scaled_to_fit_the_tv_with_bars():
    assert winmirror.fit(1920, 1080, 1920, 1080) == (0, 0, 1920, 1080)  # 16:9 fills the TV
    assert winmirror.fit(1000, 700, 1920, 1080) == (188, 0, 1543, 1080)  # narrower: bars at the sides
    assert winmirror.fit(2560, 1080, 1920, 1080) == (0, 135, 1920, 810)  # wider: bars above and below
    assert winmirror.fit(960, 540, 1920, 1080) == (0, 0, 1920, 1080)  # small windows are scaled up
    assert winmirror.fit(0, 0, 1920, 1080) == (0, 0, 0, 0)  # no picture yet


@pytest.mark.parametrize("title, cls, ex, owned, cloaked, ours, listed", [
    ("Video - Brave", "Chrome_WidgetWin_1", 0x100, False, False, False, True),
    ("", "Chrome_WidgetWin_1", 0x100, False, False, False, False),  # untitled helper windows
    ("Clock.ini", "RainmeterMeterWindow", 0x80080, False, False, False, False),  # tool windows
    ("Settings", "ApplicationFrameWindow", 0x200100, False, True, False, False),  # cloaked (suspended apps)
    ("Find", "#32770", 0x100, True, False, False, False),  # owned dialogs belong to their window
    ("Player", "MainWnd", 0x40000, True, False, False, True),  # ...unless they ask for a taskbar button
    ("Program Manager", "Progman", 0, False, False, False, False),  # the desktop
    ("Samsung TV Remote", "Qt6120QWindowIcon", 0x100, False, False, True, False),  # the remote itself
])
def test_the_window_list_is_what_the_taskbar_shows(title, cls, ex, owned, cloaked, ours, listed):
    assert winmirror.pickable(title, cls, ex, owned, cloaked, ours) is listed


def test_the_tv_is_found_as_its_own_display_or_a_copy():
    tv = winmirror.MIRACAST
    laptop, monitor = (r"\\.\DISPLAY1", 0x80000000, "a"), (r"\\.\DISPLAY5", 5, "b")
    assert winmirror.tv_state([laptop, monitor]) == (None, None)
    assert winmirror.tv_state([laptop, monitor, (r"\\.\DISPLAY7", tv, "c")]) == ("extended", r"\\.\DISPLAY7")
    assert winmirror.tv_state([laptop, monitor, (r"\\.\DISPLAY5", tv, "b")]) == ("cloned", None)  # Duplicate
    assert winmirror.tv_state([laptop, monitor, (r"\\.\DISPLAY5", tv, "z")]) == ("cloned", None)  # same display


@pytest.mark.parametrize("reported, adapter, expected", [
    # A Samsung TV connected with Win+K, reported as HDMI (5) on its Wi-Fi Direct Miracast adapter
    (5, r"\\?\SWD#WiFiDirect#tv-address#Miracast#{5b45201d-f2f2-4f3b-85bb-30ff1f953599}", 15),
    (15, "", 15),  # reported as Miracast already
    (5, r"\\?\PCI#VEN_10DE&DEV_28A1&SUBSYS_171E1025&REV_A1#4&2d946887&0&0030#{5b45201d}", 5),  # a real HDMI monitor
    (5, "", 5),  # Windows wouldn't name the adapter
])
def test_a_tv_cast_with_win_k_is_miracast_whatever_windows_calls_it(reported, adapter, expected):
    assert winmirror.output_technology(reported, adapter) == expected


def test_the_adapter_path_is_asked_for_each_display(monkeypatch):
    def device_info(ref):
        info = ref._obj
        if info.type == 4:  # DISPLAYCONFIG_DEVICE_INFO_GET_ADAPTER_NAME
            info.adapterDevicePath = r"\\?\SWD#WiFiDirect#tv-address#Miracast#{x}"
        return 0
    assert winmirror._adapter_path(SimpleNamespace(DisplayConfigGetDeviceInfo=device_info),
                                   winmirror._LUID()).endswith("#Miracast#{x}")
    assert winmirror._adapter_path(SimpleNamespace(DisplayConfigGetDeviceInfo=lambda ref: 87), winmirror._LUID()) == ""


def test_extend_runs_windows_own_display_switch(monkeypatch):
    ran = []
    monkeypatch.setenv("SystemRoot", r"C:\Windows")
    monkeypatch.setattr(winmirror.subprocess, "Popen", lambda args, **kw: ran.append(args))
    winmirror.extend_displays()
    assert len(ran) == 1 and ran[0][0].endswith("DisplaySwitch.exe") and ran[0][1:] == ["/extend"]


def test_a_thumbnail_windows_refuses_is_an_error(monkeypatch):
    calls = []

    def register(dest, source, handle):  # E_INVALIDARG, as for a window that's gone
        calls.append((dest, source))
        return -2147024809
    monkeypatch.setattr(winmirror, "_dwmapi", lambda: SimpleNamespace(DwmRegisterThumbnail=register))
    with pytest.raises(OSError, match="0x80070057"):
        winmirror.Thumbnail(1, 2)
    assert calls == [(1, 2)]


# Off Windows, wintypes.LONG (in RECT and LUID) is 8 bytes and c_wchar 4, so every size differs there.
@pytest.mark.skipif(sys.platform != "win32", reason="the structures only have Windows sizes on Windows")
def test_the_win32_structures_have_windows_sizes():
    sizes = {winmirror.ThumbnailProperties: 48,  # DWM_THUMBNAIL_PROPERTIES, naturally aligned
             winmirror._Path: 72, winmirror._Mode: 64,  # DISPLAYCONFIG_PATH_INFO, DISPLAYCONFIG_MODE_INFO
             winmirror._SourceName: 84,  # DISPLAYCONFIG_SOURCE_DEVICE_NAME
             winmirror._AdapterName: 276,  # DISPLAYCONFIG_ADAPTER_NAME
             winmirror._MonitorInfo: 104}  # MONITORINFOEXW
    assert {t: ctypes.sizeof(t) for t in sizes} == sizes
    assert winmirror.ThumbnailProperties.fVisible.offset == 40  # where DWM reads it (checked on Windows 11)


def test_a_closed_thumbnail_refuses_further_calls(monkeypatch):
    unregistered = []
    monkeypatch.setattr(winmirror, "_dwmapi", lambda: SimpleNamespace(
        DwmRegisterThumbnail=lambda dest, source, handle: setattr(handle._obj, "value", 5) or 0,
        DwmUnregisterThumbnail=unregistered.append))
    thumb = winmirror.Thumbnail(1, 2)
    thumb.close()
    thumb.close()  # once is enough
    assert len(unregistered) == 1
    with pytest.raises(OSError, match="already closed"):
        thumb.source_size()


def test_an_error_inside_a_window_listing_isnt_lost():
    seen = []

    def enum(callback, lparam):  # Windows calls back for each window until told to stop
        for hwnd in (1, 2, 3):
            if not callback(hwnd, lparam):
                break
            seen.append(hwnd)

    def visit(hwnd, _):
        if hwnd == 2:
            raise ValueError("bad window")
    with pytest.raises(OSError, match="bad window"):
        winmirror._enumerate("windows", enum, lambda f: f, visit, 0)
    assert seen == [1]  # stopped at the failure, and said so


def test_the_displays_are_asked_again_when_they_change_meanwhile(monkeypatch):
    answers = iter([winmirror.ERROR_INSUFFICIENT_BUFFER, 0])
    user32 = SimpleNamespace(GetDisplayConfigBufferSizes=lambda *a: 0,
                             QueryDisplayConfig=lambda *a: next(answers), DisplayConfigGetDeviceInfo=lambda *a: 0)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=user32), raising=False)
    assert winmirror.display_paths() == []  # (no displays in the fake) and no error
    user32.QueryDisplayConfig = lambda *a: 5  # ERROR_ACCESS_DENIED, e.g. on the secure desktop
    with pytest.raises(OSError, match="error 5"):
        winmirror.display_paths()


def test_a_cast_tv_reported_as_hdmi_is_found_by_its_target_adapter(monkeypatch):
    gpu, wifi = winmirror._LUID(LowPart=7), winmirror._LUID(LowPart=9)  # the PC's adapter, the Miracast one

    def sizes(flags, n_paths, n_modes):
        n_paths._obj.value, n_modes._obj.value = 1, 0
        return 0

    def query(flags, n_paths, paths, n_modes, modes, _):
        p = paths[0]
        p.sourceInfo.adapterId, p.sourceInfo.id = gpu, 1
        p.targetInfo.adapterId, p.targetInfo.outputTechnology = wifi, 5  # HDMI, as Windows said for the TV
        return 0

    def device_info(ref):
        info = ref._obj
        if info.type == 1:  # the source's name
            info.viewGdiDeviceName = r"\\.\DISPLAY8"
        elif info.type == 4 and info.adapterId.LowPart == wifi.LowPart:  # only the target's adapter is Miracast
            info.adapterDevicePath = r"\\?\SWD#WiFiDirect#tv-address#Miracast#{5b45201d}"
        return 0
    user32 = SimpleNamespace(GetDisplayConfigBufferSizes=sizes, QueryDisplayConfig=query,
                             DisplayConfigGetDeviceInfo=device_info)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=user32), raising=False)
    assert winmirror.display_paths() == [(r"\\.\DISPLAY8", winmirror.MIRACAST, (7, 0, 1))]
    assert winmirror.tv_display() == ("extended", r"\\.\DISPLAY8")
