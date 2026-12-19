"""WizTree executable discovery, headless config, CLI builders, and process execution."""

from __future__ import annotations

import contextlib
import ctypes
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

from .utils import WizTreeError, _DRIVE_ONLY
from .win32 import find_running_wiztree_exe, is_elevated

_ROOT_DIR = Path(__file__).resolve().parent.parent
_RUN_LOCK = threading.Lock()
_cached_exe: str | None = None

_HEADLESS_INI = (
    "[frmWizTreeMain]\n"
    "actCheckForUpdates_Checked=FALSE\n"
    "MonitorFileSystemForChanges=0\n"
    "cbDontShowWarning_Checked=TRUE\n"
    "ShowMaxModifiedDate=1\n"
    "unitbase=1024\n"
)


def reset_exe_cache() -> None:
    """Clear the cached WizTree executable path (useful in tests or after install)."""
    global _cached_exe
    _cached_exe = None


def _exe_names() -> tuple[str, str]:
    wide = sys.maxsize > 2**32
    return ("WizTree64.exe", "WizTree.exe") if wide else ("WizTree.exe", "WizTree64.exe")


def _extract_exe_from_command(command: str) -> Path | None:
    text = command.strip()
    if not text:
        return None
    if text.startswith('"'):
        end = text.find('"', 1)
        if end > 1:
            return Path(text[1:end])
    try:
        tokens = shlex.split(text, posix=False)
        if tokens:
            return Path(tokens[0].strip('"'))
    except ValueError:
        pass
    first = text.split(" ", 1)[0].strip('"')
    return Path(first) if first else None


def _registry_candidates() -> Iterator[Path]:
    try:
        import winreg
    except ImportError:
        return

    names = _exe_names()
    uninstall_roots = (
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    )
    for hive, subkey in uninstall_roots:
        try:
            with winreg.OpenKey(hive, subkey) as root:
                index = 0
                while True:
                    try:
                        child_name = winreg.EnumKey(root, index)
                    except OSError:
                        break
                    index += 1
                    try:
                        with winreg.OpenKey(root, child_name) as item:
                            display_name = ""
                            with contextlib.suppress(OSError):
                                display_name = str(winreg.QueryValueEx(item, "DisplayName")[0])
                            if "wiztree" not in display_name.lower():
                                continue
                            with contextlib.suppress(OSError):
                                install_loc = str(winreg.QueryValueEx(item, "InstallLocation")[0]).strip().strip('"')
                                if install_loc:
                                    base = Path(install_loc)
                                    for name in names:
                                        yield base / name
                            with contextlib.suppress(OSError):
                                icon = str(winreg.QueryValueEx(item, "DisplayIcon")[0]).strip()
                                if icon:
                                    icon_path = _extract_exe_from_command(icon.split(",", 1)[0])
                                    if icon_path:
                                        yield icon_path
                                        for name in names:
                                            yield icon_path.parent / name
                    except OSError:
                        continue
        except OSError:
            continue

    # WizTree installer registers .MFT file association pointing to the installed binary.
    for hive, subkey in (
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Classes\WizTreeMFT\shell\open\command"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Classes\WizTreeMFT\shell\open\command"),
    ):
        with contextlib.suppress(OSError):
            with winreg.OpenKey(hive, subkey) as key:
                cmd = str(winreg.QueryValueEx(key, "")[0])
                extracted = _extract_exe_from_command(cmd)
                if extracted:
                    yield extracted
                    for name in names:
                        yield extracted.parent / name

    for name in names:
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            with contextlib.suppress(OSError):
                with winreg.OpenKey(
                    hive, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{name}"
                ) as key:
                    val = str(winreg.QueryValueEx(key, "")[0]).strip().strip('"')
                    if val:
                        yield Path(val)


