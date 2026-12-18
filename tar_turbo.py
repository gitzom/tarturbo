#!/usr/bin/env python3
"""
TarTurbo 2.0 — browse, verify and compare huge uncompressed .tar archives.

A single-file tool (CLI + Tkinter GUI) for archives too big to extract:

  index    scan the .tar once, record byte offsets + optional SHA-256 in SQLite
  ls       browse the archive like a folder tree (no extraction)
  search   query millions of entries in milliseconds
  diff     compare the archive against a real folder by path and/or content hash
  verify   re-hash entries and compare against the stored index
  extract  jump to byte offsets and write files/folders straight out
  open     temporarily extract one file and hand it to the OS default app
  gui      graphical browser / comparison front-end

Works on Windows, macOS and Linux; no third-party dependencies.

Exit codes: 0 success / no differences, 1 differences or handled failure,
2 command-line usage error.
"""

from __future__ import annotations

import argparse
import csv
import datetime
import hashlib
import json
import os
import queue
import re
import shutil
import sqlite3
import stat
import sys
import tarfile
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import quote

APP_NAME = "TarTurbo"
VERSION = "2.0.0"

# 4 MB sequential I/O buffer: good throughput on both SSD and HDD.
CHUNK_SIZE = 4 * 1024 * 1024
HASH_CHUNK = 1024 * 1024

# Characters Windows refuses to accept in a filename.
_WINDOWS_ILLEGAL = re.compile(r'[<>:"|?*\x00-\x1f]')

# Windows refuses to create files with these legacy device names.
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

STATUS_SAME = "same"
STATUS_DIFFERENT = "different"
STATUS_ONLY_TAR = "only-in-tar"
STATUS_ONLY_FOLDER = "only-in-folder"
STATUS_ERROR = "error"

STATUS_LABELS = {
    STATUS_SAME: "Same hash",
    STATUS_DIFFERENT: "Different",
    STATUS_ONLY_TAR: "Only in archive",
    STATUS_ONLY_FOLDER: "Only in folder",
    STATUS_ERROR: "Error",
}


class CancelledError(Exception):
    """Raised when the user aborts a long operation."""


class ToolError(Exception):
    """A handled, user-facing failure (printed without a traceback)."""


class UsageError(ToolError):
    """Bad command-line value: reported like argparse, exit code 2."""


class _IndexLocationError(Exception):
    """
    Internal: the requested index location cannot host SQLite (rclone/WinFsp
    cloud mount, some NAS/FUSE shares, read-only folder). build_index() catches
    it and retries in the local cache; it never reaches the user directly.
    """


# ==============================================================================
# PLATFORM / CONSOLE HELPERS
# ==============================================================================

def ensure_console_safe() -> None:
    """
    pythonw.exe on Windows starts with sys.stdout == sys.stderr == None. Any print()
    then raises AttributeError, which would kill the GUI on its first message.
    """
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
            except Exception:
                pass


def enable_windows_dpi_awareness() -> None:
    """Stops Windows from bitmap-scaling the GUI on high-DPI screens."""
    if os.name != "nt":
        return
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)  # per-monitor aware
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def eprint(*args: object) -> None:
    """Prints to stderr, flushing stdout first so piped output stays in order.

    Windowed (pythonw / --noconsole) builds start with sys.stdout and sys.stderr
    set to None, so every step must tolerate a missing stream.
    """
    stream = sys.stdout
    if stream is not None:
        try:
            stream.flush()
        except (OSError, ValueError):
            pass
    err = sys.stderr
    if err is None:
        return
    try:
        print(*args, file=err, flush=True)
    except (OSError, ValueError):
        pass


def open_with_default_app(path: Path, reveal: bool = False) -> None:
    """Hands a file (or its containing folder) to the OS default handler."""
    target = str(path)
    if reveal:
        if os.name == "nt":
            subprocess_call(["explorer", "/select,", target])
            return
        if sys.platform == "darwin":
            subprocess_call(["open", "-R", target])
            return
        target = str(path.parent)
    if os.name == "nt":
        os.startfile(target)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess_call(["open", target])
    else:
        subprocess_call(["xdg-open", target])


def subprocess_call(argv: Sequence[str]) -> None:
    """Fire-and-forget launcher that never holds the console hostage."""
    import subprocess
    kwargs = {"stdout": os.devnull, "stderr": os.devnull, "stdin": os.devnull}
    if os.name == "nt":
        kwargs["creationflags"] = 0x00000008  # DETACHED_PROCESS
    subprocess.Popen(argv, **kwargs)


def default_cache_dir() -> Path:
    """Per-user temp-extraction cache used by 'open' and the GUI."""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("TEMP") or tempfile.gettempdir()
    elif sys.platform == "darwin":
        base = str(Path.home() / "Library" / "Caches")
    else:
        base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "TarTurbo" / "open-cache"


# ==============================================================================
# FORMATTING & PATH HELPERS
# ==============================================================================

def format_bytes(num_bytes: float) -> str:
    """Converts a raw byte count into a human-readable string (e.g., 14.25 GB)."""
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if abs(num_bytes) < 1024.0:
            return f"{num_bytes:,.2f} {unit}" if unit != "B" else f"{int(num_bytes):,} B"
        num_bytes /= 1024.0
    return f"{num_bytes:,.2f} EB"


def parse_size(size_str: str) -> int:
    """Parses human-readable sizes like '500MB', '2.5GiB', or '1024' into integer bytes."""
    cleaned = size_str.strip().upper().replace(" ", "")
    match = re.fullmatch(r"(\d+(?:\.\d+)?)(B|K|KB|KIB|M|MB|MIB|G|GB|GIB|T|TB|TIB)?", cleaned)
    if not match:
        raise ValueError(f"Invalid size specification: '{size_str}'. Examples: 500MB, 2.5GB, 1024")
    value = float(match.group(1))
    unit = match.group(2) or "B"
    multipliers = {
        "B": 1,
        "K": 1024, "KB": 1024, "KIB": 1024,
        "M": 1024 ** 2, "MB": 1024 ** 2, "MIB": 1024 ** 2,
        "G": 1024 ** 3, "GB": 1024 ** 3, "GIB": 1024 ** 3,
        "T": 1024 ** 4, "TB": 1024 ** 4, "TIB": 1024 ** 4,
    }
    return int(value * multipliers[unit])


def format_timestamp(epoch_seconds: Optional[float]) -> str:
    """Formats a Unix epoch timestamp into YYYY-MM-DD HH:MM:SS."""
    if epoch_seconds is None:
        return ""
    try:
        dt = datetime.datetime.fromtimestamp(epoch_seconds)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, OverflowError, ValueError):
        return "1970-01-01 00:00:00"


def normalize_tar_path(raw_path: str) -> str:
    """
    Normalizes archive paths so searches, comparisons and extractions match cleanly
    regardless of leading './', '.\\' or '/'. Preserves dotfiles like '.bashrc'.
    """
    path = raw_path.replace("\\", "/")
    while True:
        if path.startswith("./"):
            path = path[2:]
        elif path.startswith("/"):
            path = path[1:]
        else:
            break
    return path.rstrip("/")


def win_long_path(path_obj: Path) -> str:
    """
    Bypasses Windows' legacy 260-character MAX_PATH limit by prepending '\\\\?\\'
    when resolving deep backup directory structures.
    """
    try:
        resolved = str(path_obj.resolve())
    except OSError:
        resolved = os.path.abspath(str(path_obj))
    if os.name == "nt" and not resolved.startswith("\\\\?\\"):
        if resolved.startswith("\\\\"):
            return "\\\\?\\UNC\\" + resolved[2:]
        return "\\\\?\\" + resolved
    return resolved


def sanitize_output_relpath(norm_path: str) -> Path:
    """
    Prevents directory traversal ('..') and replaces Windows-illegal characters
    (< > : " | ? *) so Linux/macOS backups extract cleanly on Windows.
    """
    parts = []
    for part in norm_path.split("/"):
        if part in ("", ".", ".."):
            continue
        if os.name == "nt":
            part = _WINDOWS_ILLEGAL.sub("_", part).rstrip(" .")
            if part.split(".")[0].upper() in _WINDOWS_RESERVED:
                part = f"_{part}"
            if not part:
                part = "_"
        parts.append(part)
    return Path(*parts) if parts else Path("unnamed_root")


def is_within(root_real: str, candidate: str) -> bool:
    """
    True when 'candidate' still lives inside 'root_real' after resolving every
    existing symlink. Blocks the tar-slip trick of shipping a symlink to /etc and
    then a file entry that writes through it.
    """
    real = os.path.realpath(candidate)
    try:
        common = os.path.commonpath([root_real, real])
    except ValueError:  # different drives on Windows
        return False
    return os.path.normcase(common) == os.path.normcase(root_real)


def looks_like_tar(path: Path) -> bool:
    """Cheap sanity check that 'path' starts with a tar header or end-of-archive marker."""
    try:
        with open(path, "rb") as fp:
            block = fp.read(512)
    except OSError:
        return False
    if len(block) < 512:
        return False
    if block.count(b"\0") == 512:
        return True  # empty archive
    try:
        tarfile.TarInfo.frombuf(block, "utf-8", "surrogateescape")
        return True
    except tarfile.HeaderError:
        return False


def prog_name() -> str:
    """Best-effort executable name for 'run this instead' hints."""
    try:
        name = Path(sys.argv[0]).name
    except Exception:
        name = ""
    return name or "tar_turbo.py"


def default_db_path(archive_path: Path) -> Path:
    """Returns the default SQLite index path alongside the archive."""
    return Path(f"{archive_path}.index.db")


def fallback_index_dir() -> Path:
    """Local folder used for indexes when the archive's folder cannot host SQLite."""
    return default_cache_dir().parent / "indexes"


def fallback_db_path(archive_path: Path) -> Path:
    """
    Local-cache location for the index of an archive that lives on a filesystem
    SQLite cannot use (rclone/WinFsp mounts, some NAS shares). The short hash of
    the archive's absolute path keeps same-named archives in different folders
    apart.
    """
    archive_path = Path(archive_path)
    try:
        resolved = str(archive_path.resolve())
    except OSError:
        resolved = str(archive_path)
    key = hashlib.sha256(resolved.encode("utf-8", "replace")).hexdigest()[:12]
    return fallback_index_dir() / f"{archive_path.name}.{key}.index.db"


def truncate(text: str, width: int = 90) -> str:
    """Shortens long paths for table output, keeping the tail visible."""
    text = str(text)
    return text if len(text) <= width else "..." + text[-(width - 3):]


def human_path(path: Path) -> str:
    return truncate(str(path))


# ==============================================================================
# SQLITE INDEX
# ==============================================================================

SCHEMA_SQL = """
CREATE TABLE meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL,
    norm_path TEXT NOT NULL,
    entry_type TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime INTEGER NOT NULL,
    mode INTEGER NOT NULL,
    header_offset INTEGER NOT NULL,
    data_offset INTEGER NOT NULL,
    linkname TEXT,
    sha256 TEXT
);
"""


class IndexDB:
    """
    Thin wrapper around the SQLite index.

    Read-only connections are opened through a percent-encoded 'file:' URI: an
    unescaped '#', '?' or '%' in a path would otherwise truncate the filename and
    push 'mode=ro' into the URI fragment, so SQLite would open read-write and
    silently create an empty database at the wrong path.
    """

    def __init__(self, path: Path, conn: sqlite3.Connection, readonly: bool):
        self.path = path
        self.conn = conn
        self.readonly = readonly

    @classmethod
    def open(cls, path: Path, readonly: bool = True) -> "IndexDB":
        path = Path(path)
        if not path.is_file():
            raise ToolError(
                f"Index database not found: {path}\n"
                f"Run '{prog_name()} index <archive>' first to build it."
            )
        uri_path = quote(str(path.resolve()).replace("\\", "/"), safe="/:\\@+$,~")
        mode = "ro" if readonly else "rw"
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(f"file:{uri_path}?mode={mode}", uri=True,
                                   timeout=15.0, check_same_thread=False)
            conn.execute("PRAGMA busy_timeout = 15000")
            conn.execute("SELECT 1 FROM entries LIMIT 1")
        except sqlite3.DatabaseError as exc:
            if conn is not None:
                conn.close()
            raise ToolError(
                f"'{path}' is not a usable TarTurbo index: {exc}\n"
                f"Re-run '{prog_name()} index <archive>' to rebuild it."
            )
        return cls(path, conn, readonly)

    def close(self) -> None:
        try:
            self.conn.close()
        except sqlite3.Error:
            pass

    def __enter__(self) -> "IndexDB":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # -- metadata ------------------------------------------------------------
    def meta(self) -> Dict[str, str]:
        try:
            return dict(self.conn.execute("SELECT key, value FROM meta").fetchall())
        except sqlite3.Error:
            return {}

    def meta_int(self, key: str, default: int = 0) -> int:
        try:
            return int(self.meta().get(key, default) or default)
        except (TypeError, ValueError):
            return default

    # -- queries -------------------------------------------------------------
    def search(
        self,
        query: Optional[str] = None,
        sha_prefix: Optional[str] = None,
        entry_type: Optional[str] = None,
        min_size: Optional[int] = None,
        max_size: Optional[int] = None,
        sort_by: str = "offset",
        limit: int = 50,
        within: Optional[str] = None,
    ) -> List[tuple]:
        where, params = self._where(query, sha_prefix, entry_type, min_size, max_size, within)
        order_map = {
            "offset": "data_offset ASC",
            "size": "size DESC",
            "date": "mtime DESC",
            "path": "norm_path ASC",
        }
        order_sql = order_map.get(sort_by, "data_offset ASC")
        limit_sql = f"LIMIT {int(limit)}" if limit and limit > 0 else ""
        sql = f"""
            SELECT entry_type, size, mtime, data_offset, sha256, norm_path
            FROM entries {where} ORDER BY {order_sql} {limit_sql}
        """
        return self.conn.execute(sql, params).fetchall()

    def _where(self, query, sha_prefix, entry_type, min_size, max_size, within):
        clauses: List[str] = []
        params: List[object] = []
        if query:
            cleaned = normalize_tar_path(query)
            escaped = cleaned.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            if "*" in escaped or "?" in escaped:
                pattern = escaped.replace("*", "%").replace("?", "_")
            else:
                pattern = f"%{escaped}%"
            clauses.append("norm_path LIKE ? ESCAPE '\\'")
            params.append(pattern)
        if sha_prefix:
            clauses.append("sha256 LIKE ?")
            params.append(f"{sha_prefix.strip().lower()}%")
        if entry_type and entry_type != "all":
            clauses.append("entry_type = ?")
            params.append(entry_type)
        if min_size is not None:
            clauses.append("size >= ?")
            params.append(min_size)
        if max_size is not None:
            clauses.append("size <= ?")
            params.append(max_size)
        if within:
            prefix = normalize_tar_path(within)
            if prefix:
                # Strict descendants: the folder entry itself is not a result.
                clauses.append("(norm_path >= ? AND norm_path < ?)")
                params.extend([f"{prefix}/", f"{prefix}0"])
        return ("WHERE " + " AND ".join(clauses)) if clauses else "", params

    def list_children(
        self, prefix: str = ""
    ) -> List[Tuple[str, bool, Optional[int], int, str, str, Optional[str]]]:
        """
        Immediate children of 'prefix', synthesising folders that the archive never
        stored an explicit dir entry for.

        Returns (name, is_dir, size, mtime, type, norm_path, sha256).
        """
        prefix = normalize_tar_path(prefix)
        if prefix in ("", "."):
            sql = ("SELECT norm_path, entry_type, size, mtime, sha256 FROM entries "
                   "WHERE instr(norm_path, '/') = 0 ORDER BY norm_path")
            rows = self.conn.execute(sql).fetchall()
            seg_sql = ("SELECT substr(norm_path, 1, instr(norm_path, '/') - 1) AS seg, "
                       "MIN(mtime) FROM entries WHERE instr(norm_path, '/') > 0 GROUP BY seg")
            seg_params: Tuple = ()
        else:
            lo, hi = f"{prefix}/", f"{prefix}0"
            name_start = len(lo) + 1
            sql = ("SELECT norm_path, entry_type, size, mtime, sha256 FROM entries "
                   "WHERE norm_path >= ? AND norm_path < ? "
                   "AND instr(substr(norm_path, ?), '/') = 0 ORDER BY norm_path")
            rows = self.conn.execute(sql, (lo, hi, name_start)).fetchall()
            seg_sql = ("SELECT substr(norm_path, ?, instr(substr(norm_path, ?), '/') - 1) AS seg, "
                       "MIN(mtime) FROM entries WHERE norm_path >= ? AND norm_path < ? "
                       "AND instr(substr(norm_path, ?), '/') > 0 GROUP BY seg")
            seg_params = (name_start, name_start, lo, hi, name_start)

        children: Dict[str, Tuple[str, bool, Optional[int], int, str, str, Optional[str]]] = {}
        # Synthesize folders for every deeper path segment: archives written by
        # tools that store no explicit directory entries would otherwise hide
        # their subfolders from listings.
        for seg, seg_mtime in self.conn.execute(seg_sql, seg_params).fetchall():
            if not seg or seg in children:
                continue
            norm = f"{prefix}/{seg}" if prefix not in ("", ".") else seg
            children[seg] = (seg, True, None, int(seg_mtime or 0), "dir", norm, None)

        for norm_path, entry_type, size, mtime, sha in rows:
            if norm_path in ("", "."):
                continue  # the archive-root entry itself
            if prefix in ("", "."):
                remainder = norm_path
                name = norm_path.split("/", 1)[0]
            else:
                if not norm_path.startswith(prefix + "/"):
                    continue
                remainder = norm_path[len(prefix) + 1:]
                name = remainder.split("/", 1)[0]
            if not name:
                continue
            is_dir = entry_type == "dir" or "/" in remainder
            if is_dir:
                children[name] = (name, True, None, mtime, "dir",
                                  f"{prefix}/{name}" if prefix else name, None)
            else:
                children[name] = (name, False, int(size), mtime, entry_type, norm_path, sha)

        return sorted(children.values(), key=lambda c: (not c[1], c[0].lower(), c[0]))

    def get_entry(self, norm_path: str) -> Optional[Tuple]:
        """Latest entry with this exact normalized path (tars allow duplicates)."""
        return self.conn.execute("""
            SELECT id, entry_type, size, mtime, data_offset, sha256, linkname, norm_path
            FROM entries WHERE norm_path = ? ORDER BY data_offset DESC LIMIT 1
        """, (normalize_tar_path(norm_path),)).fetchone()

    def all_file_entries(self, within: Optional[str] = None) -> List[Tuple]:
        """All regular-file entries ordered by offset: (id, norm_path, size, mtime, offset, sha)."""
        where, params = self._where(None, None, "file", None, None, within)
        sql = (f"SELECT id, norm_path, size, mtime, data_offset, sha256 FROM entries "
               f"{where} ORDER BY data_offset ASC")
        return self.conn.execute(sql, params).fetchall()

    def count(self, entry_type: Optional[str] = None) -> int:
        if entry_type:
            return int(self.conn.execute(
                "SELECT COUNT(*) FROM entries WHERE entry_type = ?", (entry_type,)).fetchone()[0])
        return int(self.conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0])

    def store_hashes(self, updates: Sequence[Tuple[str, int]]) -> int:
        """Persists (sha256, id) pairs; silently skips read-only indexes."""
        if self.readonly or not updates:
            return 0
        try:
            self.conn.execute("BEGIN")
            self.conn.executemany("UPDATE entries SET sha256 = ? WHERE id = ?", updates)
            self.conn.commit()
            return len(updates)
        except sqlite3.Error:
            try:
                self.conn.rollback()
            except sqlite3.Error:
                pass
            return 0


