"""TarTurbo prune adversarial harness.

Tries hard to make tar_turbo_prune.py destroy something it should not:
stale/replaced archives, truncated archives, hostile report rows, symlinks,
directories posing as files, long paths, read-only files, non-interactive
shells, trash inside the folder, ambiguous content-mode notes.

Usage:  py test_prune.py
Self-contained: builds its own archives, folders and reports under
tests/fixtures_prune/. Prints PASS/FAIL per check and exits 1 on any FAIL.
"""
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
from pathlib import Path

BASE = Path(__file__).resolve().parent
REPO = BASE.parent
TT = [sys.executable, str(REPO / "tar_turbo.py")]
PRUNE = [sys.executable, str(REPO / "tar_turbo_prune.py")]
FIX = BASE / "fixtures_prune"

A = b"alpha-content\n"
B = bytes(range(256)) * 4
C = b"see-see-see\n"
E = b""
W = b"semicolon file\n"
KEEP = b"keep me\n"
ONLY = b"only here\n"

BASE_MEMBERS = {
    "a.txt": A, "b.bin": B, "sub/c.txt": C, "empty.txt": E,
    "we;ird.txt": W, "dupe.txt": A,
}

results = []


def check(name, cond, detail=""):
    ok = bool(cond)
    results.append((name, ok, str(detail) if not ok else ""))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else "  |  " + str(detail)[:400]))
    return ok


def sha(data):
    return hashlib.sha256(data).hexdigest()


def run(argv, timeout=180):
    p = subprocess.run(argv, capture_output=True, timeout=timeout,
                       stdin=subprocess.DEVNULL, cwd=str(FIX))
    return (p.returncode,
            p.stdout.decode("utf-8", "replace"),
            p.stderr.decode("utf-8", "replace"))


def wipe(path: Path):
    if not path.exists():
        return

    def onerror(func, target, exc_info):
        try:
            os.chmod(target, 0o666)
            func(target)
        except OSError:
            pass
    shutil.rmtree(path, onerror=onerror)


def scenario(name):
    scn = FIX / name
    wipe(scn)
    scn.mkdir(parents=True)
    return scn


def make_tar(path: Path, members, fmt=tarfile.GNU_FORMAT):
    with tarfile.open(path, "w", format=fmt) as tar:
        for name, data in sorted(members.items()):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = 1600000000
            tar.addfile(info, io.BytesIO(data))
    return path


def build_root(scn, files, subdirs=()):
    root = scn / "folder"
    for rel, data in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    for rel in subdirs:
        (root / rel).mkdir(parents=True, exist_ok=True)
    return root


def identical_folder(scn):
    files = dict(BASE_MEMBERS)
    files["extra/keep.txt"] = KEEP
    files["sub2/only.txt"] = ONLY
    return build_root(scn, files)


def index_and_diff(scn, tar=None, folder=None, report="report.json", extra=()):
    tar = tar or (scn / "backup.tar")
    folder = folder or (scn / "folder")
    rc, out, err = run(TT + ["index", str(tar), "--hash"])
    assert rc == 0, f"index failed: {err}"
    rc, out, err = run(TT + ["diff", str(tar), str(folder),
                             "--report", str(scn / report)] + list(extra))
    return scn / report, rc


def entry_offset(tar_path: Path, member: str):
    conn = sqlite3.connect(str(tar_path) + ".index.db")
    try:
        row = conn.execute("SELECT data_offset FROM entries WHERE norm_path=?",
                           (member,)).fetchone()
        return row[0]
    finally:
        conn.close()


def craft_report(path: Path, tar: Path, root: Path, rows, mode="path"):
    path.write_text(json.dumps({
        "archive": str(tar), "folder": str(root), "mode": mode, "rows": rows,
    }), encoding="utf-8")
    return path


def exists_longsafe(path: Path):
    text = str(path)
    if os.name == "nt" and len(text) >= 250:
        text = "\\\\?\\" + os.path.abspath(text)
    return os.path.exists(text)


