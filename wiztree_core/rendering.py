"""Markdown rendering helpers for MCP tool responses."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Literal

from .cache import ScanRecord
from .index import is_indexing
from .queries import DiffItem, DiffReport, Entry
from .utils import human_bytes, human_duration, markdown_table, pct, tidy_date


def snapshot_line(record: ScanRecord, target: str, reused: bool) -> str:
    age = int(time.time() - record.created_at)
    scope = "" if target.lower() == record.root.lower() else f" | query scope {target}"
    state = f"cached {age}s ago" if reused else f"fresh, scan took {human_duration(record.duration)}"
    if record.db_path and Path(record.db_path).is_file():
        indexed = " | indexed"
    elif is_indexing(record.id):
        indexed = " | indexing in background"
    else:
        indexed = ""
    return f"Snapshot {record.id} | root {record.root}{scope} | {record.rows:,} rows | {state}{indexed}"


def render_entries(
    entries: list[Entry],
    total: int,
    share_label: str = "% of scope",
    *,
    use_allocated: bool = False,
    extra_col: Literal["files", "folders", "own_size", "accessed", "created"] | None = None,
) -> str:
    if not entries:
        return "_No matching entries._"

    size_label = "Allocated" if use_allocated else "Size"
    headers = ["#", size_label, share_label]
    right_align = [0, 1, 2]

    if extra_col == "files":
        headers.append("Files")
        right_align.append(3)
    elif extra_col == "folders":
        headers.append("Folders")
        right_align.append(3)
    elif extra_col == "own_size":
        headers.append("Own size")
        right_align.append(3)
    elif extra_col == "accessed":
        headers.append("Accessed")
    elif extra_col == "created":
        headers.append("Created")

    headers.extend(["Modified", "Path"])

    rows: list[list[Any]] = []
    for index, entry in enumerate(entries, start=1):
        val = entry.allocated if use_allocated else entry.size
        row: list[Any] = [
            index,
            human_bytes(val),
            pct(val, total) if total else "-",
        ]
        if extra_col == "files":
            row.append(f"{entry.files:,}")
        elif extra_col == "folders":
            row.append(f"{entry.folders:,}")
        elif extra_col == "own_size":
            own_val = entry.own_allocated if use_allocated else entry.own_size
            row.append(human_bytes(own_val))
        elif extra_col == "accessed":
            row.append(tidy_date(entry.accessed))
        elif extra_col == "created":
            row.append(tidy_date(entry.created))
        row.extend([tidy_date(entry.modified), entry.path + "\\" if entry.is_folder else entry.path])
        rows.append(row)

    return markdown_table(headers, rows, tuple(right_align))


def _render_diff_items(items: list[DiffItem], title: str) -> str:
    if not items:
        return ""
    rows = [
        [
            idx,
            ("+" if item.delta > 0 else "") + human_bytes(item.delta),
            human_bytes(item.old_size),
            human_bytes(item.new_size),
            item.path + "\\" if item.is_folder else item.path,
        ]
        for idx, item in enumerate(items, start=1)
    ]
    return f"{title}:\n" + markdown_table(["#", "Delta", "Before", "After", "Path"], rows, (0, 1, 2, 3))


def render_diff(
    report: DiffReport,
    old_record: ScanRecord,
    new_record: ScanRecord,
    *,
    use_allocated: bool = False,
) -> str:
    metric = "allocated" if use_allocated else "logical"
    sign = "+" if report.net_delta > 0 else ""
    file_delta = report.new_files - report.old_files
    file_sign = "+" if file_delta > 0 else ""
    header = "\n".join(
        [
            f"Diff {old_record.id} ({old_record.root}) -> {new_record.id} ({new_record.root}) [{metric}]",
            f"Total size : {human_bytes(report.old_total)} -> {human_bytes(report.new_total)} ({sign}{human_bytes(report.net_delta)})",
            f"File count : {report.old_files:,} -> {report.new_files:,} ({file_sign}{file_delta:,})",
        ]
    )
    sections = [
        header,
        _render_diff_items(report.grown_folders, "Growing folders"),
        _render_diff_items(report.shrunk_folders, "Shrinking folders"),
        _render_diff_items(report.new_or_grown_files, "New or grown files"),
        _render_diff_items(report.removed_files, "Removed files"),
    ]
    body = join(*sections)
    if not any(
        [report.grown_folders, report.shrunk_folders, report.new_or_grown_files, report.removed_files]
    ):
        return join(header, "_No significant differences found._")
    return body


def join(*parts: str) -> str:
    return "\n\n".join(p for p in parts if p)
