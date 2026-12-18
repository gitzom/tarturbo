"""Deterministic TarTurbo test fixtures.

Creates scratch/tarturbo_tests/fixtures with:
  src/        plain tree of 12 files (for bsdtar)
  gnu.tar     GNU-format tar: 6 dirs, 12 files (edge sizes, unicode, long name), symlink, hardlink
  pax.tar     same members in PAX format (exercises pax header skipping)
  bsdtar.tar  made with the system bsdtar if available
  dup.tar     one path stored twice (last must win)
  concat.tar  two concatenated tars (needs --ignore-zeros)
  empty.tar   10240 zero bytes
  fake.tar.gz gzip-compressed tar (must be rejected)
  corrupt.tar byte-identical copy of gnu.tar (the harness flips a byte AFTER indexing)
  shrink.tar  gnu.tar truncated by 100 bytes (stale-size warning)
  current/    diff target: 6 identical, 2 different, 1 moved copy, 1 added; 4 tar files missing
  identical/  exact copy of all 12 tar files (diff must report zero differences)
  noidx.tar   tiny tar that never gets an index
"""
import gzip
import io
import os
import random
import shutil
import subprocess
import tarfile
from pathlib import Path

BASE = Path(__file__).resolve().parent
FIX = BASE / "fixtures"

LONG_NAME = "long/" + "x" * 120 + ".txt"

FILES = {
    "docs/readme.txt": b"TarTurbo readme v1\nline two\nline three\n",
    "docs/manual.pdf": random.Random(1).randbytes(3000),
    "docs/notes/inner.txt": b"inner notes\n",
    "media/photo.bin": random.Random(2).randbytes(10240),
    "big.bin": random.Random(3).randbytes(2 * 1024 * 1024),
    "empty.txt": b"",
    "exact512.bin": random.Random(4).randbytes(512),
    "exact1024.bin": random.Random(5).randbytes(1024),
    "unicode/h\u00e9llo-\u65e5\u672c\u8a9e-\u0444\u0430\u0439\u043b.txt":
        "unicode h\u00e9llo \u65e5\u672c\u8a9e \u0444\u0430\u0439\u043b\n".encode("utf-8"),
    "spaces/with space.txt": b"spacey content\n",
    "deep/a/b/c/d/e/f/leaf.txt": b"deep leaf\n",
    LONG_NAME: b"long name file\n",
}
DIRS = ["docs", "media", "unicode", "spaces", "deep", "long"]
MTIME = 1578000000


def make_members_tar(path: Path, fmt: int, with_links: bool = True) -> None:
    with tarfile.open(path, "w", format=fmt) as tf:
        for d in DIRS:
            ti = tarfile.TarInfo(d)
            ti.type = tarfile.DIRTYPE
            ti.mtime = MTIME
            tf.addfile(ti)
        for name, data in FILES.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            ti.mtime = MTIME
            tf.addfile(ti, io.BytesIO(data))
        if with_links:
            s = tarfile.TarInfo("link_to_readme")
            s.type = tarfile.SYMTYPE
            s.linkname = "docs/readme.txt"
            s.mtime = MTIME
            tf.addfile(s)
            h = tarfile.TarInfo("hard_of_readme")
            h.type = tarfile.LNKTYPE
            h.linkname = "docs/readme.txt"
            h.mtime = MTIME
            tf.addfile(h)


def build_src() -> None:
    src = FIX / "src"
    for name, data in FILES.items():
        p = src / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)


def build_current() -> None:
    cur = FIX / "current"
    def put(rel: str, data: bytes) -> None:
        p = cur / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    put("docs/readme.txt", FILES["docs/readme.txt"])          # identical
    put("docs/manual.pdf", random.Random(6).randbytes(3000))  # same size, different bytes
    put("docs/notes/inner.txt", b"inner notes changed completely, much longer now\n")  # diff size
    put("empty.txt", FILES["empty.txt"])                      # identical
    put("exact512.bin", FILES["exact512.bin"])
    put("exact1024.bin", FILES["exact1024.bin"])
    put("unicode/h\u00e9llo-\u65e5\u672c\u8a9e-\u0444\u0430\u0439\u043b.txt",
        FILES["unicode/h\u00e9llo-\u65e5\u672c\u8a9e-\u0444\u0430\u0439\u043b.txt"])
    put("spaces/with space.txt", FILES["spaces/with space.txt"])
    put("extra/added.txt", b"only in folder\n")               # only in folder
    put("moved/renamed_copy.txt", FILES["docs/readme.txt"])   # content-matches readme


