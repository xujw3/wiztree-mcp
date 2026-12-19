"""MCP server wiring: 18 tools with ToolError propagation, ToolAnnotations, and progress."""

from __future__ import annotations

import contextlib
import hashlib
import re
import sys
import time
from pathlib import Path
from typing import Annotated, Any, Callable, Literal

import anyio
from mcp.server.mcpserver import Context, Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import AliasChoices, Field

from .cache import (
    ScanRecord,
    _signature,
    attach_ready_index,
    cache_dir,
    clear_scans,
    config_dir,
    ensure_scan,
    ensure_scan_with_summary,
    get_scan,
    list_scans,
    register_scan,
    schedule_record_index,
)
from .cli import (
    build_dumpmft_args,
    build_export_args,
    build_treemap_args,
    ExportOptions,
    launch_gui,
    resolve_wiztree_exe,
    run_wiztree,
)
from .csv_reader import DriveInfo, summarize_csv_single_pass
from .duplicates import find_duplicates
from .index import active_index_jobs, is_indexing, sqlite_row_threshold
from .queries import (
    RowFilter,
    breakdown,
    diff_scans,
    file_types,
    to_entry,
    top_entries,
)
from .rendering import join, render_diff, render_entries, snapshot_line
from .utils import (
    MB,
    VERSION,
    WizTreeError,
    cutoff_date_str,
    glob_to_regex,
    human_bytes,
    human_duration,
    is_snapshot_file,
    markdown_table,
    norm_path,
    pct,
    tidy_date,
)
from .win32 import (
    file_version,
    find_gui_instances,
    has_runasadmin_compat_layer,
    is_elevated,
    list_logical_drives,
)

# Tool annotations let MCP clients distinguish read-only queries from mutations.
_READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
_WRITE_IDEMPOTENT = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
_WRITE_ACTION = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)
_DESTRUCTIVE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=True,
    open_world_hint=False,
)

_EXPECTED_ERRORS = (WizTreeError, ValueError, RuntimeError, TimeoutError, OSError, re.error)


