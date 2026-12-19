"""MCP server that drives WizTree, the Windows disk space analyser.

Thin compatibility facade and entry point backed by the modular ``wiztree_core`` package.

Run it with:   python wiztree_mcp.py
"""

from __future__ import annotations

import ctypes
import subprocess

from wiztree_core import cache as _cache
from wiztree_core import cli as _cli
from wiztree_core.cache import (
    ScanRecord,
    attach_ready_index,
    cache_dir,
    clear_scans,
    config_dir,
    ensure_scan,
    ensure_scan_with_summary,
    get_scan,
    list_scans,
    schedule_record_index,
)
from wiztree_core.index import (
    active_index_jobs,
    cancel_index,
    is_indexing,
    wait_for_index,
)
from wiztree_core.cli import (
    ExportOptions,
    RunResult,
    _ShellExecuteInfo,
    _run_elevated,
    build_dumpmft_args,
    build_export_args,
    build_treemap_args,
    ensure_headless_config,
    reset_exe_cache,
    resolve_wiztree_exe,
)
from wiztree_core.csv_reader import (
    BASE_COLUMNS,
    CsvMeta,
    DriveInfo,
    FileTypeRow,
    Row,
    SinglePassSummary,
    read_filetypes_csv,
    read_wiztree_csv,
    summarize_csv_single_pass,
)
from wiztree_core.duplicates import (
    SAMPLE_WINDOW,
    DuplicateGroup,
    DuplicateReport,
    find_duplicates,
)
from wiztree_core.queries import (
    Breakdown,
    DiffItem,
    DiffReport,
    Entry,
    RowFilter,
    TopResult,
    TypeAggregate,
    breakdown,
    diff_scans,
    file_types,
    top_entries,
)
from wiztree_core.server import main, server
from wiztree_core.utils import (
    MB,
    VERSION,
    WizTreeError,
    base_name,
    cutoff_date_str,
    depth_below,
    ext_of,
    glob_to_regex,
    human_bytes,
    human_duration,
    is_snapshot_file,
    is_under,
    long_path,
    markdown_table,
    norm_path,
    parent_of,
    pct,
    sortable_date,
    tidy_date,
)
from wiztree_core.win32 import (
    DriveEntry,
    GuiInstance,
    file_version,
    find_gui_instances,
    find_running_wiztree_exe,
    has_runasadmin_compat_layer,
    is_elevated,
    list_logical_drives,
)


def run_wiztree(args: list[str], timeout: float, *, on_tick=None) -> RunResult:
    """Run WizTree once, delegating through module globals so unit patches work."""
    return _cli.run_wiztree(
        args,
        timeout,
        resolve_exe=resolve_wiztree_exe,
        elevated_check=is_elevated,
        elevated_runner=_run_elevated,
        popen_fn=subprocess.Popen,
        run_fn=subprocess.run,
        on_tick=on_tick,
    )


def launch_gui(target: str | None, *, admin: bool = False) -> int:
    """Open WizTree GUI without inheriting stdio pipes."""
    return _cli.launch_gui(
        target,
        admin=admin,
        resolve_exe=resolve_wiztree_exe,
        elevated_check=is_elevated,
        popen_fn=subprocess.Popen,
    )


__all__ = [
    "BASE_COLUMNS",
    "MB",
    "SAMPLE_WINDOW",
    "VERSION",
    "Breakdown",
    "CsvMeta",
    "DiffItem",
    "DiffReport",
    "DriveEntry",
    "DriveInfo",
    "DuplicateGroup",
    "DuplicateReport",
    "Entry",
    "ExportOptions",
    "FileTypeRow",
    "GuiInstance",
    "Row",
    "RowFilter",
    "RunResult",
    "ScanRecord",
    "SinglePassSummary",
    "TopResult",
    "TypeAggregate",
    "WizTreeError",
    "_ShellExecuteInfo",
    "_cache",
    "_run_elevated",
    "active_index_jobs",
    "attach_ready_index",
    "base_name",
    "breakdown",
    "build_dumpmft_args",
    "build_export_args",
    "build_treemap_args",
    "cache_dir",
    "cancel_index",
    "clear_scans",
    "config_dir",
    "ctypes",
    "cutoff_date_str",
    "depth_below",
    "diff_scans",
    "ensure_headless_config",
    "ensure_scan",
    "ensure_scan_with_summary",
    "ext_of",
    "file_types",
    "file_version",
    "find_duplicates",
    "find_gui_instances",
    "find_running_wiztree_exe",
    "get_scan",
    "glob_to_regex",
    "has_runasadmin_compat_layer",
    "human_bytes",
    "human_duration",
    "is_elevated",
    "is_indexing",
    "is_snapshot_file",
    "is_under",
    "launch_gui",
    "list_logical_drives",
    "list_scans",
    "long_path",
    "main",
    "markdown_table",
    "norm_path",
    "parent_of",
    "pct",
    "read_filetypes_csv",
    "read_wiztree_csv",
    "reset_exe_cache",
    "resolve_wiztree_exe",
    "run_wiztree",
    "schedule_record_index",
    "server",
    "sortable_date",
    "subprocess",
    "summarize_csv_single_pass",
    "tidy_date",
    "top_entries",
    "wait_for_index",
]


if __name__ == "__main__":
    main()
