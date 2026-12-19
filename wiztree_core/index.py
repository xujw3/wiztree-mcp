"""Lazy SQLite index builder and query acceleration for large WizTree CSV snapshots."""

from __future__ import annotations

import contextlib
import os
import queue
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .csv_reader import (
    _build_extra_indices,
    _clean_path,
    _parse_header_and_first_data,
    _to_int,
    split_wiztree_line,
)
from .utils import base_name, depth_below, ext_of, parent_of, sortable_date

SCHEMA_VERSION = "1"
SQLITE_ROW_THRESHOLD = int(os.environ.get("WIZTREE_MCP_SQLITE_THRESHOLD", "25000"))

_BUILD_LOCKS_GUARD = threading.Lock()
_BUILD_LOCKS: dict[str, threading.Lock] = {}

_BG_LOCK = threading.Lock()
_BG_JOBS: dict[str, _IndexJob] = {}
_BG_QUEUE: queue.Queue[_IndexJob] = queue.Queue()
_BG_WORKER: threading.Thread | None = None


@dataclass
class _IndexJob:
    scan_id: str
    record: Any
    cache_folder: Path
    force: bool
    on_built: Callable[[str], None] | None
    should_commit: Callable[[], bool] | None
    cancel_event: threading.Event
    done_event: threading.Event


def sqlite_row_threshold() -> int:
    """Return the active SQLite indexing threshold (supports env overrides at runtime)."""
    raw = os.environ.get("WIZTREE_MCP_SQLITE_THRESHOLD")
    if raw is None or not raw.strip():
        return SQLITE_ROW_THRESHOLD
    try:
        return max(1, int(raw))
    except ValueError:
        return SQLITE_ROW_THRESHOLD


def _lock_for(key: str) -> threading.Lock:
    with _BUILD_LOCKS_GUARD:
        lock = _BUILD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _BUILD_LOCKS[key] = lock
        return lock


def target_db_path(record: Any, cache_folder: Path) -> Path:
    if record.owned:
        return Path(record.csv_path).with_suffix(".db")
    return cache_folder / f"idx-{record.id}.db"


def _is_db_fresh(db_path: Path, csv_path: Path) -> bool:
    if not db_path.is_file():
        return False
    try:
        st = csv_path.stat()
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        finally:
            conn.close()
        return (
            meta.get("schema_version") == SCHEMA_VERSION
            and meta.get("csv_size") == str(st.st_size)
            and meta.get("csv_mtime_ns") == str(st.st_mtime_ns)
        )
    except (OSError, sqlite3.Error):
        return False


def is_db_ready(record: Any, cache_folder: Path) -> str | None:
    """Return the fresh SQLite db path without blocking or scheduling a build."""
    csv_path = Path(record.csv_path)
    if not csv_path.is_file():
        return None
    if record.db_path:
        explicit = Path(record.db_path)
        if _is_db_fresh(explicit, csv_path):
            return str(explicit)
    db_path = target_db_path(record, cache_folder)
    if _is_db_fresh(db_path, csv_path):
        return str(db_path)
    return None


def _aborted(
    cancel_event: threading.Event | None,
    csv_path: Path,
    should_commit: Callable[[], bool] | None = None,
    *,
    check_commit: bool = False,
) -> bool:
    if cancel_event is not None and cancel_event.is_set():
        return True
    if not csv_path.is_file():
        return True
    if check_commit and should_commit is not None and not should_commit():
        return True
    return False


