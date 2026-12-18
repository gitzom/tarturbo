#!/usr/bin/env python3
"""
tar_turbo_prune.py - delete folder files that a TarTurbo diff export proves are
identical to their copy inside the archive.

The report must come from:
    tar_turbo.py diff backup.tar C:\\data --report report.json
    tar_turbo.py diff backup.tar C:\\data --report report.csv

Typical use:
    py tar_turbo_prune.py report.json --folder C:\\data              # dry run
    py tar_turbo_prune.py report.json --folder C:\\data --apply      # asks to confirm
    py tar_turbo_prune.py report.json --folder C:\\data --apply --yes
    py tar_turbo_prune.py report.json --folder C:\\data --apply --trash C:\\pruned
    py tar_turbo_prune.py report.csv --folder C:\\data --apply --yes --archive backup.tar

Safety rules, all enforced here:
  * Only rows whose status is exactly "same" are considered.
  * The folder side is re-hashed right before deletion. A file that changed
    since the export is skipped, never deleted.
  * The archive itself is re-read before anything is deleted: every
    candidate's (size, SHA-256) must be present in the current archive file.
    A report produced against an old, replaced, re-created or corrupted
    archive therefore cannot authorize deletion. The archive is taken from
    the JSON report, or from --archive (CSV reports carry no archive path).
    --trust-report disables this check; only use it if you understand why
    the report might otherwise be stale.
  * Only regular files inside the folder root are touched. Symlinks, absolute
    paths, '..' segments, drive letters, NTFS stream (colon) names and
    Windows reserved device names are refused.
  * Dry run is the default. --apply needs an interactive confirmation or --yes,
    and is refused outright in non-interactive shells without --yes. Keystrokes
    buffered by the console while a long verification is running are discarded
    before the prompt, so a stray Enter cannot abort (or approve) the run.
  * --trash DIR moves files there instead of unlinking them; it must live
    outside the folder (and must not contain it).

Known residual risks (documented, accepted):
  * A file changed between the re-hash and the unlink loses a race measured in
    milliseconds; an attacker with write access to the folder mid-run could
    abuse that window.
  * In content mode a filename containing ';' cannot be told apart from the
    ';' separator in the report's "matched:" note; such rows are refused.
"""
import argparse
import csv
import hashlib
import json
import os
import shutil
import stat
import sys
import tarfile
import time
from pathlib import Path

CHUNK = 8 * 1024 * 1024
STATUS_SAME = "same"

WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def fs_path(path: Path) -> str:
    """Windows long-path safe string for open()/stat()/unlink()."""
    text = str(path)
    if os.name == "nt" and len(text) >= 250 and not text.startswith("\\\\?\\"):
        return "\\\\?\\" + os.path.abspath(text)
    return text


