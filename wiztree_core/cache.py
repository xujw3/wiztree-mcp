"""Thread-safe snapshot registry, cache pruning, sidecar lifecycle, and ensure_scan."""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import os
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

from .cli import ExportOptions, build_export_args, ensure_headless_config, run_wiztree
from .csv_reader import DriveInfo, SinglePassSummary, summarize_csv_single_pass
from .index import (
    cancel_index,
    ensure_index,
    is_db_ready,
    schedule_index,
    target_db_path,
)
from .utils import WizTreeError, is_snapshot_file, is_under, norm_path

_REGISTRY_LOCK = threading.RLock()


def cache_dir() -> Path:
    override = os.environ.get("WIZTREE_MCP_CACHE")
    if override:
        base = Path(override)
    else:
        local = os.environ.get("LOCALAPPDATA")
        base = Path(local) / "wiztree-mcp" if local else Path(os.environ.get("TEMP", ".")) / "wiztree-mcp"
    base.mkdir(parents=True, exist_ok=True)
    return base


def config_dir() -> Path:
    return ensure_headless_config(cache_dir() / "wiztree-config")


def _registry_file() -> Path:
    return cache_dir() / "scans.json"


@dataclass
class ScanRecord:
    id: str
    root: str
    csv_path: str
    created_at: float
    duration: float
    csv_bytes: int
    rows: int
    admin: bool
    signature: str
    total_size: int
    total_allocated: int
    total_files: int
    total_folders: int
    filter: str | None = None
    filter_exclude: str | None = None
    drive_capacity: int = 0
    drive_free: int = 0
    drive_used: int = 0
    # False for CSVs the user exported themselves: those are never deleted by
    # pruning or by wiztree_clear_cache, we only stop tracking them.
    owned: bool = True
    filetypes_csv: str | None = None
    db_path: str | None = None
    filter_full_path: bool = False
    all_dates: bool = False
    all_sizes: bool = False
    mft_rec_no: bool = False
    export_max_depth: int | None = None
    export_folders: bool = True
    export_files: bool = True
    source_mft: str | None = None


_RECORD_FIELDS = frozenset(f.name for f in dataclasses.fields(ScanRecord))