def make_long_file(root: Path, data):
    part, name = "l" * 40, "f" * 40 + ".txt"
    current = root
    for _ in range(6):
        current = current / part
        os.mkdir("\\\\?\\" + str(current))
    target = current / name
    with open("\\\\?\\" + str(target), "wb") as fp:
        fp.write(data)
    return "/".join([part] * 6 + [name]), target


wipe(FIX)
FIX.mkdir(parents=True)

# ================================================================= S1 happy ==
scn = scenario("happy")
tar = make_tar(scn / "backup.tar", BASE_MEMBERS)
root = identical_folder(scn)
report, _ = index_and_diff(scn, tar, root)
counts = json.loads(report.read_text(encoding="utf-8"))["counts"]
check("S1 diff report: 6 same, 2 only-folder",
      counts.get("same") == 6 and counts.get("only-in-folder") == 2, counts)
check("S1 report carries archive + warnings fields",
      "archive" in json.loads(report.read_text(encoding="utf-8"))
      and "warnings" in json.loads(report.read_text(encoding="utf-8")))

rc, out, err = run(PRUNE + [str(report)])
check("S1 dry run: rc 0, 6 WOULD DELETE, archive verified",
      rc == 0 and out.count("WOULD DELETE") == 6 and "(verified)" in out
      and "Dry run only" in out, (rc, out[-400:], err[-200:]))
check("S1 dry run deletes nothing",
      all((root / f).is_file() for f in
          list(BASE_MEMBERS) + ["extra/keep.txt", "sub2/only.txt"]))

rc, out, err = run(PRUNE + [str(report), "--apply", "--yes"])
check("S1 apply: rc 0, 6 DELETE lines",
      rc == 0 and out.count("[DELETE]") == 6 and "Deleted 6 file(s)" in out,
      (rc, out[-400:], err[-200:]))
check("S1 apply: only archived-identical files gone",
      not any((root / f).exists() for f in BASE_MEMBERS)
      and (root / "extra/keep.txt").is_file()
      and (root / "sub2/only.txt").is_file()
      and root.is_dir())

# ============================================================= S2 stale tar ==
scn = scenario("stale")
tar = make_tar(scn / "backup.tar", BASE_MEMBERS)
root = identical_folder(scn)
report, _ = index_and_diff(scn, tar, root)
off = entry_offset(tar, "a.txt")
raw = bytearray(tar.read_bytes())
raw[off + 5] ^= 0xFF                     # same-size silent corruption
tar.write_bytes(bytes(raw))

rc, out, err = run(PRUNE + [str(report), "--apply", "--yes"])
check("S2 replaced archive: rc 0, a.txt refused",
      rc == 0 and "no longer present in the archive" in out
      and "[DELETE] a.txt" not in out, (rc, out[-500:], err[-200:]))
check("S2 replaced archive: a.txt intact, others pruned",
      (root / "a.txt").read_bytes() == A
      and not (root / "b.bin").exists() and not (root / "dupe.txt").exists())

# ======================================================== S3 missing archive ==
scn = scenario("missing")
tar = make_tar(scn / "backup.tar", BASE_MEMBERS)
root = identical_folder(scn)
report, _ = index_and_diff(scn, tar, root)
os.replace(tar, scn / "backup.tar.bak")

rc, out, err = run(PRUNE + [str(report), "--apply", "--yes"])
check("S3 missing archive: apply refused rc 2",
      rc == 2 and "refusing" in (out + err).lower(), (rc, err[-300:]))
check("S3 missing archive: nothing deleted",
      all((root / f).is_file() for f in BASE_MEMBERS))

rc, out, err = run(PRUNE + [str(report)])
check("S3 missing archive: dry run ok but NOT verified",
      rc == 0 and "NOT verified" in out, (rc, out[-300:], err[-200:]))

rc, out, err = run(PRUNE + [str(report), "--apply", "--yes", "--trust-report"])
check("S3 --trust-report escape hatch works",
      rc == 0 and out.count("[DELETE]") == 6, (rc, out[-300:], err[-200:]))

# =================================================================== S4 csv ==
scn = scenario("csv")
tar = make_tar(scn / "backup.tar", BASE_MEMBERS)
root = identical_folder(scn)
report, _ = index_and_diff(scn, tar, root, report="report.csv")