def ensure_index(
    record: Any,
    cache_folder: Path,
    *,
    force: bool = False,
    on_built: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    should_commit: Callable[[], bool] | None = None,
) -> str | None:
    """Build or verify a SQLite index for `record` if large enough (or `force=True`)."""
    if not force and record.rows < sqlite_row_threshold():
        return None
    csv_path = Path(record.csv_path)
    if _aborted(cancel_event, csv_path):
        return None

    db_path = target_db_path(record, cache_folder)
    if _is_db_fresh(db_path, csv_path):
        if _aborted(cancel_event, csv_path, should_commit, check_commit=True):
            return None
        if record.db_path != str(db_path) and on_built is not None:
            on_built(str(db_path))
        return str(db_path)

    lock = _lock_for(str(db_path))
    with lock:
        if _aborted(cancel_event, csv_path):
            return None
        if _is_db_fresh(db_path, csv_path):
            if _aborted(cancel_event, csv_path, should_commit, check_commit=True):
                return None
            if record.db_path != str(db_path) and on_built is not None:
                on_built(str(db_path))
            return str(db_path)

        tmp_path = db_path.with_name(db_path.name + ".tmp")
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        db_path.parent.mkdir(parents=True, exist_ok=True)

        st = csv_path.stat()
        conn = sqlite3.connect(str(tmp_path))
        cancelled = False
        try:
            conn.execute("PRAGMA synchronous=OFF")
            conn.execute("PRAGMA journal_mode=OFF")
            conn.execute("PRAGMA temp_store=MEMORY")
            conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute(
                """
                CREATE TABLE rows (
                    path TEXT NOT NULL,
                    path_lower TEXT NOT NULL,
                    parent_lower TEXT NOT NULL,
                    name TEXT NOT NULL,
                    ext TEXT NOT NULL,
                    is_folder INTEGER NOT NULL,
                    depth INTEGER NOT NULL,
                    size INTEGER NOT NULL,
                    allocated INTEGER NOT NULL,
                    own_size INTEGER NOT NULL,
                    own_allocated INTEGER NOT NULL,
                    modified TEXT NOT NULL,
                    accessed TEXT NOT NULL,
                    created TEXT NOT NULL,
                    attributes INTEGER NOT NULL,
                    files INTEGER NOT NULL,
                    folders INTEGER NOT NULL,
                    mft_rec_no INTEGER NOT NULL
                )
                """
            )

            batch: list[tuple[Any, ...]] = []
            root = record.root
            with open(csv_path, encoding="utf-8-sig", newline="") as handle:
                header, first_data = _parse_header_and_first_data(handle)
                extra = _build_extra_indices(header)
                created_idx = extra.get("CREATEDDATE", -1)
                accessed_idx = extra.get("LASTACCESSDATE", -1)
                own_size_idx = extra.get("FOLDERSIZE", -1)
                own_alloc_idx = extra.get("FOLDERALLOCATED", -1)
                mft_idx = extra.get("MFTRECNO", -1)

                def _iter_lines():
                    if first_data is not None:
                        yield first_data
                    yield from handle

                for raw in _iter_lines():
                    fields = split_wiztree_line(raw)
                    if not fields or not fields[0]:
                        continue
                    path_value, is_folder = _clean_path(fields[0])
                    bare = path_value[:-1] if is_folder else path_value
                    n = len(fields)
                    batch.append(
                        (
                            bare,
                            bare.lower(),
                            parent_of(bare),
                            base_name(bare),
                            "" if is_folder else ext_of(bare),
                            1 if is_folder else 0,
                            depth_below(bare, root),
                            _to_int(fields[1]) if n > 1 else 0,
                            _to_int(fields[2]) if n > 2 else 0,
                            _to_int(fields[own_size_idx]) if 0 <= own_size_idx < n else 0,
                            _to_int(fields[own_alloc_idx]) if 0 <= own_alloc_idx < n else 0,
                            sortable_date(fields[3] if n > 3 else ""),
                            sortable_date(fields[accessed_idx] if 0 <= accessed_idx < n else ""),
                            sortable_date(fields[created_idx] if 0 <= created_idx < n else ""),
                            _to_int(fields[4]) if n > 4 else 0,
                            _to_int(fields[5]) if n > 5 else 0,
                            _to_int(fields[6]) if n > 6 else 0,
                            _to_int(fields[mft_idx]) if 0 <= mft_idx < n else 0,
                        )
                    )
                    if len(batch) >= 5000:
                        if _aborted(cancel_event, csv_path):
                            cancelled = True
                            break
                        conn.executemany(
                            "INSERT INTO rows VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            batch,
                        )
                        batch.clear()
                if not cancelled and batch:
                    if _aborted(cancel_event, csv_path):
                        cancelled = True
                    else:
                        conn.executemany(
                            "INSERT INTO rows VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            batch,
                        )

            if cancelled or _aborted(cancel_event, csv_path):
                cancelled = True
            else:
                conn.executemany(
                    "INSERT INTO meta (key, value) VALUES (?, ?)",
                    [
                        ("schema_version", SCHEMA_VERSION),
                        ("csv_path", str(csv_path)),
                        ("csv_size", str(st.st_size)),
                        ("csv_mtime_ns", str(st.st_mtime_ns)),
                        ("root", root),
                    ],
                )
                conn.execute("CREATE INDEX idx_parent ON rows(parent_lower)")
                conn.execute("CREATE INDEX idx_path_lower ON rows(path_lower)")
                conn.execute("CREATE INDEX idx_kind_size ON rows(is_folder, size DESC)")
                conn.execute("CREATE INDEX idx_kind_alloc ON rows(is_folder, allocated DESC)")
                conn.execute("CREATE INDEX idx_kind_files ON rows(is_folder, files DESC)")
                conn.execute("CREATE INDEX idx_ext_size ON rows(ext, size DESC)")
                conn.execute("CREATE INDEX idx_depth_folder ON rows(is_folder, depth, size DESC)")
                conn.commit()
        except Exception:
            conn.close()
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
            raise
        else:
            conn.close()

        if cancelled or _aborted(cancel_event, csv_path, should_commit, check_commit=True):
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
            return None

        os.replace(tmp_path, db_path)
        if on_built is not None:
            on_built(str(db_path))
        return str(db_path)