def _guard(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Convert expected domain errors into ToolError so MCP 2.4 preserves the message."""
    try:
        return fn(*args, **kwargs)
    except ToolError:
        raise
    except _EXPECTED_ERRORS as exc:
        raise ToolError(str(exc)) from exc


async def _guard_async(coro_fn: Callable[[], Any]) -> Any:
    try:
        return await coro_fn()
    except ToolError:
        raise
    except _EXPECTED_ERRORS as exc:
        raise ToolError(str(exc)) from exc


def _make_tick_callback(ctx: Context | None, label: str) -> Callable[[float], None] | None:
    if ctx is None:
        return None

    def on_tick(elapsed: float) -> None:
        with contextlib.suppress(Exception):
            anyio.from_thread.run(
                ctx.report_progress, elapsed, None, f"{label} ({int(elapsed)}s)"
            )

    return on_tick


def _make_progress_callback(ctx: Context | None) -> Callable[[float, float, str], None] | None:
    if ctx is None:
        return None

    def on_progress(done: float, total: float, msg: str) -> None:
        with contextlib.suppress(Exception):
            anyio.from_thread.run(ctx.report_progress, done, total, msg)

    return on_progress


def _attach_index(record: ScanRecord) -> ScanRecord:
    """Attach a ready SQLite index immediately, or schedule background indexing."""
    with contextlib.suppress(Exception):
        db = attach_ready_index(record)
        record.db_path = db
    return record


def resolve_target(value: str | None) -> str:
    if value and value.strip():
        return norm_path(value)
    scans = list_scans()
    if not scans:
        raise WizTreeError(
            'No cached scan yet - pass "path" (for example "C:") or call wiztree_scan first.'
        )
    return scans[0].root


def snapshot_for(
    path: str | None,
    refresh: bool,
    max_age_minutes: int,
    admin: bool,
    filter_: str | None,
    filter_exclude: str | None,
    timeout_seconds: int,
    *,
    all_dates: bool = False,
    all_sizes: bool = False,
    mft_rec_no: bool = False,
    filter_full_path: bool = False,
    export_max_depth: int | None = None,
    on_tick: Callable[[float], None] | None = None,
) -> tuple[ScanRecord, str, bool]:
    target = resolve_target(path)
    record, reused = ensure_scan(
        target,
        refresh=refresh,
        max_age_minutes=max_age_minutes,
        admin=admin,
        filter_=filter_,
        filter_exclude=filter_exclude,
        filter_full_path=filter_full_path,
        all_dates=all_dates,
        all_sizes=all_sizes,
        mft_rec_no=mft_rec_no,
        export_max_depth=export_max_depth,
        timeout_seconds=timeout_seconds,
        on_tick=on_tick,
    )
    return record, target, reused


server = MCPServer(
    name="wiztree",
    version=VERSION,
    instructions=(
        "Drives WizTree (Windows disk space analyser) to answer questions about what is using "
        "disk space. Scans are cached as CSV snapshots (with native file-type summaries and lazy "
        "SQLite indexes on large trees) and reused across tools, so call wiztree_scan once per "
        "drive and then query it with wiztree_top_files / wiztree_top_folders / "
        "wiztree_folder_breakdown / wiztree_file_types / wiztree_search / wiztree_diff. "
        "Full NTFS volume scans are near-instant with admin=true (MFT read, triggers UAC). "
        "To reuse an elevated volume snapshot offline without repeated UAC prompts, call "
        "wiztree_dump_mft once and then scan the saved .mft file. "
        "When the user refers to what is open in their WizTree window ('this drive', 'here'), "
        "call wiztree_gui_state first."
    ),
)

PATH_ALIASES = AliasChoices("path", "drive", "folder", "directory", "target")

PathArg = Annotated[
    str | None,
    Field(
        default=None,
        validation_alias=PATH_ALIASES,
        description='Drive, folder, or .mft/.csv file (e.g. "C:" or "C:\\Users\\me"). Defaults to the most recent scan.',
    ),
]
RefreshArg = Annotated[
    bool, Field(default=False, description="Force a fresh scan instead of reusing the snapshot.")
]
MaxAgeArg = Annotated[
    int, Field(default=60, ge=0, le=10080, description="Max snapshot age in minutes.")
]
AdminArg = Annotated[
    bool,
    Field(
        default=False,
        description="Run elevated for fast NTFS MFT reads (triggers UAC).",
    ),
]
FilterArg = Annotated[
    str | None,
    Field(
        default=None,
        description=(
            'WizTree include filter during scan. Supports wildcards, OR "|", AND space, '
            'and size rules like ">100m" or "a>100m" (allocated), e.g. "*.mp4|*.mkv" or ">500m".'
        ),
    ),
]
FilterExcludeArg = Annotated[
    str | None,
    Field(
        default=None,
        description='WizTree exclude filter during scan, e.g. "*.tmp|*.log".',
    ),
]
TimeoutArg = Annotated[
    int, Field(default=900, ge=10, le=7200, description="Abort WizTree after N seconds.")
]


def _wiztree_info_sync() -> str:
    exe = resolve_wiztree_exe()
    elevated = (
        "yes - fast MFT scans available"
        if is_elevated()
        else "no - whole-volume scans fall back to a slow directory walk unless admin=true is passed (UAC prompt)"
    )
    lines = [
        f"WizTree executable : {exe}",
        f"WizTree version    : {file_version(exe) or 'unknown'}",
        f"Elevated process   : {elevated}",
        f"Snapshot cache     : {cache_dir()}",
        f"Cached snapshots   : {len(list_scans())}",
        f"SQLite threshold   : {sqlite_row_threshold():,} rows (background async)",
        f"Server version     : wiztree-mcp {VERSION} on Python {sys.version.split()[0]}",
    ]
    active_jobs = active_index_jobs()
    if active_jobs:
        lines.append(f"Background indexing: {active_jobs} active")
    if not is_elevated() and has_runasadmin_compat_layer(exe):
        lines.append(
            "Compat layer note  : Windows marks this exe RUNASADMIN; non-admin CLI runs use "
            "__COMPAT_LAYER=RunAsInvoker automatically."
        )
    return "\n".join(lines)


@server.tool(
    name="wiztree_info",
    description=(
        "Report the WizTree executable, version, elevation status, compat flags, cache path, "
        "SQLite index threshold and snapshot count. Call this first when troubleshooting."
    ),
    annotations=_READ_ONLY,
)
def wiztree_info() -> str:
    return _guard(_wiztree_info_sync)


def _list_drives_sync() -> str:
    drives = list_logical_drives()
    if not drives:
        return "No logical drives reported by Windows."
    rows = [
        [
            d.letter,
            d.label or "-",
            d.filesystem or "-",
            d.kind,
            human_bytes(d.capacity) if d.capacity else "-",
            human_bytes(d.used) if d.capacity else "-",
            human_bytes(d.free) if d.capacity else "-",
            pct(d.used, d.capacity) if d.capacity else "-",
        ]
        for d in drives
    ]
    return markdown_table(
        ["Drive", "Label", "FS", "Type", "Capacity", "Used", "Free", "Used %"],
        rows,
        (4, 5, 6, 7),
    )


@server.tool(
    name="wiztree_list_drives",
    description="List Windows logical drives with capacity, used/free space and file system.",
    annotations=_READ_ONLY,
)
def wiztree_list_drives() -> str:
    return _guard(_list_drives_sync)


@server.tool(
    name="wiztree_scan",
    description=(
        "Scan a drive, folder, or saved .mft/.csv file and cache the snapshot (with native "
        "file-type summary). Reused automatically by all query tools."
    ),
    annotations=_WRITE_IDEMPOTENT,
)
async def wiztree_scan(
    path: Annotated[
        str,
        Field(
            validation_alias=PATH_ALIASES,
            description='Drive, folder, or .mft/.csv file to scan (e.g. "C:" or "D:\\data").',
        ),
    ],
    top_level_limit: Annotated[
        int, Field(default=15, ge=0, le=100, description="Top-level items in summary.")
    ] = 15,
    refresh: RefreshArg = False,
    max_age_minutes: MaxAgeArg = 60,
    admin: AdminArg = False,
    filter: FilterArg = None,
    filter_exclude: FilterExcludeArg = None,
    filter_full_path: Annotated[
        bool, Field(default=False, description="Apply scan filters to full paths.")
    ] = False,
    all_dates: Annotated[
        bool, Field(default=False, description="Capture CREATEDDATE and LASTACCESSDATE.")
    ] = False,
    all_sizes: Annotated[
        bool, Field(default=False, description="Capture folder own-size (excluding subfolders).")
    ] = False,
    mft_rec_no: Annotated[
        bool, Field(default=False, description="Capture MFTRECNO and MFTPARENTRECNO.")
    ] = False,
    max_depth: Annotated[
        int | None, Field(default=None, ge=1, le=30, description="Limit exported depth for fast overview scans.")
    ] = None,
    timeout_seconds: TimeoutArg = 900,
    ctx: Context = None,  # type: ignore[assignment]
) -> str:
    on_tick = _make_tick_callback(ctx, f"Scanning {path}")

    def _run() -> str:
        target = resolve_target(path)
        record, reused, single_pass = ensure_scan_with_summary(
            target,
            refresh=refresh,
            max_age_minutes=max_age_minutes,
            admin=admin,
            filter_=filter,
            filter_exclude=filter_exclude,
            filter_full_path=filter_full_path,
            all_dates=all_dates,
            all_sizes=all_sizes,
            mft_rec_no=mft_rec_no,
            export_max_depth=max_depth,
            timeout_seconds=timeout_seconds,
            top_level_limit=top_level_limit,
            on_tick=on_tick,
        )
        summary = [
            f"Scanned root  : {record.root}",
            f"Total size    : {human_bytes(record.total_size)} ({record.total_size:,} bytes)",
            f"On disk       : {human_bytes(record.total_allocated)} allocated",
            f"Contents      : {record.total_files:,} files in {record.total_folders:,} folders",
        ]
        if record.source_mft:
            summary.append(f"Source MFT    : {record.source_mft}")
        if record.drive_capacity:
            summary.append(
                f"Volume        : {human_bytes(record.drive_capacity)} capacity, "
                f"{human_bytes(record.drive_used)} used ({pct(record.drive_used, record.drive_capacity)}), "
                f"{human_bytes(record.drive_free)} free"
            )
        if record.filter or record.filter_exclude:
            summary.append(
                f"Scan filters  : include={record.filter or '-'} exclude={record.filter_exclude or '-'}"
                + (" (full path)" if record.filter_full_path else "")
            )
        if record.export_max_depth:
            summary.append(f"Max depth     : {record.export_max_depth}")

        parts = [snapshot_line(record, target, reused), "\n".join(summary)]
        if top_level_limit > 0:
            if single_pass is not None and single_pass.derived_root.lower() == record.root.lower():
                children = [to_entry(r) for r in single_pass.children]
                scope_total = single_pass.root_row.size if single_pass.root_row else record.total_size
                other_count = single_pass.other_count
                other_size = single_pass.other_size
            else:
                _attach_index(record)
                view = breakdown(
                    record.csv_path, record.root, top_level_limit, False, db_path=record.db_path
                )
                children = view.children
                scope_total = view.folder.size if view.folder else record.total_size
                other_count = view.other_count
                other_size = view.other_size

            parts.append(
                f"Biggest items directly under {record.root}:\n"
                + render_entries(children, scope_total, "% of root")
            )
            if other_count:
                parts.append(
                    f"+ {other_count} smaller items totalling {human_bytes(other_size)}."
                )
        return join(*parts)

    return await _guard_async(lambda: anyio.to_thread.run_sync(_run))


def _top_files_sync(
    path: str | None,
    limit: int,
    min_size_mb: float,
    extensions: list[str] | None,
    exclude_pattern: str | None,
    use_allocated: bool,
    sort_by: Literal["size", "allocated", "modified", "accessed", "created"] | None,
    older_than_days: float | None,
    refresh: bool,
    max_age_minutes: int,
    admin: bool,
    filter_: str | None,
    filter_exclude: str | None,
    timeout_seconds: int,
) -> str:
    need_all_dates = (
        sort_by in ("accessed", "created")
        or (older_than_days is not None and sort_by in ("accessed", "created"))
    )
    record, target, reused = snapshot_for(
        path,
        refresh,
        max_age_minutes,
        admin,
        filter_,
        filter_exclude,
        timeout_seconds,
        all_dates=need_all_dates,
    )
    _attach_index(record)
    scoped = target.lower() != record.root.lower()
    effective_sort = sort_by if sort_by is not None else ("allocated" if use_allocated else "size")
    rank_by_allocated = use_allocated or effective_sort == "allocated"

    modified_before = accessed_before = created_before = None
    if older_than_days is not None:
        cutoff = cutoff_date_str(older_than_days)
        if effective_sort == "accessed":
            accessed_before = cutoff
        elif effective_sort == "created":
            created_before = cutoff
        else:
            modified_before = cutoff

    rf = RowFilter(
        under=target if scoped else None,
        kind="file",
        min_size=int(min_size_mb * MB) if min_size_mb else None,
        extensions=extensions or None,
        exclude=exclude_pattern,
        use_allocated=rank_by_allocated,
        modified_before=modified_before,
        accessed_before=accessed_before,
        created_before=created_before,
    )
    result = top_entries(
        record.csv_path, record.root, rf, limit, effective_sort, db_path=record.db_path
    )
    extra_col: Literal["accessed", "created"] | None = (
        effective_sort if effective_sort in ("accessed", "created") else None
    )
    metric_label = " allocated" if rank_by_allocated else ""
    return join(
        snapshot_line(record, target, reused),
        f"{result.matched:,} files match, totalling {human_bytes(result.matched_size)}{metric_label}. "
        f"Showing the top {len(result.entries)}.",
        render_entries(
            result.entries,
            result.matched_size,
            "% of matches",
            use_allocated=rank_by_allocated,
            extra_col=extra_col,
        ),
    )


@server.tool(
    name="wiztree_top_files",
    description="List the largest or oldest files in a snapshot with optional folder, extension, size and age filters.",
    annotations=_READ_ONLY,
)
def wiztree_top_files(
    path: PathArg = None,
    limit: Annotated[int, Field(default=25, ge=1, le=500, description="Max files to return.")] = 25,
    min_size_mb: Annotated[float, Field(default=0, ge=0, description="Minimum file size in MB.")] = 0,
    extensions: Annotated[
        list[str] | None, Field(default=None, description='Extensions filter, e.g. ["mp4", ".iso"].')
    ] = None,
    exclude_pattern: Annotated[
        str | None, Field(default=None, description="Exclude paths containing this text (case-insensitive).")
    ] = None,
    use_allocated: Annotated[
        bool, Field(default=False, description="Rank and display allocated disk space.")
    ] = False,
    sort_by: Annotated[
        Literal["size", "allocated", "modified", "accessed", "created"] | None,
        Field(default=None, description="Ranking key (defaults to 'allocated' when use_allocated=true, else 'size')."),
    ] = None,
    older_than_days: Annotated[
        float | None,
        Field(default=None, ge=0, description="Only files older than this many days (uses sort_by date field, default modified)."),
    ] = None,
    refresh: RefreshArg = False,
    max_age_minutes: MaxAgeArg = 60,
    admin: AdminArg = False,
    filter: FilterArg = None,
    filter_exclude: FilterExcludeArg = None,
    timeout_seconds: TimeoutArg = 900,
) -> str:
    return _guard(
        _top_files_sync,
        path,
        limit,
        min_size_mb,
        extensions,
        exclude_pattern,
        use_allocated,
        sort_by,
        older_than_days,
        refresh,
        max_age_minutes,
        admin,
        filter,
        filter_exclude,
        timeout_seconds,
    )


def _top_folders_sync(
    path: str | None,
    limit: int,
    min_size_mb: float,
    max_depth: int | None,
    exclude_pattern: str | None,
    use_allocated: bool,
    sort_by: Literal["size", "allocated", "own_size", "files", "folders"] | None,
    empty_only: bool,
    min_files: int | None,
    refresh: bool,
    max_age_minutes: int,
    admin: bool,
    filter_: str | None,
    filter_exclude: str | None,
    timeout_seconds: int,
) -> str:
    need_all_sizes = sort_by == "own_size"
    record, target, reused = snapshot_for(
        path,
        refresh,
        max_age_minutes,
        admin,
        filter_,
        filter_exclude,
        timeout_seconds,
        all_sizes=need_all_sizes,
    )
    _attach_index(record)
    scoped = target.lower() != record.root.lower()
    effective_sort = sort_by if sort_by is not None else ("allocated" if use_allocated else "size")
    rank_by_allocated = use_allocated or effective_sort == "allocated"
    use_own_size = effective_sort == "own_size"

    rf = RowFilter(
        under=target if scoped else None,
        kind="folder",
        min_size=int(min_size_mb * MB) if min_size_mb else None,
        exclude=exclude_pattern,
        max_depth=max_depth,
        use_allocated=rank_by_allocated,
        use_own_size=use_own_size,
        min_files=min_files,
        empty_only=empty_only,
    )
    result = top_entries(
        record.csv_path,
        target if scoped else record.root,
        rf,
        limit,
        effective_sort,
        db_path=record.db_path,
    )
    scope_total = result.scope_size or (record.total_allocated if rank_by_allocated else record.total_size)
    extra_col: Literal["files", "folders", "own_size"] | None = None
    if effective_sort == "files":
        extra_col = "files"
    elif effective_sort == "folders":
        extra_col = "folders"
    elif effective_sort == "own_size":
        extra_col = "own_size"
    return join(
        snapshot_line(record, target, reused),
        f"{result.matched:,} folders match, inside {human_bytes(scope_total)} of scanned data. "
        f"Showing the top {len(result.entries)} (sorted by {effective_sort}). "
        "Sizes are recursive unless viewing Own size.",
        render_entries(
            result.entries,
            scope_total,
            use_allocated=rank_by_allocated,
            extra_col=extra_col,
        ),
    )


@server.tool(
    name="wiztree_top_folders",
    description=(
        "List the largest or highest-file-count folders in a snapshot. "
        "Use sort_by='own_size' for direct contents only, 'files' for small-file explosions, "
        "or empty_only=true to find empty directories."
    ),
    annotations=_READ_ONLY,
)
def wiztree_top_folders(
    path: PathArg = None,
    limit: Annotated[int, Field(default=25, ge=1, le=500, description="Max folders to return.")] = 25,
    min_size_mb: Annotated[float, Field(default=0, ge=0, description="Minimum folder size in MB.")] = 0,
    max_depth: Annotated[
        int | None, Field(default=None, ge=1, le=30, description="Max depth below scope (1 = direct children).")
    ] = None,
    exclude_pattern: Annotated[
        str | None, Field(default=None, description="Exclude paths containing this text (case-insensitive).")
    ] = None,
    use_allocated: Annotated[
        bool, Field(default=False, description="Rank and display allocated size.")
    ] = False,
    sort_by: Annotated[
        Literal["size", "allocated", "own_size", "files", "folders"] | None,
        Field(default=None, description="Ranking key."),
    ] = None,
    empty_only: Annotated[
        bool, Field(default=False, description="Return only empty folders (0 files, 0 bytes).")
    ] = False,
    min_files: Annotated[
        int | None, Field(default=None, ge=0, description="Only folders containing at least N files.")
    ] = None,
    refresh: RefreshArg = False,
    max_age_minutes: MaxAgeArg = 60,
    admin: AdminArg = False,
    filter: FilterArg = None,
    filter_exclude: FilterExcludeArg = None,
    timeout_seconds: TimeoutArg = 900,
) -> str:
    return _guard(
        _top_folders_sync,
        path,
        limit,
        min_size_mb,
        max_depth,
        exclude_pattern,
        use_allocated,
        sort_by,
        empty_only,
        min_files,
        refresh,
        max_age_minutes,
        admin,
        filter,
        filter_exclude,
        timeout_seconds,
    )


def _folder_breakdown_sync(
    path: str,
    limit: int,
    use_allocated: bool,
    refresh: bool,
    max_age_minutes: int,
    admin: bool,
    filter_: str | None,
    filter_exclude: str | None,
    timeout_seconds: int,
) -> str:
    record, target, reused = snapshot_for(
        path, refresh, max_age_minutes, admin, filter_, filter_exclude, timeout_seconds
    )
    _attach_index(record)
    view = breakdown(record.csv_path, target, limit, use_allocated, db_path=record.db_path)
    if view.folder is None and not view.children:
        return join(
            snapshot_line(record, target, reused),
            f"No entry for {target} in this snapshot. Check the path, or rescan with refresh=true.",
        )
    total = 0
    header = target
    if view.folder is not None:
        total = view.folder.allocated if use_allocated else view.folder.size
        header = (
            f"{target} - {human_bytes(total)}{' allocated' if use_allocated else ''} across "
            f"{view.folder.files:,} files in {view.folder.folders:,} folders."
        )
    parts = [
        snapshot_line(record, target, reused),
        header,
        render_entries(view.children, total, "% of folder", use_allocated=use_allocated),
    ]
    if view.other_count:
        parts.append(
            f"+ {view.other_count} smaller children totalling {human_bytes(view.other_size)}."
        )
    return join(*parts)


@server.tool(
    name="wiztree_folder_breakdown",
    description="Show direct children (subfolders and files) of one folder, biggest first, with share of parent.",
    annotations=_READ_ONLY,
)
def wiztree_folder_breakdown(
    path: Annotated[
        str, Field(validation_alias=PATH_ALIASES, description='Folder to inspect, e.g. "C:\\Users\\me\\AppData".')
    ],
    limit: Annotated[int, Field(default=25, ge=1, le=200, description="Max children to show.")] = 25,
    use_allocated: Annotated[
        bool, Field(default=False, description="Rank and display allocated disk space.")
    ] = False,
    refresh: RefreshArg = False,
    max_age_minutes: MaxAgeArg = 60,
    admin: AdminArg = False,
    filter: FilterArg = None,
    filter_exclude: FilterExcludeArg = None,
    timeout_seconds: TimeoutArg = 900,
) -> str:
    return _guard(
        _folder_breakdown_sync,
        path,
        limit,
        use_allocated,
        refresh,
        max_age_minutes,
        admin,
        filter,
        filter_exclude,
        timeout_seconds,
    )


def _file_types_sync(
    path: str | None,
    limit: int,
    min_size_mb: float,
    refresh: bool,
    max_age_minutes: int,
    admin: bool,
    filter_: str | None,
    filter_exclude: str | None,
    timeout_seconds: int,
) -> str:
    record, target, reused = snapshot_for(
        path, refresh, max_age_minutes, admin, filter_, filter_exclude, timeout_seconds
    )
    scoped = target.lower() != record.root.lower()
    if scoped or min_size_mb:
        _attach_index(record)
    rf = RowFilter(
        under=target if scoped else None,
        min_size=int(min_size_mb * MB) if min_size_mb else None,
    )
    types, total_size, total_count = file_types(
        record.csv_path,
        record.root,
        rf,
        limit,
        filetypes_csv=record.filetypes_csv,
        db_path=record.db_path,
    )
    if not types:
        body = "_No files in scope._"
    else:
        has_desc = any(a.description for a in types)
        headers = ["#", "Extension"]
        if has_desc:
            headers.append("Type")
        headers.extend(["Size", "% of scope", "Files", "On disk"])
        right_align = (0, 3, 4, 5, 6) if has_desc else (0, 2, 3, 4, 5)
        rows = []
        for index, aggregate in enumerate(types, start=1):
            row: list[Any] = [index, aggregate.extension]
            if has_desc:
                row.append(aggregate.description)
            row.extend(
                [
                    human_bytes(aggregate.size),
                    pct(aggregate.size, total_size),
                    f"{aggregate.count:,}",
                    human_bytes(aggregate.allocated),
                ]
            )
            rows.append(row)
        body = markdown_table(headers, rows, right_align)
    return join(
        snapshot_line(record, target, reused),
        f"{total_count:,} files totalling {human_bytes(total_size)} in scope.",
        body,
    )


@server.tool(
    name="wiztree_file_types",
    description=(
        "Aggregate disk usage by file extension. Instant on whole snapshots via WizTree's native "
        "/exportfiletypes summary (includes Windows file type descriptions)."
    ),
    annotations=_READ_ONLY,
)
def wiztree_file_types(
    path: PathArg = None,
    limit: Annotated[int, Field(default=20, ge=1, le=200, description="Max extensions to list.")] = 20,
    min_size_mb: Annotated[float, Field(default=0, ge=0, description="Ignore files smaller than N MB.")] = 0,
    refresh: RefreshArg = False,
    max_age_minutes: MaxAgeArg = 60,
    admin: AdminArg = False,
    filter: FilterArg = None,
    filter_exclude: FilterExcludeArg = None,
    timeout_seconds: TimeoutArg = 900,
) -> str:
    return _guard(
        _file_types_sync,
        path,
        limit,
        min_size_mb,
        refresh,
        max_age_minutes,
        admin,
        filter,
        filter_exclude,
        timeout_seconds,
    )


def _search_sync(
    pattern: str,
    path: str | None,
    regex: bool,
    match_full_path: bool,
    kind: Literal["file", "folder", "any"],
    limit: int,
    min_size_mb: float,
    sort_by: Literal["size", "allocated", "modified", "name"],
    older_than_days: float | None,
    use_allocated: bool,
    refresh: bool,
    max_age_minutes: int,
    admin: bool,
    filter_: str | None,
    filter_exclude: str | None,
    timeout_seconds: int,
) -> str:
    # Compile early so invalid regex fails cleanly before triggering a scan.
    looks_like_glob = any(c in pattern for c in "*?[")
    effective = pattern if (regex or looks_like_glob) else f"*{pattern}*"
    try:
        compiled = re.compile(effective, re.IGNORECASE) if regex else glob_to_regex(effective)
    except re.error as exc:
        raise WizTreeError(f"Invalid regular expression '{pattern}': {exc}") from exc

    record, target, reused = snapshot_for(
        path, refresh, max_age_minutes, admin, filter_, filter_exclude, timeout_seconds
    )
    _attach_index(record)
    scoped = target.lower() != record.root.lower()
    rank_by_allocated = use_allocated or sort_by == "allocated"

    rf = RowFilter(
        under=target if scoped else None,
        kind=kind,
        min_size=int(min_size_mb * MB) if min_size_mb else None,
        name_match=None if match_full_path else compiled,
        path_match=compiled if match_full_path else None,
        use_allocated=rank_by_allocated,
        modified_before=cutoff_date_str(older_than_days) if older_than_days is not None else None,
    )
    result = top_entries(
        record.csv_path, record.root, rf, limit, sort_by, db_path=record.db_path
    )
    if not result.entries:
        body = "_No matches._"
    else:
        size_header = "Allocated" if rank_by_allocated else "Size"
        rows = [
            [
                index,
                "folder" if entry.is_folder else "file",
                human_bytes(entry.allocated if rank_by_allocated else entry.size),
                tidy_date(entry.modified),
                entry.path + "\\" if entry.is_folder else entry.path,
            ]
            for index, entry in enumerate(result.entries, start=1)
        ]
        body = markdown_table(["#", "Type", size_header, "Modified", "Path"], rows, (0, 2))
    return join(
        snapshot_line(record, target, reused),
        f"{result.matched:,} matches totalling {human_bytes(result.matched_size)}. "
        f"Showing {len(result.entries)}.",
        body,
    )


@server.tool(
    name="wiztree_search",
    description="Search files/folders in a snapshot by glob, bare substring, or regex (name or full path).",
    annotations=_READ_ONLY,
)
def wiztree_search(
    pattern: Annotated[
        str,
        Field(
            validation_alias=AliasChoices("pattern", "query", "name", "search"),
            description='Glob (e.g. "*.iso"), bare substring (e.g. "node_modules"), or regex when regex=true.',
        ),
    ],
    path: PathArg = None,
    regex: Annotated[bool, Field(default=False, description="Treat pattern as a Python regex.")] = False,
    match_full_path: Annotated[
        bool, Field(default=False, description="Match full path instead of entry name.")
    ] = False,
    kind: Annotated[Literal["file", "folder", "any"], Field(default="any", description="Entry type filter.")] = "any",
    limit: Annotated[int, Field(default=30, ge=1, le=500, description="Max hits to return.")] = 30,
    min_size_mb: Annotated[float, Field(default=0, ge=0, description="Minimum entry size in MB.")] = 0,
    sort_by: Annotated[
        Literal["size", "allocated", "modified", "name"], Field(default="size", description="Ranking key.")
    ] = "size",
    older_than_days: Annotated[
        float | None, Field(default=None, ge=0, description="Only entries modified more than N days ago.")
    ] = None,
    use_allocated: Annotated[
        bool, Field(default=False, description="Show allocated disk space.")
    ] = False,
    refresh: RefreshArg = False,
    max_age_minutes: MaxAgeArg = 60,
    admin: AdminArg = False,
    filter: FilterArg = None,
    filter_exclude: FilterExcludeArg = None,
    timeout_seconds: TimeoutArg = 900,
) -> str:
    return _guard(
        _search_sync,
        pattern,
        path,
        regex,
        match_full_path,
        kind,
        limit,
        min_size_mb,
        sort_by,
        older_than_days,
        use_allocated,
        refresh,
        max_age_minutes,
        admin,
        filter,
        filter_exclude,
        timeout_seconds,
    )


@server.tool(
    name="wiztree_duplicates",
    description=(
        "Find duplicate files (same size and content) in parallel with NTFS hardlink "
        "deduplication. Files <=128 KB are hashed in full; larger files sample head/middle/tail "
        "64 KB windows (or whole file when verify='full')."
    ),
    annotations=_READ_ONLY,
)
async def wiztree_duplicates(
    path: PathArg = None,
    min_size_mb: Annotated[
        float, Field(default=1, ge=0, description="Ignore files smaller than N MB.")
    ] = 1,
    limit: Annotated[int, Field(default=25, ge=1, le=200, description="Max duplicate groups.")] = 25,
    paths_per_group: Annotated[int, Field(default=10, ge=2, le=100, description="Max paths per group.")] = 10,
    extensions: Annotated[
        list[str] | None, Field(default=None, description='Extensions filter, e.g. ["iso", ".mp4"].')
    ] = None,
    exclude_pattern: Annotated[
        str | None, Field(default=None, description="Exclude paths containing this text (case-insensitive).")
    ] = None,
    verify: Annotated[
        Literal["sample", "full"],
        Field(default="sample", description="'sample' (fast; full <=128 KB, head+mid+tail otherwise) or 'full' (whole-file hash)."),
    ] = "sample",
    max_read_gb: Annotated[
        float, Field(default=8, ge=0.1, le=1000, description="Read budget (GB) for verify='full'.")
    ] = 8,
    max_candidates: Annotated[
        int, Field(default=200000, ge=1000, le=5000000, description="Max files entering comparison.")
    ] = 200000,
    refresh: RefreshArg = False,
    max_age_minutes: MaxAgeArg = 60,
    admin: AdminArg = False,
    filter: FilterArg = None,
    filter_exclude: FilterExcludeArg = None,
    timeout_seconds: TimeoutArg = 900,
    ctx: Context = None,  # type: ignore[assignment]
) -> str:
    on_tick = _make_tick_callback(ctx, "Scanning for duplicate search")
    on_progress = _make_progress_callback(ctx)

    def _run() -> str:
        record, target, reused = snapshot_for(
            path, refresh, max_age_minutes, admin, filter, filter_exclude, timeout_seconds, on_tick=on_tick
        )
        scoped = target.lower() != record.root.lower()
        rf = RowFilter(
            under=target if scoped else None,
            min_size=int(min_size_mb * MB) if min_size_mb else None,
            extensions=extensions or None,
            exclude=exclude_pattern,
        )

        started = time.monotonic()
        report = find_duplicates(
            record.csv_path,
            record.root,
            rf,
            verify_full=verify == "full",
            max_read_bytes=int(max_read_gb * 1024 * MB),
            max_candidates=max_candidates,
            on_progress=on_progress,
        )
        elapsed = time.monotonic() - started

        if not report.groups:
            extra = (
                f" ({report.hardlinks_skipped:,} hardlink aliases skipped)"
                if report.hardlinks_skipped
                else ""
            )
            return join(
                snapshot_line(record, target, reused),
                f"No duplicates found among {report.candidates:,} files of at least "
                f"{human_bytes(int(min_size_mb * MB))}{extra}.",
            )

        headline = (
            f"{report.total_groups:,} duplicate groups, {report.total_copies:,} redundant copies, "
            f"{human_bytes(report.total_wasted)} reclaimable."
        )
        method = (
            "whole-file blake2b hash"
            if verify == "full"
            else "size + full <=128 KB or head/middle/tail 64 KB windows"
        )
        stats = (
            f"Compared {report.candidates:,} files by size, then hashed {report.hashed:,} unique files "
            f"({human_bytes(report.bytes_read)} read) in {human_duration(elapsed)}. Method: {method}."
        )

        notes = []
        if report.hardlinks_skipped:
            notes.append(f"{report.hardlinks_skipped:,} NTFS hardlink aliases skipped (0 bytes wasted).")
        if report.unreadable:
            notes.append(f"{report.unreadable:,} files could not be read and were skipped.")
        if report.budget_exhausted:
            notes.append(
                f"The {max_read_gb} GB read budget ran out; groups marked [sample] were not fully "
                "verified. Raise max_read_gb to confirm them."
            )
        if report.truncated:
            notes.append(
                f"Only the first {max_candidates:,} matching files were compared. Raise min_size_mb "
                "or max_candidates for full coverage."
            )

        blocks = []
        for index, group in enumerate(report.groups[:limit], start=1):
            mark = "" if group.verified else "  [sample]"
            header = (
                f"{index}. {human_bytes(group.size)} x {len(group.paths)} = "
                f"{human_bytes(group.wasted)} reclaimable{mark}"
            )
            shown = group.paths[:paths_per_group]
            lines = [f"   {p}" for p in shown]
            if len(group.paths) > len(shown):
                lines.append(f"   ... and {len(group.paths) - len(shown)} more copies")
            blocks.append("\n".join([header, *lines]))

        tail = ""
        if report.total_groups > limit:
            remaining = report.groups[limit:]
            tail = (
                f"+ {len(remaining):,} smaller groups worth "
                f"{human_bytes(sum(g.wasted for g in remaining))}."
            )

        return join(
            snapshot_line(record, target, reused),
            headline,
            stats,
            " ".join(notes),
            "\n\n".join(blocks),
            tail,
        )

    return await _guard_async(lambda: anyio.to_thread.run_sync(_run))


@server.tool(
    name="wiztree_treemap",
    description=(
        "Render WizTree's treemap of a drive, folder, or .mft/.csv file as a PNG. "
        "Reuses an unfiltered matching snapshot when available."
    ),
    annotations=_WRITE_ACTION,
    structured_output=False,
)
async def wiztree_treemap(
    path: PathArg = None,
    output_path: Annotated[
        str | None, Field(default=None, description="Destination PNG path (defaults to snapshot cache).")
    ] = None,
    width: Annotated[int, Field(default=1600, ge=160, le=7680, description="Image width (px).")] = 1600,
    height: Annotated[int, Field(default=1000, ge=120, le=4320, description="Image height (px).")] = 1000,
    grayscale: Annotated[bool, Field(default=False, description="Render in grayscale.")] = False,
    show_free_space: Annotated[bool, Field(default=False, description="Include free space block.")] = False,
    show_allocated: Annotated[bool, Field(default=False, description="Size blocks by allocated space.")] = False,
    return_image: Annotated[
        bool, Field(default=False, description="Return PNG inline (if <= 4 MB).")
    ] = False,
    refresh: RefreshArg = False,
    admin: AdminArg = False,
    timeout_seconds: TimeoutArg = 900,
    ctx: Context = None,  # type: ignore[assignment]
) -> list[Any]:
    on_tick = _make_tick_callback(ctx, "Rendering treemap")

    def _run() -> list[Any]:
        target = resolve_target(path)
        out = (
            Path(output_path).resolve()
            if output_path
            else cache_dir() / f"treemap-{int(time.time() * 1000)}.png"
        )
        out.parent.mkdir(parents=True, exist_ok=True)

        source = target
        note = "rendered from a fresh WizTree scan"
        reused_file = is_snapshot_file(target)
        if not refresh and not reused_file:
            for record in list_scans():
                if (
                    record.root.lower() == target.lower()
                    and not record.filter
                    and not record.filter_exclude
                    and record.export_max_depth is None
                    and record.export_folders
                    and record.export_files
                    and Path(record.csv_path).exists()
                ):
                    source = record.csv_path
                    reused_file = True
                    note = f"rendered from cached snapshot {record.id}"
                    break
        elif reused_file:
            note = f"rendered from {Path(target).suffix.lower()} file"

        if not reused_file and not Path(target).exists():
            raise WizTreeError(f"Path not found: {target}")

        effective_admin = False if reused_file else admin
        timeout = min(max(timeout_seconds, 10), 7200)
        run = run_wiztree(
            build_treemap_args(
                source,
                str(out),
                width,
                height,
                grayscale,
                show_free_space,
                show_allocated,
                effective_admin,
                str(config_dir()),
            ),
            timeout,
            on_tick=on_tick,
        )
        if run.timed_out:
            with contextlib.suppress(OSError):
                out.unlink(missing_ok=True)
            raise WizTreeError(f"Treemap generation for {target} timed out after {timeout}s.")
        if run.exit_code not in (0, None):
            with contextlib.suppress(OSError):
                out.unlink(missing_ok=True)
            raise WizTreeError(f"WizTree failed generating treemap for {target} (exit {run.exit_code}).")
        if not out.exists():
            raise WizTreeError(
                f"WizTree produced no treemap for {target} (exit {run.exit_code})."
            )

        size = out.stat().st_size
        summary = (
            f"Treemap of {target} -> {out} ({human_bytes(size)}, {note}, "
            f"{human_duration(run.duration)})."
        )
        if return_image:
            if size <= 4 * MB:
                return [summary, Image(path=str(out))]
            summary += f" (Inline image omitted: {human_bytes(size)} exceeds 4 MB limit.)"
        return [summary]

    return await _guard_async(lambda: anyio.to_thread.run_sync(_run))


@server.tool(
    name="wiztree_export_csv",
    description=(
        "Export a drive, folder, or .mft file to CSV with full WizTree CLI options "
        "(including optional /exportfiletypes summary CSV)."
    ),
    annotations=_WRITE_ACTION,
)
async def wiztree_export_csv(
    path: Annotated[
        str, Field(validation_alias=PATH_ALIASES, description="Drive, folder, or .mft file to scan.")
    ],
    output_path: Annotated[str, Field(description="Destination .csv file.")],
    include_folders: Annotated[bool, Field(default=True, description="Include folder rows.")] = True,
    include_files: Annotated[bool, Field(default=True, description="Include file rows.")] = True,
    drive_capacity: Annotated[
        bool, Field(default=True, description="Include DRIVECAPACITY/FREESPACE/USEDSPACE/RESERVEDSPACE columns.")
    ] = True,
    filetypes_output_path: Annotated[
        str | None, Field(default=None, description="Optional path for /exportfiletypes summary CSV.")
    ] = None,
    sort_by_filetypes: Annotated[
        int, Field(default=1, ge=0, le=2, description="0 = extension name, 1 = size desc, 2 = allocated desc.")
    ] = 1,
    filter: FilterArg = None,
    filter_exclude: FilterExcludeArg = None,
    filter_full_path: Annotated[
        bool, Field(default=False, description="Apply filters to full path.")
    ] = False,
    all_dates: Annotated[
        bool, Field(default=False, description="Add LASTACCESSDATE and CREATEDDATE columns.")
    ] = False,
    all_sizes: Annotated[
        bool, Field(default=False, description="Add FOLDERSIZE and FOLDERALLOCATED columns.")
    ] = False,
    mft_rec_no: Annotated[
        bool, Field(default=False, description="Add MFTRECNO and MFTPARENTRECNO columns.")
    ] = False,
    split_file_name: Annotated[
        bool, Field(default=False, description="Add ROOT, FOLDERNAME, FILENAME and FILEEXT columns.")
    ] = False,
    percent_of_parent: Annotated[
        bool, Field(default=False, description="Add PERCENTOFPARENT column.")
    ] = False,
    utc_time: Annotated[bool, Field(default=False, description="Write timestamps in UTC.")] = False,
    sort_by: Annotated[
        int,
        Field(default=1, ge=0, le=3, description="0 = file name, 1 = size desc, 2 = allocated desc, 3 = modified desc."),
    ] = 1,
    export_limit: Annotated[
        int | None, Field(default=None, ge=1, description="Stop after N exported rows.")
    ] = None,
    export_max_depth: Annotated[
        int | None, Field(default=None, ge=1, description="Only export N levels below root.")
    ] = None,
    admin: AdminArg = False,
    timeout_seconds: TimeoutArg = 900,
    ctx: Context = None,  # type: ignore[assignment]
) -> str:
    on_tick = _make_tick_callback(ctx, f"Exporting {path}")

    def _run() -> str:
        if not include_folders and not include_files:
            raise WizTreeError(
                "At least one of include_folders or include_files must be true."
            )
        target = norm_path(path)
        if not Path(target).exists():
            raise WizTreeError(f"Path not found: {target}")
        out = Path(output_path).resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        ft_out: Path | None = None
        if filetypes_output_path:
            ft_out = Path(filetypes_output_path).resolve()
            ft_out.parent.mkdir(parents=True, exist_ok=True)

        effective_admin = False if is_snapshot_file(target) else admin
        options = ExportOptions(
            export_folders=include_folders,
            export_files=include_files,
            drive_capacity=drive_capacity,
            filter=filter,
            filter_exclude=filter_exclude,
            filter_full_path=filter_full_path,
            all_dates=all_dates,
            all_sizes=all_sizes,
            mft_rec_no=mft_rec_no,
            split_file_name=split_file_name,
            percent_of_parent=percent_of_parent,
            utc_time=utc_time,
            sort_by=sort_by,
            export_limit=export_limit,
            export_max_depth=export_max_depth,
            filetypes_out=str(ft_out) if ft_out else None,
            sort_by_filetypes=sort_by_filetypes,
            admin=effective_admin,
        )
        timeout = min(max(timeout_seconds, 10), 7200)
        run = run_wiztree(
            build_export_args(target, str(out), options, str(config_dir())),
            timeout,
            on_tick=on_tick,
        )
        if run.timed_out:
            with contextlib.suppress(OSError):
                out.unlink(missing_ok=True)
                if ft_out:
                    ft_out.unlink(missing_ok=True)
            raise WizTreeError(f"Export of {target} timed out after {timeout}s.")
        if run.exit_code not in (0, None):
            with contextlib.suppress(OSError):
                out.unlink(missing_ok=True)
                if ft_out:
                    ft_out.unlink(missing_ok=True)
            raise WizTreeError(f"WizTree failed exporting {target} (exit {run.exit_code}).")
        if not out.exists():
            raise WizTreeError(f"WizTree produced no export for {target} (exit {run.exit_code}).")

        msg = (
            f"Exported {target} to {out} ({human_bytes(out.stat().st_size)}) "
            f"in {human_duration(run.duration)}."
        )
        if ft_out and ft_out.exists():
            msg += f" File types summary: {ft_out} ({human_bytes(ft_out.stat().st_size)})."
        return msg

    return await _guard_async(lambda: anyio.to_thread.run_sync(_run))


@server.tool(
    name="wiztree_dump_mft",
    description=(
        "Dump an NTFS volume's raw Master File Table (.mft) via /dumpmftfile. "
        "Requires admin (default true). The saved .mft file can then be queried or rendered "
        "offline via wiztree_scan / wiztree_treemap / wiztree_export_csv without UAC prompts."
    ),
    annotations=_WRITE_ACTION,
)
async def wiztree_dump_mft(
    path: Annotated[
        str, Field(validation_alias=PATH_ALIASES, description='NTFS drive letter to dump, e.g. "C:".')
    ],
    output_path: Annotated[
        str | None, Field(default=None, description="Destination .mft file (defaults to snapshot cache).")
    ] = None,
    admin: Annotated[
        bool, Field(default=True, description="Run elevated (required to read NTFS MFT).")
    ] = True,
    timeout_seconds: TimeoutArg = 900,
    ctx: Context = None,  # type: ignore[assignment]
) -> str:
    on_tick = _make_tick_callback(ctx, f"Dumping MFT for {path}")

    def _run() -> str:
        target = norm_path(path)
        if len(target) != 3 or target[1:] != ":\\":
            raise WizTreeError(
                f"wiztree_dump_mft expects a drive root such as 'C:', got: {target}"
            )
        drive_letter = target[0].lower()
        out = (
            Path(output_path).resolve()
            if output_path
            else cache_dir() / f"mft-{drive_letter}-{time.strftime('%Y%m%d-%H%M%S')}.mft"
        )
        out.parent.mkdir(parents=True, exist_ok=True)
        timeout = min(max(timeout_seconds, 10), 7200)
        run = run_wiztree(
            build_dumpmft_args(target, str(out), admin=admin, config_folder=str(config_dir())),
            timeout,
            on_tick=on_tick,
        )
        if run.timed_out:
            with contextlib.suppress(OSError):
                out.unlink(missing_ok=True)
            raise WizTreeError(f"MFT dump for {target} timed out after {timeout}s.")
        if run.exit_code not in (0, None):
            with contextlib.suppress(OSError):
                out.unlink(missing_ok=True)
            raise WizTreeError(f"WizTree failed dumping MFT for {target} (exit {run.exit_code}).")
        if not out.exists():
            raise WizTreeError(
                f"WizTree produced no MFT dump for {target}. Ensure the drive is NTFS and admin=true."
            )
        return (
            f"Dumped MFT of {target} to {out} ({human_bytes(out.stat().st_size)}) "
            f"in {human_duration(run.duration)}. "
            f"You can now scan it offline without UAC via wiztree_scan(path='{out}')."
        )

    return await _guard_async(lambda: anyio.to_thread.run_sync(_run))


def _gui_state_sync() -> str:
    instances = find_gui_instances()
    if not instances:
        return (
            "No WizTree window is open. Use wiztree_open_gui to start one, or just pass an "
            "explicit path to the query tools - they do not need the GUI."
        )

    blocks = []
    for index, gui in enumerate(instances, start=1):
        lines = [
            f"{index}. WizTree window (pid {gui.pid})",
            f"   Title           : {gui.title or '(none)'}",
            f"   Loaded target   : {gui.target or 'nothing scanned yet'}",
        ]
        if gui.drive_selection:
            lines.append(f"   Drive selector  : {gui.drive_selection}")
        if gui.drive_choices:
            lines.append(f"   Available       : {', '.join(gui.drive_choices)}")
        if gui.tabs:
            lines.append(f"   Tabs            : {', '.join(gui.tabs)}")
        if gui.status:
            lines.append(f"   Status bar      : {gui.status}")
        if not gui.responding:
            lines.append("   (window is busy, probably mid-scan)")
        blocks.append("\n".join(lines))

    targets = [gui.target for gui in instances if gui.target]
    hint = ""
    if targets:
        hint = (
            f"To answer questions about what is on screen, query {targets[0]} with the other "
            "tools. If the user scanned it elevated in the GUI, exporting from WizTree "
            "(File > Export) and calling wiztree_import_csv avoids rescanning it here."
        )
    return join("\n\n".join(blocks), hint)


@server.tool(
    name="wiztree_gui_state",
    description=(
        "Inspect open WizTree GUI windows and report loaded target, drive selector, tabs and "
        "status bar. (Result rows are owner-drawn and cannot be read directly.)"
    ),
    annotations=_READ_ONLY,
)
def wiztree_gui_state() -> str:
    return _guard(_gui_state_sync)


@server.tool(
    name="wiztree_open_gui",
    description="Open the WizTree GUI on a drive or folder (returns immediately; stays open for the user).",
    annotations=_WRITE_ACTION,
)
def wiztree_open_gui(
    path: Annotated[
        str | None,
        Field(default=None, validation_alias=PATH_ALIASES, description='Drive or folder to open, e.g. "D:".'),
    ] = None,
    admin: Annotated[
        bool, Field(default=False, description="Launch the GUI elevated (triggers UAC).")
    ] = False,
) -> str:
    def _run() -> str:
        target = norm_path(path) if path else None
        if target and not Path(target).exists():
            raise WizTreeError(f"Path not found: {target}")
        pid = launch_gui(target, admin=admin)
        where = target or "no target"
        return (
            f"Opened WizTree on {where} (pid {pid}). The window belongs to the user now - it stays "
            "open and this server keeps working alongside it."
        )

    return _guard(_run)


def _import_csv_sync(csv_path: str, root: str | None) -> str:
    source = Path(csv_path).resolve()
    if not source.is_file():
        raise WizTreeError(f"CSV not found: {source}")

    summary = summarize_csv_single_pass(str(source), expected_root=root)
    if not summary.meta.rows:
        raise WizTreeError(
            f"{source} does not look like a WizTree export (no data rows found). "
            "Export it from WizTree with File > Export, not from another tool."
        )

    derived = summary.derived_root
    if not derived:
        raise WizTreeError(f"Could not derive scan root for {source}; pass 'root' explicitly.")

    scan_id = hashlib.sha1(f"import{source}{time.time_ns()}".encode()).hexdigest()[:12]
    drive = summary.meta.drive or DriveInfo()
    extra = summary.meta.extra_index
    record = ScanRecord(
        id=scan_id,
        root=derived,
        csv_path=str(source),
        created_at=time.time(),
        duration=0.0,
        csv_bytes=source.stat().st_size,
        rows=summary.meta.rows,
        admin=False,
        signature=_signature(None, None),
        total_size=summary.total_size,
        total_allocated=summary.total_allocated,
        total_files=summary.total_files,
        total_folders=summary.total_folders,
        drive_capacity=drive.capacity,
        drive_free=drive.free,
        drive_used=drive.used,
        owned=False,
        all_dates=("CREATEDDATE" in extra and "LASTACCESSDATE" in extra),
        all_sizes=("FOLDERSIZE" in extra and "FOLDERALLOCATED" in extra),
        mft_rec_no=("MFTRECNO" in extra),
    )
    register_scan(record)
    schedule_record_index(record)

    return join(
        f"Imported {source} as snapshot {scan_id}.",
        "\n".join(
            [
                f"Root        : {derived}",
                f"Rows        : {summary.meta.rows:,}",
                f"Total size  : {human_bytes(summary.total_size)}",
                f"Allocated   : {human_bytes(summary.total_allocated)}",
                f"Contents    : {summary.total_files:,} files in {summary.total_folders:,} folders",
            ]
        ),
        f"Query it like any other snapshot, e.g. wiztree_top_files with path={derived}. "
        "The CSV stays where it is; clearing the cache only stops tracking it.",
    )


@server.tool(
    name="wiztree_import_csv",
    description="Register an existing WizTree CSV export as a queryable snapshot (never modifies or deletes the file).",
    annotations=_WRITE_IDEMPOTENT,
)
def wiztree_import_csv(
    csv_path: Annotated[
        str,
        Field(
            validation_alias=AliasChoices("csv_path", "path", "file", "csv"),
            description="Path to a CSV exported by WizTree.",
        ),
    ],
    root: Annotated[
        str | None, Field(default=None, description="Explicit scan root if not derivable from CSV.")
    ] = None,
) -> str:
    return _guard(_import_csv_sync, csv_path, root)


def _diff_sync(
    before_id: str | None,
    after_id: str | None,
    path: str | None,
    limit: int,
    min_delta_mb: float,
    use_allocated: bool,
) -> str:
    scans = list_scans()
    if before_id and after_id:
        old_rec = get_scan(before_id)
        new_rec = get_scan(after_id)
        if old_rec is None:
            raise WizTreeError(f"Unknown before_id snapshot: {before_id}")
        if new_rec is None:
            raise WizTreeError(f"Unknown after_id snapshot: {after_id}")
    elif before_id or after_id:
        raise WizTreeError("Specify both before_id and after_id, or omit both to compare the 2 latest scans for 'path'.")
    else:
        target = norm_path(path) if path else None
        candidates = (
            [r for r in scans if r.root.lower() == target.lower()]
            if target
            else scans
        )
        if len(candidates) < 2:
            scope = f" for {target}" if target else ""
            raise WizTreeError(
                f"Need at least 2 cached snapshots{scope} to compute a diff (found {len(candidates)}). "
                "Run wiztree_scan with refresh=true first."
            )
        new_rec, old_rec = candidates[0], candidates[1]

    _attach_index(old_rec)
    _attach_index(new_rec)
    under: str | None = None
    if path:
        norm = norm_path(path)
        if norm.lower() != old_rec.root.lower() or norm.lower() != new_rec.root.lower():
            under = norm

    report = diff_scans(
        old_rec,
        new_rec,
        under=under,
        limit=limit,
        min_delta_bytes=int(min_delta_mb * MB),
        use_allocated=use_allocated,
    )
    return render_diff(report, old_rec, new_rec, use_allocated=use_allocated)


@server.tool(
    name="wiztree_diff",
    description=(
        "Compare two snapshots to find growing/shrinking folders and newly added/removed files. "
        "Pass before_id and after_id, or omit them to compare the 2 most recent scans for path."
    ),
    annotations=_READ_ONLY,
)
def wiztree_diff(
    before_id: Annotated[str | None, Field(default=None, description="Older snapshot id.")] = None,
    after_id: Annotated[str | None, Field(default=None, description="Newer snapshot id.")] = None,
    path: PathArg = None,
    limit: Annotated[int, Field(default=20, ge=1, le=200, description="Max items per section.")] = 20,
    min_delta_mb: Annotated[float, Field(default=0, ge=0, description="Ignore changes smaller than N MB.")] = 0,
    use_allocated: Annotated[bool, Field(default=False, description="Compare allocated disk space.")] = False,
) -> str:
    return _guard(_diff_sync, before_id, after_id, path, limit, min_delta_mb, use_allocated)


@server.tool(
    name="wiztree_list_scans",
    description="Show cached WizTree snapshots with root, age, sizes, admin flag, index and filetypes status.",
    annotations=_READ_ONLY,
)
def wiztree_list_scans() -> str:
    scans = list_scans()
    if not scans:
        return "No cached snapshots. Run wiztree_scan first."
    rows = [
        [
            record.id,
            record.root,
            f"{int((time.time() - record.created_at) / 60)} min",
            human_bytes(record.total_size),
            f"{record.total_files:,}",
            f"{record.rows:,}",
            human_bytes(record.csv_bytes),
            "yes" if record.admin else "no",
            "yes"
            if (record.db_path and Path(record.db_path).is_file())
            else ("building..." if is_indexing(record.id) else "no"),
            "yes" if (record.filetypes_csv and Path(record.filetypes_csv).is_file()) else "no",
            "yes" if (record.filter or record.filter_exclude or record.export_max_depth) else "no",
        ]
        for record in scans
    ]
    return markdown_table(
        ["ID", "Root", "Age", "Total size", "Files", "CSV rows", "CSV size", "Admin", "Indexed", "Types", "Filtered"],
        rows,
        (3, 4, 5, 6),
    )


@server.tool(
    name="wiztree_clear_cache",
    description="Delete cached snapshots, sidecar indexes/filetypes CSVs, and cached treemap PNGs (never deletes imported CSVs).",
    annotations=_DESTRUCTIVE,
)
def wiztree_clear_cache(
    id: Annotated[
        str | None,
        Field(default=None, description="Snapshot id from wiztree_list_scans. Omit to clear everything."),
    ] = None,
) -> str:
    def _run() -> str:
        if id and not any(record.id == id for record in list_scans()):
            raise WizTreeError(f"Unknown snapshot id: {id}")
        removed = clear_scans(id)
        plural = "" if removed == 1 else "s"
        return f"Removed {removed} cached snapshot{plural} from {cache_dir()}."

    return _guard(_run)


def main() -> None:
    if sys.platform != "win32":
        print("wiztree-mcp only runs on Windows: WizTree is a Windows application.", file=sys.stderr)
        raise SystemExit(1)
    print(f"wiztree-mcp {VERSION} ready (cache: {cache_dir()})", file=sys.stderr)
    server.run(transport="stdio")