# ==============================================================================
# INDEX BUILD
# ==============================================================================

def build_index(
    archive_path: Path,
    db_path: Path,
    compute_hash: bool = False,
    export_csv: bool = False,
    ignore_zeros: bool = False,
    progress: Optional[Callable[[float, str], None]] = None,
    cancel: Optional[threading.Event] = None,
) -> Dict[str, object]:
    """
    Scans the uncompressed .tar once, recording every member's metadata and exact
    starting byte offset into a SQLite database.

    The index is normally written next to the archive. Some filesystems cannot
    host SQLite at all (rclone/WinFsp cloud mounts without VFS caching, some
    NAS/FUSE shares: no byte-range locking, no seekable writes) and fail with
    'disk I/O error'. When the default location is unusable, the index is stored
    in the local cache instead (fallback_db_path) and the chosen location is
    returned as stats['db_path']. An explicitly requested --db path is never
    redirected; its errors are reported unchanged.
    """
    archive_path = Path(archive_path)
    try:
        return _build_index_at(archive_path, db_path, compute_hash=compute_hash,
                               export_csv=export_csv, ignore_zeros=ignore_zeros,
                               progress=progress, cancel=cancel)
    except _IndexLocationError as exc:
        if Path(db_path) != default_db_path(archive_path):
            # The caller explicitly asked for this location; do not second-guess.
            raise ToolError(f"Indexing failed: {exc}") from exc
        alt = fallback_db_path(archive_path)
        eprint(f"[WARNING] Cannot store the index next to the archive ({exc}).")
        eprint(f"[WARNING] Cloud or virtual mount detected - keeping the index "
               f"locally instead: {alt}")
        try:
            return _build_index_at(archive_path, alt, compute_hash=compute_hash,
                                   export_csv=export_csv, ignore_zeros=ignore_zeros,
                                   progress=progress, cancel=cancel)
        except _IndexLocationError as exc2:
            raise ToolError(f"Indexing failed: {exc2}") from exc2