def _worker_loop() -> None:
    while True:
        job = _BG_QUEUE.get()
        try:
            if not job.cancel_event.is_set():
                with contextlib.suppress(Exception):
                    ensure_index(
                        job.record,
                        job.cache_folder,
                        force=job.force,
                        on_built=job.on_built,
                        cancel_event=job.cancel_event,
                        should_commit=job.should_commit,
                    )
        finally:
            job.done_event.set()
            with _BG_LOCK:
                if _BG_JOBS.get(job.scan_id) is job:
                    del _BG_JOBS[job.scan_id]
            _BG_QUEUE.task_done()


def _ensure_worker_started() -> None:
    global _BG_WORKER
    if _BG_WORKER is None or not _BG_WORKER.is_alive():
        _BG_WORKER = threading.Thread(
            target=_worker_loop, name="wiztree-sqlite-indexer", daemon=True
        )
        _BG_WORKER.start()


def schedule_index(
    record: Any,
    cache_folder: Path,
    *,
    force: bool = False,
    on_built: Callable[[str], None] | None = None,
    should_commit: Callable[[], bool] | None = None,
) -> bool:
    """Enqueue a background SQLite index build; returns True if queued or already active."""
    if not force and record.rows < sqlite_row_threshold():
        return False
    if not Path(record.csv_path).is_file():
        return False
    if is_db_ready(record, cache_folder) is not None:
        return False

    with _BG_LOCK:
        existing = _BG_JOBS.get(record.id)
        if existing is not None and not existing.cancel_event.is_set():
            return True
        job = _IndexJob(
            scan_id=record.id,
            record=record,
            cache_folder=cache_folder,
            force=force,
            on_built=on_built,
            should_commit=should_commit,
            cancel_event=threading.Event(),
            done_event=threading.Event(),
        )
        _BG_JOBS[record.id] = job
        _ensure_worker_started()
        _BG_QUEUE.put(job)
        return True