def _candidate_paths() -> Iterator[Path]:
    # 1. Explicit env exe
    env_exe = os.environ.get("WIZTREE_EXE")
    if env_exe:
        yield Path(env_exe)

    names = _exe_names()

    # 2. Explicit env dir
    env_dir = os.environ.get("WIZTREE_DIR")
    if env_dir:
        base = Path(env_dir)
        for name in names:
            yield base / name

    # 3. Portable layout (this repo may live inside <wiztree-portable>/wiztree-mcp)
    directories: list[Path] = [_ROOT_DIR.parent, _ROOT_DIR, _ROOT_DIR.parent.parent, Path.cwd()]

    # 4. Standard installation directories
    for key in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        base = os.environ.get(key)
        if base:
            directories.append(Path(base) / "WizTree")
    local = os.environ.get("LOCALAPPDATA")
    if local:
        directories.append(Path(local) / "Programs" / "WizTree")

    for directory in directories:
        for name in names:
            yield directory / name

    # 5 & 6. Windows Registry (Uninstall keys, WizTreeMFT association, App Paths)
    yield from _registry_candidates()

    # 7. PATH lookup
    for name in names:
        found = shutil.which(name)
        if found:
            yield Path(found)

    # 8. Common package manager directories (Scoop, Chocolatey, WinGet)
    profile = os.environ.get("USERPROFILE")
    if profile:
        scoop_dir = Path(profile) / "scoop" / "apps" / "wiztree" / "current"
        for name in names:
            yield scoop_dir / name
    program_data = os.environ.get("ProgramData")
    if program_data:
        choco_dir = Path(program_data) / "chocolatey" / "lib" / "wiztree" / "tools"
        for name in names:
            yield choco_dir / name
    if local:
        winget_links = Path(local) / "Microsoft" / "WinGet" / "Links"
        for name in names:
            yield winget_links / name

    # 9. Currently running WizTree GUI process
    running = find_running_wiztree_exe()
    if running:
        yield Path(running)


def resolve_wiztree_exe() -> str:
    global _cached_exe
    if _cached_exe:
        return _cached_exe
    for candidate in _candidate_paths():
        with contextlib.suppress(OSError):
            if candidate.is_file():
                _cached_exe = str(candidate)
                return _cached_exe
    raise WizTreeError(
        "WizTree executable not found. Set the WIZTREE_EXE environment variable to the "
        "full path of WizTree64.exe, or WIZTREE_DIR to the folder containing it."
    )


def ensure_headless_config(directory: Path) -> Path:
    """Create an isolated WizTree config directory with headless-friendly defaults."""
    directory.mkdir(parents=True, exist_ok=True)
    ini_path = directory / "WizTree3.ini"
    if not ini_path.exists():
        with contextlib.suppress(OSError):
            ini_path.write_text(_HEADLESS_INI, encoding="utf-8")
    return directory


@dataclass
class RunResult:
    exit_code: int | None
    duration: float
    timed_out: bool


class _ShellExecuteInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("fMask", wintypes.ULONG),
        ("hwnd", wintypes.HWND),
        ("lpVerb", wintypes.LPCWSTR),
        ("lpFile", wintypes.LPCWSTR),
        ("lpParameters", wintypes.LPCWSTR),
        ("lpDirectory", wintypes.LPCWSTR),
        ("nShow", ctypes.c_int),
        ("hInstApp", wintypes.HINSTANCE),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", wintypes.LPCWSTR),
        ("hkeyClass", wintypes.HKEY),
        ("dwHotKey", wintypes.DWORD),
        ("hIcon", wintypes.HANDLE),
        ("hProcess", wintypes.HANDLE),
    ]


def _run_elevated(exe: str, args: list[str], timeout: float) -> int:
    """Keep a handle to the elevated process, not WizTree's short-lived launcher."""
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_ShellExecuteInfo)]
    shell32.ShellExecuteExW.restype = wintypes.BOOL
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    info = _ShellExecuteInfo()
    info.cbSize = ctypes.sizeof(info)
    # NOCLOSEPROCESS | NOASYNC | FLAG_NO_UI: UAC consent is still shown by Windows.
    info.fMask = 0x40 | 0x100 | 0x400
    info.lpVerb = "runas"
    info.lpFile = exe
    info.lpParameters = subprocess.list2cmdline(args)
    info.nShow = 0  # SW_HIDE
    if not shell32.ShellExecuteExW(ctypes.byref(info)):
        error = ctypes.get_last_error()
        if error == 1223:  # ERROR_CANCELLED
            raise RuntimeError("WizTree administrator request was cancelled.")
        raise ctypes.WinError(error)
    if not info.hProcess:
        raise RuntimeError("Windows returned no handle for elevated WizTree.")
    try:
        # The scan timeout starts after Windows finishes the UAC consent dialog.
        status = kernel32.WaitForSingleObject(info.hProcess, int(timeout * 1000))
        if status == 0x102:  # WAIT_TIMEOUT
            if not kernel32.TerminateProcess(info.hProcess, 1):
                raise RuntimeError(
                    "Elevated WizTree timed out and could not be stopped; "
                    "close that scan before retrying."
                )
            kernel32.WaitForSingleObject(info.hProcess, 10000)
            # Never let callers accept a partial export on timeout.
            raise TimeoutError(f"Elevated WizTree scan aborted after {timeout}s.")
        if status != 0:  # WAIT_OBJECT_0
            raise ctypes.WinError(ctypes.get_last_error())
        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(exit_code)):
            raise ctypes.WinError(ctypes.get_last_error())
        if exit_code.value:
            raise RuntimeError(f"Elevated WizTree failed (exit code {exit_code.value}).")
        return exit_code.value
    finally:
        kernel32.CloseHandle(info.hProcess)


