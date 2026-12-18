#!/usr/bin/env python3
"""
tar_turbo_restore.py - copy archive members that a TarTurbo diff export marks
as 'only-in-tar' back into the folder.

The report must come from:
    tar_turbo.py diff backup.tar C:\\data --report report.json
    tar_turbo.py diff backup.tar C:\\data --report report.csv

Typical use:
    py tar_turbo_restore.py report.json --folder C:\\data              # dry run
    py tar_turbo_restore.py report.json --folder C:\\data --apply      # asks to confirm
    py tar_turbo_restore.py report.json --folder C:\\data --apply --yes
    py tar_turbo_restore.py report.csv --folder C:\\data --apply --yes --archive backup.tar

Safety rules, all enforced here:
  * Only rows whose status is exactly "only-in-tar" are considered.
  * Nothing is ever overwritten: an existing file, directory or symlink at the
    destination is skipped, never replaced.
  * Each member is extracted to a temp file next to the destination, verified
    against the report's tar_sha256 (and tar_size), and only then moved into
    place. A member that changed since the export is refused.
  * Member paths are sanitized: absolute paths, '..' segments, drive letters,
    NTFS stream (colon) names, Windows reserved device names, and names with
    trailing dots/spaces are refused. Destinations must resolve inside the
    folder root.
  * Dry run is the default. --apply needs an interactive confirmation (type
    COPY) or --yes, and is refused outright in non-interactive shells without
    --yes. Keystrokes buffered while the tool was busy are discarded first.
  * The archive is the source of truth: if it is missing or unreadable the
    tool exits 2 and writes nothing. CSV reports carry no archive path, so
    they need --archive.

Duplicate members: the LAST entry with a given name wins, matching tar
extraction semantics and the index the diff was built from.
"""
import argparse
import csv
import hashlib
import json
import os
import stat
import sys
import tarfile
import time
from pathlib import Path

CHUNK = 8 * 1024 * 1024
STATUS_ONLY_TAR = "only-in-tar"
PART_SUFFIX = ".tarturbo-part"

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


def norm_member(name: str) -> str:
    name = name.replace("\\", "/")
    while name.startswith("./"):
        name = name[2:]
    return name


def build_plan(rows, root: Path, warn):
    """Maps member rel path -> (destination, expected_sha or None, expected_size)."""
    plan = {}
    conflicts = set()
    for row in rows:
        if not isinstance(row, dict):
            warn(f"skip malformed report entry {row!r}")
            continue
        if str(row.get("status") or "").strip() != STATUS_ONLY_TAR:
            continue
        rel = normalize_rel(row.get("path") or "")
        if not rel:
            warn(f"skip {row.get('path')!r}: unusable path in export")
            continue
        dest = resolve_inside(root, rel)
        if dest is None:
            warn(f"skip {rel!r}: outside the folder root or unsafe")
            continue
        sha = str(row.get("tar_sha256") or "").strip().lower()
        if len(sha) != 64:
            sha = None
        size = parse_int(row.get("tar_size"))
        previous = plan.get(rel)
        if previous is not None and previous[1] != sha:
            conflicts.add(rel)
            continue
        plan[rel] = (dest, sha, size)
    for rel in conflicts:
        plan.pop(rel, None)
        warn(f"skip {rel}: export lists conflicting hashes for the same path")
    return plan


def locate_members(archive: Path, wanted, progress=None):
    """Maps member rel path -> header offset of its LAST occurrence in the archive."""
    chosen = {}
    stats = {"members": 0, "bytes": 0}
    try:
        total = archive.stat().st_size
    except OSError:
        total = 0
    started = time.monotonic()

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
            name = norm_member(member.name)
            if name in wanted:
                chosen[name] = member.offset
        try:
            stats["bytes"] = tar.fileobj.tell()
        except (AttributeError, OSError, ValueError):
            pass
    return chosen, stats


def unique_temp_path(dest: Path) -> Path:
    counter = 0
    while True:
        candidate = dest.with_name(
            f"{dest.name}{PART_SUFFIX}-{os.getpid()}-{counter}")
        if not os.path.lexists(fs_path(candidate)):
            return candidate
        counter += 1


