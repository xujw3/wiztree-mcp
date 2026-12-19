"""Snapshot query engine: fast-path streaming, native filetypes CSV, SQLite index, and diffs."""

from __future__ import annotations

import heapq
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal

from .csv_reader import Row, read_filetypes_csv, read_wiztree_csv
from .index import (
    load_diff_map_indexed,
    query_breakdown_indexed,
    query_file_types_indexed,
    query_top_indexed,
)
from .utils import base_name, depth_below, ext_of, sortable_date


@dataclass(slots=True)
class Entry:
    path: str
    name: str
    is_folder: bool
    size: int
    allocated: int
    modified: str
    files: int
    folders: int
    created: str = ""
    accessed: str = ""
    own_size: int = 0
    own_allocated: int = 0
    mft_rec_no: int = 0


def to_entry(row: Row) -> Entry:
    return Entry(
        path=row.path[:-1] if row.is_folder else row.path,
        name=base_name(row.path),
        is_folder=row.is_folder,
        size=row.size,
        allocated=row.allocated,
        modified=row.modified,
        files=row.files,
        folders=row.folders,
        created=row.created,
        accessed=row.accessed,
        own_size=row.own_size,
        own_allocated=row.own_allocated,
        mft_rec_no=row.mft_rec_no,
    )


@dataclass
class RowFilter:
    under: str | None = None
    kind: Literal["file", "folder", "any"] = "any"
    min_size: int | None = None
    extensions: list[str] | None = None
    name_match: re.Pattern[str] | None = None
    path_match: re.Pattern[str] | None = None
    exclude: str | None = None
    max_depth: int | None = None
    use_allocated: bool = False
    use_own_size: bool = False
    modified_before: str | None = None
    accessed_before: str | None = None
    created_before: str | None = None
    min_files: int | None = None
    empty_only: bool = False


def _metric_of_row(row: Row, rf: RowFilter) -> int:
    if rf.use_own_size:
        return row.own_allocated if rf.use_allocated else row.own_size
    return row.allocated if rf.use_allocated else row.size


def _make_predicate(rf: RowFilter, root: str) -> Callable[[Row], bool]:
    # Queries are always relative to an anchor: the explicit scope when given,
    # otherwise the scan root. The anchor row itself is never a result.
    anchor = (rf.under or root).rstrip("\\").lower()
    anchor_prefix = anchor + "\\"
    scoped = rf.under is not None
    depth_base = rf.under or root
    extensions = (
        {e if e.startswith(".") else "." + e for e in (x.lower() for x in rf.extensions)}
        if rf.extensions
        else None
    )
    exclude = rf.exclude.lower() if rf.exclude else None

    def predicate(row: Row) -> bool:
        if rf.kind == "file" and row.is_folder:
            return False
        if rf.kind == "folder" and not row.is_folder:
            return False

        if rf.empty_only and (not row.is_folder or row.files > 0 or row.size > 0):
            return False

        if rf.min_files is not None and row.files < rf.min_files:
            return False

        if rf.min_size is not None and _metric_of_row(row, rf) < rf.min_size:
            return False

        bare = row.path[:-1] if row.is_folder else row.path
        lower = bare.lower()
        if lower == anchor:
            return False
        if scoped and not lower.startswith(anchor_prefix):
            return False

        if rf.max_depth is not None and depth_below(bare, depth_base) > rf.max_depth:
            return False
        if extensions is not None and (row.is_folder or ext_of(row.path) not in extensions):
            return False
        if exclude and exclude in lower:
            return False

        if rf.modified_before:
            mod = sortable_date(row.modified)
            if not mod or mod >= rf.modified_before:
                return False
        if rf.accessed_before:
            acc = sortable_date(row.accessed)
            if not acc or acc >= rf.accessed_before:
                return False
        if rf.created_before:
            cre = sortable_date(row.created)
            if not cre or cre >= rf.created_before:
                return False

        if rf.name_match and not rf.name_match.search(base_name(row.path)):
            return False
        if rf.path_match and not rf.path_match.search(row.path):
            return False
        return True

    return predicate


class _RevStr:
    """Inverts string ordering so a min-heap keeps the lexicographically smallest N items."""

    __slots__ = ("value",)

    def __init__(self, value: str) -> None:
        self.value = value

    def __lt__(self, other: _RevStr) -> bool:
        return self.value > other.value

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _RevStr) and self.value == other.value


@dataclass
class TopResult:
    entries: list[Entry]
    matched: int
    matched_size: int
    scope_size: int


SortKey = Literal[
    "size", "allocated", "own_size", "modified", "accessed", "created", "files", "folders", "name"
]


