"""TarTurbo end-to-end CLI harness.

Usage:  py test_cli.py [TARGET ...]
TARGET defaults to this repo's tar_turbo.py, run with the current interpreter.
(e.g.  py test_cli.py dist/TarTurbo.exe)

Run make_fixtures.py first. Prints PASS/FAIL per check and exits 1 on any FAIL.
"""
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
REPO = BASE.parent
FIX = BASE / "fixtures"
GNU = str(FIX / "gnu.tar")

# Default target: the checked-out tar_turbo.py, run by this same interpreter.
# Pass an explicit path (e.g. dist/TarTurbo.exe) to test a frozen build instead.
DEFAULT = [sys.executable, str(REPO / "tar_turbo.py")]
TARGET = sys.argv[1:] or DEFAULT

LONG_NAME = "long/" + "x" * 120 + ".txt"
UNAME = "unicode/h\u00e9llo-\u65e5\u672c\u8a9e-\u0444\u0430\u0439\u043b.txt"
EXPECTED_FILES = {
    "docs/readme.txt", "docs/manual.pdf", "docs/notes/inner.txt", "media/photo.bin",
    "big.bin", "empty.txt", "exact512.bin", "exact1024.bin", UNAME,
    "spaces/with space.txt", "deep/a/b/c/d/e/f/leaf.txt", LONG_NAME,
}

results = []


def check(name, cond, detail=""):
    ok = bool(cond)
    results.append((name, ok, str(detail) if not ok else ""))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else "  |  " + str(detail)[:400]))


def run(*args, timeout=180):
    argv = TARGET + [str(a) for a in args]
    p = subprocess.run(argv, capture_output=True, timeout=timeout, cwd=str(FIX))
    return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")


def db_of(tar_name):
    return FIX / f"{tar_name}.index.db"


def q(db_path, sql, params=()):
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def norm_file_set(db_path):
    rows = q(db_path, "SELECT norm_path FROM entries WHERE entry_type = 'file'")
    return {r[0] for r in rows}


# ---------------------------------------------------------------- basics ----
rc, out, err = run("--version")
check("version: rc 0 + name", rc == 0 and "TarTurbo" in out, (rc, out, err))

for cmd in ("index", "ls", "search", "stats", "diff", "verify", "extract", "open", "gui"):
    rc, out, err = run(cmd, "--help")
    check(f"help {cmd}", rc == 0 and "usage" in out.lower(), (rc, err[:200]))

rc, out, err = run("definitely-not-a-command")
check("unknown command -> rc 2", rc == 2, (rc, err[:200]))

# ---------------------------------------------------------------- index -----
rc, out, err = run("index", GNU, "--hash", "--csv")
db = db_of("gnu.tar")
csv_path = FIX / "gnu.tar.index.csv"
check("index gnu --hash --csv: rc 0", rc == 0 and "SUCCESS" in out, (rc, out[-300:], err[-300:]))
check("index gnu: db + csv created", db.is_file() and csv_path.is_file())
check("index gnu: 20 entries / 12 files",
      q(db, "SELECT COUNT(*) FROM entries")[0][0] == 20
      and q(db, "SELECT COUNT(*) FROM entries WHERE entry_type='file'")[0][0] == 12,
      q(db, "SELECT entry_type, COUNT(*) FROM entries GROUP BY entry_type"))
check("index gnu: 12 stored hashes",
      q(db, "SELECT COUNT(*) FROM entries WHERE sha256 IS NOT NULL AND sha256 != ''")[0][0] == 12)
check("index gnu: db file set matches fixture",
      norm_file_set(db) == EXPECTED_FILES,
      norm_file_set(db) ^ EXPECTED_FILES)
meta = dict(q(db, "SELECT key, value FROM meta"))
check("index gnu: meta archive_size", int(meta.get("archive_size", "0"))
      == (FIX / "gnu.tar").stat().st_size, meta)

# pax format (pax headers must be skipped transparently)
rc, out, err = run("index", str(FIX / "pax.tar"))
pdb = db_of("pax.tar")
check("index pax: rc 0, same 20 entries, same file set",
      rc == 0 and q(pdb, "SELECT COUNT(*) FROM entries")[0][0] == 20
      and norm_file_set(pdb) == EXPECTED_FILES, (rc, err[-200:]))