def fmt_bytes(num) -> str:
    size = float(num or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{int(size)} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def drain_console_input() -> int:
    """Discard keystrokes buffered by the console while the tool was busy."""
    if os.name == "nt":
        try:
            import msvcrt
        except ImportError:
            return 0
        drained = 0
        try:
            while msvcrt.kbhit():
                msvcrt.getwch()
                drained += 1
        except OSError:
            pass
        return drained
    try:
        import termios
        termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
    except (ImportError, AttributeError, OSError, ValueError):
        pass
    return 0


def sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with open(fs_path(path), "rb") as fp:
        while True:
            block = fp.read(CHUNK)
            if not block:
                break
            hasher.update(block)
    return hasher.hexdigest()


def parse_int(value) -> "int | None":
    if value is None:
        return None
    text = str(value).strip()
    if text in ("", "-", "None"):
        return None
    try:
        return int(text)
    except ValueError:
        return None


def load_report(path: Path):
    """Returns (archive, folder, mode, rows, warnings)."""
    suffix = path.suffix.lower()
    if suffix == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or "rows" not in data:
            raise ValueError("JSON report has no 'rows' list")
        archive = data.get("archive")
        folder = data.get("folder")
        mode = str(data.get("mode") or "path").strip().lower()
        rows = data["rows"]
        warnings = [str(w) for w in (data.get("warnings") or []) if w]
    elif suffix in (".csv", ".txt"):
        with open(path, newline="", encoding="utf-8-sig") as fp:
            rows = [dict(row) for row in csv.DictReader(fp)]
        archive = None
        folder = None
        # CSV has no mode column; content-mode reports carry "matched:" notes.
        mode = "content" if any(
            (row.get("note") or "").strip().startswith("matched:")
            for row in rows if isinstance(row, dict)) else "path"
        warnings = []
    else:
        raise ValueError("report must be .json or .csv (TarTurbo diff --report)")

    if not isinstance(rows, list):
        raise ValueError("'rows' is not a list")
    return ((str(archive) if archive else None),
            (str(folder) if folder else None),
            mode, rows, warnings)


def normalize_rel(text: str) -> "str | None":
    rel = (text or "").replace("\\", "/").strip()
    while rel.startswith("./"):
        rel = rel[2:]
    if not rel or rel.startswith("/"):
        return None
    parts = [part for part in rel.split("/") if part]
    if not parts:
        return None
    for part in parts:
        if part in ("..", "."):
            return None
        if ":" in part:
            return None  # drive letters and NTFS alternate data streams
        if part.upper() in WINDOWS_RESERVED:
            return None
        if part.endswith(" ") or part.endswith("."):
            return None  # Win32 strips these: could hit a different real file
    return "/".join(parts)


def resolve_inside(root: Path, rel: str) -> "Path | None":
    candidate = (root / Path(*rel.split("/"))).resolve()
    root_resolved = root.resolve()
    try:
        same = os.path.normcase(os.path.commonpath(
            [str(root_resolved), str(candidate)])) == os.path.normcase(str(root_resolved))
    except ValueError:
        same = False
    if not same or candidate == root_resolved:
        return None
    return candidate


def candidate_rels(row: dict, mode: str) -> "tuple[list[str], str]":
    """Folder-relative paths named by one 'same' row, plus a skip reason."""
    if mode == "path":
        rel = normalize_rel(row.get("path") or "")
        return ([rel] if rel else []), "" if rel else "unusable path in export"
    note = (row.get("note") or "").strip()
    if not note.startswith("matched:"):
        return [], "content-mode row lists no folder paths"
    if "(+" in note:
        return [], "content-mode row hides extra matches; use a path-mode report"
    body = note[len("matched:"):].strip()
    parts = [piece.strip() for piece in body.split(";")]
    if "; ".join(parts) != body:
        return [], "ambiguous matched: note (a filename contains ';')"
    rels = [rel for rel in (normalize_rel(piece) for piece in parts) if rel]
    return rels, "" if rels else "content-mode row lists no folder paths"


def build_plan(rows, mode: str, root: Path, warn):
    """Maps resolved path -> (expected_sha, expected_size, rel)."""
    plan = {}
    conflicts = set()
    for row in rows:
        if not isinstance(row, dict):
            warn(f"skip malformed report entry {row!r}")
            continue
        if str(row.get("status") or "").strip() != STATUS_SAME:
            continue
        expected = str(row.get("folder_sha256") or "").strip().lower()
        if len(expected) != 64:
            warn(f"skip {row.get('path')!r}: export has no full SHA-256")
            continue
        size = parse_int(row.get("folder_size"))
        rels, reason = candidate_rels(row, mode)
        if reason:
            warn(f"skip {row.get('path')!r}: {reason}")
            continue
        for rel in rels:
            path = resolve_inside(root, rel)
            if path is None:
                warn(f"skip {rel!r}: outside the folder root or unsafe")
                continue
            previous = plan.get(path)
            if previous is not None and previous[0] != expected:
                conflicts.add(path)
                continue
            plan[path] = (expected, size, rel)
    for path in conflicts:
        plan.pop(path, None)
        warn(f"skip {path}: export lists conflicting hashes for the same path")
    return plan


def scan_archive_digests(archive: Path, plan, progress=None):
    """
    Two views of the CURRENT archive file:

    * pairs:  set of (size, sha256) over all regular members - proves the
      bytes exist somewhere (used for content-mode reports).
    * by_name: member name -> (size, sha256) of the LAST member with that
      name, matching tar extraction semantics - used for path-mode reports,
      where the report's claim is specifically "the member with this name
      has this content".
    * stats:  {"members": N, "bytes": B} for progress/reporting.

    Members whose size matches no planned file are skipped: they cannot hold
    any candidate's content. A report built against a different (old, edited,
    re-created, corrupted) archive will fail these lookups and its candidates
    are refused.
    """
    sizes = {entry[1] for entry in plan.values() if entry[1] is not None}
    need_every_size = any(entry[1] is None for entry in plan.values())
    pairs = set()
    by_name = {}
    stats = {"members": 0, "bytes": 0}
    try:
        total = archive.stat().st_size
    except OSError:
        total = 0
    started = time.monotonic()

    def norm_member(name):
        name = name.replace("\\", "/")
        while name.startswith("./"):
            name = name[2:]
        return name

    def tick():
        if progress is None:
            return
        try:
            done = tar.fileobj.tell()
        except (AttributeError, OSError, ValueError):
            done = 0
        elapsed = max(time.monotonic() - started, 1e-6)
        fraction = min(1.0, done / total) if total else 0.0
        progress(fraction, done, total, stats["members"], done / elapsed)

    tar = None
    with tarfile.open(fs_path(archive), "r:*", ignore_zeros=True) as tar:
        for member in tar:
            stats["members"] += 1
            tick()
            if not member.isfile():
                continue
            if not need_every_size and member.size not in sizes:
                continue
            fp = tar.extractfile(member)
            if fp is None:
                continue
            hasher = hashlib.sha256()
            while True:
                block = fp.read(CHUNK)
                if not block:
                    break
                hasher.update(block)
                tick()
            digest = (member.size, hasher.hexdigest())
            pairs.add(digest)
            by_name[norm_member(member.name)] = digest
        try:
            stats["bytes"] = tar.fileobj.tell()
        except (AttributeError, OSError, ValueError):
            pass
    return pairs, by_name, stats


def move_to_trash(path: Path, root: Path, trash: Path) -> Path:
    rel = path.resolve().relative_to(root.resolve())
    dest = trash / rel
    os.makedirs(fs_path(dest.parent), exist_ok=True)
    if os.path.exists(fs_path(dest)):
        counter = 1
        while True:
            alternative = dest.with_name(f"{dest.name}.{counter}")
            if not os.path.exists(fs_path(alternative)):
                dest = alternative
                break
            counter += 1
    shutil.move(fs_path(path), fs_path(dest))
    return dest


def prune_empty_dirs(start_dirs, root: Path, dry_run: bool, will_delete=frozenset()):
    removed = []
    root_resolved = root.resolve()
    planned = set()

    def empty_now(directory: Path) -> bool:
        try:
            with os.scandir(fs_path(directory)) as entries:
                for entry in entries:
                    child = directory / entry.name
                    if child in will_delete:
                        continue
                    if dry_run and child in planned:
                        continue
                    return False
            return True
        except OSError:
            return False

    pending = sorted({d for d in start_dirs if d != root_resolved},
                     key=lambda p: len(p.parts), reverse=True)
    seen = set()
    while pending:
        directory = pending.pop(0)
        if directory in seen:
            continue
        seen.add(directory)
        if not os.path.isdir(fs_path(directory)) or not empty_now(directory):
            continue
        if not dry_run:
            try:
                os.rmdir(fs_path(directory))
            except OSError:
                continue
        planned.add(directory)
        removed.append(directory)
        parent = directory.parent
        if parent != root_resolved and parent not in seen:
            pending.append(parent)
    return removed


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Delete folder files that a TarTurbo diff export marks as " 
                    "identical ('same') to the archive copy.")
    parser.add_argument("report", type=Path,
                        help="diff --report file (.json or .csv)")
    parser.add_argument("--folder", type=Path, default=None,
                        help="folder to prune (default: the report's folder)")
    parser.add_argument("--archive", type=Path, default=None, metavar="TAR",
                        help="verify candidates against this archive "
                             "(default: the archive named by a JSON report)")
    parser.add_argument("--apply", action="store_true",
                        help="actually delete; without this it is a dry run")
    parser.add_argument("--yes", action="store_true",
                        help="skip the interactive confirmation (for scripts)")
    parser.add_argument("--trash", type=Path, default=None, metavar="DIR",
                        help="move removed files into DIR instead of unlinking")
    parser.add_argument("--prune-empty-dirs", action="store_true",
                        help="remove folders left empty by the deletions")
    parser.add_argument("--trust-report", action="store_true",
                        help="allow --apply even when the archive cannot be "
                             "re-verified (unsafe: the export is trusted as-is)")
    args = parser.parse_args(argv)

    if not args.report.is_file():
        print(f"[ERROR] report not found: {args.report}", file=sys.stderr)
        return 2
    try:
        report_archive, report_folder, mode, rows, report_warnings = \
            load_report(args.report)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"[ERROR] cannot read report: {exc}", file=sys.stderr)
        return 2

    folder_text = str(args.folder) if args.folder else report_folder
    if not folder_text:
        print("[ERROR] the CSV report has no folder; pass --folder", file=sys.stderr)
        return 2
    root = Path(folder_text).expanduser()
    if not root.is_dir():
        print(f"[ERROR] folder not found: {root}", file=sys.stderr)
        return 2
    root = root.resolve()

    if args.trash:
        trash_resolved = args.trash.expanduser().resolve()
        root_norm = os.path.normcase(str(root))
        trash_norm = os.path.normcase(str(trash_resolved))
        if (trash_norm == root_norm
                or trash_norm.startswith(root_norm + os.sep)
                or root_norm.startswith(trash_norm + os.sep)):
            print("[ERROR] --trash must be outside the pruned folder "
                  "(and must not contain it)", file=sys.stderr)
            return 2

    warnings = []
    plan = build_plan(rows, mode, root, warnings.append)

    # ---- archive re-verification -------------------------------------------
    archive_text = str(args.archive) if args.archive else report_archive
    archive_path = None
    if archive_text:
        for candidate in (Path(archive_text),
                          args.report.parent / Path(archive_text).name):
            if candidate.expanduser().is_file():
                archive_path = candidate.expanduser()
                break
        if archive_path is None:
            archive_path = Path(archive_text).expanduser()

    archive_pairs = None      # (size, sha256) pairs present in the real archive
    archive_by_name = None    # member name -> (size, sha256), last entry wins
    archive_error = ""
    if archive_path is not None:
        if archive_path.is_file():
            tty = sys.stdout.isatty()
            last_tick = [0.0]
            bar_shown = [False]

            def report(fraction, done, total, members, rate):
                now = time.monotonic()
                if now - last_tick[0] < (0.5 if tty else 10.0):
                    return
                last_tick[0] = now
                line = (f"[verify] {fraction * 100:5.1f}%  {fmt_bytes(done)} / "
                        f"{fmt_bytes(total)}  {members:,} members  {fmt_bytes(rate)}/s")
                if tty:
                    sys.stdout.write("\r" + line.ljust(110))
                    sys.stdout.flush()
                    bar_shown[0] = True
                else:
                    print(line, flush=True)

            def finish(line=None):
                if bar_shown[0]:
                    sys.stdout.write("\r" + " " * 110 + "\r")
                    sys.stdout.flush()
                    bar_shown[0] = False
                if line:
                    print(line, flush=True)

            try:
                total_size = archive_path.stat().st_size
            except OSError:
                total_size = 0
            print(f"[verify] reading {archive_path} ({fmt_bytes(total_size)}) ...",
                  flush=True)
            started = time.monotonic()
            try:
                archive_pairs, archive_by_name, verify_stats = \
                    scan_archive_digests(archive_path, plan, progress=report)
                finish(f"[verify] OK - {verify_stats['members']:,} members, "
                       f"{fmt_bytes(verify_stats['bytes'])} read in "
                       f"{time.monotonic() - started:.0f}s")
            except KeyboardInterrupt:
                finish()
                print("\nAborted; nothing was deleted.")
                return 2
            except (OSError, tarfile.TarError) as exc:
                finish()
                archive_error = f"cannot read the archive: {exc}"
        else:
            archive_error = f"archive file not found: {archive_path}"

    if archive_pairs is not None:
        digests = {digest for (_size, digest) in archive_pairs}
        for path, (expected, size, rel) in list(plan.items()):
            if mode == "path":
                # The report's claim is member-by-name: the archive must still
                # hold that member with that exact content.
                member = archive_by_name.get(rel)
                if member is None:
                    ok = False
                elif size is None:
                    ok = member[1] == expected
                else:
                    ok = member == (size, expected)
            else:
                # Content mode: the claim is that the bytes exist somewhere.
                ok = ((size, expected) in archive_pairs
                      or (size is None and expected in digests))
            if not ok:
                warnings.append(
                    f"skip {rel}: content no longer present in the archive "
                    f"(archive changed since the export?)")
                del plan[path]

    if args.apply and not args.trust_report and archive_pairs is None:
        if archive_path is None:
            message = ("the CSV report carries no archive path; pass --archive "
                       "TAR (or --trust-report to delete without verification)")
        else:
            message = (f"{archive_error}; refusing to delete without verifying "
                       f"the archive (pass --archive TAR or --trust-report)")
        print(f"[ERROR] {message}", file=sys.stderr)
        return 2
    # -------------------------------------------------------------------------

    print(f"Report : {args.report}")
    print(f"Mode   : {mode}")
    print(f"Folder : {root}")
    if archive_path is not None:
        state = "verified" if archive_pairs is not None else "NOT verified"
        print(f"Archive: {archive_path} ({state})")
    else:
        print("Archive: (unknown - plan NOT verified against any archive)")
    for message in report_warnings:
        print(f"  [WARNING] {message}")
    print(f"Plan   : {len(plan):,} file(s) marked 'same'"
          + (" and present in the current archive" if archive_pairs is not None else ""))
    for message in warnings:
        print(f"  [SKIP] {message}")

    if not plan:
        print("Nothing to do.")
        return 0

    if args.apply and not args.yes:
        interactive = sys.stdin is not None and sys.stdin.isatty()
        if not interactive:
            print("[ERROR] refusing to delete in a non-interactive shell without --yes",
                  file=sys.stderr)
            return 2
        stale = drain_console_input()
        if stale:
            print(f"(ignored {stale} keystroke(s) buffered while the tool was busy)")
        try:
            answer = input(f"Type DELETE to remove {len(plan):,} file(s): ")
        except (EOFError, KeyboardInterrupt):
            print("\nAborted; nothing was deleted.")
            return 2
        if answer.strip() != "DELETE":
            print("Aborted; nothing was deleted.")
            return 2

    deleted = skipped = errors = 0
    freed = 0
    deleted_files = []
    for path, (expected, expected_size, rel) in sorted(plan.items()):
        try:
            info = os.lstat(fs_path(path))
        except FileNotFoundError:
            print(f"  [SKIP] {rel}: missing")
            skipped += 1
            continue
        except OSError as exc:
            print(f"  [ERR ] {rel}: {exc}")
            errors += 1
            continue
        if stat.S_ISLNK(info.st_mode):
            print(f"  [SKIP] {rel}: symlink")
            skipped += 1
            continue
        if not stat.S_ISREG(info.st_mode):
            print(f"  [SKIP] {rel}: not a regular file")
            skipped += 1
            continue
        if expected_size is not None and info.st_size != expected_size:
            print(f"  [SKIP] {rel}: size changed since the export")
            skipped += 1
            continue
        try:
            actual = sha256_file(path)
        except OSError as exc:
            print(f"  [ERR ] {rel}: cannot hash: {exc}")
            errors += 1
            continue
        if actual != expected:
            print(f"  [SKIP] {rel}: content changed since the export")
            skipped += 1
            continue

        action = "DELETE"
        note = ""
        if not args.apply:
            action = "WOULD DELETE"
        else:
            try:
                if args.trash:
                    note = f" -> {move_to_trash(path, root, args.trash.resolve())}"
                else:
                    os.unlink(fs_path(path))
            except OSError as exc:
                print(f"  [ERR ] {rel}: {exc}")
                errors += 1
                continue
        print(f"  [{action}] {rel}{note}")
        deleted += 1
        freed += info.st_size
        deleted_files.append(path)

    removed_dirs = []
    if args.prune_empty_dirs and deleted_files:
        removed_dirs = prune_empty_dirs(
            {p.parent for p in deleted_files}, root, dry_run=not args.apply,
            will_delete={p.resolve() for p in deleted_files})

    verb = "Deleted" if args.apply else "Would delete"
    print("-" * 70)
    print(f"{verb} {deleted:,} file(s), {freed / (1024 * 1024):.2f} MB; "
          f"skipped {skipped:,}, errors {errors:,}.")
    if removed_dirs:
        word = "Removed" if args.apply else "Would remove"
        print(f"{word} {len(removed_dirs):,} empty folder(s).")
    if not args.apply:
        print("Dry run only. Add --apply (with --yes for scripts) to delete.")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