def top_entries(
    csv_path: str,
    root: str,
    rf: RowFilter,
    limit: int,
    sort: SortKey = "size",
    *,
    db_path: str | None = None,
) -> TopResult:
    """Return the top `limit` matching rows (indexed via SQLite when available)."""
    if db_path and Path(db_path).is_file():
        return query_top_indexed(db_path, root, rf, limit, sort, Entry, TopResult)

    predicate = _make_predicate(rf, root)
    anchor = (rf.under or root).rstrip("\\").lower()
    heap: list[tuple[Any, int, Entry]] = []
    counter = 0
    matched = 0
    matched_size = 0
    scope_size = 0

    def score(row: Row) -> Any:
        if sort == "allocated":
            return row.allocated
        if sort == "own_size":
            return row.own_allocated if rf.use_allocated else row.own_size
        if sort == "modified":
            return sortable_date(row.modified)
        if sort == "accessed":
            return sortable_date(row.accessed)
        if sort == "created":
            return sortable_date(row.created)
        if sort == "files":
            return (row.files, row.size)
        if sort == "folders":
            return (row.folders, row.size)
        if sort == "name":
            return _RevStr((row.path[:-1] if row.is_folder else row.path).lower())
        return row.size

    def visit(row: Row) -> None:
        nonlocal counter, matched, matched_size, scope_size
        if not scope_size and row.is_folder and row.path[:-1].lower() == anchor:
            scope_size = row.allocated if rf.use_allocated else row.size
        if not predicate(row):
            return
        matched += 1
        matched_size += _metric_of_row(row, rf)
        key = score(row)
        if len(heap) < limit:
            counter += 1
            heapq.heappush(heap, (key, counter, to_entry(row)))
        elif key > heap[0][0]:
            counter += 1
            heapq.heapreplace(heap, (key, counter, to_entry(row)))

    read_wiztree_csv(csv_path, visit)

    if sort == "name":
        entries = [e for _, _, e in sorted(heap, key=lambda i: i[2].path.lower())]
    else:
        entries = [e for _, _, e in sorted(heap, key=lambda i: i[0], reverse=True)]
    return TopResult(entries, matched, matched_size, scope_size)


@dataclass
class Breakdown:
    folder: Entry | None
    children: list[Entry]
    other_count: int
    other_size: int


def breakdown(
    csv_path: str,
    folder: str,
    limit: int,
    use_allocated: bool,
    *,
    db_path: str | None = None,
) -> Breakdown:
    """du-style listing of the direct children of one folder."""
    if db_path and Path(db_path).is_file():
        return query_breakdown_indexed(db_path, folder, limit, use_allocated, Entry, Breakdown)

    target = folder.rstrip("\\").lower()
    prefix = target + "\\"
    found: Entry | None = None
    children: list[Entry] = []

    def visit(row: Row) -> None:
        nonlocal found
        bare = (row.path[:-1] if row.is_folder else row.path).lower()
        if bare == target:
            found = to_entry(row)
            return
        if not bare.startswith(prefix):
            return
        if "\\" in bare[len(prefix) :]:
            return
        children.append(to_entry(row))

    read_wiztree_csv(csv_path, visit)
    key = (lambda e: e.allocated) if use_allocated else (lambda e: e.size)
    children.sort(key=key, reverse=True)
    rest = children[limit:]
    return Breakdown(found, children[:limit], len(rest), sum(key(e) for e in rest))


@dataclass
class TypeAggregate:
    extension: str
    count: int
    size: int
    allocated: int
    description: str = ""


def file_types(
    csv_path: str,
    root: str,
    rf: RowFilter,
    limit: int,
    *,
    filetypes_csv: str | None = None,
    db_path: str | None = None,
) -> tuple[list[TypeAggregate], int, int]:
    # Fast path: use WizTree's native /exportfiletypes summary for whole-snapshot queries.
    if (
        filetypes_csv
        and Path(filetypes_csv).is_file()
        and rf.under is None
        and rf.min_size is None
        and rf.exclude is None
        and rf.max_depth is None
        and rf.extensions is None
        and rf.name_match is None
        and rf.path_match is None
        and rf.modified_before is None
        and rf.accessed_before is None
        and rf.created_before is None
    ):
        ft_rows = read_filetypes_csv(filetypes_csv)
        if ft_rows:
            total_size = sum(r.size for r in ft_rows)
            total_count = sum(r.files for r in ft_rows)
            ordered = [
                TypeAggregate(r.extension, r.files, r.size, r.allocated, r.description)
                for r in ft_rows[:limit]
            ]
            return ordered, total_size, total_count

    rf.kind = "file"
    if db_path and Path(db_path).is_file():
        return query_file_types_indexed(db_path, root, rf, limit, TypeAggregate)

    predicate = _make_predicate(rf, root)
    totals: dict[str, TypeAggregate] = {}
    total_size = 0
    total_count = 0

    def visit(row: Row) -> None:
        nonlocal total_size, total_count
        if not predicate(row):
            return
        extension = ext_of(row.path) or "(no extension)"
        aggregate = totals.get(extension)
        if aggregate is None:
            aggregate = TypeAggregate(extension, 0, 0, 0)
            totals[extension] = aggregate
        aggregate.count += 1
        aggregate.size += row.size
        aggregate.allocated += row.allocated
        total_size += row.size
        total_count += 1

    read_wiztree_csv(csv_path, visit)
    ordered = sorted(totals.values(), key=lambda a: a.size, reverse=True)[:limit]
    return ordered, total_size, total_count