def _build_index_at(
    archive_path: Path,
    db_path: Path,
    compute_hash: bool = False,
    export_csv: bool = False,
    ignore_zeros: bool = False,
    progress: Optional[Callable[[float, str], None]] = None,
    cancel: Optional[threading.Event] = None,
) -> Dict[str, object]:
    """
    Single-location index build used by build_index().

    Raises _IndexLocationError instead of ToolError when the target folder cannot
    host SQLite, so build_index() can redirect to the local cache.

    TarFile caches every TarInfo in tf.members; clearing it per iteration keeps RAM
    flat (~15 MB) even for tens of millions of entries.
    """
    archive_path = Path(archive_path)
    db_path = Path(db_path)
    if not archive_path.is_file():
        raise ToolError(f"Archive not found: {archive_path}")

    total_archive_bytes = archive_path.stat().st_size
    tmp_db_path = Path(f"{db_path}.building.tmp")
    if tmp_db_path.exists():
        try:
            tmp_db_path.unlink()
        except OSError as exc:
            raise ToolError(f"Cannot replace stale temporary index {tmp_db_path}: {exc}")

    conn: Optional[sqlite3.Connection] = None
    success = False
    try:
        # FUSE/cloud mounts (rclone, some NAS) cannot host SQLite: no locking and,
        # without VFS caching, no seekable writes. That surfaces as a sqlite3
        # error on the very first write, or as an OS error when the folder is
        # read-only — both before the scan starts, so probe here and fail fast,
        # letting build_index() redirect to the local cache without re-reading
        # the archive.
        try:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(tmp_db_path))
            cur = conn.cursor()
            cur.execute("PRAGMA journal_mode = OFF;")
            cur.execute("PRAGMA synchronous = OFF;")
            cur.execute("PRAGMA cache_size = -64000;")  # 64 MB page cache
            cur.executescript(SCHEMA_SQL)
        except (sqlite3.Error, OSError) as exc:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
                conn = None
            try:
                tmp_db_path.unlink()
            except OSError:
                pass
            raise _IndexLocationError(str(exc)) from exc

        start_time = time.monotonic()
        last_tick = start_time
        batch: List[tuple] = []
        batch_size = 5000

        total_items = total_files = total_dirs = total_payload_bytes = 0
        last_member_end = 0

        with tarfile.open(archive_path, mode="r:", ignore_zeros=ignore_zeros) as tf:
            for member in tf:
                if cancel is not None and cancel.is_set():
                    raise CancelledError()

                if member.isfile():
                    entry_type = "file"
                    total_files += 1
                    total_payload_bytes += member.size
                elif member.isdir():
                    entry_type = "dir"
                    total_dirs += 1
                elif member.issym():
                    entry_type = "symlink"
                elif member.islnk():
                    entry_type = "hardlink"
                else:
                    entry_type = "other"

                norm_path = normalize_tar_path(member.name)
                if not norm_path and entry_type == "dir":
                    norm_path = "."

                sha256_hex: Optional[str] = None
                if compute_hash and member.isfile():
                    hasher = hashlib.sha256()
                    if member.size > 0:
                        stream = tf.extractfile(member)
                        if stream is not None:
                            with stream:
                                while True:
                                    chunk = stream.read(CHUNK_SIZE)
                                    if not chunk:
                                        break
                                    hasher.update(chunk)
                                    if cancel is not None and cancel.is_set():
                                        raise CancelledError()
                    sha256_hex = hasher.hexdigest()

                batch.append((
                    member.name, norm_path, entry_type, int(member.size),
                    int(member.mtime), int(member.mode), int(member.offset),
                    int(member.offset_data), member.linkname or "", sha256_hex,
                ))
                total_items += 1
                last_member_end = max(
                    last_member_end,
                    member.offset_data + ((member.size + 511) // 512) * 512,
                )
                tf.members.clear()

                if len(batch) >= batch_size:
                    cur.executemany(
                        "INSERT INTO entries (path, norm_path, entry_type, size, mtime, mode, "
                        "header_offset, data_offset, linkname, sha256) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", batch)
                    batch.clear()

                if progress is not None:
                    now = time.monotonic()
                    if now - last_tick >= 0.15:
                        scanned = min(member.offset_data + member.size, total_archive_bytes)
                        frac = (scanned / total_archive_bytes) if total_archive_bytes else 1.0
                        elapsed = max(now - start_time, 0.001)
                        speed = (scanned / (1024 * 1024)) / elapsed
                        progress(frac, f"Scanning {total_items:,} entries · {speed:,.0f} MB/s")
                        last_tick = now

            if batch:
                cur.executemany(
                    "INSERT INTO entries (path, norm_path, entry_type, size, mtime, mode, "
                    "header_offset, data_offset, linkname, sha256) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", batch)
                batch.clear()

        cur.execute("CREATE INDEX idx_entries_norm_path ON entries(norm_path);")
        cur.execute("CREATE INDEX idx_entries_size ON entries(size);")
        if compute_hash:
            cur.execute("CREATE INDEX idx_entries_sha256 ON entries(sha256);")

        meta_rows = [
            ("format_version", "2"),
            ("archive_name", archive_path.name),
            ("archive_size", str(total_archive_bytes)),
            ("indexed_at", datetime.datetime.now().isoformat(timespec="seconds")),
            ("has_hashes", "1" if compute_hash else "0"),
            ("total_items", str(total_items)),
            ("total_files", str(total_files)),
            ("total_dirs", str(total_dirs)),
            ("total_payload_bytes", str(total_payload_bytes)),
        ]
        cur.executemany("INSERT INTO meta (key, value) VALUES (?, ?);", meta_rows)
        conn.commit()

        if export_csv:
            csv_path = Path(f"{archive_path}.index.csv")
            cur.execute("""
                SELECT entry_type, size, mtime, header_offset, data_offset, sha256, norm_path
                FROM entries ORDER BY id ASC
            """)
            with open(csv_path, "w", newline="", encoding="utf-8") as csv_file:
                writer = csv.writer(csv_file)
                writer.writerow(["type", "size_bytes", "modified_date", "header_offset",
                                 "data_offset", "sha256", "path"])
                for row in cur:
                    writer.writerow([row[0], row[1], format_timestamp(row[2]), row[3],
                                     row[4], row[5] or "", row[6]])

        conn.close()
        conn = None

        trailing = total_archive_bytes - last_member_end
        if not ignore_zeros and trailing > 10240:
            eprint(f"[WARNING] {format_bytes(trailing)} of trailing data after the last indexed "
                   f"entry was not scanned (concatenated archive? try --ignore-zeros).")

        if db_path.exists():
            try:
                db_path.unlink()
            except OSError as exc:
                raise ToolError(f"Cannot replace existing index {db_path}: {exc}")
        tmp_db_path.replace(db_path)
        success = True

        elapsed_total = time.monotonic() - start_time
        return {
            "items": total_items,
            "files": total_files,
            "dirs": total_dirs,
            "payload_bytes": total_payload_bytes,
            "archive_bytes": total_archive_bytes,
            "seconds": elapsed_total,
            "db_bytes": db_path.stat().st_size,
            "db_path": str(db_path),
        }

    except tarfile.ReadError as exc:
        raise ToolError(
            f"Could not read '{archive_path}' as an uncompressed .tar file: {exc}\n"
            f"Byte-offset random access only works on uncompressed .tar archives "
            f"(not .tar.gz / .tar.zst / .tar.xz)."
        )
    except sqlite3.Error as exc:
        # Unusable index location (disk I/O error, locked, quota) - build_index()
        # may retry in the local cache before giving up.
        raise _IndexLocationError(str(exc)) from exc
    except OSError as exc:
        raise ToolError(f"Indexing failed: {exc}")
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        if not success and tmp_db_path.exists():
            try:
                tmp_db_path.unlink()
            except OSError:
                pass


# ==============================================================================
# HASHING & RANDOM ACCESS
# ==============================================================================

def hash_file(path: Path, cancel: Optional[threading.Event] = None) -> str:
    """SHA-256 of a plain file, streamed in 1 MB chunks."""
    hasher = hashlib.sha256()
    with open(win_long_path(Path(path)), "rb") as fp:
        while True:
            chunk = fp.read(HASH_CHUNK)
            if not chunk:
                break
            hasher.update(chunk)
            if cancel is not None and cancel.is_set():
                raise CancelledError()
    return hasher.hexdigest()


def hash_range(fp, offset: int, size: int, cancel: Optional[threading.Event] = None) -> str:
    """SHA-256 of exactly 'size' bytes starting at 'offset' inside an open archive."""
    hasher = hashlib.sha256()
    fp.seek(offset)
    remaining = size
    while remaining > 0:
        chunk = fp.read(min(HASH_CHUNK, remaining))
        if not chunk:
            raise ToolError(f"Unexpected end of archive at offset {offset:,}")
        hasher.update(chunk)
        remaining -= len(chunk)
        if cancel is not None and cancel.is_set():
            raise CancelledError()
    return hasher.hexdigest()


def _locked_progress(fn: Optional[Callable[[int], None]]) -> Optional[Callable[[int], None]]:
    """Serializes progress callbacks coming from worker threads."""
    if fn is None:
        return None
    lock = threading.Lock()

    def tick(delta: int) -> None:
        with lock:
            fn(delta)

    return tick


def hash_archive_ranges(
    archive_path: Path,
    jobs: Sequence[Tuple[str, int, int]],
    workers: int = 1,
    progress: Optional[Callable[[int], None]] = None,
    cancel: Optional[threading.Event] = None,
) -> Tuple[Dict[str, str], Dict[str, str]]:
    """
    Hashes (key, offset, size) jobs read straight out of the archive.

    Jobs arrive sorted by offset. With one worker the archive is read strictly
    sequentially; with several, each worker gets one contiguous slice of offsets
    and its own file handle, so reads stay sequential per thread and there are no
    seek races. Returns (hashes, errors).
    """
    results: Dict[str, str] = {}
    errors: Dict[str, str] = {}
    if not jobs:
        return results, errors

    workers = max(1, min(int(workers), len(jobs)))
    tick = _locked_progress(progress)

    def process(chunk: Sequence[Tuple[str, int, int]]) -> Tuple[Dict[str, str], Dict[str, str]]:
        out: Dict[str, str] = {}
        errs: Dict[str, str] = {}
        with open(win_long_path(archive_path), "rb") as fp:
            for key, offset, size in chunk:
                try:
                    out[key] = hash_range(fp, offset, size, cancel)
                except (ToolError, OSError) as exc:
                    errs[key] = str(exc)
                if tick is not None:
                    tick(size)
        return out, errs

    if workers == 1:
        results, errors = process(jobs)
        return results, errors

    step = (len(jobs) + workers - 1) // workers
    chunks = [jobs[i:i + step] for i in range(0, len(jobs), step)]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for part_hashes, part_errors in pool.map(process, chunks):
            results.update(part_hashes)
            errors.update(part_errors)
    return results, errors


def hash_folder_files(
    files: Sequence[Tuple[str, Path, int]],
    workers: int = 4,
    progress: Optional[Callable[[int], None]] = None,
    cancel: Optional[threading.Event] = None,
) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Hashes (key, path, size) pairs. Returns (hashes, errors) — unreadable files are errors."""
    results: Dict[str, str] = {}
    errors: Dict[str, str] = {}
    if not files:
        return results, errors

    workers = max(1, min(int(workers), len(files)))
    tick = _locked_progress(progress)

    def run(item: Tuple[str, Path, int]) -> Tuple[str, Optional[str], Optional[str]]:
        key, path, size = item
        try:
            return key, hash_file(path, cancel), None
        except (OSError, ToolError) as exc:
            return key, None, str(exc)

    def account(key: str, digest: Optional[str], error: Optional[str], size: int) -> None:
        if digest is not None:
            results[key] = digest
        else:
            errors[key] = error or "unreadable"
        if tick is not None:
            tick(size)

    if workers == 1:
        for key, path, size in files:
            k, digest, error = run((key, path, size))
            account(k, digest, error, size)
        return results, errors

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(run, item): item for item in files}
        for future in as_completed(futures):
            item = futures[future]
            k, digest, error = future.result()
            account(k, digest, error, item[2])
    return results, errors


# ==============================================================================
# FOLDER SCAN
# ==============================================================================

def scan_folder(
    root: Path,
    cancel: Optional[threading.Event] = None,
    follow_symlinks: bool = False,
) -> Tuple[List[Tuple[str, Path, int, float]], int, List[Tuple[str, str]]]:
    """
    Walks 'root' and returns (files, skipped_link_count, errors).

    files entries: (relative posix path, absolute path, size, mtime).
    Symlinks and special files are counted but never followed or compared.
    """
    root = Path(root)
    if not root.is_dir():
        raise ToolError(f"Folder not found: {root}")

    files: List[Tuple[str, Path, int, float]] = []
    skipped = 0
    errors: List[Tuple[str, str]] = []

    def on_walk_error(exc: OSError) -> None:
        # os.walk silently swallows unreadable directories by default; on Windows
        # this is also how >260-character paths fail. Report them instead of
        # pretending the folder simply did not contain them.
        errors.append((getattr(exc, "filename", "?") or "?", str(exc)))

    for dirpath, dirnames, filenames in os.walk(root, followlinks=follow_symlinks,
                                                onerror=on_walk_error):
        if cancel is not None and cancel.is_set():
            raise CancelledError()
        dirnames.sort(key=str.lower)
        filenames.sort(key=str.lower)
        for name in filenames:
            full = Path(dirpath) / name
            try:
                st = full.lstat()
            except OSError as exc:
                errors.append((name, str(exc)))
                continue
            rel = os.path.relpath(str(full), str(root)).replace(os.sep, "/")
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                skipped += 1
                continue
            files.append((normalize_tar_path(rel), full, int(st.st_size), st.st_mtime))

    return files, skipped, errors


# ==============================================================================
# COMPARISON ENGINE
# ==============================================================================

STATUS_ORDER = {
    STATUS_DIFFERENT: 0,
    STATUS_ONLY_TAR: 1,
    STATUS_ONLY_FOLDER: 2,
    STATUS_ERROR: 3,
    STATUS_SAME: 4,
}


class DiffRow(tuple):
    """(status, path, tar_size, folder_size, tar_sha, folder_sha, note) with names."""
    __slots__ = ()

    def __new__(cls, status, path, tar_size, folder_size, tar_sha, folder_sha, note=""):
        return super().__new__(cls, (status, path, tar_size, folder_size,
                                     tar_sha, folder_sha, note))

    status = property(lambda self: self[0])
    path = property(lambda self: self[1])
    tar_size = property(lambda self: self[2])
    folder_size = property(lambda self: self[3])
    tar_sha = property(lambda self: self[4])
    folder_sha = property(lambda self: self[5])
    note = property(lambda self: self[6])


class DiffResult:
    """Outcome of comparing an archive against a folder."""

    def __init__(self):
        self.rows: List[DiffRow] = []
        self.counts: Dict[str, int] = {
            STATUS_SAME: 0, STATUS_DIFFERENT: 0,
            STATUS_ONLY_TAR: 0, STATUS_ONLY_FOLDER: 0, STATUS_ERROR: 0,
        }
        self.bytes: Dict[str, int] = {
            STATUS_SAME: 0, STATUS_DIFFERENT: 0,
            STATUS_ONLY_TAR: 0, STATUS_ONLY_FOLDER: 0, STATUS_ERROR: 0,
        }
        self.archive = ""
        self.folder = ""
        self.mode = "path"
        self.duplicate_entries = 0
        self.skipped_links = 0
        self.hashed_tar = 0
        self.hashed_folder = 0
        self.reused_hashes = 0
        self.seconds = 0.0
        self.warnings: List[str] = []

    def add(self, row: DiffRow) -> None:
        self.rows.append(row)
        self.counts[row.status] = self.counts.get(row.status, 0) + 1
        size = row.tar_size if row.tar_size is not None else (row.folder_size or 0)
        self.bytes[row.status] = self.bytes.get(row.status, 0) + (size or 0)

    @property
    def has_differences(self) -> bool:
        return any(self.counts.get(s) for s in
                   (STATUS_DIFFERENT, STATUS_ONLY_TAR, STATUS_ONLY_FOLDER, STATUS_ERROR))

    def filtered(self, only: Optional[str]) -> List[DiffRow]:
        if not only or only == "all":
            return self.rows
        return [r for r in self.rows if r.status == only]


def compare_archive_folder(
    archive_path: Path,
    db: IndexDB,
    folder: Path,
    mode: str = "path",
    ignore_case: bool = False,
    workers: int = 4,
    progress: Optional[Callable[[float, str], None]] = None,
    cancel: Optional[threading.Event] = None,
    cache_hashes: bool = True,
    min_size: Optional[int] = None,
    max_size: Optional[int] = None,
    rehash: bool = False,
) -> DiffResult:
    """
    Compares every regular file in the archive with every file in 'folder'.

    mode='path'     pair files by relative path, then compare size + SHA-256
    mode='content'  match files by SHA-256 regardless of path (moved/renamed files)

    A size mismatch is decided without hashing. Equal sizes are hashed on both
    sides (or reused from the index unless rehash=True), and fresh hashes are
    written back so the next comparison is instant.
    """
    archive_path = Path(archive_path)
    folder = Path(folder)
    started = time.monotonic()
    result = DiffResult()
    result.archive = str(archive_path)
    result.folder = str(folder)
    result.mode = mode

    indexed_size = db.meta_int("archive_size")
    if indexed_size and indexed_size != archive_path.stat().st_size:
        result.warnings.append(
            f"Archive size changed since indexing ({format_bytes(indexed_size)} -> "
            f"{format_bytes(archive_path.stat().st_size)}); stored byte offsets and "
            f"hashes may be stale. Re-run 'index'.")

    folder_files, skipped_links, scan_errors = scan_folder(folder, cancel)
    result.skipped_links = skipped_links

    def in_range(size: int) -> bool:
        if min_size is not None and size < min_size:
            return False
        if max_size is not None and size > max_size:
            return False
        return True

    tar_entries = [e for e in db.all_file_entries() if in_range(int(e[2]))]
    folder_files = [f for f in folder_files if in_range(int(f[2]))]

    key_of = (lambda p: p.lower()) if ignore_case else (lambda p: p)

    # Later tar entries override earlier ones on extraction, so the last one wins.
    tar_by_key: Dict[str, Tuple] = {}
    for row in tar_entries:
        key = key_of(row[1])
        if key in tar_by_key:
            result.duplicate_entries += 1
        tar_by_key[key] = row

    folder_by_key: Dict[str, Tuple[str, Path, int, float]] = {}
    for item in folder_files:
        key = key_of(item[0])
        if key in folder_by_key:
            result.duplicate_entries += 1
        folder_by_key[key] = item

    rows: List[DiffRow] = []
    pairs: List[Tuple[str, Tuple, Tuple, str]] = []
    tar_hash_jobs: List[Tuple[str, int, int]] = []
    folder_hash_jobs: List[Tuple[str, Path, int]] = []
    hash_bytes_total = 0

    if mode == "content":
        for key, row in tar_by_key.items():
            if row[5] and not rehash:
                result.reused_hashes += 1
            else:
                tar_hash_jobs.append((key, row[4], row[2]))
                hash_bytes_total += row[2]
        for key, item in folder_by_key.items():
            folder_hash_jobs.append((key, item[1], item[2]))
            hash_bytes_total += item[2]
    else:
        for key, row in tar_by_key.items():
            item = folder_by_key.get(key)
            if item is None:
                rows.append(DiffRow(STATUS_ONLY_TAR, row[1], row[2], None, row[5], None))
                continue
            if int(item[2]) != int(row[2]):
                pairs.append((key, row, item, "size mismatch"))
                continue
            pairs.append((key, row, item, ""))
            if row[5] and not rehash:
                result.reused_hashes += 1
            else:
                tar_hash_jobs.append((key, row[4], row[2]))
                hash_bytes_total += row[2]
            folder_hash_jobs.append((key, item[1], item[2]))
            hash_bytes_total += item[2]
        for key, item in folder_by_key.items():
            if key not in tar_by_key:
                rows.append(DiffRow(STATUS_ONLY_FOLDER, item[0], None, item[2], None, None))

    state = {"done": 0}
    phase = "Hashing" if mode == "path" else "Hashing (content mode)"

    def tick(delta: int) -> None:
        if progress is None:
            return
        state["done"] += delta
        frac = min(state["done"] / hash_bytes_total, 1.0) if hash_bytes_total else 1.0
        progress(frac, f"{phase}: {format_bytes(state['done'])} / {format_bytes(hash_bytes_total)}")

    tar_hashes: Dict[str, str] = {}
    tar_errors: Dict[str, str] = {}
    if tar_hash_jobs:
        tar_hashes, tar_errors = hash_archive_ranges(
            archive_path, tar_hash_jobs, workers=workers,
            progress=tick if progress else None, cancel=cancel)
        result.hashed_tar = len(tar_hashes)

    folder_hashes: Dict[str, str] = {}
    folder_errors: Dict[str, str] = {}
    if folder_hash_jobs:
        folder_hashes, folder_errors = hash_folder_files(
            folder_hash_jobs, workers=workers,
            progress=tick if progress else None, cancel=cancel)
        result.hashed_folder = len(folder_hashes)

    if cache_hashes and tar_hashes:
        db.store_hashes([(digest, tar_by_key[key][0]) for key, digest in tar_hashes.items()])

    def tar_sha_of(key: str) -> Optional[str]:
        return (None if rehash else tar_by_key[key][5]) or tar_hashes.get(key)

    if mode == "content":
        folder_by_hash: Dict[str, List[str]] = {}
        for key, digest in folder_hashes.items():
            folder_by_hash.setdefault(digest, []).append(folder_by_key[key][0])
        tar_by_hash: Dict[str, List[str]] = {}
        for key in tar_by_key:
            digest = tar_sha_of(key)
            if digest:
                tar_by_hash.setdefault(digest, []).append(tar_by_key[key][1])
            else:
                rows.append(DiffRow(STATUS_ERROR, tar_by_key[key][1], tar_by_key[key][2],
                                    None, None, None,
                                    tar_errors.get(key, "could not hash archive entry")))

        for digest, tar_paths in tar_by_hash.items():
            folder_paths = folder_by_hash.get(digest)
            if folder_paths:
                shown = sorted(folder_paths)
                note = "matched: " + "; ".join(shown[:3])
                if len(shown) > 3:
                    note += f" (+{len(shown) - 3:,} more)"
                for tar_path in sorted(tar_paths):
                    size = tar_by_key[key_of(tar_path)][2]
                    rows.append(DiffRow(STATUS_SAME, tar_path, size, size, digest, digest, note))
            else:
                for tar_path in sorted(tar_paths):
                    size = tar_by_key[key_of(tar_path)][2]
                    rows.append(DiffRow(STATUS_ONLY_TAR, tar_path, size, None, digest, None))

        for digest, folder_paths in folder_by_hash.items():
            if digest in tar_by_hash:
                continue
            for folder_path in sorted(folder_paths):
                key = key_of(folder_path)
                rows.append(DiffRow(STATUS_ONLY_FOLDER, folder_path, None,
                                    folder_by_key[key][2], None, digest))
        for key, message in folder_errors.items():
            item = folder_by_key[key]
            rows.append(DiffRow(STATUS_ERROR, item[0], None, item[2], None, None, message))
    else:
        for key, row, item, note in pairs:
            if note == "size mismatch":
                rows.append(DiffRow(STATUS_DIFFERENT, row[1], row[2], item[2],
                                    tar_sha_of(key), None, note))
                continue
            t_sha = tar_sha_of(key)
            f_sha = folder_hashes.get(key)
            if t_sha is None or f_sha is None:
                message = tar_errors.get(key) or folder_errors.get(key) or "could not hash"
                rows.append(DiffRow(STATUS_ERROR, row[1], row[2], item[2],
                                    t_sha, f_sha, message))
            elif t_sha == f_sha:
                rows.append(DiffRow(STATUS_SAME, row[1], row[2], item[2], t_sha, f_sha))
            else:
                rows.append(DiffRow(STATUS_DIFFERENT, row[1], row[2], item[2], t_sha, f_sha))

    for path, message in scan_errors:
        rows.append(DiffRow(STATUS_ERROR, normalize_tar_path(path), None, None, None, None, message))

    for row in rows:
        result.add(row)

    result.rows.sort(key=lambda r: (STATUS_ORDER.get(r.status, 9), r.path.lower()))
    result.seconds = time.monotonic() - started
    if cancel is not None and cancel.is_set():
        raise CancelledError()
    return result


# ==============================================================================
# EXTRACTION
# ==============================================================================

def extract_entries(
    archive_path: Path,
    db: IndexDB,
    out_dir: Path,
    rows: Sequence[Tuple],
    strip_components: int = 0,
    progress: Optional[Callable[[float, str], None]] = None,
    cancel: Optional[threading.Event] = None,
) -> Dict[str, int]:
    """
    Streams each entry straight from its byte offset to disk.

    rows come from the index: (entry_type, size, mtime, data_offset, linkname,
    sha256, norm_path).
    """
    archive_path = Path(archive_path)
    out_dir = Path(out_dir)
    archive_size = archive_path.stat().st_size

    if out_dir.exists() and not out_dir.is_dir():
        raise ToolError(f"Output path exists but is not a directory: {out_dir}")
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ToolError(f"Cannot create output directory '{out_dir}': {exc}")

    out_root = os.path.realpath(out_dir)
    stats = {"files": 0, "dirs": 0, "links": 0, "bytes": 0,
             "verified": 0, "mismatches": 0, "failures": 0, "blocked": 0}

    total_bytes = sum(int(r[1]) for r in rows if r[0] == "file") or 1
    done_bytes = 0
    started = time.monotonic()

    with open(win_long_path(archive_path), "rb") as tar_fp:
        for entry_type, size, mtime, data_offset, linkname, expected_sha, norm_path in rows:
            if cancel is not None and cancel.is_set():
                raise CancelledError()

            if norm_path in ("", "."):
                continue  # archive-root entry: the output folder itself
            rel_path = sanitize_output_relpath(norm_path)
            if strip_components > 0:
                parts = rel_path.parts
                if len(parts) <= strip_components:
                    continue
                rel_path = Path(*parts[strip_components:])

            dest_path = out_dir / rel_path
            parent = dest_path.parent

            if entry_type in ("file", "dir"):
                if not is_within(out_root, str(parent)):
                    eprint(f"[BLOCKED] Refusing to write outside '{out_dir}': {norm_path}")
                    stats["blocked"] += 1
                    continue
                try:
                    os.makedirs(win_long_path(parent), exist_ok=True)
                except OSError as exc:
                    eprint(f"[ERROR] Cannot create folder for '{norm_path}': {exc}")
                    stats["failures"] += 1
                    continue

            safe_dest = win_long_path(dest_path)

            if entry_type == "dir":
                stats["dirs"] += 1
                continue

            if entry_type == "file":
                if data_offset + size > archive_size:
                    eprint(f"[ERROR] '{norm_path}' points past end of archive "
                           f"(offset {data_offset:,} + {size:,} > {archive_size:,}); "
                           f"index is stale or archive truncated.")
                    stats["failures"] += 1
                    continue

                tar_fp.seek(data_offset)
                remaining = size
                hasher = hashlib.sha256() if expected_sha else None

                try:
                    with open(safe_dest, "wb") as out_fp:
                        while remaining > 0:
                            chunk = tar_fp.read(min(CHUNK_SIZE, remaining))
                            if not chunk:
                                raise IOError(f"unexpected EOF at offset {data_offset} "
                                              f"({remaining:,} bytes short)")
                            out_fp.write(chunk)
                            if hasher:
                                hasher.update(chunk)
                            remaining -= len(chunk)
                            if cancel is not None and cancel.is_set():
                                raise CancelledError()
                except CancelledError:
                    try:
                        os.unlink(safe_dest)
                    except OSError:
                        pass
                    raise
                except OSError as exc:
                    eprint(f"[ERROR] Failed to extract '{norm_path}': {exc}")
                    try:
                        os.unlink(safe_dest)
                    except OSError:
                        pass
                    stats["failures"] += 1
                    continue

                try:
                    os.utime(safe_dest, (mtime, mtime))
                except OSError:
                    pass

                if expected_sha and hasher:
                    if hasher.hexdigest() == expected_sha:
                        stats["verified"] += 1
                    else:
                        stats["mismatches"] += 1
                        eprint(f"[WARNING] SHA-256 mismatch on '{norm_path}'!")

                stats["files"] += 1
                stats["bytes"] += size
                done_bytes += size
                if progress is not None:
                    elapsed = max(time.monotonic() - started, 0.001)
                    speed = (done_bytes / (1024 * 1024)) / elapsed
                    progress(min(done_bytes / total_bytes, 1.0),
                             f"{stats['files']:,} files · {format_bytes(done_bytes)} "
                             f"· {speed:,.0f} MB/s")
                continue

            if entry_type in ("symlink", "hardlink"):
                if not is_within(out_root, str(parent)):
                    eprint(f"[BLOCKED] Refusing to write outside '{out_dir}': {norm_path}")
                    stats["blocked"] += 1
                    continue
                try:
                    os.makedirs(win_long_path(parent), exist_ok=True)
                except OSError as exc:
                    eprint(f"[ERROR] Cannot create folder for '{norm_path}': {exc}")
                    stats["failures"] += 1
                    continue

                created = False
                if entry_type == "hardlink":
                    target_rel = sanitize_output_relpath(normalize_tar_path(linkname))
                    if strip_components > 0 and len(target_rel.parts) > strip_components:
                        target_rel = Path(*target_rel.parts[strip_components:])
                    linked = out_dir / target_rel
                    if linked.is_file():
                        try:
                            if os.path.lexists(safe_dest):
                                os.unlink(safe_dest)
                            os.link(linked, safe_dest)
                            created = True
                        except OSError:
                            created = False
                if not created:
                    try:
                        if os.path.lexists(safe_dest):
                            os.unlink(safe_dest)
                        os.symlink(linkname, safe_dest)
                        created = True
                    except OSError:
                        created = False
                if created:
                    stats["links"] += 1
                else:
                    try:
                        with open(f"{safe_dest}.link.txt", "w", encoding="utf-8") as lf:
                            lf.write(f"{entry_type} -> {linkname}\n")
                        stats["links"] += 1
                    except OSError as exc:
                        eprint(f"[ERROR] Failed to write link reference for '{norm_path}': {exc}")
                        stats["failures"] += 1

    return stats


def temp_extract(
    archive_path: Path,
    db: IndexDB,
    norm_path: str,
    cache_dir: Optional[Path] = None,
) -> Path:
    """
    Extracts a single file into a per-user cache and returns its path.

    The cache key is the file's SHA-256 (falling back to offset+size), so opening
    the same file repeatedly does not re-read the archive or re-write the disk.
    """
    row = db.get_entry(norm_path)
    if row is None:
        raise ToolError(f"'{norm_path}' is not in the index.")
    eid, entry_type, size, mtime, data_offset, sha, linkname, norm = row
    if entry_type != "file":
        raise ToolError(f"'{norm_path}' is a {entry_type}, not a regular file.")

    if not sha:
        with open(win_long_path(Path(archive_path)), "rb") as fp:
            sha = hash_range(fp, data_offset, size)

    cache_dir = Path(cache_dir) if cache_dir else default_cache_dir()
    name = Path(norm).name or "file"
    name = _WINDOWS_ILLEGAL.sub("_", name)[:120] or "file"
    target_dir = cache_dir / sha[:2]
    target = target_dir / f"{sha[:16]}-{name}"

    if target.is_file() and target.stat().st_size == size:
        return target

    target_dir.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".part")
    with open(win_long_path(Path(archive_path)), "rb") as fp:
        fp.seek(data_offset)
        remaining = size
        hasher = hashlib.sha256()
        with open(tmp, "wb") as out:
            while remaining > 0:
                chunk = fp.read(min(CHUNK_SIZE, remaining))
                if not chunk:
                    raise ToolError(f"Unexpected end of archive while extracting '{norm_path}'.")
                out.write(chunk)
                hasher.update(chunk)
                remaining -= len(chunk)
    if hasher.hexdigest() != sha:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise ToolError(f"SHA-256 mismatch while extracting '{norm_path}'; archive may have changed.")
    try:
        os.utime(tmp, (mtime, mtime))
    except OSError:
        pass
    tmp.replace(target)
    return target


# ==============================================================================
# REPORTING
# ==============================================================================

def print_diff_table(result: DiffResult, only: Optional[str] = None, limit: int = 0) -> None:
    rows = result.filtered(only)
    if limit and limit > 0:
        rows = rows[:limit]

    headers = ("STATUS", "TAR SIZE", "FOLDER SIZE", "SHA (TAR)", "SHA (FOLDER)", "PATH")
    print(f"{headers[0]:<14} | {headers[1]:>11} | {headers[2]:>11} | "
          f"{headers[3]:<12} | {headers[4]:<12} | {headers[5]}")
    print("-" * 132)
    for row in rows:
        note = f"  [{row.note}]" if row.note else ""
        print(f"{row.status:<14} | "
              f"{(format_bytes(row.tar_size) if row.tar_size is not None else '-'):>11} | "
              f"{(format_bytes(row.folder_size) if row.folder_size is not None else '-'):>11} | "
              f"{(row.tar_sha[:12] if row.tar_sha else '-'):<12} | "
              f"{(row.folder_sha[:12] if row.folder_sha else '-'):<12} | {truncate(row.path)}{note}")
    print("-" * 132)
    shown = len(rows)
    total = len(result.filtered(only))
    if limit and limit > 0 and total > shown:
        print(f"Showing {shown:,} of {total:,} rows (--limit 0 for all).")


def print_diff_summary(result: DiffResult) -> None:
    print()
    print("=" * 78)
    print(f"Archive  : {result.archive}")
    print(f"Folder   : {result.folder}")
    print(f"Mode     : {'content hashes (paths ignored)' if result.mode == 'content' else 'path + hash'}")
    print("-" * 78)
    label = {STATUS_SAME: "Identical (same SHA-256)",
             STATUS_DIFFERENT: "Different content",
             STATUS_ONLY_TAR: "Only in archive",
             STATUS_ONLY_FOLDER: "Only in folder",
             STATUS_ERROR: "Errors"}

    def fmt(status: str) -> str:
        return (f"  {label[status]:<28} {result.counts.get(status, 0):>9,}"
                f"   {format_bytes(result.bytes.get(status, 0)):>12}")

    print(fmt(STATUS_SAME))
    print(fmt(STATUS_DIFFERENT))
    print(fmt(STATUS_ONLY_TAR))
    print(fmt(STATUS_ONLY_FOLDER))
    if result.counts.get(STATUS_ERROR):
        print(fmt(STATUS_ERROR))
    print("-" * 78)
    extras = []
    if result.reused_hashes:
        extras.append(f"{result.reused_hashes:,} hashes reused from the index")
    if result.hashed_tar or result.hashed_folder:
        extras.append(f"{result.hashed_tar:,} archive + {result.hashed_folder:,} folder files hashed")
    if result.duplicate_entries:
        extras.append(f"{result.duplicate_entries:,} duplicate path(s) in archive")
    if result.skipped_links:
        extras.append(f"{result.skipped_links:,} symlink(s) skipped")
    if extras:
        print("  " + "; ".join(extras))
    print(f"  Completed in {result.seconds:.2f}s")
    print("=" * 78)


def write_diff_report(result: DiffResult, path: Path) -> None:
    suffix = path.suffix.lower()
    if suffix == ".json":
        payload = {
            "archive": result.archive,
            "folder": result.folder,
            "mode": result.mode,
            "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "counts": result.counts,
            "bytes": result.bytes,
            "warnings": result.warnings,
            "rows": [
                {"status": r.status, "path": r.path, "tar_size": r.tar_size,
                 "folder_size": r.folder_size, "tar_sha256": r.tar_sha,
                 "folder_sha256": r.folder_sha, "note": r.note}
                for r in result.rows
            ],
        }
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return
    with open(path, "w", newline="", encoding="utf-8-sig") as fp:
        writer = csv.writer(fp)
        writer.writerow(["status", "path", "tar_size", "folder_size",
                         "tar_sha256", "folder_sha256", "note"])
        for r in result.rows:
            writer.writerow([r.status, r.path,
                             "" if r.tar_size is None else r.tar_size,
                             "" if r.folder_size is None else r.folder_size,
                             r.tar_sha or "", r.folder_sha or "", r.note])


# ==============================================================================
# CLI COMMANDS
# ==============================================================================

def find_db_path(archive: Path) -> Path:
    """
    Where this archive's index lives: next to the archive when possible, else the
    local-cache copy that build_index() writes for cloud/virtual mounts. Returns
    the default (next-to-archive) path when neither exists yet.
    """
    primary = default_db_path(archive)
    if primary.is_file():
        return primary
    alt = fallback_db_path(archive)
    if alt.is_file():
        return alt
    return primary


def resolve_db(archive: Path, custom_db: Optional[Path]) -> Path:
    if custom_db:
        return Path(custom_db)
    archive = Path(archive)
    if archive.suffix == ".db" and archive.is_file():
        return archive
    return find_db_path(archive)


def cli_index(args: argparse.Namespace) -> int:
    if not args.archive.is_file():
        raise ToolError(f"Archive not found: {args.archive}")
    db_path = resolve_db(args.archive, args.db)
    last = {"text": ""}

    def progress(frac: float, text: str) -> None:
        if sys.stdout.isatty() and text != last["text"]:
            sys.stdout.write(f"\r[{frac * 100:5.1f}%] {text:<70}")
            sys.stdout.flush()
            last["text"] = text

    print(f"Archive : {args.archive} ({format_bytes(args.archive.stat().st_size)})")
    print(f"Index DB: {db_path}")
    print(f"Hashing : {'ENABLED (reads every payload)' if args.hash else 'DISABLED (header-seek scan)'}")
    print("-" * 78)
    cancel = threading.Event()
    try:
        stats = build_index(args.archive, db_path, compute_hash=args.hash,
                            export_csv=args.csv, ignore_zeros=args.ignore_zeros,
                            progress=progress, cancel=cancel)
    finally:
        if sys.stdout.isatty():
            sys.stdout.write("\r" + " " * 95 + "\r")
    print(f"SUCCESS! Indexed {stats['items']:,} entries "
          f"({stats['files']:,} files, {stats['dirs']:,} folders) in {stats['seconds']:.2f}s.")
    print(f"Payload size : {format_bytes(stats['payload_bytes'])}")
    print(f"Index size   : {format_bytes(stats['db_bytes'])}")
    if str(stats.get("db_path") or db_path) != str(db_path):
        print(f"Index stored : {stats['db_path']}")
        print("               (the archive's folder cannot host an SQLite index - a cloud")
        print("                or virtual mount - so TarTurbo keeps this index in its local")
        print("                cache and finds it automatically next time.)")
    return 0


def cli_ls(args: argparse.Namespace) -> int:
    db_path = resolve_db(args.archive, args.db)
    with IndexDB.open(db_path) as db:
        children = db.list_children(args.path or "")
        if not children:
            print(f"(empty folder: {args.path or '/'})")
            return 0
        if args.long:
            print(f"{'TYPE':<8} | {'SIZE':>11} | {'MODIFIED':<19} | NAME")
            print("-" * 78)
            for name, is_dir, size, mtime, etype, norm, _sha in children:
                shown = format_bytes(size) if size is not None else "-"
                print(f"{'dir' if is_dir else etype:<8} | {shown:>11} | "
                      f"{format_timestamp(mtime):<19} | {name}{'/' if is_dir else ''}")
        else:
            for name, is_dir, size, mtime, etype, norm, _sha in children:
                if is_dir:
                    print(f"{name}/")
                else:
                    print(f"{name:<55} {format_bytes(size or 0):>12}")
        parent = normalize_tar_path(args.path or "")
        where = f"/{parent}" if parent else "/"
        print(f"\n{len(children):,} item(s) in {where}")
    return 0


def cli_search(args: argparse.Namespace) -> int:
    db_path = resolve_db(args.archive, args.db)
    if args.limit < 0:
        raise UsageError("--limit must be 0 (unlimited) or positive")
    min_b = max_b = None
    if args.min_size:
        try:
            min_b = parse_size(args.min_size)
        except ValueError as exc:
            raise UsageError(str(exc))
    if args.max_size:
        try:
            max_b = parse_size(args.max_size)
        except ValueError as exc:
            raise UsageError(str(exc))

    with IndexDB.open(db_path) as db:
        rows = db.search(query=args.query, sha_prefix=args.hash, entry_type=args.type,
                         min_size=min_b, max_size=max_b, sort_by=args.sort,
                         limit=args.limit, within=args.within)
        if args.json:
            print(json.dumps([
                {"type": r[0], "size": r[1], "mtime": r[2], "offset": r[3],
                 "sha256": r[4], "path": r[5]} for r in rows], indent=2))
            return 0
        if args.csv:
            writer = csv.writer(sys.stdout)
            writer.writerow(["type", "size", "modified", "data_offset", "sha256", "path"])
            for r in rows:
                writer.writerow([r[0], r[1], format_timestamp(r[2]), r[3], r[4] or "", r[5]])
            return 0
        if not rows:
            print("No matching entries found in index.")
            return 0

        with_hash = any(r[4] for r in rows)
        if with_hash:
            print(f"{'TYPE':<7} | {'SIZE':>11} | {'MODIFIED':<19} | {'BYTE OFFSET':>15} | "
                  f"{'SHA-256 (PREFIX)':<16} | PATH")
            print("-" * 115)
            for r in rows:
                print(f"{r[0]:<7} | {format_bytes(r[1]):>11} | {format_timestamp(r[2]):<19} | "
                      f"{r[3]:>15,} | {(r[4][:16] if r[4] else '-'):<16} | {r[5]}")
        else:
            print(f"{'TYPE':<7} | {'SIZE':>11} | {'MODIFIED':<19} | {'BYTE OFFSET':>15} | PATH")
            print("-" * 96)
            for r in rows:
                print(f"{r[0]:<7} | {format_bytes(r[1]):>11} | {format_timestamp(r[2]):<19} | "
                      f"{r[3]:>15,} | {r[5]}")
        print("-" * 96)
        note = " (--limit 0 for all)" if args.limit and len(rows) == args.limit else ""
        print(f"Showing {len(rows):,} result(s).{note}")
        return 0


def cli_stats(args: argparse.Namespace) -> int:
    db_path = resolve_db(args.archive, args.db)
    with IndexDB.open(db_path) as db:
        meta = db.meta()
        print("=" * 78)
        print(f"Archive Name      : {meta.get('archive_name', 'Unknown')}")
        print(f"Archive Disk Size : {format_bytes(int(meta.get('archive_size', 0) or 0))}")
        print(f"Total Payload Size: {format_bytes(int(meta.get('total_payload_bytes', 0) or 0))}")
        print(f"Indexed Items     : {int(meta.get('total_items', 0) or 0):,} "
              f"({int(meta.get('total_files', 0) or 0):,} files, "
              f"{int(meta.get('total_dirs', 0) or 0):,} folders)")
        print(f"SHA-256 Recorded  : {'Yes' if meta.get('has_hashes') == '1' else 'No'}")
        print(f"Indexed At        : {meta.get('indexed_at', 'Unknown')}")
        print(f"Index Path        : {db_path}")
        print("=" * 78)
        print("Top 10 Largest Files in Archive:")
        for sz, off, p in db.conn.execute("""
                SELECT size, data_offset, norm_path FROM entries
                WHERE entry_type = 'file' ORDER BY size DESC LIMIT 10"""):
            print(f"  {format_bytes(sz):>11} | offset {off:>15,} | {human_path(Path(p))}")
        return 0


def cli_diff(args: argparse.Namespace) -> int:
    db_path = resolve_db(args.archive, args.db)
    if not Path(args.archive).is_file():
        raise ToolError(f"Archive not found: {args.archive}")
    min_b = max_b = None
    if args.min_size:
        try:
            min_b = parse_size(args.min_size)
        except ValueError as exc:
            raise ToolError(str(exc))
    if args.max_size:
        try:
            max_b = parse_size(args.max_size)
        except ValueError as exc:
            raise ToolError(str(exc))

    cancel = threading.Event()
    last = {"t": 0.0}

    def progress(frac: float, text: str) -> None:
        if not sys.stdout.isatty():
            return
        now = time.monotonic()
        if now - last["t"] < 0.1:
            return
        last["t"] = now
        sys.stdout.write(f"\r[{frac * 100:5.1f}%] {text:<70}")
        sys.stdout.flush()

    ignore_case = args.ignore_case if args.ignore_case is not None else (os.name == "nt")
    with IndexDB.open(db_path, readonly=not args.cache) as db:
        result = compare_archive_folder(
            Path(args.archive), db, Path(args.folder), mode=args.mode,
            ignore_case=ignore_case, workers=max(1, args.workers),
            progress=progress, cancel=cancel, cache_hashes=args.cache,
            min_size=min_b, max_size=max_b, rehash=args.rehash)

    if sys.stdout.isatty():
        sys.stdout.write("\r" + " " * 90 + "\r")

    if args.report:
        write_diff_report(result, Path(args.report))
        if not args.json:
            print(f"Report written to {args.report}")

    if args.json:
        # Machine-readable output only: never mix the human summary into stdout.
        print(json.dumps({
            "archive": result.archive,
            "folder": result.folder,
            "mode": result.mode,
            "counts": result.counts,
            "bytes": result.bytes,
            "rows": len(result.rows),
            "has_differences": result.has_differences,
            "warnings": result.warnings,
        }, indent=2))
        return 1 if result.has_differences else 0

    if not args.quiet:
        print_diff_table(result, only=args.only, limit=args.limit)
    print_diff_summary(result)
    for warning in result.warnings:
        eprint(f"[WARNING] {warning}")
    return 1 if result.has_differences else 0


def cli_verify(args: argparse.Namespace) -> int:
    db_path = resolve_db(args.archive, args.db)
    archive = Path(args.archive)
    if not archive.is_file():
        raise ToolError(f"Archive not found: {archive}")

    with IndexDB.open(db_path) as db:
        rows = db.conn.execute("""
            SELECT id, norm_path, size, data_offset, sha256 FROM entries
            WHERE entry_type = 'file' AND sha256 IS NOT NULL AND sha256 != ''
            ORDER BY data_offset ASC
        """).fetchall()
        if not rows:
            raise ToolError("This index has no stored hashes. Re-index with --hash first.")
        if args.limit:
            rows = rows[:args.limit]

        checked = mismatched = errors = 0
        last = 0.0
        with open(win_long_path(archive), "rb") as fp:
            for eid, norm, size, offset, expected in rows:
                try:
                    actual = hash_range(fp, offset, size)
                except ToolError as exc:
                    errors += 1
                    eprint(f"[ERROR] {norm}: {exc}")
                    continue
                checked += 1
                if actual != expected:
                    mismatched += 1
                    eprint(f"[MISMATCH] {norm} (expected {expected[:12]}, got {actual[:12]})")
                if sys.stdout.isatty():
                    now = time.monotonic()
                    if now - last > 0.1:
                        last = now
                        sys.stdout.write(f"\rVerified {checked:,}/{len(rows):,} files")
                        sys.stdout.flush()

    if sys.stdout.isatty():
        sys.stdout.write("\r" + " " * 60 + "\r")
    print(f"Verified {checked:,} file(s): {checked - mismatched - errors:,} OK, "
          f"{mismatched:,} mismatch(es), {errors:,} error(s).")
    return 1 if (mismatched or errors) else 0


def cli_extract(args: argparse.Namespace) -> int:
    archive = Path(args.archive)
    db_path = resolve_db(archive, args.db)
    if not archive.is_file():
        raise ToolError(f"Archive not found: {archive}")
    if not looks_like_tar(archive):
        raise ToolError(f"'{archive}' does not look like an uncompressed .tar archive.\n"
                        f"Pass the .tar file as the first argument; the index is read "
                        f"from the matching .index.db.")
    if not (args.path or args.pattern or args.hash):
        raise ToolError("Provide --path, --pattern, or --hash to specify what to extract.")

    with IndexDB.open(db_path) as db:
        meta = db.meta()
        if args.path:
            norm = normalize_tar_path(args.path)
            if norm in ("", "."):
                rows = db.conn.execute("""
                    SELECT entry_type, size, mtime, data_offset, linkname, sha256, norm_path
                    FROM entries ORDER BY data_offset ASC""").fetchall()
            else:
                escaped = norm.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                rows = db.conn.execute("""
                    SELECT entry_type, size, mtime, data_offset, linkname, sha256, norm_path
                    FROM entries WHERE norm_path = ? OR norm_path LIKE ? ESCAPE '\\'
                    ORDER BY data_offset ASC""", (norm, f"{escaped}/%")).fetchall()
        elif args.pattern:
            pat = normalize_tar_path(args.pattern)
            escaped = pat.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like = (escaped.replace("*", "%").replace("?", "_")
                    if ("*" in escaped or "?" in escaped) else f"%{escaped}%")
            rows = db.conn.execute("""
                SELECT entry_type, size, mtime, data_offset, linkname, sha256, norm_path
                FROM entries WHERE norm_path LIKE ? ESCAPE '\\'
                ORDER BY data_offset ASC""", (like,)).fetchall()
        else:
            rows = db.conn.execute("""
                SELECT entry_type, size, mtime, data_offset, linkname, sha256, norm_path
                FROM entries WHERE sha256 LIKE ? ORDER BY data_offset ASC""",
                (f"{(args.hash or '').strip().lower()}%",)).fetchall()

        if not rows:
            print("[NOT FOUND] No matching file or folder found in the index.")
            return 1

        archived_size = db.meta_int("archive_size")
        actual_size = archive.stat().st_size
        if archived_size and archived_size != actual_size:
            eprint(f"[WARNING] Archive size changed since indexing "
                   f"({format_bytes(archived_size)} -> {format_bytes(actual_size)}); "
                   f"offsets may be stale. Re-run 'index' if extraction looks wrong.")

        print(f"Found {len(rows):,} matching item(s). Seeking directly to byte offsets in {archive.name}...")
        started = time.monotonic()
        last = [0.0]

        def progress(frac: float, text: str) -> None:
            if not sys.stdout.isatty():
                return
            now = time.monotonic()
            if now - last[0] < 0.1:
                return
            last[0] = now
            sys.stdout.write(f"\r[{frac * 100:5.1f}%] {text:<70}")
            sys.stdout.flush()

        stats = extract_entries(archive, db, Path(args.out), rows,
                                strip_components=args.strip, progress=progress)

    if sys.stdout.isatty():
        sys.stdout.write("\r" + " " * 90 + "\r")
    print("-" * 78)
    print(f"DONE! Extracted {stats['files']:,} file(s), {stats['dirs']:,} folder(s) and "
          f"{stats['links']:,} link(s) ({format_bytes(stats['bytes'])}) in "
          f"{time.monotonic() - started:.3f} seconds.")
    print(f"Output Folder: {Path(args.out).resolve()}")
    if stats["verified"] or stats["mismatches"]:
        print(f"SHA-256 Check: {stats['verified']:,} verified OK, {stats['mismatches']:,} mismatches.")
    if stats["failures"] or stats["blocked"] or stats["mismatches"]:
        eprint(f"[WARNING] {stats['failures']:,} failed, {stats['blocked']:,} blocked, "
               f"{stats['mismatches']:,} SHA-256 mismatch(es).")
        return 1
    return 0


def cli_open(args: argparse.Namespace) -> int:
    archive = Path(args.archive)
    db_path = resolve_db(archive, args.db)
    if not archive.is_file():
        raise ToolError(f"Archive not found: {archive}")

    with IndexDB.open(db_path) as db:
        target = temp_extract(archive, db, args.path,
                              cache_dir=Path(args.cache_dir) if args.cache_dir else None)

    print(target)
    if not args.no_launch:
        open_with_default_app(target, reveal=args.reveal)
        print(f"Opened with the default application ({format_bytes(target.stat().st_size)}).")
    return 0


# ==============================================================================
# CLI PARSER
# ==============================================================================

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tar_turbo.py",
        description=f"{APP_NAME} {VERSION}: browse, verify and compare huge .tar archives.",
        epilog="Exit codes: 0 ok / identical, 1 differences or failure, 2 usage error.",
    )
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {VERSION}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("index", help="Scan a .tar once and build the byte-offset index.")
    p.add_argument("archive", type=Path)
    p.add_argument("--db", type=Path, default=None)
    p.add_argument("--hash", action="store_true", help="Also compute SHA-256 for every file.")
    p.add_argument("--csv", action="store_true", help="Also export a human-readable CSV.")
    p.add_argument("--ignore-zeros", action="store_true",
                   help="Keep scanning past zero blocks (concatenated tars).")
    p.set_defaults(func=cli_index)

    p = sub.add_parser("ls", help="Browse the archive like a folder tree.")
    p.add_argument("archive", type=Path)
    p.add_argument("path", nargs="?", default="", help="Folder inside the archive (default: root).")
    p.add_argument("--db", type=Path, default=None)
    p.add_argument("-l", "--long", action="store_true", help="Show sizes and timestamps.")
    p.set_defaults(func=cli_ls)

    p = sub.add_parser("search", help="Search the index in milliseconds.")
    p.add_argument("archive", type=Path)
    p.add_argument("-q", "--query", default=None, help="Substring or wildcard, e.g. '*.mp4'.")
    p.add_argument("--db", type=Path, default=None)
    p.add_argument("--hash", default=None, help="SHA-256 (or prefix).")
    p.add_argument("--type", choices=["all", "file", "dir", "symlink", "hardlink", "other"],
                   default="all")
    p.add_argument("--min-size", default=None)
    p.add_argument("--max-size", default=None)
    p.add_argument("--within", default=None, help="Restrict to a folder inside the archive.")
    p.add_argument("--sort", choices=["offset", "size", "date", "path"], default="offset")
    p.add_argument("--limit", type=int, default=50, help="0 = unlimited.")
    p.add_argument("--json", action="store_true")
    p.add_argument("--csv", action="store_true")
    p.set_defaults(func=cli_search)

    p = sub.add_parser("stats", help="Show archive summary and biggest files.")
    p.add_argument("archive", type=Path)
    p.add_argument("--db", type=Path, default=None)
    p.set_defaults(func=cli_stats)

    p = sub.add_parser("diff", help="Compare the archive with a real folder (hash-aware).")
    p.add_argument("archive", type=Path)
    p.add_argument("folder", type=Path)
    p.add_argument("--db", type=Path, default=None)
    p.add_argument("--mode", choices=["path", "content"], default="path",
                   help="path: pair by relative path; content: match by SHA-256 anywhere.")
    p.add_argument("--ignore-case", dest="ignore_case", action="store_true", default=None,
                   help="Case-insensitive path matching (default: on for Windows).")
    p.add_argument("--no-ignore-case", dest="ignore_case", action="store_false",
                   help="Force case-sensitive path matching.")
    p.add_argument("--workers", type=int, default=4, help="Hashing threads (1 for HDDs).")
    p.add_argument("--only", choices=["all", "same", "different", "only-in-tar",
                                      "only-in-folder", "error"], default="all")
    p.add_argument("--limit", type=int, default=0, help="Max table rows (0 = all).")
    p.add_argument("--min-size", default=None)
    p.add_argument("--max-size", default=None)
    p.add_argument("--report", default=None, help="Write a .csv or .json report.")
    p.add_argument("--no-cache", dest="cache", action="store_false",
                   help="Do not read/write hashes in the index.")
    p.add_argument("--rehash", action="store_true",
                   help="Ignore stored hashes and re-hash the archive (detects silent corruption).")
    p.add_argument("--json", action="store_true", help="Print machine-readable summary.")
    p.add_argument("--quiet", action="store_true", help="Summary only, no table.")
    p.set_defaults(func=cli_diff, cache=True)

    p = sub.add_parser("verify", help="Re-hash files and compare with the stored index.")
    p.add_argument("archive", type=Path)
    p.add_argument("--db", type=Path, default=None)
    p.add_argument("--limit", type=int, default=0)
    p.set_defaults(func=cli_verify)

    p = sub.add_parser("extract", help="Jump to byte offsets and extract instantly.")
    p.add_argument("archive", type=Path)
    p.add_argument("--db", type=Path, default=None)
    p.add_argument("--path", default=None)
    p.add_argument("--pattern", default=None)
    p.add_argument("--hash", default=None)
    p.add_argument("-o", "--out", type=Path, default=Path("./extracted"))
    p.add_argument("--strip", type=int, default=0)
    p.set_defaults(func=cli_extract)

    p = sub.add_parser("open", help="Temporarily extract one file and open it.")
    p.add_argument("archive", type=Path)
    p.add_argument("--path", required=True)
    p.add_argument("--db", type=Path, default=None)
    p.add_argument("--reveal", action="store_true", help="Open the containing folder instead.")
    p.add_argument("--no-launch", action="store_true", help="Only print the temp path.")
    p.add_argument("--cache-dir", type=Path, default=None)
    p.set_defaults(func=cli_open)

    p = sub.add_parser("gui", help="Launch the graphical browser.")
    p.add_argument("archive", nargs="?", type=Path, default=None)
    p.set_defaults(func=None)

    return parser


def run_gui(archive: Optional[Path] = None) -> None:
    raise ToolError("This build has no GUI section (gui.py was not appended).")


def main(argv: Optional[Sequence[str]] = None) -> int:
    ensure_console_safe()
    # Double-clicking the script (or running it bare) opens the GUI.
    if argv is None and len(sys.argv) == 1:
        run_gui(None)
        return 0
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "gui":
        try:
            run_gui(args.archive)
        except ToolError as exc:
            eprint(f"[ERROR] {exc}")
            return 1
        return 0

    for attr, value in (("strip", getattr(args, "strip", 0)),
                        ("limit", getattr(args, "limit", 0) or 0)):
        if attr == "strip" and value < 0:
            parser.error("--strip must be zero or positive.")
        if attr == "limit" and value < 0:
            parser.error("--limit must be zero or positive.")

    try:
        return args.func(args) or 0
    except UsageError as exc:
        parser.error(str(exc))
    except CancelledError:
        eprint("[ABORTED] Cancelled.")
        return 130
    except ToolError as exc:
        eprint(f"[ERROR] {exc}")
        return 1
    except KeyboardInterrupt:
        eprint("[ABORTED] Cancelled by user.")
        return 130
    except BrokenPipeError:
        raise



# ==============================================================================
# GUI (Tkinter — stdlib only, ships with CPython on Windows/macOS/Linux)
# ==============================================================================

# Tkinter ships with CPython on Windows/macOS but is an optional package on Linux.
# Import failure must not break the CLI, so fall back to inert placeholders and let
# run_gui() explain the problem only when the GUI is actually requested.
GUI_AVAILABLE = True
GUI_IMPORT_ERROR: Optional[BaseException] = None
try:
    import tkinter as tk
    import tkinter.font as tkfont
    from tkinter import filedialog, messagebox, ttk
except Exception as _gui_exc:  # pragma: no cover - depends on the host install
    GUI_AVAILABLE = False
    GUI_IMPORT_ERROR = _gui_exc

    class _Inert:
        """Absorbs any attribute access so class definitions still import."""

        def __init__(self, *args, **kwargs):
            pass

        def __getattr__(self, _name):
            return _Inert()

        def __call__(self, *args, **kwargs):
            return _Inert()

    tk = _Inert()            # type: ignore[assignment]
    ttk = _Inert()           # type: ignore[assignment]
    tkfont = _Inert()        # type: ignore[assignment]
    filedialog = _Inert()    # type: ignore[assignment]
    messagebox = _Inert()    # type: ignore[assignment]
    tk.Toplevel = object     # base classes must be real classes at import time
    tk.Tk = object
    tk.TclError = Exception

CONFIG_PATH = (
    Path(os.environ.get("APPDATA") or Path.home() / ".config") / "TarTurbo" / "config.json"
    if os.name == "nt"
    else Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "TarTurbo" / "config.json"
)

# 64x64 PNG app icon, embedded so the tool stays a single portable file.
APP_ICON_B64 = "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAYAAACqaXHeAAANi0lEQVR4nN2ba5Ac1XXHf+fe7p6Z3dmHHiDx0gOZh8TD2CKReVkyCHC5FGwewhFlA3EVSQrbqSJVpEiZoIhU8LMShypT5UpibGP7gzdYPG3CI0gYKLANwhJIBCSwQNJqAWu1j9mdme57Tz50z+5KaLWzu7OLwn/rlko9fW+f8+9zzzn33NvCYbHaQocHdOjS0qVh62DYQu/he047WuHoantp+/ZHKgf+sNpChxutm4x+fbWpdWxbdP5SUfkM6s5BWIRKe8bJaP2nG5qJ0ofIm4I+DzzS/cYzT6c/rzWwThn5IjMcSgGp3dj+kU8sR4NbBVZiAtDUGFTfN84RAREBBERAPar6HPiv79/x7APZLQbwB/Q5aIzshuVB+yL/LRG5CRHUJ4riELInHDFv/mCkb1lRBCvGCghe/T3GD3y1+40XejiIhJGKCMCcOWc2VYpt94sNLlIXe1AFsdOrR8PgQBEbWe+SzXFiLh3YuXEvI0ioEZDO+eXvSPtu999iwws1SWKE8AMTvZFQYrE2VO9e0dic37NzRW/NJ5j0jtThte/y3zI2d6EmSSwi4ZFq5+OBACISqnOxseFpErj/hHU+1Tl98xY63IxTLjhXNHhGfZIgYtFsxn8YoGSuXROxUaBJ/PnuHU/9HJYHBpakLt3LHYhkrlQEGenv/p+34ehgUK8Y/pklqyPY6ASg7aTlZxkxm1DvSR3EhxeqToLQ+iT5s/3bNz4UAIjIZWIDNIk98iEnAFHEKEavAFICUD03mydy5Ib4BkHUoCqCORsQYenScEZf6yti7EmqiQepywKMmHRqfQDwPs11JggFEVT3B0FhcdBSam8V0RmgCKYulYwxDJYrVOM4CxXTmxo3FQoEgcH7yTxXmpPK4KxAjFVcooypSPq7iKGvf4DFJy3Q+fOO9S5x02IJtRnqVXnx99tsb3+JQj6H937MvqNBRDT1AUPZ/eE1McbS1z/A5z97sbv73/6xYj4Yd6lbtu2wV3zp5tw773VLGAYTX5xFWvP4Y8dSQUgST3tbi377tr+pGgNxnOCcxzk3Tc1TqVbljMWL3E1/eU3cVxrEGluX/IduMMICxpgCIvjEUWxuIgzTbtYazDSbgWbZe3t7K8YYdJJr01STula5aUbl/JFRD3CuVuSZHANDBMgYA9UWBtaYrPDwwcJkcsiQ7OOHEnGQEzwMBKy1lKvVoXuTxGHMIStNUwQhSRxBEFCpVPGqw0uWCaLuKaAKYRDwx329csedPw6//Q9fqUTR9JcLgsDS9e4+870f3hs0FwpZLjDpKVDfGE49xeYC37v73mDLtu3mpBPneec81k59wUhV8d6jwIZnX7A7d+2VYlMBr35SFiCtSy6ZGSCvirFHofXRaUyaDCXO4b3Hl0pTPAsUgpCwuQnvPc1NBXJRONEkKNVRiRXOyizAMB5v6r3S2lIkcQmFfJ5Vn15DW2srzvuGZ4WqShgEvLztf3nq6ecoFPI47ydt+tno43CCIyAIzjuMGG6/9e+4+MJzKFc8ZgqiQ82wROCfvvFdOtY/SLG5CScNMDnNfIDUEQZHwhhDf6nEsrM/xgXnLaNzbzemvnXUhOC9p1hs5qrPreKBhx9FtTH1Oh22gBFlo3qQ3R+EAXEcY62dUgKMSStZXj1BYBu3J6WTLH95ZdqSotpzGu1rx5EKHyAOIBgRalnxVNMw7AuGnzlx1NY948kER3aX9O035Yyb3RLomyUNdAopUIUcMLc9isVI4J02xvAiCKANKDMRC0Dh6BZTDSg4P4UMeK/Mbs/5N6qhek84ee2H+wetQFlkeGe1nu61+zNBZrZEySQlquuxTtU05tWPIKABo5E4L8ZOXV3AO09gzZSY2AgCxjkFRliMMLW7KbWVvwfEZFlr5sdU/Yitr3pHrOk5mTyA4SlQLxLn3ldMsWb0qlLtbE6YVuq1WQRXrqLq0cRhwgCTz2fK6zgc+TBbDZkC9cB7T5CuGg9+T+K9fx8JDqitMbeXK+Z3pYrdVFZzytq/hWqV0h/epuf3W+nb+joYweZy2c7e+BDQClQmYAFG6r7deY81Rv/n6ReDZ373isnnIrz3iAhfvOri5JijZ+lIEjLldX+cmDt374ue6Rm0JecIrfUzP3aaV1WZce5SOe6qVfRs3srOu3/OwM5dBM1NdZJQ01Wn3gLSeoHRLdvesFfccFsuThwigjVCb/8ATz67yfzqJ98cOtlVU/7tctXevKMrt6uaSJs1vi0XGReEZiBxhNZgyhV8JaZ96ZkUTz6R175xF72bt2Kbm1Hv6nYJ6SGBLKyNq9Vbi8v8ZC4X0VJsQgBrJCPBMKOtCJmwPlWe/XFibt7RleuKncywRpMoZwrQt8T6569eOHd98+s73urftZewtahJXwmTizj5779M86IF+HIls6SxdYjITSIVrnPKWGNwznPyice7X93zzfILW14zURSiqhgRVq38hKtJkL0xvXP3vtyuaiIzrdFqGMqyQvDU2vlzH7K9vS0bn3o2/4M7f3Da63u7OeGylXrcms+Kr8QExSYW3LCGbbf9S5oqH9ZBH7wvMMWw1uC9l9NPXehPP3XhwYcWxXsPxmCBHQNV+3TPgG0zouUwkmV58+vb58/+L2DNtvd6ll5+y3cjaw1RLuCtn91nXDVmwQ1rSPr6aVlyMm0fP53u518iaC7U5Q9Sr1MLgxNpdcJklhAniSSJG2o155fJqs/3DdhBr6i1MgM3cOu8OY9459YA51gxLgrS/W0QcrNn0vXIBvq2bU/DIdD+8dPB+7HlzpbvZpgHmUAbH6w1hEFAENihVvP8tdFeG6iYQISBxPGnxXyYs9yYwEeBEpBu7SNSM3NfTdi/6WVMFOLjhKb5x2Py+RHlzcPLP6HV4CQ4GB0ZDyWnGIFYYW4UAMwmDQ6C6oF+V9PMsPped5oIqWKaCkgUUNeaORpREjMI9S7oxltCGw/yVoYy232xEyCG4U3ckQyIEQQlbG/NTBt8uQLOZynz6BrUZJ9ECt9Y5TXzAR8pRD5RyImwqb9sAGMP9axaFLKWtjMXo0mCCUPKuzrx5coYBAxj2pzgWMgO5sjZxYKPBHIGdpRj0/FOT2itUcjmgbVIYBFrqe7bz6wL/oTWM0/FDZZBoGfLq2BM3bLXfT6gUY5wNNhMwdOKebe0mHc9Tmmxwr93dofr3+kJAW0zokn/AHFvCVca5KiV57PghjVoNcbkcgy8uYvu517CFgrZomss2SdYEhsqCE3RbtBXj5sZb32905Q9khPhX3fvizb2V4L55aqfs/I8TEuRto8upvWMU/DVGHXpme7cUbM4+tJP0nn/Y4StxSwSHF7IwLtYkPRYef0spA4zyIogjTovYIHEw/H5yN2xcE7llje6cv3eS1tg2NxTMi+KmAVfvhZE0CTBDQxicrn0+apIYJj/pasRY9iz/tGMhEMlQwIqojgxTbPK/UalT8Sklxn7DyCylq53uwXSHdtGITDgQM4o5t1dJx9TObM57/ucYnMh7U05fLWKr1YRawmKzZR3702VtwZNPK40wLzrr+LYyy8h6e1PfYYcpEH6/4FAbI8AzF12zRPpEfnYIdSlTbo7NMiNX1yV3H7TtVUrw9cbgcR7gmys3/aV7c+2vhn8Zs97Nt9axJUrlHfvpWfzq3Q//xJHX/JJ5v3FVbjSwFB/29zEWz+8l8773mcJXkxgvEte7Zofn56dFOU3IvZT6YZpfdPAe6WpkOeuex4Ofvnkb21LsUnThzTOMXpUBLRoLXu6/ijv9JYIciE+cWm8F8EW8nQ+8DiIMO/6K4dISC3hSgA673tsmATFi7EiPtlER4cLAIw3D6q6W5Da8c9657RQLBbY3bVPXOd7jc+Ksod4VcIwJMqFqNfU/FuaAVCvhK1FOu9/DATmXXcIEqRGQgvqXJpKYx4ACFi71uxZx3Nzlm3fZILwLE0Sh9T/iYz3ShSFw7w1moZszNTP6VD81hGnRFMSWui873FAmHfdFQeScN2VgNC5/lEftrUa56qdDPIgIIatWwXWecF+TdJooOPNBVTTBZiv/dvIlo2pQzuio8mghG0tdN7/OG/96BfY5qYhglxpgHnXXs5xa1apOkSQ27s2/6TE8uWZ61q92tLR4eYs+8JPba5wjY8HYzDhdJ8BnjwEMULS288xn1vJCdcOW4KKuKitzbz5/Z9ufPnrX7lorSrrRLJThx0dnrVrjc9X/krj6hZr86GgcT0h8cj6A4amwxO8/eP12KYCCh71VTGBLPzrLzwC+A0bMAx/NIWyDt7d2NEfV5NLvSYvm7AQAgngJ7VW+ADa0HS47zG/u+OXLmpvN7mZRxXivp7e6lu7H0JVVmw48LO5DGsNrPPzzr9mRkzu+8aEq9U71CWOdB/myDgleXjUPpxEjLXqYPanzn5y/g1//kTvzt2/eGrFGdvSuoKMds4iJQHgmPOuvwbM14wNliCCepclFEeib8gO1BszFMTUJX/AmO/s+fV/3EVN6BHKw+hBS2CtwDrPktXRsbNbPo3nMoWzVf0JAi1TrM0EISXQPRjzoiAPxab34Xc3dvSrqqwAuwL8OpHDfjt8ILLoMPLSUctvnGvd4MxGiz55RAQRPbtmXbSXjquHZV6+PGDjxlG37/8Pw7lPzMyiC+8AAAAASUVORK5CYII="


STATUS_TITLES = {
    STATUS_SAME: "Identical",
    STATUS_DIFFERENT: "Different",
    STATUS_ONLY_TAR: "Only in archive",
    STATUS_ONLY_FOLDER: "Only in folder",
    STATUS_ERROR: "Error",
}

STATUS_COLORS = {
    STATUS_SAME: "#e6f4ea",
    STATUS_DIFFERENT: "#fdecea",
    STATUS_ONLY_TAR: "#e8f0fe",
    STATUS_ONLY_FOLDER: "#f1e4fb",
    STATUS_ERROR: "#fff4e5",
}


class AppConfig:
    """Tiny JSON config: last archive, last folder, window geometry."""

    def __init__(self) -> None:
        self.data: Dict[str, object] = {}
        try:
            if CONFIG_PATH.is_file():
                self.data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}

    def get(self, key: str, default=None):
        return self.data.get(key, default)

    def set(self, key: str, value) -> None:
        self.data[key] = value

    def save(self) -> None:
        try:
            CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
            CONFIG_PATH.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
        except OSError:
            pass


def apply_theme(root: tk.Misc) -> ttk.Style:
    """Native theme where available, a tidy fallback elsewhere, plus readable row heights."""
    style = ttk.Style(root)
    available = style.theme_names()
    for wanted in ("vista", "winnative", "aqua", "clam", "default"):
        if wanted in available:
            try:
                style.theme_use(wanted)
                break
            except tk.TclError:
                continue

    family = "Segoe UI" if os.name == "nt" else ("Helvetica" if sys.platform == "darwin" else "DejaVu Sans")
    for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
        try:
            font = tkfont.nametofont(name)
            if family in tkfont.families(root):
                font.configure(family=family)
            font.configure(size=10)
        except tk.TclError:
            pass

    try:
        base = tkfont.nametofont("TkDefaultFont")
        row_height = max(20, int(base.metrics("linespace") * 1.55))
    except tk.TclError:
        row_height = 24

    style.configure("Treeview", rowheight=row_height, borderwidth=0)
    style.configure("Treeview.Heading", padding=(6, 4))
    style.configure("Card.TFrame", relief="flat")
    style.configure("Title.TLabel", font=(family, 11, "bold"))
    style.configure("Muted.TLabel", foreground="#666666")
    style.configure("Count.TLabel", font=(family, 15, "bold"))
    style.configure("Toolbar.TButton", padding=(10, 4))
    return style


class DiffWindow(tk.Toplevel):
    """Comparison results: color-coded table, filters, export, extract, open."""

    MAX_ROWS = 5000

    def __init__(self, app: "TarTurboApp", result: DiffResult):
        super().__init__(app)
        self.app = app
        self.result = result
        self.rows: List[DiffRow] = []
        self.meta: Dict[str, DiffRow] = {}

        self.title(f"Compare — {Path(result.archive).name} vs {result.folder}")
        self.geometry("1180x680")
        self.minsize(860, 480)
        self.transient(app)

        self._build_summary()
        self._build_toolbar()
        self._build_table()
        self._apply_filter()

        self.bind("<Escape>", lambda e: self.destroy())
        self.bind("<Double-1>", self._on_double_click)
        self.after(50, self._refresh_status)

    # -- layout -------------------------------------------------------------
    def _build_summary(self) -> None:
        frame = ttk.Frame(self, padding=(12, 10, 12, 4))
        frame.pack(fill="x")

        cards = [
            ("Identical", self.result.counts[STATUS_SAME], "#137333"),
            ("Different", self.result.counts[STATUS_DIFFERENT], "#b3261e"),
            ("Only in archive", self.result.counts[STATUS_ONLY_TAR], "#1a4b8c"),
            ("Only in folder", self.result.counts[STATUS_ONLY_FOLDER], "#6a1b9a"),
            ("Errors", self.result.counts[STATUS_ERROR], "#a15c00"),
        ]
        for idx, (caption, count, colour) in enumerate(cards):
            if count == 0 and caption != "Identical":
                colour = "#8a8a8a"
            card = tk.Frame(frame, bg="#ffffff", highlightbackground="#d9d9d9",
                            highlightthickness=1, width=176, height=62)
            card.grid(row=0, column=idx, sticky="w", padx=(0, 10))
            card.grid_propagate(False)
            tk.Label(card, text=f"{count:,}", bg="#ffffff", fg=colour,
                     font=("Segoe UI" if os.name == "nt" else "DejaVu Sans", 16, "bold")
                     ).place(x=12, y=6)
            tk.Label(card, text=caption, bg="#ffffff", fg="#555555").place(x=13, y=36)

        detail = (f"{'Content' if self.result.mode == 'content' else 'Path'} mode · "
                  f"{self.result.seconds:.2f}s · {self.result.reused_hashes:,} hashes reused")
        ttk.Label(frame, text=detail, style="Muted.TLabel").grid(
            row=1, column=0, columnspan=5, sticky="w", pady=(8, 0))
        for warning in self.result.warnings:
            ttk.Label(frame, text=f"⚠ {warning}", foreground="#a15c00",
                      wraplength=1000, justify="left").grid(
                row=2, column=0, columnspan=5, sticky="w")

    def _build_toolbar(self) -> None:
        bar = ttk.Frame(self, padding=(12, 4))
        bar.pack(fill="x")

        ttk.Label(bar, text="Show:").pack(side="left")
        self.filter_var = tk.StringVar(value="All statuses")
        self.filter_box = ttk.Combobox(
            bar, textvariable=self.filter_var, state="readonly", width=18,
            values=["All statuses", "Different", "Only in archive", "Only in folder",
                    "Same hash", "Errors"])
        self.filter_box.pack(side="left", padx=(6, 16))
        self.filter_box.bind("<<ComboboxSelected>>", lambda e: self._apply_filter())

        ttk.Label(bar, text="Filter:").pack(side="left")
        self.search_var = tk.StringVar()
        entry = ttk.Entry(bar, textvariable=self.search_var, width=28)
        entry.pack(side="left", padx=(6, 16))
        self.search_var.trace_add("write", lambda *_: self._apply_filter())

        self.btn_export = ttk.Button(bar, text="Export report…", command=self._export)
        self.btn_export.pack(side="right", padx=(6, 0))
        self.btn_extract = ttk.Button(bar, text="Extract selected…", command=self._extract_selected)
        self.btn_extract.pack(side="right", padx=(6, 0))
        self.btn_open = ttk.Button(bar, text="Open selected", command=self._open_selected,
                                   state="disabled")
        self.btn_open.pack(side="right", padx=(6, 0))
        self.btn_extract.configure(state="disabled")

    def _build_table(self) -> None:
        frame = ttk.Frame(self, padding=(12, 4, 12, 8))
        frame.pack(fill="both", expand=True)

        columns = ("status", "path", "tar", "folder", "sha_tar", "sha_folder")
        self.tree = ttk.Treeview(frame, columns=columns, show="headings", selectmode="extended")
        headings = {
            "status": ("Status", 130, "w"),
            "path": ("Path", 430, "w"),
            "tar": ("Archive size", 100, "e"),
            "folder": ("Folder size", 100, "e"),
            "sha_tar": ("SHA-256 (archive)", 160, "w"),
            "sha_folder": ("SHA-256 (folder)", 160, "w"),
        }
        for key, (text, width, anchor) in headings.items():
            self.tree.heading(key, text=text, command=lambda k=key: self._sort_by(k))
            self.tree.column(key, width=width, anchor=anchor, stretch=(key == "path"))

        for status, colour in STATUS_COLORS.items():
            self.tree.tag_configure(status, background=colour)

        vsb = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)

        self.status = ttk.Label(self, text="", padding=(12, 2, 12, 8), style="Muted.TLabel")
        self.status.pack(fill="x")
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._refresh_status())
        self.tree.bind("<<TreeviewSelect>>", self._sync_buttons, add="+")

    # -- data ---------------------------------------------------------------
    def _apply_filter(self) -> None:
        label = self.filter_var.get()
        status = {
            "All statuses": None,
            "Different": STATUS_DIFFERENT,
            "Only in archive": STATUS_ONLY_TAR,
            "Only in folder": STATUS_ONLY_FOLDER,
            "Same hash": STATUS_SAME,
            "Errors": STATUS_ERROR,
        }.get(label)
        needle = self.search_var.get().strip().lower()

        rows = self.result.rows if status is None else [r for r in self.result.rows if r.status == status]
        if needle:
            rows = [r for r in rows if needle in r.path.lower()]

        self.tree.delete(*self.tree.get_children())
        self.meta.clear()
        self.rows = rows[:self.MAX_ROWS]
        for idx, row in enumerate(self.rows):
            iid = f"r{idx}"
            values = (
                STATUS_TITLES.get(row.status, row.status),
                row.path,
                format_bytes(row.tar_size) if row.tar_size is not None else "—",
                format_bytes(row.folder_size) if row.folder_size is not None else "—",
                (row.tar_sha[:16] if row.tar_sha else "—"),
                (row.folder_sha[:16] if row.folder_sha else "—"),
            )
            self.tree.insert("", "end", iid=iid, values=values, tags=(row.status,))
            self.meta[iid] = row
        self._refresh_status()

    def _sort_by(self, column: str) -> None:
        index = {"status": 0, "path": 1, "tar": 2, "folder": 3,
                 "sha_tar": 4, "sha_folder": 5}[column]
        reverse = getattr(self, "_sort_reverse", {}).get(column, False)
        if column in ("tar", "folder"):
            key = lambda r: (r.tar_size if column == "tar" else r.folder_size) or -1
        elif column == "status":
            key = lambda r: STATUS_ORDER.get(r.status, 9)
        else:
            key = lambda r: str(r[index]).lower()
        self.result.rows.sort(key=key, reverse=reverse)
        self._sort_reverse = getattr(self, "_sort_reverse", {})
        self._sort_reverse[column] = not reverse
        self._apply_filter()

    def _sync_buttons(self, _event=None) -> None:
        state = "normal" if self.tree.selection() else "disabled"
        self.btn_open.configure(state=state)
        self.btn_extract.configure(state=state)
        self._refresh_status()

    def _refresh_status(self) -> None:
        shown, total = len(self.rows), len(self.result.rows)
        selected = len(self.tree.selection())
        bits = [f"{shown:,} of {total:,} rows shown"]
        if shown < total:
            bits.append(f"table capped at {self.MAX_ROWS:,}; export for the full list")
        if selected:
            bits.append(f"{selected:,} selected")
        self.status.configure(text=" · ".join(bits))

    # -- actions ------------------------------------------------------------
    def _selected_rows(self) -> List[DiffRow]:
        return [self.meta[iid] for iid in self.tree.selection() if iid in self.meta]

    def _on_double_click(self, event) -> None:
        iid = self.tree.identify_row(event.y)
        if iid:
            self.tree.selection_set(iid)
            self._open_selected()

    def _open_selected(self) -> None:
        rows = self._selected_rows()
        if not rows:
            return
        self.app.open_diff_rows(self, rows)

    def _extract_selected(self) -> None:
        rows = self._selected_rows()
        if not rows:
            messagebox.showinfo("Extract", "Select one or more rows first.", parent=self)
            return
        target = filedialog.askdirectory(parent=self, title="Extract selected files to…")
        if not target:
            return
        self.app.extract_diff_rows(self, rows, Path(target))

    def _export(self) -> None:
        path = filedialog.asksaveasfilename(
            parent=self, title="Save comparison report",
            defaultextension=".csv",
            filetypes=[("CSV report", "*.csv"), ("JSON report", "*.json"), ("All files", "*.*")])
        if not path:
            return
        try:
            write_diff_report(self.result, Path(path))
        except OSError as exc:
            messagebox.showerror("Export failed", str(exc), parent=self)
            return
        messagebox.showinfo("Export", f"Report written to:\n{path}", parent=self)


class CompareDialog(tk.Toplevel):
    """Options dialog shown before comparing the archive with a folder."""

    def __init__(self, app: "TarTurboApp"):
        super().__init__(app)
        self.app = app
        self.result: Optional[dict] = None

        self.title("Compare archive with folder")
        self.resizable(False, False)
        self.transient(app)
        self.grab_set()

        body = ttk.Frame(self, padding=16)
        body.pack(fill="both", expand=True)

        ttk.Label(body, text="Folder to compare against:").grid(row=0, column=0, sticky="w")
        self.folder_var = tk.StringVar(value=str(app.config_data.get("last_folder", "") or ""))
        ttk.Entry(body, textvariable=self.folder_var, width=54).grid(
            row=1, column=0, sticky="we", pady=(4, 0))
        ttk.Button(body, text="Browse…", command=self._browse).grid(
            row=1, column=1, padx=(8, 0), pady=(4, 0))

        mode_box = ttk.LabelFrame(body, text="Matching", padding=10)
        mode_box.grid(row=2, column=0, columnspan=2, sticky="we", pady=(14, 0))
        self.mode_var = tk.StringVar(value=str(app.config_data.get("diff_mode", "path")))
        ttk.Radiobutton(mode_box, text="By relative path (same layout)", value="path",
                        variable=self.mode_var).pack(anchor="w")
        ttk.Radiobutton(mode_box, text="By content hash (files may have moved/renamed)",
                        value="content", variable=self.mode_var).pack(anchor="w")

        opts = ttk.Frame(body)
        opts.grid(row=3, column=0, columnspan=2, sticky="we", pady=(12, 0))
        self.ignore_case = tk.BooleanVar(
            value=bool(app.config_data.get("ignore_case", os.name == "nt")))
        self.rehash = tk.BooleanVar(value=False)
        ttk.Checkbutton(opts, text="Ignore path case", variable=self.ignore_case).pack(side="left")
        ttk.Checkbutton(opts, text="Re-hash archive (slow, detects silent corruption)",
                        variable=self.rehash).pack(side="left", padx=(16, 0))

        threads = ttk.Frame(body)
        threads.grid(row=4, column=0, columnspan=2, sticky="we", pady=(12, 0))
        ttk.Label(threads, text="Hashing threads:").pack(side="left")
        self.workers = tk.IntVar(value=int(app.config_data.get("workers", 4) or 4))
        ttk.Spinbox(threads, from_=1, to=32, width=5, textvariable=self.workers).pack(
            side="left", padx=(8, 0))
        ttk.Label(threads, text="(1 is best for spinning disks)",
                  style="Muted.TLabel").pack(side="left", padx=(8, 0))

        buttons = ttk.Frame(body)
        buttons.grid(row=5, column=0, columnspan=2, sticky="e", pady=(18, 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(buttons, text="Compare", command=self._accept).pack(side="right", padx=(0, 8))

        self.bind("<Return>", lambda e: self._accept())
        self.bind("<Escape>", lambda e: self.destroy())
        self.after(50, lambda: self.focus_force())

    def _browse(self) -> None:
        folder = filedialog.askdirectory(parent=self, title="Folder to compare against")
        if folder:
            self.folder_var.set(folder)

    def _accept(self) -> None:
        folder = self.folder_var.get().strip()
        if not folder or not Path(folder).is_dir():
            messagebox.showerror("Compare", "Choose an existing folder first.", parent=self)
            return
        try:
            workers = max(1, int(self.workers.get()))
        except (tk.TclError, ValueError):
            workers = 4
        self.result = {
            "folder": Path(folder),
            "mode": self.mode_var.get(),
            "ignore_case": bool(self.ignore_case.get()),
            "rehash": bool(self.rehash.get()),
            "workers": workers,
        }
        self.destroy()


class TarTurboApp(tk.Tk):
    """Main window: archive tree on the left, file list on the right."""

    MAX_FILES_SHOWN = 5000

    def __init__(self, archive: Optional[Path] = None):
        super().__init__()
        self.config_data = AppConfig()
        self.db: Optional[IndexDB] = None
        self.archive: Optional[Path] = None
        self.cancel_event = threading.Event()
        self.queue: "queue.Queue[tuple]" = queue.Queue()
        self.busy = False
        self._closing = False
        self._search_after_id: Optional[str] = None
        self._progress_visible = False
        self.current_prefix = ""
        self._last_progress_push = 0.0
        self._progress_lock = threading.Lock()
        self._rows_meta: Dict[str, Tuple[str, str]] = {}
        self._sort_state: Dict[str, bool] = {}

        apply_theme(self)
        try:
            self._icon_image = tk.PhotoImage(data=APP_ICON_B64)
            self.iconphoto(True, self._icon_image)
        except tk.TclError:
            self._icon_image = None
        self.title(f"{APP_NAME} {VERSION}")
        self.geometry(self._restore_geometry(self.config_data.get("geometry")))
        self.minsize(900, 560)

        self._build_menu()
        self._build_toolbar()
        self._build_body()
        self._build_status()
        self._bind_keys()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(80, self._poll_queue)

        if archive:
            self.after(120, lambda: self.open_archive(Path(archive)))
        else:
            last = self.config_data.get("last_archive")
            if isinstance(last, str) and Path(last).is_file():
                self.after(150, self._open_last_archive)
            else:
                self._set_status("Open a .tar archive to begin — Ctrl+O")

    def _open_last_archive(self) -> None:
        """Reopen the previous archive, unless something was opened meanwhile."""
        if self.archive is not None:
            return
        last = self.config_data.get("last_archive")
        if isinstance(last, str) and Path(last).is_file():
            self.open_archive(Path(last))

    @staticmethod
    def _restore_geometry(saved) -> str:
        """Restore the last window size, but never a postage stamp."""
        if isinstance(saved, str):
            match = re.match(r"(\d+)x(\d+)([+-]\d+[+-]\d+)?$", saved)
            if match and int(match.group(1)) >= 1000 and int(match.group(2)) >= 640:
                return saved
        return "1280x800"

    # -- layout -------------------------------------------------------------
    def _build_menu(self) -> None:
        menubar = tk.Menu(self)

        file_menu = tk.Menu(menubar, tearoff=0)
        file_menu.add_command(label="Open archive…", accelerator="Ctrl+O", command=self.choose_archive)
        file_menu.add_command(label="Close archive", command=self.close_archive)
        file_menu.add_separator()
        file_menu.add_command(label="Exit", command=self._on_close)
        menubar.add_cascade(label="File", menu=file_menu)

        tools = tk.Menu(menubar, tearoff=0)
        tools.add_command(label="Build / rebuild index…", command=self.rebuild_index)
        tools.add_command(label="Compare with folder…", accelerator="Ctrl+D", command=self.compare)
        tools.add_command(label="Verify archive (re-hash)…", command=self.verify_archive)
        tools.add_separator()
        tools.add_command(label="Extract selected…", command=self.extract_selected)
        tools.add_command(label="Clear open-cache", command=self.clear_cache)
        menubar.add_cascade(label="Tools", menu=tools)

        help_menu = tk.Menu(menubar, tearoff=0)
        help_menu.add_command(label="Keyboard shortcuts", command=self.show_shortcuts)
        help_menu.add_command(label="About", command=self.show_about)
        menubar.add_cascade(label="Help", menu=help_menu)

        self.configure(menu=menubar)

    def _build_toolbar(self) -> None:
        bar = ttk.Frame(self, padding=(12, 8, 12, 6))
        bar.pack(fill="x")

        ttk.Button(bar, text="Open archive…", style="Toolbar.TButton",
                   command=self.choose_archive).pack(side="left")

        self.archive_label = ttk.Label(bar, text="No archive open", style="Title.TLabel")
        self.archive_label.pack(side="left", padx=(12, 0))

        ttk.Button(bar, text="Compare with folder…", style="Toolbar.TButton",
                   command=self.compare).pack(side="right")
        self.btn_extract_main = ttk.Button(bar, text="Extract selected…", style="Toolbar.TButton",
                                          command=self.extract_selected, state="disabled")
        self.btn_extract_main.pack(side="right", padx=(0, 8))

        search_bar = ttk.Frame(self, padding=(12, 0, 12, 8))
        search_bar.pack(fill="x")
        ttk.Label(search_bar, text="Search:").pack(side="left")
        self.search_var = tk.StringVar()
        self.search_entry = ttk.Entry(search_bar, textvariable=self.search_var)
        self.search_entry.pack(side="left", fill="x", expand=True, padx=(8, 8))
        self.search_var.trace_add("write", lambda *_: self._schedule_search())
        self.search_count = ttk.Label(search_bar, text="", style="Muted.TLabel")
        self.search_count.pack(side="left")
        self.btn_clear = ttk.Button(search_bar, text="Clear", command=self._clear_search,
                                    state="disabled")
        self.btn_clear.pack(side="left", padx=(8, 0))
        self.search_var.trace_add("write", lambda *_: self.btn_clear.configure(
            state="normal" if self.search_var.get() else "disabled"))

    def _build_body(self) -> None:
        paned = ttk.Panedwindow(self, orient="horizontal")
        paned.pack(fill="both", expand=True, padx=12, pady=(0, 6))

        left = ttk.LabelFrame(paned, text="Folders", padding=4)
        self.tree_folders = ttk.Treeview(left, show="tree", selectmode="browse")
        vsb = ttk.Scrollbar(left, orient="vertical", command=self.tree_folders.yview)
        self.tree_folders.configure(yscrollcommand=vsb.set)
        self.tree_folders.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        left.rowconfigure(0, weight=1)
        left.columnconfigure(0, weight=1)
        self.tree_folders.tag_configure("dir", foreground="#1a4b8c")
        self.tree_folders.bind("<<TreeviewOpen>>", self._on_folder_open)
        self.tree_folders.bind("<<TreeviewSelect>>", self._on_folder_select)
        self.tree_folders.bind("<Button-3>", self._show_folder_menu)
        self._folder_menu = tk.Menu(self, tearoff=0)
        self._folder_menu.add_command(label="Open in list", command=self._open_folder_from_menu)
        self._folder_menu.add_command(label="Copy path", command=self._copy_folder_path)
        paned.add(left, weight=1)

        right = ttk.LabelFrame(paned, text="Contents", padding=4)
        self.panel_right = right
        columns = ("name", "size", "modified", "type", "sha")
        self.tree_files = ttk.Treeview(right, columns=columns, show="headings", selectmode="extended")
        headings = {"name": ("Name", 380, "w"), "size": ("Size", 100, "e"),
                    "modified": ("Modified", 150, "w"), "type": ("Type", 90, "w"),
                    "sha": ("SHA-256 (first 16)", 180, "w")}
        for key, (text, width, anchor) in headings.items():
            self.tree_files.heading(key, text=text, command=lambda k=key: self._sort_files(k))
            self.tree_files.column(key, width=width, anchor=anchor, stretch=(key == "name"))
        self.tree_files.tag_configure("dir", foreground="#1a4b8c")
        vsb2 = ttk.Scrollbar(right, orient="vertical", command=self.tree_files.yview)
        self.tree_files.configure(yscrollcommand=vsb2.set)
        self.tree_files.grid(row=0, column=0, sticky="nsew")
        vsb2.grid(row=0, column=1, sticky="ns")
        right.rowconfigure(0, weight=1)
        right.columnconfigure(0, weight=1)
        self.tree_files.bind("<Double-1>", self._on_file_double_click)
        self.tree_files.bind("<<TreeviewSelect>>", self._sync_extract_button)
        self.tree_files.bind("<Button-3>", self._show_file_menu)
        self.tree_files.bind("<Button-2>", self._show_file_menu)  # macOS secondary click
        self._file_menu = tk.Menu(self, tearoff=0)
        self._file_menu.add_command(label="Open", command=self._open_selected_rows)
        self._file_menu.add_command(label="Extract…", command=self.extract_selected)
        self._file_menu.add_separator()
        self._file_menu.add_command(label="Copy path", command=self._copy_path)
        paned.add(right, weight=3)

        paned.sashpos(0, 280)

    def _build_status(self) -> None:
        bar = ttk.Frame(self, padding=(12, 0, 12, 8))
        bar.pack(fill="x")
        self.status_label = ttk.Label(bar, text="", style="Muted.TLabel")
        self.status_label.pack(side="left")
        self.cancel_button = ttk.Button(bar, text="Cancel", command=self._cancel_work)
        self.progress = ttk.Progressbar(bar, mode="determinate", maximum=100, length=240)
        self.progress_label = ttk.Label(bar, text="", style="Muted.TLabel")
        self.progress_label.pack(side="right", padx=(0, 8))

    def _bind_keys(self) -> None:
        self.bind("<Control-o>", lambda e: self.choose_archive())
        self.bind("<Control-f>", lambda e: self.search_entry.focus_set())
        self.bind("<Control-d>", lambda e: self.compare())
        self.bind("<F5>", lambda e: self.refresh_view())
        self.bind("<Control-e>", lambda e: self.extract_selected())

    # -- status / progress --------------------------------------------------
    def _set_status(self, text: str) -> None:
        self.status_label.configure(text=text)

    def _show_progress(self, frac: float, text: str = "") -> None:
        self.progress.configure(value=max(0.0, min(100.0, frac * 100.0)))
        self.progress_label.configure(text=text)
        if not self._progress_visible:
            self.cancel_button.pack(side="right", padx=(8, 0))
            self.progress.pack(side="right", padx=(8, 0), pady=3)
            self.progress_label.pack(side="right")
            self._progress_visible = True

    def _hide_progress(self) -> None:
        self.progress.configure(value=0)
        self.progress_label.configure(text="")
        if self._progress_visible:
            self.cancel_button.pack_forget()
            self.progress.pack_forget()
            self.progress_label.pack_forget()
            self._progress_visible = False

    def _cancel_work(self) -> None:
        self.cancel_event.set()
        self._set_status("Cancelling…")

    # -- background work ----------------------------------------------------
    def _start_work(self, fn, on_done, description: str) -> None:
        """Runs fn(progress_cb) in a thread; results are delivered on the UI thread."""
        if self.busy:
            messagebox.showinfo(APP_NAME, "Another operation is still running.", parent=self)
            return
        self.busy = True
        self.cancel_event = threading.Event()
        cancel = self.cancel_event
        self._set_status(description)
        self._show_progress(0.0, "")

        def progress(frac: float, text: str = "") -> None:
            # Throttle: a 1 GB extraction would otherwise flood the queue.
            now = time.monotonic()
            with self._progress_lock:
                if now - self._last_progress_push < 0.08 and frac < 1.0:
                    return
                self._last_progress_push = now
            self.queue.put(("progress", frac, text))

        def work() -> None:
            try:
                result = fn(progress, cancel)
                self.queue.put(("done", on_done, result, None))
            except CancelledError:
                self.queue.put(("cancelled", None, None, None))
            except ToolError as exc:
                self.queue.put(("error", None, None, exc))
            except Exception as exc:  # noqa: BLE001 - surfaced to the user, never swallowed
                self.queue.put(("error", None, None, exc))

        threading.Thread(target=work, daemon=True).start()

    def _poll_queue(self) -> None:
        if self._closing:
            return
        try:
            while True:
                item = self.queue.get_nowait()
                kind = item[0]
                if kind == "progress":
                    self._show_progress(item[1], item[2])
                elif kind == "done":
                    self.busy = False
                    self._hide_progress()
                    _, callback, result, _ = item
                    if callback:
                        callback(result)
                elif kind == "cancelled":
                    self.busy = False
                    self._hide_progress()
                    self._set_status("Cancelled.")
                elif kind == "error":
                    self.busy = False
                    self._hide_progress()
                    exc = item[3]
                    if isinstance(exc, ToolError):
                        messagebox.showerror(APP_NAME, str(exc), parent=self)
                    else:
                        messagebox.showerror(APP_NAME, f"{type(exc).__name__}: {exc}", parent=self)
                    self._set_status("Failed.")
        except queue.Empty:
            pass
        self.after(80, self._poll_queue)

    # -- archive lifecycle --------------------------------------------------
    def choose_archive(self) -> None:
        path = filedialog.askopenfilename(
            parent=self, title="Open a .tar archive",
            filetypes=[("Tar archives", "*.tar"), ("Index files", "*.index.db"),
                       ("All files", "*.*")])
        if path:
            self.open_archive(Path(path))

    def open_archive(self, archive: Path) -> None:
        archive = Path(archive)
        if archive.name.endswith(".index.db"):
            # Dropping the index file itself is a natural mistake; resolve the archive.
            archive = Path(str(archive)[:-len(".index.db")])
        if not archive.is_file():
            messagebox.showerror(APP_NAME, f"Archive not found:\n{archive}", parent=self)
            return
        self.close_archive()
        # find_db_path resolves indexes that were redirected into the local cache
        # because the archive lives on a cloud/virtual mount (rclone, NAS, ...).
        db_path = find_db_path(archive)
        if not db_path.is_file():
            build = messagebox.askyesno(
                APP_NAME,
                f"No index found for:\n{archive.name}\n\n"
                f"Build it now? This scans the archive once (headers only, fast).\n"
                f"Index file: {db_path.name}", parent=self)
            if not build:
                return
            self._build_index(archive, db_path, with_hash=False, then_open=True)
            return
        self._load_archive(archive, db_path)

    def _load_archive(self, archive: Path, db_path: Path) -> None:
        try:
            self.db = IndexDB.open(db_path)
        except ToolError as exc:
            messagebox.showerror(APP_NAME, str(exc), parent=self)
            return
        self.archive = archive
        self.config_data.set("last_archive", str(archive))
        self.title(f"{APP_NAME} — {archive.name}")
        self.archive_label.configure(text=archive.name)
        meta = self.db.meta()
        self._set_status(
            f"{int(meta.get('total_items', 0) or 0):,} entries · "
            f"{format_bytes(int(meta.get('total_payload_bytes', 0) or 0))} payload · "
            f"{format_bytes(archive.stat().st_size)} archive")
        self._populate_folders()
        self._clear_search()

    def close_archive(self) -> None:
        if self.db is not None:
            self.db.close()
            self.db = None
        self.archive = None
        self.tree_folders.delete(*self.tree_folders.get_children())
        self.tree_files.delete(*self.tree_files.get_children())
        self._rows_meta.clear()
        self.archive_label.configure(text="No archive open")
        self.search_count.configure(text="")
        self.title(f"{APP_NAME} {VERSION}")

    def _build_index(self, archive: Path, db_path: Path, with_hash: bool, then_open: bool) -> None:
        def work(progress, cancel):
            return build_index(archive, db_path, compute_hash=with_hash,
                               progress=progress, cancel=cancel)

        def done(stats):
            # build_index may have redirected the index into the local cache
            # (cloud/virtual mounts cannot host SQLite); open the real location.
            actual_db = Path(str(stats.get("db_path") or db_path))
            suffix = "" if actual_db == Path(db_path) else " (index kept locally)"
            self._set_status(
                f"Indexed {stats['items']:,} entries in {stats['seconds']:.1f}s{suffix}")
            if then_open:
                self._load_archive(archive, actual_db)

        self._start_work(work, done, f"Indexing {archive.name}…")

    def rebuild_index(self) -> None:
        if not self.archive:
            messagebox.showinfo(APP_NAME, "Open an archive first.", parent=self)
            return
        with_hash = messagebox.askyesno(
            APP_NAME,
            "Compute SHA-256 for every archived file?\n\n"
            "Yes — slower, required for 'verify' and for hash comparisons.\n"
            "No  — header scan only, much faster.", parent=self)
        db_path = find_db_path(self.archive)
        if self.db is not None:
            self.db.close()
            self.db = None
        self.tree_folders.delete(*self.tree_folders.get_children())
        self.tree_files.delete(*self.tree_files.get_children())
        self._build_index(self.archive, db_path, with_hash=with_hash, then_open=True)

    # -- folder tree --------------------------------------------------------
    def _populate_folders(self) -> None:
        if self.db is None or self.archive is None:
            return
        self.tree_folders.delete(*self.tree_folders.get_children())
        root_id = "d:"
        self.tree_folders.insert("", "end", iid=root_id, text=f"{self.archive.name}/",
                                 open=True, tags=("dir",))
        self._load_folder_children(root_id, "")
        self.tree_folders.selection_set(root_id)
        self._populate_files("")

    def _load_folder_children(self, parent_iid: str, prefix: str) -> None:
        if self.db is None:
            return
        for child in self.tree_folders.get_children(parent_iid):
            self.tree_folders.delete(child)
        try:
            children = self.db.list_children(prefix)
        except sqlite3.Error as exc:
            messagebox.showerror(APP_NAME, f"Index query failed: {exc}", parent=self)
            return
        for name, is_dir, size, mtime, etype, norm, _sha in children:
            if not is_dir:
                continue
            iid = f"d:{norm}"
            self.tree_folders.insert(parent_iid, "end", iid=iid, text=f"{name}/", tags=("dir",))
            # Lazy loading: a placeholder arrow is cheap, a probe query per folder is not.
            self.tree_folders.insert(iid, "end", iid=f"{iid}::stub", text="…")

    def _on_folder_open(self, _event=None) -> None:
        iid = self.tree_folders.focus()
        if not iid or not iid.startswith("d:") or self.db is None:
            return
        stub = f"{iid}::stub"
        if stub in self.tree_folders.get_children(iid):
            prefix = iid[2:]
            self._load_folder_children(iid, prefix)

    def _on_folder_select(self, _event=None) -> None:
        selection = self.tree_folders.selection()
        if not selection or self.search_var.get().strip():
            return
        iid = selection[0]
        if iid.startswith("d:"):
            self._populate_files(iid[2:])

    # -- file list ----------------------------------------------------------
    def _populate_files(self, prefix: str) -> None:
        if self.db is None:
            return
        try:
            children = self.db.list_children(prefix)
        except sqlite3.Error as exc:
            messagebox.showerror(APP_NAME, f"Index query failed: {exc}", parent=self)
            return
        self.tree_files.delete(*self.tree_files.get_children())
        self._rows_meta.clear()
        self.tree_files.heading("name", text="Name")
        self.current_prefix = prefix
        parts = [self.archive.name if self.archive else "archive"]
        parts += [p for p in prefix.split("/") if p]
        self.panel_right.configure(text="  /  ".join(parts))
        shown = children[:self.MAX_FILES_SHOWN]
        for idx, (name, is_dir, size, mtime, etype, norm, sha) in enumerate(shown):
            iid = f"f{idx}"
            values = (
                f"{name}/" if is_dir else name,
                "" if is_dir else format_bytes(size or 0),
                format_timestamp(mtime),
                "Folder" if is_dir else etype.capitalize(),
                "" if is_dir else (sha[:16] if sha else "—"),
            )
            self.tree_files.insert("", "end", iid=iid, values=values,
                                   tags=("dir",) if is_dir else ())
            self._rows_meta[iid] = ("dir" if is_dir else "file", norm, size or 0, mtime)
        count = len(children)
        label = f"{count:,} item" + ("" if count == 1 else "s")
        if count > len(shown):
            label += f" (showing first {len(shown):,})"
        self.search_count.configure(text=label)

    def _sort_files(self, column: str) -> None:
        items = [(self.tree_files.set(iid, column), iid) for iid in self.tree_files.get_children()]
        reverse = self._sort_state.get(column, False)

        def key(pair):
            iid = pair[1]
            meta = self._rows_meta.get(iid)
            if column == "size":
                return meta[2] if meta else -1
            if column == "modified":
                return meta[3] if meta else 0
            return pair[0].lower()

        items.sort(key=key, reverse=reverse)
        for index, (_, iid) in enumerate(items):
            self.tree_files.move(iid, "", index)
        self._sort_state[column] = not reverse

    # -- search -------------------------------------------------------------
    def _schedule_search(self) -> None:
        if self._search_after_id:
            try:
                self.after_cancel(self._search_after_id)
            except tk.TclError:
                pass
        self._search_after_id = self.after(250, self._run_search)

    def _clear_search(self) -> None:
        self.search_var.set("")
        self.search_count.configure(text="")
        selection = self.tree_folders.selection()
        prefix = selection[0][2:] if selection and selection[0].startswith("d:") else ""
        if self.db is not None:
            self._populate_files(prefix)

    def _run_search(self) -> None:
        self._search_after_id = None
        if self.db is None:
            return
        needle = self.search_var.get().strip()
        if not needle:
            self.search_count.configure(text="")
            return
        try:
            rows = self.db.search(query=needle, limit=1000)
        except sqlite3.Error as exc:
            messagebox.showerror(APP_NAME, f"Search failed: {exc}", parent=self)
            return
        self.tree_files.delete(*self.tree_files.get_children())
        self._rows_meta.clear()
        for idx, (etype, size, mtime, offset, sha, norm) in enumerate(rows):
            iid = f"s{idx}"
            self.tree_files.insert("", "end", iid=iid, values=(
                norm, format_bytes(size) if etype == "file" else "",
                format_timestamp(mtime), etype.capitalize(), (sha or "")[:16]),
                tags=("dir",) if etype == "dir" else ())
            self._rows_meta[iid] = ("file" if etype == "file" else "other", norm, size or 0, mtime)
        shown = f"{len(rows):,} match(es)"
        if len(rows) >= 1000:
            shown += " (first 1,000 — refine the search)"
        self.search_count.configure(text=shown)
        self.tree_files.heading("name", text="Path (search results)")
        self.panel_right.configure(text=f"Search results — “{needle}”")

    # -- file actions -------------------------------------------------------
    def _sync_extract_button(self, _event=None) -> None:
        state = "normal" if self.tree_files.selection() else "disabled"
        if hasattr(self, "btn_extract_main"):
            self.btn_extract_main.configure(state=state)

    def _on_file_double_click(self, event) -> None:
        iid = self.tree_files.identify_row(event.y)
        if not iid or iid not in self._rows_meta:
            return
        kind, norm = self._rows_meta[iid]
        if kind == "dir":
            target = f"d:{norm}"
            try:
                self.tree_folders.see(target)
                self.tree_folders.selection_set(target)
            except tk.TclError:
                pass
            self._populate_files(norm)
            return
        self._open_archive_entry(norm)

    def _show_file_menu(self, event) -> None:
        iid = self.tree_files.identify_row(event.y)
        if iid:
            if iid not in self.tree_files.selection():
                self.tree_files.selection_set(iid)
            self._file_menu.tk_popup(event.x_root, event.y_root)
            return "break"

    def _show_folder_menu(self, event) -> None:
        iid = self.tree_folders.identify_row(event.y)
        if iid:
            self.tree_folders.selection_set(iid)
            self._folder_menu.tk_popup(event.x_root, event.y_root)
            return "break"

    def _open_folder_from_menu(self) -> None:
        selection = self.tree_folders.selection()
        if selection and selection[0].startswith("d:"):
            self._populate_files(selection[0][2:])

    def _copy_path(self) -> None:
        paths = [self._rows_meta[iid][1] for iid in self.tree_files.selection()
                 if iid in self._rows_meta]
        if paths:
            self.clipboard_clear()
            self.clipboard_append("\n".join(paths))
            self._set_status(f"Copied {len(paths)} path(s) to the clipboard.")

    def _copy_folder_path(self) -> None:
        selection = self.tree_folders.selection()
        if selection and selection[0].startswith("d:"):
            self.clipboard_clear()
            self.clipboard_append(selection[0][2:] or "/")
            self._set_status("Copied folder path to the clipboard.")

    def _open_selected_rows(self) -> None:
        selection = [iid for iid in self.tree_files.selection() if iid in self._rows_meta]
        if not selection:
            return
        kind, norm = self._rows_meta[selection[0]][0], self._rows_meta[selection[0]][1]
        if kind == "dir":
            self._populate_files(norm)
        else:
            self._open_archive_entry(norm)

    def _open_archive_entry(self, norm: str) -> None:
        if self.db is None or self.archive is None:
            return
        archive, db_path = self.archive, self.db.path

        def work(progress, cancel):
            progress(0.0, "Extracting…")
            with IndexDB.open(db_path) as db:
                return temp_extract(archive, db, norm)

        def done(path: Path) -> None:
            self._set_status(f"Opened {norm} from cache")
            try:
                open_with_default_app(path)
            except OSError as exc:
                messagebox.showerror(APP_NAME, f"Could not launch the file:\n{exc}", parent=self)

        self._start_work(work, done, f"Opening {Path(norm).name}…")

    def extract_selected(self) -> None:
        if self.db is None:
            messagebox.showinfo(APP_NAME, "Open an archive first.", parent=self)
            return
        selection = [iid for iid in self.tree_files.selection() if iid in self._rows_meta]
        if not selection:
            messagebox.showinfo(APP_NAME, "Select files in the list first.", parent=self)
            return
        target = filedialog.askdirectory(parent=self, title="Extract to folder…")
        if not target:
            return
        paths = [self._rows_meta[iid][1] for iid in selection]
        self._extract_paths(paths, Path(target))

    def _extract_paths(self, paths: List[str], target: Path) -> None:
        if self.db is None or self.archive is None:
            return
        archive, db_path = self.archive, self.db.path

        def work(progress, cancel):
            with IndexDB.open(db_path, readonly=False) as db:
                rows = []
                for path in paths:
                    entry = db.get_entry(path)
                    if entry is not None:
                        _id, etype, size, mtime, offset, sha, linkname, norm = entry
                        rows.append((etype, size, mtime, offset, linkname, sha, norm))
                return extract_entries(archive, db, target, rows,
                                       progress=progress, cancel=cancel)

        def done(stats) -> None:
            self._set_status(f"Extracted {stats['files']:,} file(s) to {target}")
            messagebox.showinfo(
                APP_NAME,
                f"Extracted {stats['files']:,} file(s) and {stats['dirs']:,} folder(s) "
                f"({format_bytes(stats['bytes'])}).\n\n{target}", parent=self)

        self._start_work(work, done, f"Extracting {len(paths):,} item(s)…")

    # -- comparison ---------------------------------------------------------
    def compare(self) -> None:
        if self.db is None or self.archive is None:
            messagebox.showinfo(APP_NAME, "Open an archive first.", parent=self)
            return
        dialog = CompareDialog(self)
        self.wait_window(dialog)
        options = dialog.result
        if not options:
            return

        self.config_data.set("last_folder", str(options["folder"]))
        self.config_data.set("diff_mode", options["mode"])
        self.config_data.set("ignore_case", options["ignore_case"])
        self.config_data.set("workers", options["workers"])

        archive, db_path = self.archive, self.db.path

        def work(progress, cancel):
            with IndexDB.open(db_path, readonly=False) as db:
                return compare_archive_folder(
                    archive, db, options["folder"], mode=options["mode"],
                    ignore_case=options["ignore_case"], workers=options["workers"],
                    progress=progress, cancel=cancel, cache_hashes=True,
                    rehash=options["rehash"])

        def done(result: DiffResult) -> None:
            self._set_status(
                f"Compared {len(result.rows):,} files — "
                f"{result.counts[STATUS_DIFFERENT]:,} different, "
                f"{result.counts[STATUS_ONLY_TAR]:,} only in archive, "
                f"{result.counts[STATUS_ONLY_FOLDER]:,} only in folder")
            DiffWindow(self, result)

        self._start_work(work, done, "Comparing archive with folder…")

    # -- misc actions -------------------------------------------------------
    def verify_archive(self) -> None:
        if self.db is None or self.archive is None:
            messagebox.showinfo(APP_NAME, "Open an archive first.", parent=self)
            return
        meta = self.db.meta()
        if meta.get("has_hashes") != "1":
            messagebox.showinfo(
                APP_NAME,
                "This index has no stored hashes.\n\n"
                "Use Tools → Build / rebuild index and choose 'Yes' to compute SHA-256, "
                "then verify.", parent=self)
            return
        archive, db_path = self.archive, self.db.path

        def work(progress, cancel):
            with IndexDB.open(db_path) as db:
                rows = db.conn.execute("""
                    SELECT norm_path, size, data_offset, sha256 FROM entries
                    WHERE entry_type='file' AND sha256 IS NOT NULL AND sha256 != ''
                    ORDER BY data_offset ASC""").fetchall()
                mismatches: List[str] = []
                done_bytes = 0
                total = sum(r[1] for r in rows) or 1
                with open(win_long_path(archive), "rb") as fp:
                    for norm, size, offset, expected in rows:
                        if cancel.is_set():
                            raise CancelledError()
                        actual = hash_range(fp, offset, size, cancel)
                        if actual != expected:
                            mismatches.append(norm)
                        done_bytes += size
                        progress(done_bytes / total, f"Verifying {len(mismatches)} mismatch(es)")
                return len(rows), mismatches

        def done(result) -> None:
            checked, mismatches = result
            if mismatches:
                preview = "\n".join(mismatches[:15])
                messagebox.showwarning(
                    APP_NAME,
                    f"{len(mismatches):,} of {checked:,} file(s) do NOT match the index.\n\n"
                    f"{preview}" + ("\n…" if len(mismatches) > 15 else ""), parent=self)
                self._set_status(f"Verify: {len(mismatches):,} mismatch(es)")
            else:
                messagebox.showinfo(APP_NAME, f"All {checked:,} file(s) verified OK.", parent=self)
                self._set_status(f"Verify: {checked:,} files OK")

        self._start_work(work, done, "Verifying archive…")

    def clear_cache(self) -> None:
        cache = default_cache_dir()
        if not cache.exists():
            messagebox.showinfo(APP_NAME, "Cache is already empty.", parent=self)
            return
        size = sum(f.stat().st_size for f in cache.rglob("*") if f.is_file())
        if not messagebox.askyesno(
                APP_NAME, f"Delete {format_bytes(size)} of temporarily extracted files?\n\n{cache}",
                parent=self):
            return
        try:
            shutil.rmtree(cache)
        except OSError as exc:
            messagebox.showerror(APP_NAME, f"Could not clear cache: {exc}", parent=self)
            return
        self._set_status("Open-cache cleared.")

    def refresh_view(self) -> None:
        if self.db is None:
            return
        selection = self.tree_folders.selection()
        prefix = selection[0][2:] if selection and selection[0].startswith("d:") else ""
        self._populate_folders()
        self._populate_files(prefix)

    def show_shortcuts(self) -> None:
        messagebox.showinfo(
            "Keyboard shortcuts",
            "Ctrl+O   Open archive\n"
            "Ctrl+F   Focus search\n"
            "Ctrl+D   Compare with folder\n"
            "Ctrl+E   Extract selected\n"
            "F5       Refresh view\n"
            "Enter    (in compare dialog) run\n"
            "Esc      Close dialog\n"
            "Double-click a file to open it", parent=self)

    def show_about(self) -> None:
        messagebox.showinfo(
            f"About {APP_NAME}",
            f"{APP_NAME} {VERSION}\n\n"
            "Browse, verify and compare huge uncompressed .tar archives without "
            "extracting them.\n\n"
            "Byte-offset index · SHA-256 comparison · temporary extraction cache\n"
            "Single file, no third-party dependencies.", parent=self)

    # -- lifecycle ----------------------------------------------------------
    def open_diff_rows(self, window: DiffWindow, rows: List[DiffRow]) -> None:
        if self.archive is None or self.db is None:
            return
        tar_rows = [r for r in rows if r.tar_size is not None or r.status != STATUS_ONLY_FOLDER]
        folder_rows = [r for r in rows if r.status == STATUS_ONLY_FOLDER]

        if folder_rows and len(folder_rows) == len(rows):
            target = Path(window.result.folder) / folder_rows[0].path
            try:
                open_with_default_app(target)
            except OSError as exc:
                messagebox.showerror(APP_NAME, f"Could not open:\n{exc}", parent=window)
            return
        if not tar_rows:
            return
        self._open_archive_entry(tar_rows[0].path)

    def extract_diff_rows(self, window: DiffWindow, rows: List[DiffRow], target: Path) -> None:
        if self.db is None or self.archive is None:
            return
        tar_paths = [r.path for r in rows if r.status != STATUS_ONLY_FOLDER]
        folder_only = [r for r in rows if r.status == STATUS_ONLY_FOLDER]
        archive, db_path = self.archive, self.db.path

        def work(progress, cancel):
            copied = 0
            for row in folder_only:
                source = Path(window.result.folder) / row.path
                if source.is_file():
                    destination = target / Path(row.path)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, destination)
                    copied += 1
            if not tar_paths:
                return {"files": copied, "dirs": 0, "bytes": 0}
            with IndexDB.open(db_path, readonly=False) as db:
                entries = []
                for path in tar_paths:
                    entry = db.get_entry(path)
                    if entry is not None:
                        _id, etype, size, mtime, offset, sha, linkname, norm = entry
                        entries.append((etype, size, mtime, offset, linkname, sha, norm))
                stats = extract_entries(archive, db, target, entries,
                                        progress=progress, cancel=cancel)
            stats["files"] += copied
            return stats

        def done(stats) -> None:
            self._set_status(f"Extracted {stats['files']:,} file(s) to {target}")
            messagebox.showinfo(APP_NAME,
                                f"Extracted {stats['files']:,} file(s) to:\n{target}",
                                parent=window)

        self._start_work(work, done, f"Extracting {len(rows):,} item(s)…")

    def _on_close(self) -> None:
        self._closing = True
        self.cancel_event.set()
        try:
            self.config_data.set("geometry", self.winfo_geometry())
            self.config_data.save()
        except Exception:
            pass
        if self.db is not None:
            self.db.close()
            self.db = None
        self.destroy()


def run_gui(archive: Optional[Path] = None) -> None:
    """Entry point for 'tar_turbo.py gui [archive]' and for double-click launches."""
    # The .pyw launcher (and the --noconsole exe) calls this directly, without
    # going through main(), so the console guard has to happen here too.
    ensure_console_safe()
    if not GUI_AVAILABLE:
        raise ToolError(
            f"The GUI needs tkinter, which is not available in this Python: {GUI_IMPORT_ERROR}\n"
            f"Debian/Ubuntu:  sudo apt install python3-tk\n"
            f"Fedora:         sudo dnf install python3-tkinter\n"
            f"The command line (index/ls/search/diff/extract/open) works without it.")
    enable_windows_dpi_awareness()
    app = TarTurboApp(Path(archive) if archive else None)
    app.mainloop()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
        except OSError:
            pass
        sys.exit(141)
