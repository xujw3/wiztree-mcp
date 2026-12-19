"""Shared constants, exception types, path helpers, and formatting utilities."""

from __future__ import annotations

import fnmatch
import os
import re
import time
from pathlib import Path
from typing import Any

VERSION = "2.0.0"
MB = 1024 * 1024

SNAPSHOT_SUFFIXES = frozenset({".csv", ".tsv", ".mft"})
_DRIVE_ONLY = re.compile(r"^[a-zA-Z]:[\\/]?$")
_UNITS = ("B", "KB", "MB", "GB", "TB", "PB")


class WizTreeError(Exception):
    """Expected operational error whose message should surface to MCP clients."""


def norm_path(value: str) -> str:
    """Normalise a Windows path for comparison and for passing to WizTree.

    Drive specs are special cased: ``os.path.abspath("C:")`` resolves to the
    *current directory on drive C:*, which is never what the caller means.
    Drive roots keep their trailing backslash, everything else loses it.
    """
    raw = value.strip().strip('"')
    if not raw:
        raise ValueError("Empty path")
    if _DRIVE_ONLY.match(raw):
        return raw[0].upper() + ":\\"
    result = os.path.abspath(raw)
    if len(result) > 1 and result[1] == ":":
        result = result[0].upper() + result[1:]
    if len(result) > 3:
        result = result.rstrip("\\")
    return result


def is_under(child: str, parent: str) -> bool:
    """True when `child` is `parent` itself or lives underneath it."""
    lower_child = child.lower()
    lower_parent = parent.lower()
    if lower_child == lower_parent:
        return True
    prefix = lower_parent if lower_parent.endswith("\\") else lower_parent + "\\"
    return lower_child.startswith(prefix)


def base_name(path: str) -> str:
    trimmed = path[:-1] if path.endswith("\\") else path
    idx = trimmed.rfind("\\")
    return trimmed if idx < 0 else trimmed[idx + 1 :]


def ext_of(path: str) -> str:
    """Lower-case extension including the dot; "" when the file has none."""
    name = base_name(path)
    idx = name.rfind(".")
    if idx <= 0:
        return ""
    return name[idx:].lower()


def parent_of(path: str) -> str:
    """Normalized lowercase parent key for SQLite indexing.

    Drive root ``C:\\`` has parent ``""``; direct child ``C:\\foo`` has parent
    ``"c:"`` (matching ``bare.rstrip("\\\\").lower()`` of ``C:\\``); deeper
    entries like ``C:\\foo\\bar`` have parent ``"c:\\foo"``.
    """
    bare = path[:-1] if path.endswith("\\") else path
    lower = bare.lower()
    if len(lower) <= 3 and lower.endswith(":"):
        return ""
    if len(lower) == 3 and lower[1] == ":" and lower[2] == "\\":
        return ""
    idx = lower.rfind("\\")
    if idx < 0:
        return ""
    return lower[:idx]


def depth_below(target: str, root: str) -> int:
    """Number of path separators below `root`. `root` itself is depth 0."""
    root_len = len(root) if root.endswith("\\") else len(root) + 1
    rest = target[root_len:].rstrip("\\")
    if not rest:
        return 0
    return 1 + rest.count("\\")


def long_path(path: str) -> str:
    r"""Add the ``\\?\`` prefix so deep paths (>240 chars) stay openable."""
    if len(path) < 240:
        return path
    if path.startswith("\\\\?\\"):
        return path
    if path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + path[2:]
    return "\\\\?\\" + path


def is_snapshot_file(path: str) -> bool:
    """True if `path` points to an existing .csv, .tsv, or .mft file."""
    p = Path(path)
    return p.suffix.lower() in SNAPSHOT_SUFFIXES and p.is_file()


def human_bytes(size: float) -> str:
    """Human readable size using the 1024-based units WizTree itself shows."""
    sign = "-" if size < 0 else ""
    value = abs(float(size))
    unit = 0
    while value >= 1024 and unit < len(_UNITS) - 1:
        value /= 1024
        unit += 1
    digits = 0 if unit == 0 else (1 if value >= 100 else 2)
    return f"{sign}{value:.{digits}f} {_UNITS[unit]}"


def pct(part: float, whole: float) -> str:
    if not whole:
        return "-"
    return f"{part / whole * 100:.1f}%"


def human_duration(seconds: float) -> str:
    if seconds < 1:
        return f"{int(seconds * 1000)} ms"
    if seconds < 60:
        return f"{seconds:.1f} s"
    minutes = int(seconds // 60)
    return f"{minutes}m {int(seconds - minutes * 60)}s"


def markdown_table(
    headers: list[str],
    rows: list[list[Any]],
    right_align: tuple[int, ...] = (),
) -> str:
    separator = ["---:" if i in right_align else "---" for i in range(len(headers))]

    def line(cells: list[Any]) -> str:
        return "| " + " | ".join(str(c).replace("|", "\\|") for c in cells) + " |"

    return "\n".join([line(headers), line(separator), *(line(r) for r in rows)])


def tidy_date(value: str) -> str:
    """WizTree writes 1899/12/30 when a timestamp is unknown."""
    if not value or value.startswith("1899/12/30"):
        return ""
    return value


def sortable_date(value: str) -> str:
    """Return a lexicographically sortable WizTree timestamp, or '' if unknown."""
    return tidy_date(value)


def cutoff_date_str(older_than_days: float) -> str:
    """Format ``now - older_than_days`` as ``YYYY/MM/DD HH:MM:SS``."""
    return time.strftime("%Y/%m/%d %H:%M:%S", time.localtime(time.time() - older_than_days * 86400))


def glob_to_regex(pattern: str) -> re.Pattern[str]:
    return re.compile(fnmatch.translate(pattern), re.IGNORECASE)