@dataclass(slots=True)
class DiffItem:
    path: str
    is_folder: bool
    old_size: int
    new_size: int
    delta: int


@dataclass
class DiffReport:
    old_total: int
    new_total: int
    net_delta: int
    old_files: int
    new_files: int
    grown_folders: list[DiffItem]
    shrunk_folders: list[DiffItem]
    new_or_grown_files: list[DiffItem]
    removed_files: list[DiffItem]


def _load_diff_map_csv(
    csv_path: str,
    under: str | None,
    use_allocated: bool,
) -> dict[str, tuple[str, int, bool]]:
    result: dict[str, tuple[str, int, bool]] = {}
    anchor = under.rstrip("\\").lower() if under else None
    prefix = (anchor + "\\") if anchor else None

    def visit(row: Row) -> None:
        bare = row.path[:-1] if row.is_folder else row.path
        lower = bare.lower()
        if anchor is not None and lower != anchor and not lower.startswith(prefix):
            return
        val = row.allocated if use_allocated else row.size
        result[lower] = (bare, val, row.is_folder)

    read_wiztree_csv(csv_path, visit)
    return result


def diff_scans(
    old_record: Any,
    new_record: Any,
    *,
    under: str | None = None,
    limit: int = 25,
    min_delta_bytes: int = 0,
    use_allocated: bool = False,
) -> DiffReport:
    """Compare two snapshots and report growing/shrinking folders and added/removed files."""
    old_map = (
        load_diff_map_indexed(old_record.db_path, under, use_allocated)
        if old_record.db_path and Path(old_record.db_path).is_file()
        else _load_diff_map_csv(old_record.csv_path, under, use_allocated)
    )
    new_map = (
        load_diff_map_indexed(new_record.db_path, under, use_allocated)
        if new_record.db_path and Path(new_record.db_path).is_file()
        else _load_diff_map_csv(new_record.csv_path, under, use_allocated)
    )

    if under:
        anchor = under.rstrip("\\").lower()
        old_total = old_map[anchor][1] if anchor in old_map else sum(v[1] for v in old_map.values() if not v[2])
        new_total = new_map[anchor][1] if anchor in new_map else sum(v[1] for v in new_map.values() if not v[2])
        old_files = sum(1 for v in old_map.values() if not v[2])
        new_files = sum(1 for v in new_map.values() if not v[2])
    else:
        old_total = old_record.total_allocated if use_allocated else old_record.total_size
        new_total = new_record.total_allocated if use_allocated else new_record.total_size
        old_files = old_record.total_files
        new_files = new_record.total_files

    anchor_key = under.rstrip("\\").lower() if under else None
    all_keys = set(old_map.keys()) | set(new_map.keys())
    grown_folders: list[DiffItem] = []
    shrunk_folders: list[DiffItem] = []
    new_or_grown_files: list[DiffItem] = []
    removed_files: list[DiffItem] = []

    for key in all_keys:
        if key == anchor_key:
            continue
        old_item = old_map.get(key)
        new_item = new_map.get(key)
        old_sz = old_item[1] if old_item else 0
        new_sz = new_item[1] if new_item else 0
        delta = new_sz - old_sz
        if delta == 0:
            continue
        path = new_item[0] if new_item else old_item[0]
        is_folder = new_item[2] if new_item else old_item[2]

        if is_folder:
            if delta > min_delta_bytes:
                grown_folders.append(DiffItem(path, True, old_sz, new_sz, delta))
            elif delta < -min_delta_bytes:
                shrunk_folders.append(DiffItem(path, True, old_sz, new_sz, delta))
        else:
            if delta > min_delta_bytes:
                new_or_grown_files.append(DiffItem(path, False, old_sz, new_sz, delta))
            elif new_item is None and old_sz > min_delta_bytes:
                removed_files.append(DiffItem(path, False, old_sz, 0, -old_sz))

    grown_folders.sort(key=lambda d: d.delta, reverse=True)
    shrunk_folders.sort(key=lambda d: d.delta)
    new_or_grown_files.sort(key=lambda d: d.delta, reverse=True)
    removed_files.sort(key=lambda d: d.old_size, reverse=True)

    return DiffReport(
        old_total=old_total,
        new_total=new_total,
        net_delta=new_total - old_total,
        old_files=old_files,
        new_files=new_files,
        grown_folders=grown_folders[:limit],
        shrunk_folders=shrunk_folders[:limit],
        new_or_grown_files=new_or_grown_files[:limit],
        removed_files=removed_files[:limit],
    )
