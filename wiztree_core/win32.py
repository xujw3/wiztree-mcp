"""Windows API helpers: elevation, PE version, compat layers, drives, and live GUI state."""

from __future__ import annotations

import contextlib
import ctypes
import functools
import os
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from ctypes import wintypes
from dataclasses import dataclass

from .utils import norm_path

# Win32 window message constants for reading WizTree's TfrmWizTreeMain state.
_WM_GETTEXT = 0x000D
_WM_GETTEXTLENGTH = 0x000E
_SB_GETTEXTLENGTHW = 0x040C
_SB_GETTEXTW = 0x040D
_CB_GETCOUNT = 0x0146
_CB_GETLBTEXT = 0x0148
_CB_GETLBTEXTLEN = 0x0149
_SMTO_ABORTIFHUNG = 0x0002

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SEM_FAILCRITICALERRORS = 0x0001

_MAIN_WINDOW_CLASS = "TfrmWizTreeMain"
_TITLE_TARGET = re.compile(r"^\[(?P<target>.+?)\]\s*-\s*WizTree", re.IGNORECASE)
_DRIVE_ITEM = re.compile(r"^\[[A-Za-z]:\]")

_ENUM_PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

_DRIVE_TYPES = {
    0: "unknown",
    1: "no root dir",
    2: "removable",
    3: "local",
    4: "network",
    5: "CD-ROM",
    6: "RAM disk",
}


def is_elevated() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001 - any failure means "assume not elevated"
        return False


class _FixedFileInfo(ctypes.Structure):
    _fields_ = [
        ("dwSignature", ctypes.c_uint32),
        ("dwStrucVersion", ctypes.c_uint32),
        ("dwFileVersionMS", ctypes.c_uint32),
        ("dwFileVersionLS", ctypes.c_uint32),
        ("dwProductVersionMS", ctypes.c_uint32),
        ("dwProductVersionLS", ctypes.c_uint32),
        ("dwFileFlagsMask", ctypes.c_uint32),
        ("dwFileFlags", ctypes.c_uint32),
        ("dwFileOS", ctypes.c_uint32),
        ("dwFileType", ctypes.c_uint32),
        ("dwFileSubtype", ctypes.c_uint32),
        ("dwFileDateMS", ctypes.c_uint32),
        ("dwFileDateLS", ctypes.c_uint32),
    ]


def file_version(path: str) -> str | None:
    """Read the PE version resource, so wiztree_info can report it."""
    try:
        version_dll = ctypes.WinDLL("version")
        size = version_dll.GetFileVersionInfoSizeW(path, None)
        if not size:
            return None
        buffer = ctypes.create_string_buffer(size)
        if not version_dll.GetFileVersionInfoW(path, 0, size, buffer):
            return None
        block = ctypes.c_void_p()
        length = ctypes.c_uint()
        if not version_dll.VerQueryValueW(
            buffer, "\\", ctypes.byref(block), ctypes.byref(length)
        ):
            return None
        info = ctypes.cast(block, ctypes.POINTER(_FixedFileInfo)).contents
        return (
            f"{info.dwFileVersionMS >> 16}.{info.dwFileVersionMS & 0xFFFF}."
            f"{info.dwFileVersionLS >> 16}.{info.dwFileVersionLS & 0xFFFF}"
        )
    except Exception:  # noqa: BLE001
        return None


def has_runasadmin_compat_layer(exe_path: str) -> bool:
    """True when Windows AppCompatFlags marks `exe_path` with RUNASADMIN."""
    try:
        import winreg
    except ImportError:
        return False
    target = os.path.normcase(os.path.normpath(exe_path))
    subkey = r"Software\Microsoft\Windows NT\CurrentVersion\AppCompatFlags\Layers"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, subkey) as key:
                index = 0
                while True:
                    try:
                        value_name, value_data, _ = winreg.EnumValue(key, index)
                    except OSError:
                        break
                    index += 1
                    if os.path.normcase(os.path.normpath(value_name)) == target:
                        if "RUNASADMIN" in str(value_data).upper():
                            return True
        except OSError:
            continue
    return False


