"""Parallel duplicate file detection with full <=128KB sampling and NTFS hardlink dedupe."""

from __future__ import annotations

import contextlib
import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable

from .csv_reader import Row, read_wiztree_csv
from .queries import RowFilter, _make_predicate
from .utils import long_path

SAMPLE_WINDOW = 64 * 1024
_DEFAULT_WORKERS = min(8, max(2, os.cpu_count() or 4))


def _sample_digest(path: str, size: int) -> tuple[bytes | None, int]:
    """Hash size + full content (<=128 KB) or head+middle+tail 64 KB windows."""
    digest = hashlib.blake2b(digest_size=16)
    digest.update(size.to_bytes(8, "little"))
    bytes_read = 0
    try:
        with open(long_path(path), "rb") as handle:
            if size <= 2 * SAMPLE_WINDOW:
                data = handle.read()
                bytes_read = len(data)
                digest.update(data)
            else:
                head = handle.read(SAMPLE_WINDOW)
                bytes_read += len(head)
                digest.update(head)
                if size > 3 * SAMPLE_WINDOW:
                    mid = (size - SAMPLE_WINDOW) // 2
                    handle.seek(mid)
                    middle = handle.read(SAMPLE_WINDOW)
                    bytes_read += len(middle)
                    digest.update(middle)
                handle.seek(-SAMPLE_WINDOW, os.SEEK_END)
                tail = handle.read(SAMPLE_WINDOW)
                bytes_read += len(tail)
                digest.update(tail)
    except OSError:
        return None, 0
    return digest.digest(), bytes_read


def _full_digest(path: str) -> tuple[bytes | None, int]:
    """Compute a full-file blake2b-128 digest using C-level file_digest."""
    try:
        with open(long_path(path), "rb") as handle:
            digest = hashlib.file_digest(handle, lambda: hashlib.blake2b(digest_size=16))
            size = os.fstat(handle.fileno()).st_size
            return digest.digest(), size
    except OSError:
        return None, 0


def _stat_file_id(path: str) -> tuple[str, tuple[int, int] | None]:
    try:
        st = os.stat(long_path(path))
        if st.st_ino:
            return path, (st.st_dev, st.st_ino)
        return path, (0, 0)
    except OSError:
        return path, None


def _dedupe_hardlinks(
    paths: list[str], pool: ThreadPoolExecutor
) -> tuple[list[str], int, int]:
    """Collapse paths sharing the same (st_dev, st_ino) to a single representative."""
    seen: set[tuple[int, int]] = set()
    unique: list[str] = []
    hardlinks_skipped = 0
    unreadable = 0
    for path, file_id in pool.map(_stat_file_id, paths):
        if file_id is None:
            unreadable += 1
            continue
        if file_id != (0, 0):
            if file_id in seen:
                hardlinks_skipped += 1
                continue
            seen.add(file_id)
        unique.append(path)
    return unique, hardlinks_skipped, unreadable


@dataclass
class DuplicateGroup:
    size: int
    paths: list[str]
    verified: bool

    @property
    def wasted(self) -> int:
        return self.size * (len(self.paths) - 1)


@dataclass
class DuplicateReport:
    groups: list[DuplicateGroup]
    total_groups: int
    total_copies: int
    total_wasted: int
    candidates: int
    hashed: int
    bytes_read: int
    unreadable: int
    truncated: bool
    budget_exhausted: bool
    hardlinks_skipped: int = 0


def _split_by_digest_parallel(
    paths: list[str],
    digest_of: Callable[[str], tuple[bytes | None, int]],
    pool: ThreadPoolExecutor,
) -> tuple[list[list[str]], int, int]:
    """Bucket paths by content digest in parallel, returning (groups, unreadable, bytes_read)."""
    buckets: dict[bytes, list[str]] = {}
    unreadable = 0
    bytes_read = 0
    for path, (digest, read_now) in zip(paths, pool.map(digest_of, paths)):
        bytes_read += read_now
        if digest is None:
            unreadable += 1
            continue
        buckets.setdefault(digest, []).append(path)
    return [group for group in buckets.values() if len(group) > 1], unreadable, bytes_read


def find_duplicates(
    csv_path: str,
    root: str,
    rf: RowFilter,
    *,
    verify_full: bool,
    max_read_bytes: int,
    max_candidates: int,
    on_progress: Callable[[float, float, str], None] | None = None,
) -> DuplicateReport:
    rf.kind = "file"
    predicate = _make_predicate(rf, root)
    by_size: dict[int, list[str]] = {}
    candidates = 0
    truncated = False

    def visit(row: Row) -> None:
        nonlocal candidates, truncated
        if row.size <= 0 or not predicate(row):
            return
        if candidates >= max_candidates:
            truncated = True
            return
        candidates += 1
        by_size.setdefault(row.size, []).append(row.path)

    read_wiztree_csv(csv_path, visit)

    size_buckets = sorted((s for s, p in by_size.items() if len(p) > 1), reverse=True)
    total_to_process = sum(len(by_size[s]) for s in size_buckets)
    processed = 0

    hashed = 0
    bytes_read = 0
    unreadable = 0
    hardlinks_skipped = 0
    budget_exhausted = False
    groups: list[DuplicateGroup] = []

    with ThreadPoolExecutor(max_workers=_DEFAULT_WORKERS) as pool:
        for size in size_buckets:
            raw_paths = by_size[size]
            unique_paths, hl_skipped, stat_missing = _dedupe_hardlinks(raw_paths, pool)
            hardlinks_skipped += hl_skipped
            unreadable += stat_missing
            processed += len(raw_paths)

            if len(unique_paths) < 2:
                continue

            hashed += len(unique_paths)
            sampled, sample_missing, sample_bytes = _split_by_digest_parallel(
                unique_paths, lambda p, s=size: _sample_digest(p, s), pool
            )
            unreadable += sample_missing
            bytes_read += sample_bytes

            for group in sampled:
                # Files at or below 2 * SAMPLE_WINDOW were read completely in _sample_digest.
                already_complete = size <= 2 * SAMPLE_WINDOW
                if not verify_full or already_complete:
                    groups.append(DuplicateGroup(size, group, verified=already_complete))
                    continue
                cost = size * len(group)
                if bytes_read + cost > max_read_bytes:
                    budget_exhausted = True
                    groups.append(DuplicateGroup(size, group, verified=False))
                    continue
                confirmed, full_missing, full_bytes = _split_by_digest_parallel(
                    group, _full_digest, pool
                )
                bytes_read += full_bytes
                unreadable += full_missing
                for exact in confirmed:
                    groups.append(DuplicateGroup(size, exact, verified=True))

            if on_progress is not None and total_to_process > 0:
                with contextlib.suppress(Exception):
                    on_progress(processed, total_to_process, f"Hashed {processed:,}/{total_to_process:,} candidates")

    groups.sort(key=lambda g: g.wasted, reverse=True)
    return DuplicateReport(
        groups=groups,
        total_groups=len(groups),
        total_copies=sum(len(g.paths) - 1 for g in groups),
        total_wasted=sum(g.wasted for g in groups),
        candidates=candidates,
        hashed=hashed,
        bytes_read=bytes_read,
        unreadable=unreadable,
        truncated=truncated,
        budget_exhausted=budget_exhausted,
        hardlinks_skipped=hardlinks_skipped,
    )