def build_identical() -> None:
    ident = FIX / "identical"
    for name, data in FILES.items():
        p = ident / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)


def main() -> None:
    if FIX.exists():
        shutil.rmtree(FIX)
    FIX.mkdir(parents=True)

    build_src()
    make_members_tar(FIX / "gnu.tar", tarfile.GNU_FORMAT)
    make_members_tar(FIX / "pax.tar", tarfile.PAX_FORMAT)
    make_members_tar(FIX / "corrupt.tar", tarfile.GNU_FORMAT)

    bsdtar = None
    candidates = [r"C:\Windows\System32\tar.exe",
                  r"C:\Program Files\Git\usr\bin\tar.exe",
                  shutil.which("tar") or ""]
    for cand in candidates:
        if not cand or not Path(cand).is_file():
            continue
        try:
            subprocess.run([cand, "-cf", str(FIX / "bsdtar.tar"),
                            "-C", str(FIX / "src"), "."],
                           check=True, capture_output=True, timeout=120)
            listing = subprocess.run([cand, "-tf", str(FIX / "bsdtar.tar")],
                                     capture_output=True, timeout=60)
            count = len(listing.stdout.splitlines())
            if listing.returncode == 0 and count >= 20:
                bsdtar = cand
                print(f"bsdtar.tar via {cand} ({count} entries)")
                break
            print(f"{cand}: incomplete archive ({count} entries); trying next")
        except (subprocess.CalledProcessError, OSError, subprocess.TimeoutExpired) as exc:
            print(f"{cand} failed ({exc}); trying next")
        (FIX / "bsdtar.tar").unlink(missing_ok=True)
    if not bsdtar:
        print("no working third-party tar; skipping bsdtar.tar")

    with tarfile.open(FIX / "dup.tar", "w") as tf:
        for name, data in (("data/dup.txt", b"version one\n"),
                           ("data/other.txt", b"other\n"),
                           ("data/dup.txt", b"version two!\n")):
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            ti.mtime = MTIME
            tf.addfile(ti, io.BytesIO(data))

    tmp_a = FIX / "_a.tar"
    tmp_b = FIX / "_b.tar"
    for path, rel, data in ((tmp_a, "a/1.txt", b"first archive\n"),
                            (tmp_b, "b/2.txt", b"second archive\n")):
        with tarfile.open(path, "w") as tf:
            ti = tarfile.TarInfo(rel)
            ti.size = len(data)
            ti.mtime = MTIME
            tf.addfile(ti, io.BytesIO(data))
    (FIX / "concat.tar").write_bytes(tmp_a.read_bytes() + tmp_b.read_bytes())
    tmp_a.unlink()
    tmp_b.unlink()

    (FIX / "empty.tar").write_bytes(b"\0" * 10240)
    (FIX / "fake.tar.gz").write_bytes(gzip.compress((FIX / "gnu.tar").read_bytes()))

    gnu = (FIX / "gnu.tar").read_bytes()
    # Full copy: the harness indexes it, then truncates it to create the
    # stale-size state (the index must exist BEFORE the shrink).
    (FIX / "shrink.tar").write_bytes(gnu)

    with tarfile.open(FIX / "noidx.tar", "w") as tf:
        ti = tarfile.TarInfo("lonely.txt")
        ti.size = 6
        ti.mtime = MTIME
        tf.addfile(ti, io.BytesIO(b"alone\n"))

    build_current()
    build_identical()

    print(f"Fixtures built in {FIX}")
    print(f"  gnu.tar entries : 6 dirs + 12 files + 2 links = 20")
    print(f"  bsdtar available: {bool(bsdtar)}")


if __name__ == "__main__":
    main()