@functools.lru_cache(maxsize=1)
def _win32():
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SendMessageTimeoutW.argtypes = [
        wintypes.HWND,
        ctypes.c_uint,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_uint,
        ctypes.c_uint,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    user32.SendMessageTimeoutW.restype = ctypes.c_size_t
    return user32


def _send(user32, hwnd, message, wparam=0, lparam=None, timeout_ms=1500) -> int | None:
    """SendMessage that gives up instead of hanging on a busy WizTree."""
    result = ctypes.c_size_t()
    ok = user32.SendMessageTimeoutW(
        hwnd, message, wparam, lparam, _SMTO_ABORTIFHUNG, timeout_ms, ctypes.byref(result)
    )
    return None if ok == 0 else result.value


def _control_text(user32, hwnd, length: int | None = None) -> str:
    if length is None:
        length = _send(user32, hwnd, _WM_GETTEXTLENGTH)
    if not length:
        return ""
    buffer = ctypes.create_unicode_buffer(length + 1)
    if _send(user32, hwnd, _WM_GETTEXT, length + 1, ctypes.cast(buffer, ctypes.c_void_p)) is None:
        return ""
    return buffer.value


def _class_name(user32, hwnd) -> str:
    buffer = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buffer, 256)
    return buffer.value


def _combo_items(user32, hwnd) -> list[str]:
    count = _send(user32, hwnd, _CB_GETCOUNT) or 0
    items = []
    for index in range(min(count, 32)):
        length = _send(user32, hwnd, _CB_GETLBTEXTLEN, index)
        if not length or length > 4096:
            continue
        buffer = ctypes.create_unicode_buffer(length + 1)
        if _send(user32, hwnd, _CB_GETLBTEXT, index, ctypes.cast(buffer, ctypes.c_void_p)) is None:
            continue
        items.append(buffer.value)
    return items


def _query_process_image(pid: int) -> str | None:
    if not pid:
        return None
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        size = wintypes.DWORD(32768)
        buf = ctypes.create_unicode_buffer(size.value)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value
        return None
    finally:
        kernel32.CloseHandle(handle)


def _wiztree_hwnds(user32) -> list[int]:
    windows: list[int] = []

    def collect(hwnd, _):
        if user32.IsWindowVisible(hwnd):
            buffer = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, buffer, 256)
            if buffer.value == _MAIN_WINDOW_CLASS:
                windows.append(hwnd)
        return True

    user32.EnumWindows(_ENUM_PROC(collect), 0)
    return windows


def find_running_wiztree_exe() -> str | None:
    """Return the image path of a running WizTree GUI process, if any."""
    try:
        user32 = _win32()
        for hwnd in _wiztree_hwnds(user32):
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            image = _query_process_image(pid.value)
            if image and os.path.isfile(image):
                return image
    except Exception:  # noqa: BLE001
        return None
    return None


@dataclass
class GuiInstance:
    pid: int
    hwnd: int
    title: str
    target: str | None
    drive_selection: str
    drive_choices: list[str]
    tabs: list[str]
    status: str
    responding: bool


def find_gui_instances() -> list[GuiInstance]:
    """Report every visible WizTree main window and what it points at."""
    user32 = _win32()
    windows = _wiztree_hwnds(user32)

    instances: list[GuiInstance] = []
    for hwnd in windows:
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))

        title_len = _send(user32, hwnd, _WM_GETTEXTLENGTH)
        responding = title_len is not None
        if not responding:
            instances.append(
                GuiInstance(
                    pid=pid.value,
                    hwnd=hwnd,
                    title="",
                    target=None,
                    drive_selection="",
                    drive_choices=[],
                    tabs=[],
                    status="",
                    responding=False,
                )
            )
            continue

        title = _control_text(user32, hwnd, length=title_len)
        target = None
        match = _TITLE_TARGET.match(title)
        if match:
            raw_target = match.group("target").strip()
            if raw_target.lower() not in {"multiple", "mft file", "csv file"}:
                with contextlib.suppress(ValueError):
                    candidate = norm_path(raw_target)
                    # Avoid mistaking bare non-path labels for relative paths under cwd.
                    if (
                        raw_target.startswith("\\\\")
                        or (len(raw_target) >= 2 and raw_target[1] == ":")
                        or os.path.exists(candidate)
                    ):
                        target = candidate

        children: list[int] = []

        def gather(child, _):
            children.append(child)
            return True

        user32.EnumChildWindows(hwnd, _ENUM_PROC(gather), 0)

        drive_selection = ""
        drive_choices: list[str] = []
        tabs: list[str] = []
        status_parts: list[str] = []
        for child in children:
            cls = _class_name(user32, child)
            if cls == "TComboBox":
                items = _combo_items(user32, child)
                if any(_DRIVE_ITEM.match(item) for item in items):
                    drive_choices = items
                    drive_selection = _control_text(user32, child)
            elif cls == "TTabSheet":
                text = _control_text(user32, child)
                if text:
                    tabs.append(text)
            elif cls == "TStatusBar":
                for part in range(4):
                    length = _send(user32, child, _SB_GETTEXTLENGTHW, part)
                    if not length:
                        continue
                    length &= 0xFFFF
                    buffer = ctypes.create_unicode_buffer(length + 1)
                    if _send(user32, child, _SB_GETTEXTW, part, ctypes.cast(buffer, ctypes.c_void_p)) is None:
                        continue
                    if buffer.value:
                        status_parts.append(buffer.value)

        instances.append(
            GuiInstance(
                pid=pid.value,
                hwnd=hwnd,
                title=title,
                target=target,
                drive_selection=drive_selection,
                drive_choices=drive_choices,
                tabs=tabs,
                status=" | ".join(status_parts),
                responding=True,
            )
        )
    return instances