def _spawn_non_elevated(
    popen_fn,
    exe: str,
    args: list[str],
    *,
    creation_flags: int,
    close_fds: bool = False,
):
    cmd = [exe, *args]
    kwargs = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "creationflags": creation_flags,
    }
    if close_fds:
        kwargs["close_fds"] = True
    try:
        return popen_fn(cmd, **kwargs)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 740:  # ERROR_ELEVATION_REQUIRED
            raise
        # User may have AppCompatFlags RUNASADMIN set on WizTree64.exe even though
        # its manifest is asInvoker; retry once with __COMPAT_LAYER=RunAsInvoker.
        env = {**os.environ, "__COMPAT_LAYER": "RunAsInvoker"}
        try:
            return popen_fn(cmd, env=env, **kwargs)
        except OSError as retry_exc:
            if getattr(retry_exc, "winerror", None) == 740:
                raise WizTreeError(
                    "WizTree requires elevation (WinError 740). Pass admin=true (triggers UAC), "
                    "run the MCP server elevated, or uncheck 'Run as administrator' on WizTree64.exe."
                ) from retry_exc
            raise


def run_wiztree(
    args: list[str],
    timeout: float,
    *,
    resolve_exe: Callable[[], str] | None = None,
    elevated_check: Callable[[], bool] | None = None,
    elevated_runner: Callable[[str, list[str], float], int] | None = None,
    popen_fn=None,
    run_fn=None,
    on_tick: Callable[[float], None] | None = None,
) -> RunResult:
    """Run WizTree once, serialised against every other run."""
    exe = (resolve_exe or resolve_wiztree_exe)()
    check_elevated = elevated_check or is_elevated
    run_elevated = elevated_runner or _run_elevated
    popen = popen_fn or subprocess.Popen
    sub_run = run_fn or subprocess.run

    # WizTree documents drive targets as C:, avoiding a quoted trailing backslash.
    if args and _DRIVE_ONLY.fullmatch(args[0]):
        args = [args[0][:2], *args[1:]]

    with _RUN_LOCK:
        started = time.monotonic()
        if "/admin=1" in args and not check_elevated():
            exit_code = run_elevated(exe, args, timeout)
            return RunResult(exit_code, time.monotonic() - started, False)

        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        process = _spawn_non_elevated(popen, exe, args, creation_flags=creation_flags)
        timed_out = False
        try:
            if on_tick is None:
                process.wait(timeout=timeout)
            else:
                deadline = started + timeout
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(cmd=[exe, *args], timeout=timeout)
                    try:
                        process.wait(timeout=min(1.0, remaining))
                        break
                    except subprocess.TimeoutExpired:
                        with contextlib.suppress(Exception):
                            on_tick(time.monotonic() - started)
        except subprocess.TimeoutExpired:
            timed_out = True
            # WizTree is a GUI process; taskkill is more reliable than terminate().
            with contextlib.suppress(Exception):
                sub_run(  # noqa: S603
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    capture_output=True,
                    check=False,
                    creationflags=creation_flags,
                )
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=10)
        return RunResult(process.returncode, time.monotonic() - started, timed_out)


def launch_gui(
    target: str | None,
    *,
    admin: bool = False,
    resolve_exe: Callable[[], str] | None = None,
    elevated_check: Callable[[], bool] | None = None,
    popen_fn=None,
) -> int:
    """Start a WizTree window and return immediately - it stays open for the user."""
    exe = (resolve_exe or resolve_wiztree_exe)()
    check_elevated = elevated_check or is_elevated
    popen = popen_fn or subprocess.Popen

    args: list[str] = []
    if target:
        cli_target = target[:2] if _DRIVE_ONLY.fullmatch(target) else target
        args.append(cli_target)

    if admin and not check_elevated():
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_ShellExecuteInfo)]
        shell32.ShellExecuteExW.restype = wintypes.BOOL
        kernel32.GetProcessId.argtypes = [wintypes.HANDLE]
        kernel32.GetProcessId.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        info = _ShellExecuteInfo()
        info.cbSize = ctypes.sizeof(info)
        info.fMask = 0x40  # SEE_MASK_NOCLOSEPROCESS
        info.lpVerb = "runas"
        info.lpFile = exe
        info.lpParameters = subprocess.list2cmdline(args) if args else None
        info.nShow = 1  # SW_SHOWNORMAL
        if not shell32.ShellExecuteExW(ctypes.byref(info)):
            error = ctypes.get_last_error()
            if error == 1223:
                raise WizTreeError("WizTree administrator request was cancelled.")
            raise ctypes.WinError(error)
        try:
            return int(kernel32.GetProcessId(info.hProcess)) if info.hProcess else 0
        finally:
            if info.hProcess:
                kernel32.CloseHandle(info.hProcess)

    creation_flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    process = _spawn_non_elevated(
        popen, exe, args, creation_flags=creation_flags, close_fds=True
    )
    return process.pid