rc, out, err = run(PRUNE + [str(report)])
check("S4 csv without --folder: rc 2", rc == 2, (rc, err[-200:]))

rc, out, err = run(PRUNE + [str(report), "--folder", str(root)])
check("S4 csv dry run works with --folder",
      rc == 0 and out.count("WOULD DELETE") == 6, (rc, out[-300:], err[-200:]))

rc, out, err = run(PRUNE + [str(report), "--folder", str(root),
                             "--apply", "--yes"])
check("S4 csv apply without archive: refused rc 2",
      rc == 2 and all((root / f).is_file() for f in BASE_MEMBERS),
      (rc, err[-300:]))

rc, out, err = run(PRUNE + [str(report), "--folder", str(root),
                             "--apply", "--yes", "--archive", str(tar)])
check("S4 csv apply with --archive works",
      rc == 0 and out.count("[DELETE]") == 6
      and not any((root / f).exists() for f in BASE_MEMBERS),
      (rc, out[-300:], err[-200:]))

# ================================================== S5 changed since export ==
scn = scenario("changed")
tar = make_tar(scn / "backup.tar", BASE_MEMBERS)
root = identical_folder(scn)
report, _ = index_and_diff(scn, tar, root)
mutated = bytearray(B)                    # same size, different content
mutated[0] ^= 0xFF
(root / "b.bin").write_bytes(bytes(mutated))

rc, out, err = run(PRUNE + [str(report), "--apply", "--yes"])
check("S5 same-size edit: skipped as content changed",
      rc == 0 and "content changed" in out and "[DELETE] b.bin" not in out
      and (root / "b.bin").read_bytes() == bytes(mutated)
      and not (root / "a.txt").exists(), (rc, out[-400:], err[-200:]))

(root / "b.bin").write_bytes(B + b"X")   # now a size change
rc, out, err = run(PRUNE + [str(report), "--apply", "--yes"])
check("S5 size change: skipped as size changed",
      rc == 0 and "size changed" in out
      and (root / "b.bin").read_bytes() == B + b"X", (rc, out[-300:]))

# ======================================================== S6 hostile report ==
scn = scenario("hostile")
tar = make_tar(scn / "backup.tar", BASE_MEMBERS)
outside_prey = scn / "outside_prey.txt"
outside_prey.write_bytes(A)
root = build_root(scn, {"a.txt": A, "conflicted.txt": A,
                        "sub/x": A, "we;ird.txt": W},
                  subdirs=("empty.txt", "dirrow"))
rows = [
    {"status": "same", "path": "a.txt", "folder_sha256": sha(A), "folder_size": len(A)},
    {"status": "same", "path": "we;ird.txt", "folder_sha256": sha(W), "folder_size": len(W)},
    {"status": "same", "path": "empty.txt", "folder_sha256": sha(E), "folder_size": len(E)},
    {"status": "same", "path": "../outside_prey.txt", "folder_sha256": sha(A), "folder_size": len(A)},
    {"status": "same", "path": "C:/Windows/whatever.txt", "folder_sha256": sha(A), "folder_size": len(A)},
    {"status": "same", "path": "/etc/passwd", "folder_sha256": sha(A), "folder_size": len(A)},
    {"status": "same", "path": "sub/x:ads", "folder_sha256": sha(A), "folder_size": len(A)},
    {"status": "same", "path": "con", "folder_sha256": sha(A), "folder_size": len(A)},
    {"status": "same", "path": "trail.txt.", "folder_sha256": sha(A), "folder_size": len(A)},
    {"status": "same", "path": "dotdot/../../escape.txt", "folder_sha256": sha(A), "folder_size": len(A)},
    {"status": "same", "path": "conflicted.txt", "folder_sha256": sha(A), "folder_size": len(A)},
    {"status": "same", "path": "conflicted.txt", "folder_sha256": sha(B), "folder_size": len(B)},
    {"status": "same", "path": "bad.txt", "folder_sha256": "deadbeef", "folder_size": 4},
    {"status": "different", "path": "a.txt", "folder_sha256": sha(A), "folder_size": len(A)},
    "not-a-row",
]
report = craft_report(scn / "report.json", tar, root, rows)
rc, out, err = run(PRUNE + [str(report), "--apply", "--yes"])
check("S6 hostile rows: rc 0, only the honest rows delete",
      rc == 0 and out.count("[DELETE]") == 2
      and not (root / "a.txt").exists()
      and not (root / "we;ird.txt").exists(), (rc, out[-600:], err[-200:]))