def is_indexing(scan_id: str) -> bool:
    """True when a non-cancelled background index job is queued or running for `scan_id`."""
    with _BG_LOCK:
        job = _BG_JOBS.get(scan_id)
        return job is not None and not job.cancel_event.is_set()


def active_index_jobs() -> int:
    """Count of non-cancelled background index jobs currently queued or running."""
    with _BG_LOCK:
        return sum(1 for job in _BG_JOBS.values() if not job.cancel_event.is_set())


def cancel_index(scan_id: str | None = None, *, wait_timeout: float = 5.0) -> None:
    """Cancel one or all background index jobs and wait briefly for handles to close.

    Callers MUST NOT hold ``_REGISTRY_LOCK`` while calling this function, because the
    background worker may acquire ``_REGISTRY_LOCK`` inside ``should_commit`` or ``on_built``.
    """
    with _BG_LOCK:
        if scan_id is None:
            jobs = list(_BG_JOBS.values())
        else:
            job = _BG_JOBS.get(scan_id)
            jobs = [job] if job is not None else []
        for job in jobs:
            job.cancel_event.set()
    deadline = time.monotonic() + max(0.0, wait_timeout)
    for job in jobs:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        job.done_event.wait(timeout=remaining)


def wait_for_index(scan_id: str | None = None, *, timeout: float = 10.0) -> bool:
    """Wait for one or all background index jobs to complete without cancelling them."""
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        with _BG_LOCK:
            if scan_id is None:
                jobs = list(_BG_JOBS.values())
            else:
                job = _BG_JOBS.get(scan_id)
                jobs = [job] if job is not None else []
        if not jobs:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        for job in jobs:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return False
            if not job.done_event.wait(timeout=rem):
                return False


def _connect_ro(db_path: str) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)


def _prefix_range(prefix: str) -> tuple[str, str]:
    # prefix ends with '\' (ord 92); ord 93 is ']'.
    return prefix, prefix[:-1] + chr(ord(prefix[-1]) + 1)


def _build_where(
    rf: Any, root: str
) -> tuple[str, list[Any], dict[str, re.Pattern[str]]]:
    clauses: list[str] = []
    params: list[Any] = []
    patterns: dict[str, re.Pattern[str]] = {}

    anchor = (rf.under or root).rstrip("\\").lower()
    scoped = rf.under is not None

    if rf.kind == "file":
        clauses.append("is_folder = 0")
    elif rf.kind == "folder":
        clauses.append("is_folder = 1")

    if rf.min_size is not None:
        if rf.use_own_size:
            col = "own_allocated" if rf.use_allocated else "own_size"
        else:
            col = "allocated" if rf.use_allocated else "size"
        clauses.append(f"{col} >= ?")
        params.append(rf.min_size)

    if rf.min_files is not None:
        clauses.append("files >= ?")
        params.append(rf.min_files)

    if rf.empty_only:
        clauses.append("is_folder = 1 AND files = 0 AND size = 0")

    clauses.append("path_lower != ?")
    params.append(anchor)

    if scoped:
        lo, hi = _prefix_range(anchor + "\\")
        clauses.append("path_lower >= ? AND path_lower < ?")
        params.extend([lo, hi])

    if rf.max_depth is not None:
        base_depth = depth_below(rf.under, root) if scoped else 0
        clauses.append("depth <= ?")
        params.append(base_depth + rf.max_depth)

    if rf.extensions:
        exts = sorted({e if e.startswith(".") else "." + e for e in (x.lower() for x in rf.extensions)})
        placeholders = ",".join("?" for _ in exts)
        clauses.append(f"is_folder = 0 AND ext IN ({placeholders})")
        params.extend(exts)

    if rf.exclude:
        clauses.append("instr(path_lower, ?) = 0")
        params.append(rf.exclude.lower())

    if rf.modified_before:
        clauses.append("modified != '' AND modified < ?")
        params.append(rf.modified_before)

    if rf.accessed_before:
        clauses.append("accessed != '' AND accessed < ?")
        params.append(rf.accessed_before)

    if rf.created_before:
        clauses.append("created != '' AND created < ?")
        params.append(rf.created_before)

    if rf.name_match is not None:
        patterns["name"] = rf.name_match
        clauses.append("RX_MATCH('name', name)")

    if rf.path_match is not None:
        patterns["path"] = rf.path_match
        clauses.append("RX_MATCH('path', path)")

    where = " AND ".join(clauses) if clauses else "1=1"
    return where, params, patterns