# bsdtar-made tar (only if the tool exists)
if (FIX / "bsdtar.tar").is_file():
    rc, out, err = run("index", str(FIX / "bsdtar.tar"))
    bdb = db_of("bsdtar.tar")
    check("index bsdtar: same file set", rc == 0 and norm_file_set(bdb) == EXPECTED_FILES,
          (rc, err[-200:], norm_file_set(bdb) ^ EXPECTED_FILES if bdb.is_file() else "no db"))
else:
    print("SKIP index bsdtar (no bsdtar on this host)")

# duplicate paths: last entry wins
rc, out, err = run("index", str(FIX / "dup.tar"))
dd = db_of("dup.tar")
check("index dup: 3 entries", rc == 0 and q(dd, "SELECT COUNT(*) FROM entries")[0][0] == 3,
      (rc, err[-200:]))

# empty archive
rc, out, err = run("index", str(FIX / "empty.tar"))
check("index empty tar: rc 0, 0 entries", rc == 0 and "Indexed 0 entries" in out, (rc, out, err))

# concatenated archives
rc, out, err = run("index", str(FIX / "concat.tar"))
cdb = db_of("concat.tar")
check("index concat (no flag): 1 entry + trailing warning",
      rc == 0 and q(cdb, "SELECT COUNT(*) FROM entries")[0][0] == 1
      and ("--ignore-zeros" in err or "concatenated" in err), (rc, err[-300:]))
rc, out, err = run("index", str(FIX / "concat.tar"), "--ignore-zeros")
check("index concat --ignore-zeros: 2 entries",
      rc == 0 and q(cdb, "SELECT COUNT(*) FROM entries")[0][0] == 2, (rc, err[-200:]))

# compressed input must be rejected politely
rc, out, err = run("index", str(FIX / "fake.tar.gz"))
check("index .tar.gz: rc 1, friendly, no traceback",
      rc == 1 and "uncompressed" in (out + err) and "Traceback" not in err, (rc, err[-300:]))

# missing archive file
rc, out, err = run("index", str(FIX / "nope.tar"))
check("index missing archive: rc 1, friendly", rc == 1 and "Archive not found" in err
      and "Traceback" not in err, (rc, err[-200:]))

# ---------------------------------------------------------------- ls --------
rc, out, err = run("ls", GNU)
check("ls root: dirs and files visible",
      rc == 0 and "docs/" in out and "media/" in out and "big.bin" in out
      and "item(s) in /" in out, (rc, out[-400:], err[-200:]))
rc, out, err = run("ls", GNU, "docs")
check("ls docs: children only",
      rc == 0 and "readme.txt" in out and "manual.pdf" in out and "notes/" in out
      and "photo.bin" not in out, (rc, out, err))
rc, out, err = run("ls", GNU, "docs", "-l")
check("ls -l docs: table with sizes",
      rc == 0 and "manual.pdf" in out and "2.93 KB" in out, (rc, out, err))
rc, out, err = run("ls", GNU, "no/such/folder")
check("ls missing folder: empty-folder message, rc 0",
      rc == 0 and "(empty folder:" in out, (rc, out, err))

# ---------------------------------------------------------------- search ----
rc, out, err = run("search", GNU, "-q", "*.pdf")
check("search *.pdf: manual only, rc 0",
      rc == 0 and "docs/manual.pdf" in out and "manual" not in out.replace("docs/manual.pdf", "")
      and "Showing 1 result" in out, (rc, out, err))
rc, out, err = run("search", GNU, "-q", "inner")
check("search substring: inner.txt", rc == 0 and "docs/notes/inner.txt" in out, (rc, out, err))
rc, out, err = run("search", GNU, "-q", "*.bin", "--min-size", "1MB", "--limit", "0")
check("search --min-size 1MB: big.bin only",
      rc == 0 and "big.bin" in out and "exact512.bin" not in out
      and "photo.bin" not in out, (rc, out, err))
rc, out, err = run("search", GNU, "--type", "symlink", "--limit", "0")
check("search --type symlink", rc == 0 and "link_to_readme" in out, (rc, out, err))
rc, out, err = run("search", GNU, "--within", "docs", "--limit", "0")
paths = [line.split("|")[-1].strip() for line in out.splitlines()
         if "|" in line and not line.startswith("TYPE")
         and not set(line.strip()) <= set("|-")]