@dataclass
class DriveEntry:
    letter: str
    label: str
    filesystem: str
    kind: str
    capacity: int
    used: int
    free: int


def _probe_drive_details(root: str) -> tuple[str, str, int, int, int]:
    kernel32 = ctypes.windll.kernel32
    old_mode = wintypes.DWORD()
    has_set_thread_mode = hasattr(kernel32, "SetThreadErrorMode")
    if has_set_thread_mode:
        kernel32.SetThreadErrorMode(_SEM_FAILCRITICALERRORS, ctypes.byref(old_mode))
    try:
        label_buf = ctypes.create_unicode_buffer(261)
        fs_buf = ctypes.create_unicode_buffer(261)
        label = fs = ""
        if kernel32.GetVolumeInformationW(
            root, label_buf, len(label_buf), None, None, None, fs_buf, len(fs_buf)
        ):
            label, fs = label_buf.value, fs_buf.value
        capacity = used = free = 0
        with contextlib.suppress(OSError):
            usage = shutil.disk_usage(root)
            capacity, used, free = usage.total, usage.used, usage.free
        return label, fs, capacity, used, free
    finally:
        if has_set_thread_mode:
            kernel32.SetThreadErrorMode(old_mode.value, None)


def list_logical_drives(*, probe_timeout: float = 2.0) -> list[DriveEntry]:
    kernel32 = ctypes.windll.kernel32
    buffer = ctypes.create_unicode_buffer(512)
    written = kernel32.GetLogicalDriveStringsW(len(buffer), buffer)
    roots = [r for r in buffer[:written].split("\0") if r]

    old_mode = wintypes.DWORD()
    has_set_thread_mode = hasattr(kernel32, "SetThreadErrorMode")
    if has_set_thread_mode:
        kernel32.SetThreadErrorMode(_SEM_FAILCRITICALERRORS, ctypes.byref(old_mode))
    try:
        drives: list[DriveEntry] = []
        slow_roots: list[tuple[int, str, str]] = []
        for root in roots:
            kind = _DRIVE_TYPES.get(kernel32.GetDriveTypeW(root), "unknown")
            if kind in ("network", "CD-ROM"):
                idx = len(drives)
                drives.append(DriveEntry(root.rstrip("\\"), "", "", kind, 0, 0, 0))
                slow_roots.append((idx, root, kind))
                continue
            label, fs, capacity, used, free = _probe_drive_details(root)
            drives.append(DriveEntry(root.rstrip("\\"), label, fs, kind, capacity, used, free))

        if slow_roots:
            # Daemon-like non-blocking wait so offline SMB shares cannot stall the server.
            pool = ThreadPoolExecutor(max_workers=min(4, len(slow_roots)))
            try:
                futures = [(idx, root, kind, pool.submit(_probe_drive_details, root)) for idx, root, kind in slow_roots]
                for idx, root, kind, future in futures:
                    try:
                        label, fs, capacity, used, free = future.result(timeout=probe_timeout)
                        drives[idx] = DriveEntry(root.rstrip("\\"), label, fs, kind, capacity, used, free)
                    except (FuturesTimeoutError, OSError):
                        drives[idx] = DriveEntry(root.rstrip("\\"), "(unreachable)", "", kind, 0, 0, 0)
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
        return drives
    finally:
        if has_set_thread_mode:
            kernel32.SetThreadErrorMode(old_mode.value, None)