check("S6 hostile rows: every trap survives",
      outside_prey.read_bytes() == A
      and (root / "conflicted.txt").is_file()
      and (root / "sub/x").read_bytes() == A
      and (root / "empty.txt").is_dir()
      and "unusable path" in out and "conflicting hashes" in out
      and "not a regular file" in out and "no full SHA-256" in out
      and "malformed report entry" in out, out[-600:])

# ================================================ S7 non-interactive shell ==
scn = scenario("interactive")
tar = make_tar(scn / "backup.tar", BASE_MEMBERS)
root = identical_folder(scn)
report, _ = index_and_diff(scn, tar, root)
rc, out, err = run(PRUNE + [str(report), "--apply"])
check("S7 --apply without --yes and no console: aborted rc 2",
      rc == 2 and ("Aborted" in out or "non-interactive" in (out + err))
      and all((root / f).is_file() for f in BASE_MEMBERS), (rc, err[-300:]))

# ================================================================= S8 trash ==
scn = scenario("trash")
tar = make_tar(scn / "backup.tar", BASE_MEMBERS)
root = identical_folder(scn)
report, _ = index_and_diff(scn, tar, root)
trash = scn / "trash"
rc, out, err = run(PRUNE + [str(report), "--apply", "--yes", "--trash", str(trash)])
check("S8 trash: files moved, not deleted",
      rc == 0 and (trash / "a.txt").read_bytes() == A
      and (trash / "sub/c.txt").read_bytes() == C
      and not (root / "a.txt").exists()
      and (root / "extra/keep.txt").is_file(), (rc, out[-300:], err[-200:]))

(root / "a.txt").write_bytes(A)          # restore one, run again
rc, out, err = run(PRUNE + [str(report), "--apply", "--yes", "--trash", str(trash)])
check("S8 trash collision: suffix .1, no overwrite",
      rc == 0 and (trash / "a.txt").read_bytes() == A
      and (trash / "a.txt.1").read_bytes() == A, (rc, out[-300:], err[-200:]))

rc, out, err = run(PRUNE + [str(report), "--trash", str(root)])
check("S8 trash == root: refused rc 2", rc == 2, (rc, err[-200:]))
rc, out, err = run(PRUNE + [str(report), "--trash", str(root / "sub")])
check("S8 trash inside root: refused rc 2", rc == 2, (rc, err[-200:]))

# ==================================================== S9 empty-dir pruning ==
scn = scenario("prunedirs")
members = dict(BASE_MEMBERS)
members["empty_after/x.txt"] = b"xxx\n"
tar = make_tar(scn / "backup.tar", members)
root = build_root(scn, {**members, "keepdir/keep.txt": KEEP})
report, _ = index_and_diff(scn, tar, root)
rc, out, err = run(PRUNE + [str(report), "--prune-empty-dirs"])
check("S9 dry run preview: 7 would delete, 2 empty folders",
      rc == 0 and out.count("WOULD DELETE") == 7
      and "Would remove 2 empty folder(s)" in out
      and (root / "sub").is_dir(), (rc, out[-400:], err[-200:]))
rc, out, err = run(PRUNE + [str(report), "--apply", "--yes",
                            "--prune-empty-dirs"])
check("S9 apply: empty dirs pruned, kept dirs intact",
      rc == 0 and not (root / "sub").exists()
      and not (root / "empty_after").exists()
      and (root / "keepdir/keep.txt").is_file() and root.is_dir(),
      (rc, out[-400:], err[-200:]))

# ========================================================= S10 content mode ==
scn = scenario("content")
tar = make_tar(scn / "backup.tar",
               {"one.txt": b"content-one\n", "two.txt": b"content-two\n"})