check("search --within docs: only docs paths",
      rc == 0 and paths and all(p.startswith("docs/") for p in paths),
      (rc, out[-400:], err))
rc, out, err = run("search", GNU, "-q", "*.bin", "--limit", "0", "--json")
try:
    jrows = json.loads(out)
    jpaths = {r["path"] for r in jrows}
    ok = jpaths == {"media/photo.bin", "big.bin", "exact512.bin", "exact1024.bin"}
    ok = ok and all("sha256" in r and "offset" in r for r in jrows)
except Exception as exc:
    ok, jrows = False, str(exc)
check("search --json: 4 .bin files with sha/offset fields", ok, (rc, jrows))
rc, out, err = run("search", GNU, "-q", "zzz-no-match-zzz")
check("search no match: friendly, rc 0", rc == 0 and "No matching entries" in out, (rc, out, err))
sha = q(db, "SELECT sha256 FROM entries WHERE norm_path='docs/readme.txt'")[0][0]
rc, out, err = run("search", GNU, "--hash", sha[:12])
check("search by hash prefix", rc == 0 and "docs/readme.txt" in out, (rc, out, err))
rc, out, err = run("search", GNU, "--limit", "-1")
check("search --limit -1: usage error rc 2", rc == 2, (rc, err[-200:]))

# ---------------------------------------------------------------- stats -----
rc, out, err = run("stats", GNU)
check("stats: summary + biggest file",
      rc == 0 and "Archive Name" in out and "gnu.tar" in out and "big.bin" in out
      and "SHA-256 Recorded  : Yes" in out, (rc, out[:400], err[:200]))

# ---------------------------------------------------------------- verify ----
rc, out, err = run("verify", GNU)
check("verify clean archive: rc 0, 12 OK, 0 mismatch",
      rc == 0 and "12 file(s)" in out and "0 mismatch" in out, (rc, out, err))
rc, out, err = run("verify", str(FIX / "pax.tar"))
check("verify index without hashes: rc 1 friendly",
      rc == 1 and "no stored hashes" in (out + err), (rc, out, err))

# ---------------------------------------------------------------- diff ------
CUR = str(FIX / "current")
rc, out, err = run("diff", GNU, CUR, "--json")
j = json.loads(out) if out.strip().startswith("{") else {}
counts = j.get("counts", {})
exp = {"same": 6, "different": 2, "only-in-tar": 4, "only-in-folder": 2, "error": 0}
check("diff path mode --json: exact counts", rc == 1 and counts == exp
      and j.get("rows") == 14 and j.get("has_differences") is True,
      (rc, counts, j.get("rows"), err[-300:]))
rc, out, err = run("diff", GNU, CUR, "--only", "only-in-folder")
check("diff --only only-in-folder: added.txt + renamed_copy.txt",
      rc == 1 and "extra/added.txt" in out and "moved/renamed_copy.txt" in out
      and "readme.txt" not in out.split("extra/added.txt")[0].split("Summary")[-1], (rc, out, err))
rc, out, err = run("diff", GNU, CUR, "--only", "different")
check("diff --only different: manual.pdf (hash) + inner.txt (size)",
      rc == 1 and "docs/manual.pdf" in out and "docs/notes/inner.txt" in out
      and "size mismatch" in out, (rc, out, err))
rc, out, err = run("diff", GNU, CUR, "--report", str(FIX / "report.csv"))
rep = (FIX / "report.csv")
rep_lines = rep.read_text(encoding="utf-8", errors="replace").splitlines() if rep.is_file() else []
check("diff --report csv written with 14 rows",
      rc == 1 and rep.is_file() and len(rep_lines) == 15 and "media/photo.bin" in rep.read_text(encoding="utf-8", errors="replace"),
      (rc, rep_lines[:3], err[-200:]))
rc, out, err = run("diff", GNU, CUR, "--workers", "1", "--json")
check("diff --workers 1: same counts", rc == 1 and json.loads(out).get("counts") == exp,
      (rc, out[-300:]))
rc, out, err = run("diff", GNU, CUR, "--rehash", "--json")
check("diff --rehash: same counts (re-hashed from disk)",
      rc == 1 and json.loads(out).get("counts") == exp, (rc, out[-300:]))