def _register_regex(conn: sqlite3.Connection, patterns: dict[str, re.Pattern[str]]) -> None:
    if not patterns:
        return

    def _rx_match(key: str, value: str) -> int:
        pat = patterns[key]
        return 1 if pat.search(value) else 0

    conn.create_function("RX_MATCH", 2, _rx_match)


def query_top_indexed(
    db_path: str,
    root: str,
    rf: Any,
    limit: int,
    sort: str,
    entry_cls: type,
    result_cls: type,
) -> Any:
    order_map = {
        "size": "size DESC",
        "allocated": "allocated DESC",
        "own_size": "own_allocated DESC" if rf.use_allocated else "own_size DESC",
        "modified": "modified DESC",
        "accessed": "accessed DESC",
        "created": "created DESC",
        "files": "files DESC, size DESC",
        "folders": "folders DESC, size DESC",
        "name": "path_lower ASC",
    }
    order_sql = order_map.get(sort, "size DESC")
    if rf.use_own_size:
        size_col = "own_allocated" if rf.use_allocated else "own_size"
    else:
        size_col = "allocated" if rf.use_allocated else "size"

    anchor = (rf.under or root).rstrip("\\").lower()
    where, params, patterns = _build_where(rf, root)

    conn = _connect_ro(db_path)
    try:
        _register_regex(conn, patterns)
        scope_row = conn.execute(
            "SELECT size, allocated FROM rows WHERE is_folder = 1 AND path_lower = ? LIMIT 1",
            (anchor,),
        ).fetchone()
        scope_size = 0
        if scope_row is not None:
            scope_size = scope_row[1] if rf.use_allocated else scope_row[0]

        agg_row = conn.execute(
            f"SELECT COUNT(*), COALESCE(SUM({size_col}), 0) FROM rows WHERE {where}",
            params,
        ).fetchone()
        matched = int(agg_row[0]) if agg_row else 0
        matched_size = int(agg_row[1]) if agg_row else 0

        sql_rows = conn.execute(
            f"""
            SELECT path, name, is_folder, size, allocated, modified, files, folders,
                   created, accessed, own_size, own_allocated, mft_rec_no
            FROM rows
            WHERE {where}
            ORDER BY {order_sql}
            LIMIT ?
            """,
            [*params, limit],
        ).fetchall()
    finally:
        conn.close()

    entries = [
        entry_cls(
            path=r[0],
            name=r[1],
            is_folder=bool(r[2]),
            size=r[3],
            allocated=r[4],
            modified=r[5],
            files=r[6],
            folders=r[7],
            created=r[8],
            accessed=r[9],
            own_size=r[10],
            own_allocated=r[11],
            mft_rec_no=r[12],
        )
        for r in sql_rows
    ]
    return result_cls(entries, matched, matched_size, scope_size)