def _load_registry() -> list[ScanRecord]:
    with _REGISTRY_LOCK:
        try:
            raw = json.loads(_registry_file().read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        records: list[ScanRecord] = []
        for item in raw if isinstance(raw, list) else []:
            if not isinstance(item, dict):
                continue
            filtered = {k: v for k, v in item.items() if k in _RECORD_FIELDS}
            with contextlib.suppress(TypeError):
                records.append(ScanRecord(**filtered))
        return records


def _save_registry(records: list[ScanRecord]) -> None:
    with _REGISTRY_LOCK:
        reg = _registry_file()
        tmp = reg.with_name(reg.name + ".tmp")
        tmp.write_text(json.dumps([asdict(r) for r in records], indent=2), encoding="utf-8")
        os.replace(tmp, reg)


def _remove_record_files(record: ScanRecord) -> None:
    if record.owned:
        with contextlib.suppress(OSError):
            Path(record.csv_path).unlink(missing_ok=True)
        if record.filetypes_csv:
            with contextlib.suppress(OSError):
                Path(record.filetypes_csv).unlink(missing_ok=True)
    # SQLite index files (and any .tmp siblings) are always owned by wiztree-mcp.
    db_candidates: set[Path] = set()
    if record.db_path:
        db_candidates.add(Path(record.db_path))
    db_candidates.add(target_db_path(record, cache_dir()))
    for db_path in db_candidates:
        with contextlib.suppress(OSError):
            db_path.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            db_path.with_name(db_path.name + ".tmp").unlink(missing_ok=True)


def _finalize_removed(records: list[ScanRecord]) -> None:
    """Cancel background index builds and remove files OUTSIDE _REGISTRY_LOCK."""
    for record in records:
        cancel_index(record.id)
        _remove_record_files(record)


def _prune_treemaps(*, remove_all: bool = False) -> None:
    try:
        folder = cache_dir()
        pngs = [p for p in folder.glob("treemap-*.png") if p.is_file()]
    except OSError:
        return
    if remove_all:
        for p in pngs:
            with contextlib.suppress(OSError):
                p.unlink(missing_ok=True)
        return
    limit = max(1, int(os.environ.get("WIZTREE_MCP_MAX_TREEMAPS", "20")))
    pngs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    for p in pngs[limit:]:
        with contextlib.suppress(OSError):
            p.unlink(missing_ok=True)


def list_scans() -> list[ScanRecord]:
    with _REGISTRY_LOCK:
        records = [r for r in _load_registry() if Path(r.csv_path).exists()]
        records.sort(key=lambda r: r.created_at, reverse=True)
        return records


def get_scan(scan_id: str) -> ScanRecord | None:
    for record in list_scans():
        if record.id == scan_id:
            return record
    return None


def register_scan(record: ScanRecord) -> None:
    with _REGISTRY_LOCK:
        records = _load_registry()
        records.append(record)
        _save_registry(records)
        evicted = _prune_locked()
    _finalize_removed(evicted)
    _prune_treemaps(remove_all=False)


def update_scan_db_path(scan_id: str, db_path: str) -> None:
    with _REGISTRY_LOCK:
        records = _load_registry()
        changed = False
        for record in records:
            if record.id == scan_id and record.db_path != db_path:
                record.db_path = db_path
                changed = True
        if changed:
            _save_registry(records)


def clear_scans(scan_id: str | None = None) -> int:
    with _REGISTRY_LOCK:
        keep: list[ScanRecord] = []
        removed: list[ScanRecord] = []
        for record in _load_registry():
            if scan_id and record.id != scan_id:
                keep.append(record)
                continue
            removed.append(record)
        _save_registry(keep)
    # Cancel background jobs and delete files after releasing _REGISTRY_LOCK to prevent deadlock.
    _finalize_removed(removed)
    if scan_id is None:
        _prune_treemaps(remove_all=True)
    return len(removed)


def _prune_locked() -> list[ScanRecord]:
    limit = max(1, int(os.environ.get("WIZTREE_MCP_MAX_SCANS", "12")))
    records = _load_registry()
    records.sort(key=lambda r: r.created_at, reverse=True)
    evicted = records[limit:]
    _save_registry([r for r in records[:limit] if Path(r.csv_path).exists()])
    return evicted


def _prune() -> None:
    with _REGISTRY_LOCK:
        evicted = _prune_locked()
    _finalize_removed(evicted)
    _prune_treemaps(remove_all=False)


def _signature(
    filter_: str | None,
    filter_exclude: str | None,
    *,
    filter_full_path: bool = False,
    export_max_depth: int | None = None,
    export_folders: bool = True,
    export_files: bool = True,
    source_mft: str | None = None,
) -> str:
    return json.dumps(
        {
            "d": export_max_depth,
            "f": filter_ or "",
            "fd": export_folders,
            "ff": filter_full_path,
            "fl": export_files,
            "m": (source_mft or "").lower(),
            "x": filter_exclude or "",
        },
        sort_keys=True,
    )


def schedule_record_index(record: ScanRecord, *, force: bool = False) -> bool:
    """Schedule a non-blocking background SQLite index build for `record`."""
    return schedule_index(
        record,
        cache_dir(),
        force=force,
        on_built=lambda path: update_scan_db_path(record.id, path),
        should_commit=lambda: get_scan(record.id) is not None,
    )


def attach_ready_index(record: ScanRecord) -> str | None:
    """Return a fresh SQLite index path immediately, or schedule one in background."""
    ready = is_db_ready(record, cache_dir())
    if ready is not None:
        if record.db_path != ready:
            record.db_path = ready
            update_scan_db_path(record.id, ready)
        return ready
    schedule_record_index(record)
    return None


def ensure_record_index(record: ScanRecord, *, force: bool = False) -> str | None:
    """Ensure SQLite index exists when row count crosses threshold (or force=True)."""
    if record.db_path and Path(record.db_path).is_file():
        return record.db_path
    return ensure_index(
        record,
        cache_dir(),
        force=force,
        on_built=lambda path: update_scan_db_path(record.id, path),
        should_commit=lambda: get_scan(record.id) is not None,
    )


def _find_covering(
    target: str,
    signature: str,
    max_age_minutes: int,
    *,
    admin: bool,
    is_file_source: bool,
    all_dates: bool,
    all_sizes: bool,
    mft_rec_no: bool,
) -> ScanRecord | None:
    max_age = max(0, max_age_minutes) * 60
    now = time.time()
    covering = [
        r
        for r in list_scans()
        if r.signature == signature
        and now - r.created_at <= max_age
        and (
            (is_file_source and source_mft is not None and r.source_mft is not None and r.source_mft.lower() == target.lower())
            or (not is_file_source and is_under(target, r.root))
        )
        and (not admin or is_file_source or r.admin)
        and (not all_dates or r.all_dates)
        and (not all_sizes or r.all_sizes)
        and (not mft_rec_no or r.mft_rec_no)
    ]
    # Most specific root first, then most recent.
    covering.sort(key=lambda r: (len(r.root), r.created_at), reverse=True)
    return covering[0] if covering else None


def _cleanup_partial(*paths: Path) -> None:
    for path in paths:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


def ensure_scan_with_summary(
    raw_target: str,
    *,
    refresh: bool = False,
    max_age_minutes: int = 60,
    admin: bool = False,
    filter_: str | None = None,
    filter_exclude: str | None = None,
    filter_full_path: bool = False,
    all_dates: bool = False,
    all_sizes: bool = False,
    mft_rec_no: bool = False,
    export_max_depth: int | None = None,
    timeout_seconds: int = 900,
    top_level_limit: int = 0,
    on_tick: Callable[[float], None] | None = None,
    runner=None,
) -> tuple[ScanRecord, bool, SinglePassSummary | None]:
    """Return a snapshot covering `raw_target`, scanning only when needed."""
    target = norm_path(raw_target)
    is_file_source = is_snapshot_file(target)
    effective_admin = False if is_file_source else admin
    source_mft = target if is_file_source and target.lower().endswith(".mft") else None

    signature = _signature(
        filter_,
        filter_exclude,
        filter_full_path=filter_full_path,
        export_max_depth=export_max_depth,
        source_mft=source_mft,
    )

    if not refresh:
        found = _find_covering(
            target,
            signature,
            max_age_minutes,
            admin=effective_admin,
            is_file_source=is_file_source,
            all_dates=all_dates,
            all_sizes=all_sizes,
            mft_rec_no=mft_rec_no,
        )
        if found is not None:
            return found, True, None

    if not Path(target).exists():
        raise WizTreeError(f"Path not found or not accessible: {target}")

    scan_id = hashlib.sha1(
        f"{target.lower()}{signature}{time.time_ns()}{threading.get_ident()}".encode()
    ).hexdigest()[:12]
    csv_path = cache_dir() / f"scan-{scan_id}.csv"
    ft_path = cache_dir() / f"scan-{scan_id}.filetypes.csv"

    options = ExportOptions(
        filter=filter_,
        filter_exclude=filter_exclude,
        filter_full_path=filter_full_path,
        all_dates=all_dates,
        all_sizes=all_sizes,
        mft_rec_no=mft_rec_no,
        export_max_depth=export_max_depth,
        sort_by=1,
        filetypes_out=str(ft_path),
        sort_by_filetypes=1,
        admin=effective_admin,
    )
    timeout = min(max(timeout_seconds, 10), 7200)
    exec_fn = runner or run_wiztree
    run = exec_fn(
        build_export_args(target, str(csv_path), options, str(config_dir())),
        timeout,
        on_tick=on_tick,
    )

    if run.timed_out:
        _cleanup_partial(csv_path, ft_path)
        raise WizTreeError(
            f"Scan of {target} aborted after {timeout}s. Raise timeout_seconds, or "
            "pass admin=true to read the NTFS master file table (far faster on whole volumes)."
        )
    if run.exit_code not in (0, None):
        _cleanup_partial(csv_path, ft_path)
        raise WizTreeError(
            f"WizTree failed while scanning {target} (exit code {run.exit_code})."
        )
    if not csv_path.exists():
        _cleanup_partial(ft_path)
        raise WizTreeError(
            f"WizTree produced no export for {target} (exit code {run.exit_code}). "
            "Check that the path exists and is readable; a whole volume may require admin=true."
        )

    summary = summarize_csv_single_pass(
        str(csv_path),
        expected_root=None if is_file_source else target,
        top_level_limit=top_level_limit,
        use_allocated=False,
    )
    drive = summary.meta.drive or DriveInfo()
    extra = summary.meta.extra_index
    ft_file: str | None = None
    with contextlib.suppress(OSError):
        if ft_path.is_file() and ft_path.stat().st_size > 0:
            ft_file = str(ft_path)

    record = ScanRecord(
        id=scan_id,
        root=summary.derived_root or target,
        csv_path=str(csv_path),
        created_at=time.time(),
        duration=run.duration,
        csv_bytes=csv_path.stat().st_size,
        rows=summary.meta.rows,
        admin=effective_admin,
        signature=signature,
        total_size=summary.total_size,
        total_allocated=summary.total_allocated,
        total_files=summary.total_files,
        total_folders=summary.total_folders,
        filter=filter_,
        filter_exclude=filter_exclude,
        drive_capacity=drive.capacity,
        drive_free=drive.free,
        drive_used=drive.used,
        owned=True,
        filetypes_csv=ft_file,
        filter_full_path=filter_full_path,
        all_dates=("CREATEDDATE" in extra and "LASTACCESSDATE" in extra),
        all_sizes=("FOLDERSIZE" in extra and "FOLDERALLOCATED" in extra),
        mft_rec_no=("MFTRECNO" in extra),
        export_max_depth=export_max_depth,
        export_folders=True,
        export_files=True,
        source_mft=source_mft,
    )

    register_scan(record)
    schedule_record_index(record)
    return record, False, summary


def ensure_scan(
    raw_target: str,
    *,
    refresh: bool = False,
    max_age_minutes: int = 60,
    admin: bool = False,
    filter_: str | None = None,
    filter_exclude: str | None = None,
    filter_full_path: bool = False,
    all_dates: bool = False,
    all_sizes: bool = False,
    mft_rec_no: bool = False,
    export_max_depth: int | None = None,
    timeout_seconds: int = 900,
    on_tick: Callable[[float], None] | None = None,
    runner=None,
) -> tuple[ScanRecord, bool]:
    """Return a snapshot covering `raw_target`, scanning only when needed."""
    record, reused, _ = ensure_scan_with_summary(
        raw_target,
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
        runner=runner,
    )
    return record, reused