rc, out, err = run("diff", GNU, str(FIX / "identical"), "--json")
j2 = json.loads(out) if out.strip().startswith("{") else {}
check("diff against identical folder: rc 0, 12 same, 0 differences",
      rc == 0 and j2.get("counts", {}).get("same") == 12 and j2.get("has_differences") is False,
      (rc, j2.get("counts"), err[-200:]))
rc, out, err = run("diff", GNU, CUR, "--mode", "content", "--json")
jc = json.loads(out).get("counts", {}) if out.strip().startswith("{") else {}
check("diff content mode: same=6, only-tar=6, only-folder=3",
      rc == 1 and jc == {"same": 6, "different": 0, "only-in-tar": 6,
                         "only-in-folder": 3, "error": 0}, (rc, jc))
rc, out, err = run("diff", GNU, CUR, "--mode", "content", "--only", "same")
check("diff content mode: readme matched to renamed_copy",
      rc == 1 and "docs/readme.txt" in out and "renamed_copy.txt" in out, (rc, out[:600], err[:200]))

# ---------------------------------------------------------------- extract ---
OUT1 = FIX / "out1"
rc, out, err = run("extract", GNU, "--path", "docs", "-o", str(OUT1))
check("extract --path docs: rc 0",
      rc == 0 and (OUT1 / "docs/readme.txt").read_bytes() == b"TarTurbo readme v1\nline two\nline three\n"
      and (OUT1 / "docs/manual.pdf").stat().st_size == 3000
      and (OUT1 / "docs/notes/inner.txt").is_file() and "DONE!" in out,
      (rc, out[-300:], err[-300:]))
OUT2 = FIX / "out2"
rc, out, err = run("extract", GNU, "--pattern", "*.txt", "-o", str(OUT2))
got2 = {str(p.relative_to(OUT2)).replace(os.sep, "/") for p in OUT2.rglob("*") if p.is_file()}
check("extract --pattern *.txt: every .txt, nothing else",
      rc == 0 and got2 == {n for n in EXPECTED_FILES if n.endswith(".txt")},
      (rc, got2 ^ {n for n in EXPECTED_FILES if n.endswith(".txt")}, err[-200:]))
OUT3 = FIX / "out3"
rc, out, err = run("extract", GNU, "--path", "docs", "--strip", "1", "-o", str(OUT3))
check("extract --strip 1: docs/ removed from paths",
      rc == 0 and (OUT3 / "readme.txt").is_file() and (OUT3 / "notes/inner.txt").is_file()
      and not (OUT3 / "docs").exists(), (rc, out[-200:], err[-200:]))
OUTA = FIX / "out_all"
if OUTA.exists():
    import shutil as _sh
    _sh.rmtree(OUTA)
rc, out, err = run("extract", GNU, "--path", "/", "-o", str(OUTA))
uni = OUTA / UNAME
lnk = OUTA / "link_to_readme"
hard = OUTA / "hard_of_readme"
check("extract everything: 12 files + links, rc 0",
      rc == 0 and uni.is_file(), (rc, err[-300:]))
check("extract: unicode name + content preserved",
      uni.is_file() and uni.read_bytes() == b"unicode h\xc3\xa9llo \xe6\x97\xa5\xe6\x9c\xac\xe8\xaa\x9e \xd1\x84\xd0\xb0\xd0\xb9\xd0\xbb\n",
      uni.name if uni.exists() else "missing")
check("extract: long 120-char name survives",
      (OUTA / LONG_NAME).is_file() and (OUTA / LONG_NAME).read_bytes() == b"long name file\n")
check("extract: symlink or .link.txt fallback",
      lnk.is_symlink() or (OUTA / "link_to_readme.link.txt").is_file(),
      str(list(OUTA.glob("link_to_readme*"))))
check("extract: hardlink resolved to readme content",
      (hard.is_file() and hard.read_bytes() == b"TarTurbo readme v1\nline two\nline three\n")
      or (OUTA / "hard_of_readme.link.txt").is_file(),
      str(list(OUTA.glob("hard_of_readme*"))))
rc, out, err = run("extract", GNU, "--path", "does-not-exist")
check("extract missing path: rc 1 friendly", rc == 1 and "[NOT FOUND]" in out, (rc, out, err))
rc, out, err = run("extract", GNU)
check("extract without selector: rc 1 friendly", rc == 1 and "Provide --path" in err, (rc, err))
rc, out, err = run("extract", str(FIX / "fake.tar.gz"), "--path", "x")
check("extract .tar.gz: rejected rc 1", rc == 1 and "does not look like" in err, (rc, err))
OUTD = FIX / "out_dup"
rc, out, err = run("extract", str(FIX / "dup.tar"), "--path", "data/dup.txt", "-o", str(OUTD))
check("extract duplicate path: last version wins",
      rc == 0 and (OUTD / "data/dup.txt").read_bytes() == b"version two!\n", (rc, err[-200:]))