def query_breakdown_indexed(
    db_path: str,
    folder: str,
    limit: int,
    use_allocated: bool,
    entry_cls: type,
    breakdown_cls: type,
) -> Any:
    target = folder.rstrip("\\").lower()
    order_col = "allocated" if use_allocated else "size"
    conn = _connect_ro(db_path)
    try:
        folder_row = conn.execute(
            """
            SELECT path, name, is_folder, size, allocated, modified, files, folders,
                   created, accessed, own_size, own_allocated, mft_rec_no
            FROM rows
            WHERE path_lower = ?
            LIMIT 1
            """,
            (target,),
        ).fetchone()
        found = (
            entry_cls(
                path=folder_row[0],
                name=folder_row[1],
                is_folder=bool(folder_row[2]),
                size=folder_row[3],
                allocated=folder_row[4],
                modified=folder_row[5],
                files=folder_row[6],
                folders=folder_row[7],
                created=folder_row[8],
                accessed=folder_row[9],
                own_size=folder_row[10],
                own_allocated=folder_row[11],
                mft_rec_no=folder_row[12],
            )
            if folder_row is not None
            else None
        )

        stats = conn.execute(
            f"SELECT COUNT(*), COALESCE(SUM({order_col}), 0) FROM rows WHERE parent_lower = ?",
            (target,),
        ).fetchone()
        total_children = int(stats[0]) if stats else 0
        total_metric = int(stats[1]) if stats else 0

        child_rows = conn.execute(
            f"""
            SELECT path, name, is_folder, size, allocated, modified, files, folders,
                   created, accessed, own_size, own_allocated, mft_rec_no
            FROM rows
            WHERE parent_lower = ?
            ORDER BY {order_col} DESC
            LIMIT ?
            """,
            (target, limit),
        ).fetchall()
    finally:
        conn.close()

    children = [
        entry_cls(
            path=r[0],
            name=r[1],
            is_folder=bool(r[2]),
            size=r[3],
            allocated=r[4],
            modified=r[5],
            files=r[6],
            folders=r[7],
            created=r[8],
            accessed=r[9],
            own_size=r[10],
            own_allocated=r[11],
            mft_rec_no=r[12],
        )
        for r in child_rows
    ]
    shown_metric = sum((e.allocated if use_allocated else e.size) for e in children)
    return breakdown_cls(
        found,
        children,
        max(0, total_children - len(children)),
        max(0, total_metric - shown_metric),
    )


def query_file_types_indexed(
    db_path: str,
    root: str,
    rf: Any,
    limit: int,
    agg_cls: type,
) -> tuple[list[Any], int, int]:
    where, params, patterns = _build_where(rf, root)
    conn = _connect_ro(db_path)
    try:
        _register_regex(conn, patterns)
        totals = conn.execute(
            f"SELECT COUNT(*), COALESCE(SUM(size), 0) FROM rows WHERE {where}",
            params,
        ).fetchone()
        total_count = int(totals[0]) if totals else 0
        total_size = int(totals[1]) if totals else 0
        rows = conn.execute(
            f"""
            SELECT CASE WHEN ext = '' THEN '(no extension)' ELSE ext END AS e,
                   COUNT(*), SUM(size), SUM(allocated)
            FROM rows
            WHERE {where}
            GROUP BY e
            ORDER BY SUM(size) DESC
            LIMIT ?
            """,
            [*params, limit],
        ).fetchall()
    finally:
        conn.close()

    ordered = [agg_cls(r[0], int(r[1]), int(r[2]), int(r[3])) for r in rows]
    return ordered, total_size, total_count


def load_diff_map_indexed(
    db_path: str,
    under: str | None,
    use_allocated: bool,
) -> dict[str, tuple[str, int, bool]]:
    col = "allocated" if use_allocated else "size"
    conn = _connect_ro(db_path)
    try:
        if under:
            anchor = under.rstrip("\\").lower()
            lo, hi = _prefix_range(anchor + "\\")
            rows = conn.execute(
                f"""
                SELECT path_lower, path, {col}, is_folder
                FROM rows
                WHERE path_lower = ? OR (path_lower >= ? AND path_lower < ?)
                """,
                (anchor, lo, hi),
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT path_lower, path, {col}, is_folder FROM rows"
            ).fetchall()
    finally:
        conn.close()
    return {r[0]: (r[1], int(r[2]), bool(r[3])) for r in rows}