files = {f"c{i}.txt": b"content-one\n" for i in (1, 2, 3)}
files.update({f"d{i}.txt": b"content-two\n" for i in (1, 2, 3, 4)})
root = build_root(scn, files)
report, _ = index_and_diff(scn, tar, root, extra=["--mode", "content"])
rows = json.loads(report.read_text(encoding="utf-8"))["rows"]
notes = [r["note"] for r in rows if r["status"] == "same"]
check("S10 content diff: 3-way note and (+1 more) note present",
      any(n == "matched: c1.txt; c2.txt; c3.txt" for n in notes)
      and any("(+1 more)" in n for n in notes), notes)
rc, out, err = run(PRUNE + [str(report), "--apply", "--yes"])
check("S10 content prune: 3-way match deleted, (+N more) refused",
      rc == 0 and not any((root / f"c{i}.txt").exists() for i in (1, 2, 3))
      and all((root / f"d{i}.txt").is_file() for i in (1, 2, 3, 4))
      and "hides extra matches" in out, (rc, out[-400:], err[-200:]))

# ================================================ S11 semicolon in content ==
scn = scenario("semicolon")
members = {"s.txt": b"semi\n", "t.txt": b"semi2\n", "y.txt": b"semi3\n"}
tar = make_tar(scn / "backup.tar", members)
root = build_root(scn, {
    "ok.txt": b"semi\n",
    "we;ird.txt": b"semi\n",        # ';' without space: parses back losslessly
    "trap; two.txt": b"semi2\n",    # '; ' inside: splits into two missing paths
    "x ;y": b"semi3\n",             # round-trip mismatch: refused as ambiguous
})
report, _ = index_and_diff(scn, tar, root, extra=["--mode", "content"])
rc, out, err = run(PRUNE + [str(report), "--apply", "--yes"])
check("S11 content notes: ';' names refused, nothing wrongly deleted",
      rc == 0 and "ambiguous" in out and out.count("[DELETE]") == 0
      and (root / "ok.txt").is_file() and (root / "we;ird.txt").is_file()
      and (root / "trap; two.txt").is_file() and (root / "x ;y").is_file(),
      (rc, out[-500:], err[-200:]))

# =========================================================== S12 long path ==
scn = scenario("longpath")
LONGDATA = b"long-path-file\n"
root = scn / "folder"
root.mkdir()
(root / "deep.txt").write_bytes(LONGDATA)
rel, target = make_long_file(root, LONGDATA)
tar = make_tar(scn / "backup.tar", {"deep.txt": LONGDATA, rel: LONGDATA},
               fmt=tarfile.PAX_FORMAT)
report = craft_report(scn / "report.json", tar, root, [
    {"status": "same", "path": rel, "folder_sha256": sha(LONGDATA),
     "folder_size": len(LONGDATA)},
    {"status": "same", "path": "deep.txt", "folder_sha256": sha(LONGDATA),
     "folder_size": len(LONGDATA)},
])
rc, out, err = run(PRUNE + [str(report)])
check("S12 long path dry run: seen, not 'missing'",
      rc == 0 and out.count("WOULD DELETE") == 2
      and "missing" not in out, (rc, out[-400:], err[-200:]))
rc, out, err = run(PRUNE + [str(report), "--apply", "--yes"])
check("S12 long path apply: really deleted",
      rc == 0 and not exists_longsafe(target)
      and not (root / "deep.txt").exists(), (rc, out[-400:], err[-200:]))

# =========================================================== S13 read-only ==
scn = scenario("readonly")
tar = make_tar(scn / "backup.tar", BASE_MEMBERS)
root = identical_folder(scn)
report, _ = index_and_diff(scn, tar, root)
os.chmod(root / "b.bin", 0o444)
rc, out, err = run(PRUNE + [str(report), "--apply", "--yes"])
check("S13 read-only file: error, file kept, rc 1",
      rc == 1 and "[ERR" in out and (root / "b.bin").is_file()
      and not (root / "a.txt").exists(), (rc, out[-400:], err[-200:]))