OUTC = FIX / "out_concat"
rc, out, err = run("extract", str(FIX / "concat.tar"), "--path", "/", "-o", str(OUTC))
check("extract concatenated tar (ignore-zeros index): both halves",
      rc == 0 and (OUTC / "a/1.txt").is_file() and (OUTC / "b/2.txt").is_file(), (rc, err[-200:]))

# stale-size warning: index a full copy, then truncate it behind the index's back
rc, out, err = run("index", str(FIX / "shrink.tar"))
shrunk = (FIX / "shrink.tar").read_bytes()
(FIX / "shrink.tar").write_bytes(shrunk[:-100])
rc, out, err = run("extract", str(FIX / "shrink.tar"), "--path", "docs", "-o", str(FIX / "out_shrink"))
check("extract shrunk archive: stale-size warning on stderr",
      "size changed" in err.lower(), (rc, err[-300:]))

# ---------------------------------------------------------------- corruption
rc, out, err = run("index", str(FIX / "corrupt.tar"), "--hash")
cdb = db_of("corrupt.tar")
check("index corrupt copy (pre-flip): rc 0", rc == 0, (rc, err[-200:]))
off, size = q(cdb, "SELECT data_offset, size FROM entries WHERE norm_path='media/photo.bin'")[0]
raw = bytearray((FIX / "corrupt.tar").read_bytes())
raw[off + 100] ^= 0xFF
(FIX / "corrupt.tar").write_bytes(bytes(raw))
rc, out, err = run("verify", str(FIX / "corrupt.tar"))
check("verify corrupted payload: rc 1 + [MISMATCH] media/photo.bin",
      rc == 1 and "[MISMATCH] media/photo.bin" in err, (rc, err[-300:]))
rc, out, err = run("extract", str(FIX / "corrupt.tar"), "--path", "media", "-o", str(FIX / "out_corrupt"))
check("extract corrupted payload: rc 1 + SHA mismatch warning",
      rc == 1 and "SHA-256 mismatch" in err, (rc, err[-300:]))

# ---------------------------------------------------------------- open ------
CACHE = FIX / "opencache"
rc, out1s, err = run("open", GNU, "--path", "docs/readme.txt", "--no-launch", "--cache-dir", str(CACHE))
target = Path(out1s.strip().splitlines()[-1]) if out1s.strip() else None
check("open --no-launch: prints cache path with matching content",
      rc == 0 and target is not None and target.is_file()
      and target.read_bytes() == b"TarTurbo readme v1\nline two\nline three\n",
      (rc, out1s, err[-200:]))
rc, out2s, err = run("open", GNU, "--path", "docs/readme.txt", "--no-launch", "--cache-dir", str(CACHE))
check("open twice: cache hit returns same path",
      rc == 0 and out2s.strip() == out1s.strip(), (out1s, out2s))
rc, out, err = run("open", GNU, "--path", "link_to_readme")
check("open a symlink: rc 1 friendly", rc == 1 and "not a regular file" in err, (rc, err))
rc, out, err = run("open", GNU, "--path", "no-such-file.txt")
check("open missing path: rc 1 friendly", rc == 1 and "is not in the index" in err, (rc, err))

# ---------------------------------------------------------------- misc ------
rc, out, err = run("ls", str(FIX / "noidx.tar"))
check("ls without index: rc 1, 'Index database not found'",
      rc == 1 and "Index database not found" in err and "Traceback" not in err, (rc, err[-300:]))
rc, out, err = run("diff", GNU, str(FIX / "no-such-folder"))
check("diff with missing folder: rc 1 friendly", rc == 1 and "Folder not found" in err, (rc, err))

fails = [r for r in results if not r[1]]
print(f"\n{len(results) - len(fails)}/{len(results)} checks passed, {len(fails)} failed.")
if fails:
    for name, _, detail in fails:
        print(f"  FAIL {name}")
    sys.exit(1)
print("ALL CHECKS PASSED")