def restore_members(archive: Path, plan, chosen, apply: bool):
    """Second pass: copies (or previews) every chosen member. Returns counters."""
    counters = {"copied": 0, "skipped": 0, "errors": 0, "bytes": 0}
    with tarfile.open(fs_path(archive), "r:*", ignore_zeros=True) as tar:
        for member in tar:
            if not member.isfile():
                continue
            rel = norm_member(member.name)
            entry = plan.get(rel)
            if entry is None or chosen.get(rel) != member.offset:
                continue
            dest, expected_sha, expected_size = entry

            if expected_size is not None and member.size != expected_size:
                print(f"  [ERR ] {rel}: archive member size changed since the export")
                counters["errors"] += 1
                continue
            if os.path.lexists(fs_path(dest)):
                print(f"  [SKIP] {rel}: already exists")
                counters["skipped"] += 1
                continue
            if expected_sha is None:
                print(f"  [WARN] {rel}: no SHA-256 in the export; copy is unverified")
            if not apply:
                print(f"  [WOULD COPY] {rel} ({fmt_bytes(member.size)})")
                counters["copied"] += 1
                counters["bytes"] += member.size
                continue

            temp = unique_temp_path(dest)
            try:
                os.makedirs(fs_path(dest.parent), exist_ok=True)
                source = tar.extractfile(member)
                if source is None:
                    raise OSError("archive member has no payload")
                hasher = hashlib.sha256()
                with open(fs_path(temp), "xb") as out:
                    while True:
                        block = source.read(CHUNK)
                        if not block:
                            break
                        out.write(block)
                        hasher.update(block)
                    out.flush()
                    os.fsync(out.fileno())
                try:
                    os.utime(fs_path(temp), (member.mtime, member.mtime))
                except OSError:
                    pass
                if expected_sha is not None and hasher.hexdigest() != expected_sha:
                    raise ValueError("archive member changed since the export")
                if os.path.lexists(fs_path(dest)):
                    raise FileExistsError("already exists")
                os.replace(fs_path(temp), fs_path(dest))
            except (OSError, ValueError, tarfile.TarError) as exc:
                try:
                    if os.path.lexists(fs_path(temp)):
                        os.unlink(fs_path(temp))
                except OSError:
                    pass
                if isinstance(exc, FileExistsError):
                    print(f"  [SKIP] {rel}: already exists")
                    counters["skipped"] += 1
                else:
                    print(f"  [ERR ] {rel}: {exc}")
                    counters["errors"] += 1
                continue
            print(f"  [COPY] {rel} ({fmt_bytes(member.size)})")
            counters["copied"] += 1
            counters["bytes"] += member.size
    return counters


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Copy archive members that a TarTurbo diff export marks as "
                    "'only-in-tar' back into the folder.")
    parser.add_argument("report", type=Path,
                        help="diff --report file (.json or .csv)")
    parser.add_argument("--folder", type=Path, default=None,
                        help="folder to restore into (default: the report's folder)")
    parser.add_argument("--archive", type=Path, default=None, metavar="TAR",
                        help="archive to copy from "
                             "(default: the archive named by a JSON report)")
    parser.add_argument("--apply", action="store_true",
                        help="actually copy; without this it is a dry run")
    parser.add_argument("--yes", action="store_true",
                        help="skip the interactive confirmation (for scripts)")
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

    warnings = []
    plan = build_plan(rows, root, warnings.append)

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

    print(f"Report : {args.report}")
    print(f"Mode   : {mode}")
    print(f"Folder : {root}")
    print(f"Archive: {archive_path if archive_path else '(unknown - pass --archive)'}")
    for message in report_warnings:
        print(f"  [WARNING] {message}")
    print(f"Plan   : {len(plan):,} file(s) marked 'only-in-tar'")
    for message in warnings:
        print(f"  [SKIP] {message}")

    if not plan:
        print("Nothing to do.")
        return 0

    if archive_path is None or not archive_path.is_file():
        print("[ERROR] the archive the report points at is missing; "
              "pass --archive TAR", file=sys.stderr)
        return 2

    tty = sys.stdout.isatty()
    last_tick = [0.0]
    bar_shown = [False]

    def report(fraction, done, total, members, rate):
        now = time.monotonic()
        if now - last_tick[0] < (0.5 if tty else 10.0):
            return
        last_tick[0] = now
        line = (f"[scan] {fraction * 100:5.1f}%  {fmt_bytes(done)} / "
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
    print(f"[scan] reading {archive_path} ({fmt_bytes(total_size)}) ...", flush=True)
    started = time.monotonic()
    try:
        chosen, stats = locate_members(archive_path, set(plan), progress=report)
        finish(f"[scan] OK - {stats['members']:,} members, "
               f"{fmt_bytes(stats['bytes'])} read in {time.monotonic() - started:.0f}s")
    except KeyboardInterrupt:
        finish()
        print("\nAborted; nothing was written.")
        return 2
    except (OSError, tarfile.TarError) as exc:
        finish()
        print(f"[ERROR] cannot read the archive: {exc}", file=sys.stderr)
        return 2

    missing = set(plan) - set(chosen)
    for rel in sorted(missing):
        print(f"  [SKIP] {rel}: not found in the archive "
              f"(archive changed since the export?)")

    if len(plan) - len(missing) == 0:
        print("Nothing to do.")
        return 0

    if args.apply and not args.yes:
        interactive = sys.stdin is not None and sys.stdin.isatty()
        if not interactive:
            print("[ERROR] refusing to write in a non-interactive shell without --yes",
                  file=sys.stderr)
            return 2
        stale = drain_console_input()
        if stale:
            print(f"(ignored {stale} keystroke(s) buffered while the tool was busy)")
        try:
            answer = input(f"Type COPY to restore {len(plan) - len(missing):,} file(s): ")
        except (EOFError, KeyboardInterrupt):
            print("\nAborted; nothing was written.")
            return 2
        if answer.strip() != "COPY":
            print("Aborted; nothing was written.")
            return 2

    counters = restore_members(archive_path, plan, chosen, apply=args.apply)
    counters["skipped"] += len(missing)

    verb = "Copied" if args.apply else "Would copy"
    print("-" * 70)
    print(f"{verb} {counters['copied']:,} file(s), "
          f"{fmt_bytes(counters['bytes'])}; skipped {counters['skipped']:,}, "
          f"errors {counters['errors']:,}.")
    if not args.apply:
        print("Dry run only. Add --apply (with --yes for scripts) to copy.")
    return 1 if counters["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