def _flag(name: str, value: bool) -> str:
    return f"/{name}={1 if value else 0}"


@dataclass
class ExportOptions:
    export_folders: bool = True
    export_files: bool = True
    drive_capacity: bool = True
    all_dates: bool = False
    all_sizes: bool = False
    mft_rec_no: bool = False
    split_file_name: bool = False
    percent_of_parent: bool = False
    utc_time: bool = False
    filter: str | None = None
    filter_exclude: str | None = None
    filter_full_path: bool = False
    sort_by: int | None = None
    export_limit: int | None = None
    export_max_depth: int | None = None
    filetypes_out: str | None = None
    sort_by_filetypes: int = 1
    slow_threads: int | None = None
    admin: bool = False


def build_export_args(
    target: str, csv_out: str, opts: ExportOptions, config_folder: str | None = None
) -> list[str]:
    # Values are passed unquoted. Python quotes each argv entry for CreateProcess,
    # and WizTree hangs on an invisible modal error if it receives doubled quotes.
    args = [target, f"/export={csv_out}"]
    if opts.filetypes_out:
        args.append(f"/exportfiletypes={opts.filetypes_out}")
        args.append(f"/sortbyfiletypes={opts.sort_by_filetypes}")
    args.append(_flag("exportfolders", opts.export_folders))
    args.append(_flag("exportfiles", opts.export_files))
    args.append(_flag("exportdrivecapacity", opts.drive_capacity))
    if opts.all_dates:
        args.append(_flag("exportalldates", True))
    if opts.all_sizes:
        args.append(_flag("exportallsizes", True))
    if opts.mft_rec_no:
        args.append(_flag("exportmftrecno", True))
    if opts.split_file_name:
        args.append(_flag("exportsplitfilename", True))
    if opts.percent_of_parent:
        args.append(_flag("exportpercentofparent", True))
    if opts.utc_time:
        args.append(_flag("exportUTCTime", True))
    if opts.filter:
        args.append(f"/filter={opts.filter}")
    if opts.filter_exclude:
        args.append(f"/filterexclude={opts.filter_exclude}")
    if opts.filter_full_path:
        args.append(_flag("filterfullpath", True))
    if opts.sort_by is not None:
        args.append(f"/sortby={opts.sort_by}")
    if opts.export_limit:
        args.append(f"/exportlimit={opts.export_limit}")
    if opts.export_max_depth:
        args.append(f"/exportmaxdepth={opts.export_max_depth}")
    if opts.slow_threads is not None:
        args.append(f"/slowthreads={opts.slow_threads}")
    args.append(_flag("admin", opts.admin))
    if config_folder:
        args.append(f"/configfolder={config_folder}")
    return args


def build_treemap_args(
    target: str,
    image_out: str,
    width: int,
    height: int,
    grayscale: bool,
    free_space: bool,
    allocated: bool,
    admin: bool,
    config_folder: str | None = None,
) -> list[str]:
    args = [
        target,
        f"/treemapimagefile={image_out}",
        f"/treemapimagewidth={width}",
        f"/treemapimageheight={height}",
        _flag("treemapimagegray", grayscale),
        _flag("treemapimagefreespace", free_space),
        _flag("treemapimageshowallocated", allocated),
        _flag("admin", admin),
    ]
    if config_folder:
        args.append(f"/configfolder={config_folder}")
    return args


def build_dumpmft_args(
    drive: str,
    mft_out: str,
    admin: bool = True,
    config_folder: str | None = None,
) -> list[str]:
    drive_spec = drive[:2] if _DRIVE_ONLY.fullmatch(drive) else drive
    args = [
        drive_spec,
        f"/dumpmftfile={mft_out}",
        _flag("admin", admin),
    ]
    if config_folder:
        args.append(f"/configfolder={config_folder}")
    return args