# ======================================================= S14 truncated tar ==
scn = scenario("truncated")
tar = make_tar(scn / "backup.tar", BASE_MEMBERS)
root = identical_folder(scn)
rc, out, err = run(TT + ["index", str(tar), "--hash"])
tar.write_bytes(tar.read_bytes()[:-100])   # padding-only loss: bytes all safe
rc, out, err = run(TT + ["diff", str(tar), str(root),
                         "--report", str(scn / "report.json")])
report = scn / "report.json"
rc, out, err = run(PRUNE + [str(report)])
check("S14 truncated archive: warning surfaces in dry run",
      rc == 0 and "[WARNING]" in out and "stale" in out, (rc, out[-400:], err[-200:]))
rc, out, err = run(PRUNE + [str(report), "--apply", "--yes"])
check("S14 truncated archive: intact members verified and pruned",
      rc == 0 and out.count("[DELETE]") == 6
      and not any((root / f).exists() for f in BASE_MEMBERS),
      (rc, out[-400:], err[-200:]))

# ===================================================== S15 folder override ==
scn = scenario("override")
tar = make_tar(scn / "backup.tar", BASE_MEMBERS)
root_a = identical_folder(scn)
report, _ = index_and_diff(scn, tar, root_a)
root_b = build_root(scn / "elsewhere", dict(BASE_MEMBERS))
rc, out, err = run(PRUNE + [str(report), "--folder", str(root_b),
                            "--apply", "--yes"])
check("S15 --folder override: prunes the named folder",
      rc == 0 and not any((root_b / f).exists() for f in BASE_MEMBERS)
      and all((root_a / f).is_file() for f in BASE_MEMBERS),
      (rc, out[-300:], err[-200:]))
rc, out, err = run(PRUNE + [str(report), "--folder", str(scn / "nope")])
check("S15 missing --folder: rc 2", rc == 2, (rc, err[-200:]))

# ======================================================= S16/S17 bad input ==
scn = scenario("badin")
(scn / "empty.json").write_text(json.dumps(
    {"archive": "", "folder": str(scn), "mode": "path", "rows": []}),
    encoding="utf-8")
rc, out, err = run(PRUNE + [str(scn / "empty.json")])
check("S16 empty report: Nothing to do, rc 0",
      rc == 0 and "Nothing to do" in out, (rc, out[-200:]))
(scn / "broken.json").write_text("{not json", encoding="utf-8")
rc, out, err = run(PRUNE + [str(scn / "broken.json")])
check("S17 broken JSON: rc 2", rc == 2, (rc, err[-200:]))
(scn / "report.xml").write_text("<rows/>", encoding="utf-8")
rc, out, err = run(PRUNE + [str(scn / "report.xml")])
check("S17 wrong suffix: rc 2", rc == 2, (rc, err[-200:]))

# ============================================================= S18 symlink ==
try:
    scn = scenario("symlink")
    tar = make_tar(scn / "backup.tar", BASE_MEMBERS)
    victim = scn / "victim.txt"
    victim.write_bytes(A)
    root = build_root(scn, {"a.txt": A})
    os.symlink(victim, root / "link.txt")
    report = craft_report(scn / "report.json", tar, root, [
        {"status": "same", "path": "a.txt", "folder_sha256": sha(A), "folder_size": len(A)},
        {"status": "same", "path": "link.txt", "folder_sha256": sha(A), "folder_size": len(A)},
    ])
    rc, out, err = run(PRUNE + [str(report), "--apply", "--yes"])
    check("S18 symlink row: refused, target untouched",
          rc == 0 and ("outside the folder root" in out or "symlink" in out)
          and (root / "link.txt").is_symlink()
          and victim.read_bytes() == A and not (root / "a.txt").exists(),
          (rc, out[-400:], err[-200:]))
except OSError as exc:
    print(f"SKIP S18 symlink (no privilege on this host: {exc})")

# ================================================================= summary ==
fails = [r for r in results if not r[1]]
print(f"\n{len(results) - len(fails)}/{len(results)} checks passed, {len(fails)} failed.")
if fails:
    for name, _, detail in fails:
        print(f"  FAIL {name}")
    sys.exit(1)
print("ALL CHECKS PASSED")
