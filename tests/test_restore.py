"""TarTurbo restore adversarial harness.

Builds tar+report fixtures under tests/fixtures_restore/ and checks that
tar_turbo_restore.py copies only-in-tar members without ever overwriting,
escaping the folder or trusting a stale archive.

Usage:  py test_restore.py
Self-contained; exits 1 on any FAIL.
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
RESTORE = [sys.executable, str(REPO / "tar_turbo_restore.py")]
FIX = BASE / "fixtures_restore"

A = b"alpha-content\n"
B = bytes(range(256)) * 4
C = b"see-see-see\n"
E = b""
KEEP = b"keep me\n"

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


def make_tar_dupes(path: Path, pairs, fmt=tarfile.GNU_FORMAT):
    with tarfile.open(path, "w", format=fmt) as tar:
        for name, data in pairs:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = 1600000000
            tar.addfile(info, io.BytesIO(data))
    return path


def build_root(scn, files=None):
    root = scn / "folder"
    root.mkdir(parents=True, exist_ok=True)
    for rel, data in (files or {}).items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return root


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


wipe(FIX)
FIX.mkdir(parents=True)

# ================================================================== R1 happy ==
scn = scenario("happy")
members = {"a.txt": A, "b.bin": B, "sub/c.txt": C, "empty.txt": E,
           "deep/a/b/c.txt": b"deep\n"}
tar = make_tar(scn / "backup.tar", members)
root = build_root(scn, {"b.bin": B, "extra/keep.txt": KEEP})
report, _ = index_and_diff(scn, tar, root)
data = json.loads(report.read_text(encoding="utf-8"))
check("R1 report: 4 only-in-tar, 1 same",
      data["counts"].get("only-in-tar") == 4 and data["counts"].get("same") == 1,
      data["counts"])

rc, out, err = run(RESTORE + [str(report)])
check("R1 dry run: rc 0, 4 WOULD COPY, nothing written",
      rc == 0 and out.count("WOULD COPY") == 4
      and "Dry run only" in out
      and not any((root / n).exists() for n in
                  ("a.txt", "sub/c.txt", "empty.txt", "deep/a/b/c.txt")),
      (rc, out[-400:], err[-200:]))

rc, out, err = run(RESTORE + [str(report), "--apply", "--yes"])
check("R1 apply: rc 0, 4 copied",
      rc == 0 and out.count("[COPY]") == 4 and "Copied 4 file(s)" in out,
      (rc, out[-400:], err[-200:]))
check("R1 apply: bytes and mtime exact",
      (root / "a.txt").read_bytes() == A
      and (root / "sub/c.txt").read_bytes() == C
      and (root / "empty.txt").read_bytes() == E
      and (root / "deep/a/b/c.txt").read_bytes() == b"deep\n"
      and int((root / "a.txt").stat().st_mtime) == 1600000000,
      [(root / n).exists() for n in ("a.txt", "sub/c.txt", "empty.txt")])
check("R1 apply: existing files untouched",
      (root / "b.bin").read_bytes() == B and (root / "extra/keep.txt").read_bytes() == KEEP)

# ============================================================ R2 no overwrite ==
scn = scenario("overwrite")
tar = make_tar(scn / "backup.tar", {"a.txt": A, "b.bin": B, "empty.txt": E})
root = build_root(scn, {"placeholder.txt": b"x\n"})
report, _ = index_and_diff(scn, tar, root)
(root / "a.txt").mkdir()                       # directory squatting the path
(root / "empty.txt").write_bytes(b"trap data")  # file squatting the path
rc, out, err = run(RESTORE + [str(report), "--apply", "--yes"])
check("R2 existing dir/file never overwritten",
      rc == 0 and (root / "a.txt").is_dir()
      and (root / "empty.txt").read_bytes() == b"trap data"
      and (root / "b.bin").read_bytes() == B
      and out.count("already exists") == 2, (rc, out[-400:], err[-200:]))

# ============================================================= R3 stale tar ==
scn = scenario("stale")
tar = make_tar(scn / "backup.tar", {"a.txt": A, "b.bin": B})
root = build_root(scn)
report, _ = index_and_diff(scn, tar, root)
off = entry_offset(tar, "a.txt")
raw = bytearray(tar.read_bytes())
raw[off + 3] ^= 0xFF                     # same-size silent corruption
tar.write_bytes(bytes(raw))
rc, out, err = run(RESTORE + [str(report), "--apply", "--yes"])
check("R3 changed member: refused, others copied, rc 1",
      rc == 1 and "changed since the export" in out
      and not (root / "a.txt").exists()
      and (root / "b.bin").read_bytes() == B, (rc, out[-400:], err[-200:]))

# ========================================================= R4 hostile report ==
scn = scenario("hostile")
tar = make_tar(scn / "backup.tar", {"ok.txt": A})
root = build_root(scn)
outside = scn / "outside_marker.txt"
outside.write_bytes(b"untouched\n")
rows = [
    {"status": "only-in-tar", "path": "ok.txt", "tar_sha256": sha(A),
     "tar_size": len(A)},
    {"status": "only-in-tar", "path": "../evil.txt", "tar_sha256": sha(A),
     "tar_size": len(A)},
    {"status": "only-in-tar", "path": "C:/Windows/evil.txt", "tar_sha256": sha(A),
     "tar_size": len(A)},
    {"status": "only-in-tar", "path": "/abs.txt", "tar_sha256": sha(A),
     "tar_size": len(A)},
    {"status": "only-in-tar", "path": "sub/x:ads", "tar_sha256": sha(A),
     "tar_size": len(A)},
    {"status": "only-in-tar", "path": "con", "tar_sha256": sha(A),
     "tar_size": len(A)},
    {"status": "only-in-tar", "path": "trail.txt.", "tar_sha256": sha(A),
     "tar_size": len(A)},
    {"status": "only-in-tar", "path": "dotdot/../../x.txt", "tar_sha256": sha(A),
     "tar_size": len(A)},
    {"status": "same", "path": "ok.txt", "tar_sha256": sha(A), "tar_size": len(A)},
    "not-a-row",
]
report = craft_report(scn / "report.json", tar, root, rows)
rc, out, err = run(RESTORE + [str(report), "--apply", "--yes"])
check("R4 hostile rows refused, honest row copies",
      rc == 0 and (root / "ok.txt").read_bytes() == A
      and outside.read_bytes() == b"untouched\n"
      and not (scn / "evil.txt").exists()
      and "unusable path" in out and "malformed report entry" in out,
      (rc, out[-500:], err[-200:]))

# ================================================================== R5 csv ==
scn = scenario("csv")
tar = make_tar(scn / "backup.tar", {"a.txt": A, "sub/c.txt": C})
root = build_root(scn)
report, _ = index_and_diff(scn, tar, root, report="report.csv")
rc, out, err = run(RESTORE + [str(report), "--folder", str(root)])
check("R5 csv without --archive: rc 2", rc == 2, (rc, err[-200:]))
rc, out, err = run(RESTORE + [str(report), "--folder", str(root),
                              "--archive", str(tar), "--apply", "--yes"])
check("R5 csv with --archive copies",
      rc == 0 and (root / "a.txt").read_bytes() == A
      and (root / "sub/c.txt").read_bytes() == C, (rc, out[-300:], err[-200:]))

# ======================================================= R6 missing archive ==
scn = scenario("missing")
tar = make_tar(scn / "backup.tar", {"a.txt": A})
root = build_root(scn)
report, _ = index_and_diff(scn, tar, root)
os.replace(tar, scn / "backup.tar.bak")
rc, out, err = run(RESTORE + [str(report)])
check("R6 missing archive: rc 2, nothing written",
      rc == 2 and not (root / "a.txt").exists(), (rc, err[-300:]))

# ======================================================== R7 noninteractive ==
scn = scenario("interactive")
tar = make_tar(scn / "backup.tar", {"a.txt": A})
root = build_root(scn)
report, _ = index_and_diff(scn, tar, root)
rc, out, err = run(RESTORE + [str(report), "--apply"])
check("R7 --apply without --yes and no console: aborted rc 2",
      rc == 2 and ("Aborted" in out or "non-interactive" in (out + err))
      and not (root / "a.txt").exists(), (rc, out[-300:], err[-200:]))

# =========================================================== R8 duplicates ==
scn = scenario("dup")
tar = make_tar_dupes(scn / "backup.tar",
                     [("dup.txt", b"version one\n"), ("dup.txt", b"version two!\n")])
root = build_root(scn)
report, _ = index_and_diff(scn, tar, root)
rc, out, err = run(RESTORE + [str(report), "--apply", "--yes"])
check("R8 duplicate members: last version wins",
      rc == 0 and (root / "dup.txt").read_bytes() == b"version two!\n",
      (rc, out[-300:], err[-200:]))

# ============================================================= R9 long path ==
scn = scenario("longpath")
part, leaf = "l" * 40, "f" * 40 + ".txt"
long_rel = "/".join([part] * 6 + [leaf])
LONGDATA = b"long-path-data\n"
tar = make_tar(scn / "backup.tar", {long_rel: LONGDATA}, fmt=tarfile.PAX_FORMAT)
root = build_root(scn)
report, _ = index_and_diff(scn, tar, root)
rc, out, err = run(RESTORE + [str(report), "--apply", "--yes"])
target = root / Path(*long_rel.split("/"))
check("R9 long path restored",
      rc == 0 and exists_longsafe(target)
      and open("\\\\?\\" + str(target), "rb").read() == LONGDATA,
      (rc, out[-300:], err[-200:]))

# ======================================================== R10 content mode ==
scn = scenario("content")
tar = make_tar(scn / "backup.tar",
               {"one.txt": b"content-one\n", "two.txt": b"content-two\n"})
root = build_root(scn, {"c1.txt": b"content-one\n"})   # c1 matches one.txt
report, _ = index_and_diff(scn, tar, root, extra=["--mode", "content"])
rc, out, err = run(RESTORE + [str(report), "--apply", "--yes"])
check("R10 content mode: only-in-tar member restored at its tar path",
      rc == 0 and (root / "two.txt").read_bytes() == b"content-two\n"
      and not (root / "one.txt").exists(), (rc, out[-400:], err[-200:]))

# ========================================================= R11 unverified ==
scn = scenario("nohash")
tar = make_tar(scn / "backup.tar", {"z.txt": E})
root = build_root(scn)
report = craft_report(scn / "report.json", tar, root, [
    {"status": "only-in-tar", "path": "z.txt", "tar_size": 0},
])
rc, out, err = run(RESTORE + [str(report), "--apply", "--yes"])
check("R11 row without SHA: copied with a warning",
      rc == 0 and (root / "z.txt").is_file()
      and (root / "z.txt").stat().st_size == 0
      and "unverified" in out, (rc, out[-300:], err[-200:]))

# ==================================================== R12 symlinked escape ==
try:
    scn = scenario("symlink")
    tar = make_tar(scn / "backup.tar", {"link/x.txt": b"evil\n"})
    outside = scn / "outside"
    outside.mkdir()
    root = build_root(scn)
    os.symlink(outside, root / "link")
    report, _ = index_and_diff(scn, tar, root)
    rc, out, err = run(RESTORE + [str(report), "--apply", "--yes"])
    check("R12 symlinked destination dir: refused, nothing escapes",
          rc == 0 and not (outside / "x.txt").exists()
          and ("outside the folder root" in out or "already exists" in out),
          (rc, out[-400:], err[-200:]))
except OSError as exc:
    print(f"SKIP R12 symlink (no privilege on this host: {exc})")

# ================================================================= summary ==
fails = [r for r in results if not r[1]]
print(f"\n{len(results) - len(fails)}/{len(results)} checks passed, {len(fails)} failed.")
if fails:
    for name, _, detail in fails:
        print(f"  FAIL {name}")
    sys.exit(1)
print("ALL CHECKS PASSED")
