# TarTurbo 2.0

> This is a personal tooling project, made with AI assistance. I use it
> myself and I'm sharing it now. It's been tested with the Python tests in `tests/`
> and by using it on my own archives on Windows.

A single-file tool for **browsing, verifying and comparing huge uncompressed `.tar`
archives** without extracting them — on Windows, macOS and Linux (I only tested it myself on Windows; the Linux and MacOS versions are tested programatically and are kindof novelties). CLI and GUI in the
same script, no third-party dependencies.

Point it at a 100 GB backup tar and a folder of current files, and it tells you — by
SHA-256 — which files are identical, which differ, and which exist on only one side.
Browsing is instant because every file's byte offset is recorded once in a small SQLite
index; opening a file extracts just that file to a cache and hands it to the OS.

---

## Requirements

* Python **3.9+** (developed and tested on 3.14).
* `tkinter` for the GUI — bundled with the python.org installers on Windows and macOS.
  On Debian/Ubuntu: `sudo apt install python3-tk`.
* No pip packages. Everything else is the standard library.

Nothing is installed system-wide; it is one `.py` file plus the index files it writes
next to your archives.

---

## Quick start

```bat
:: 1. Index once (header scan only — seconds per GB)
python tar_turbo.py index "D:\Backups\system_backup.tar"

:: 2. Browse it like a folder
python tar_turbo.py ls "D:\Backups\system_backup.tar" Users\Alice -l

:: 3. Find things without touching the tar
python tar_turbo.py search "D:\Backups\system_backup.tar" -q "*.pdf" --min-size 10MB

:: 4. Compare against the live folder by path + SHA-256
python tar_turbo.py diff "D:\Backups\system_backup.tar" "D:\Current" --report diff.csv

:: 5. Open one file in Word/Photoshop/whatever, straight out of the archive
python tar_turbo.py open "D:\Backups\system_backup.tar" --path Users/Alice/report.docx

:: 6. Or launch the GUI
python tar_turbo.py gui "D:\Backups\system_backup.tar"
```

On Windows you can also double-click **`tar_turbo_gui.pyw`** (no console window), or drop
a `.tar` file onto it.

---

## Commands

| Command | What it does |
|---|---|
| `index` | Scan the tar once and write `<archive>.index.db` (byte offsets, sizes, times, optional SHA-256). |
| `ls` | List the contents of a folder inside the archive (`ls archive.tar docs -l`). |
| `search` | Query the index: substring, wildcard, hash prefix, type, size range. |
| `stats` | Archive summary and the 10 largest files. |
| `diff` | Compare every archived file with a folder — path-based or content-based. |
| `verify` | Re-hash the archive and compare against the hashes stored at index time. |
| `extract` | Seek to byte offsets and write files/folders out. |
| `open` | Temporarily extract one file into a cache and open it with the default app. |
| `gui` | Graphical browser / comparison front-end. |

Useful flags:

```
index    --hash              compute SHA-256 for every file (needed by verify)
         --csv               also write a human-readable CSV
         --ignore-zeros      keep scanning past zero blocks (concatenated tars)

diff     --mode path|content pair by relative path, or match by hash anywhere
         --ignore-case       case-insensitive path matching (default on Windows;
                             --no-ignore-case forces exact)
         --only same|different|only-in-tar|only-in-folder|error
         --report out.csv    or out.json
         --json              machine-readable summary on stdout
         --rehash            ignore stored hashes (detects silent corruption)
         --workers N         hashing threads (1 for spinning disks, 4–8 for SSDs)
         --no-cache          neither read nor write hashes in the index

extract  --path / --pattern / --hash, --strip N, --out DIR
open     --path X, --reveal (open containing folder), --no-launch (print path only)
```

`python tar_turbo.py <command> --help` lists everything.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | Success / everything identical |
| 1 | Differences found, or a handled failure (message on stderr) |
| 2 | Command-line usage error |
| 130 | Cancelled |
| 141 | Output pipe closed (e.g. `… | head`) |

That makes `diff` usable in scripts: `tar_turbo.py diff a.tar folder || echo "drift"`.

### Pruning the source folder

`tar_turbo_prune.py` deletes folder files when a diff export proves they are
byte-identical to the archive's copy:

```
tar_turbo.py diff backup.tar D:\data --report report.json
py tar_turbo_prune.py report.json --folder D:\data              # dry run
py tar_turbo_prune.py report.json --folder D:\data --apply --yes
py tar_turbo_prune.py report.csv --folder D:\data --apply --yes --archive backup.tar
```

Every candidate is re-hashed immediately before deletion, so files that changed
since the export are skipped. Paths outside the folder are refused, symlinks are
never touched, and `--apply` needs an interactive confirmation or `--yes`.

The archive is re-verified too: before deleting anything the tool re-reads the
actual tar file and requires each candidate's (size, SHA-256) to still be there
(by member name in path mode, anywhere in content mode). A report made against
an old, replaced, re-created or corrupted archive therefore cannot authorize
deletion, and `--apply` is refused outright when the archive is missing or
unreadable. CSV reports carry no archive path, so they need `--archive TAR`
for `--apply`. `--trust-report` disables this check for cases where you
know better - avoid it.

`--trash DIR` moves files instead of unlinking them (it must live outside the
pruned folder), and `--prune-empty-dirs` removes folders left empty. JSON and
CSV reports both work; in content mode the matched folder paths come from the
report's `matched:` notes, and rows that would be ambiguous (a filename
containing `;`) are refused rather than guessed.

### Restoring archive-only files

`tar_turbo_restore.py` is the inverse: it copies archive members that a diff
export marks `only-in-tar` back into the folder.

```
tar_turbo.py diff backup.tar D:\data --report report.json
py tar_turbo_restore.py report.json --folder D:\data              # dry run
py tar_turbo_restore.py report.json --folder D:\data --apply --yes
```

It never overwrites: anything already at the destination is skipped. Each
member is written to a temp file next to its destination, checked against the
report's `tar_sha256` (a member that changed since the export is refused),
then moved into place. Paths are sanitized exactly like the pruner's, symlinks
and directories squatting a destination are left alone, duplicate members
restore the last copy (tar semantics), and `--apply` needs a typed `COPY`
confirmation or `--yes`. The archive is read once — headers only, with a
`[scan]` progress line — then matching members are streamed in a second pass.
CSV reports carry no archive path, so they need `--archive TAR`; a missing
archive is fatal because there is nothing to copy from.

---

## The GUI

```
┌────────────────────────────────────────────────────────────────────┐
│ Open archive…  backup.tar          [Extract selected] [Compare…]   │
│ Search: [ *.pdf                            ] 2 matches    [Clear]  │
├────────────────┬───────────────────────────────────────────────────┤
│ Folders        │ Contents — /docs                                  │
│  backup.tar /  │ Name        │ Size  │ Modified │ Type │ SHA-256  │
│   ▸ docs       │ readme.txt  │ 1 KB  │ …        │ file │ d878251… │
│   ▸ media      │ manual.pdf  │ 6.8KB │ …        │ file │ 46275c5… │
├────────────────┴───────────────────────────────────────────────────┤
│ 21 entries · 353 KB payload · 390 KB archive                       │
└────────────────────────────────────────────────────────────────────┘
```

* **Folders** load lazily; click to browse, double-click a file to open it.
* **Search** filters the whole archive (path substrings and `*`/`?` wildcards).
* **Compare with folder…** asks for the folder, matching mode, case sensitivity and
  thread count, then shows a result window with colour-coded rows (green identical,
  red different, blue only-in-archive, purple only-in-folder), a status filter, CSV/JSON
  export, extract-selected and open-selected.
* **Right-click** any row for Open / Extract / Copy path.
* **Tools → Verify archive** re-hashes and reports mismatches.
* **Tools → Clear open-cache** deletes temporarily extracted files.
* The window remembers its size, the last archive and the last compare folder
  (`%APPDATA%\TarTurbo\config.json` on Windows, `~/.config/TarTurbo/` elsewhere).

---

## How the comparison works

`diff` walks both sides and compares **relative path + size + SHA-256**.

1. Paths are normalised (no leading `./` or `/`), optionally case-folded.
2. A size mismatch is reported immediately without hashing.
3. Equal sizes are hashed on both sides. Hashes already stored in the index are reused;
   fresh ones are written back, so the second comparison is much faster.
4. `--mode content` ignores paths: files are matched by hash alone, which catches moved or
   renamed files. Each match lists its partner path.
5. `--rehash` throws away the stored hashes and re-reads the archive — the only way to
   notice corruption that kept the file size (normal `diff` trusts the index, `verify`
   checks it).

Index files stay compatible with TarTurbo 1.x; nothing needs rebuilding after an upgrade.

---

## Performance notes

* **Indexing** reads tar headers only (plus payloads with `--hash`). A 500 MB archive
  indexes in ~0.15 s, ~1 s with hashing. RAM stays flat (~15 MB) regardless of entry
  count because the tar member cache is cleared per entry.
* **Index size** is roughly 100–150 bytes per entry (a 1 M-file archive ≈ 120 MB).
* **Hashing** is SHA-256 over 1 MB chunks. On NVMe, `--workers 4` or `8` helps; on a
  spinning disk use `--workers 1` so reads stay sequential. Both sides are read in offset
  order, so a single worker is already sequential.
* **Extraction** seeks directly to each payload — no scanning of preceding data.

---

## Windows notes

* **Long paths** — extraction uses the `\\?\` prefix internally, but paths inside a tar
  longer than 260 characters still need Windows long-path support enabled
  (`HKLM\SYSTEM\CurrentControlSet\Control\FileSystem\LongPathsEnabled = 1`).
* **Illegal names** — `< > : " | ? *`, control characters, trailing dots/spaces and
  reserved device names (`CON`, `NUL`, `COM1`…) are rewritten on extraction so Linux
  backups can land on NTFS.
* **Symlinks** — creating symlinks on Windows normally needs Developer Mode or admin
  rights. When it fails, TarTurbo writes a `<name>.link.txt` note instead of aborting.
  Hardlinks in the archive are recreated as real hardlinks when possible.
* **Console encoding** — output is forced to UTF-8 with `errors="replace"`, so unicode
  filenames print instead of crashing a `cp1252` console.
* **GUI without a console** — run `tar_turbo_gui.pyw` (or `pythonw tar_turbo.py gui`).
  The script detects `sys.stdout is None` and redirects to `nul`.
* **High DPI** — the GUI opts into per-monitor DPI awareness so it is not bitmap-scaled.
* **Cloud/virtual drives** — rclone/WinFsp mounts (Google Drive, OneDrive, NAS) cannot
  host SQLite, so when the archive lives on such a mount the index is kept in
  `%LOCALAPPDATA%\TarTurbo\indexes` instead of next to the archive. The CLI and GUI
  find the fallback index automatically; an explicit `--db` path is always used as given.

### Building a standalone .exe

```bat
Build-Windows-EXE.bat
```

That produces `dist\TarTurbo.exe` (console, full CLI) and `dist\TarTurboGUI.exe`
(windowed, double-click / drag-a-tar-onto-it). It needs `pip install pyinstaller` once.

The script finds PyInstaller on `PATH`, via `py -m PyInstaller`, or `python -m PyInstaller`.
The icon is optional: `tar_turbo.ico`, `tarrturbo.ico` or `app_icon.ico` is used if
present, otherwise the build continues without one. Keep `tar_turbo.py` and
`tar_turbo_gui.pyw` in the same folder as the `.bat`.

Unsigned executables may trigger SmartScreen; "More info → Run anyway".

---

## Limits / things to know

* **Uncompressed `.tar` only.** Byte-offset seeking is impossible in `.tar.gz`,
  `.tar.zst`, `.tar.xz`. Decompress first (`zstd -d big.tar.zst`) — or use `tar -tf`.
* **Sparse files** are read as their logical size; extraction writes the full zeros.
* **Duplicate paths** in an archive: the last entry wins, matching `tar -x` behaviour.
* **Links are not compared** by `diff` (only regular files); symlinks in the folder are
  skipped and counted.
* **`diff` trusts the index.** If the tar changed since indexing, you get a warning when
  the size differs; use `--rehash` or `verify` for byte-level certainty.
* **Single-threaded index build.** One writer is faster than many for this workload.
* **No `.tar` writer.** TarTurbo never modifies your archives.

---

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `Index database not found` | Run `index` first (the GUI offers to). |
| `does not look like an uncompressed .tar archive` | You passed the `.index.db` or a compressed file; pass the `.tar`. |
| `This index has no stored hashes` | `verify` needs `index --hash` (or `diff --rehash`). |
| `points past end of archive` | The tar shrank or was replaced; re-index. |
| GUI shows boxes for CJK/Cyrillic | Missing fonts on minimal Linux; install `fonts-noto-cjk`. |
| `Indexing failed: disk I/O error` | The archive's folder cannot host SQLite (rclone/WinFsp mount, read-only share). The index is redirected to `%LOCALAPPDATA%\TarTurbo\indexes` automatically; this error only appears if that local folder is unwritable too. |
| `database is locked` | Another TarTurbo instance is indexing the same archive; wait or re-run. |

---

## Files

| File | Purpose |
|---|---|
| `tar_turbo.py` | The whole tool (CLI + GUI + index engine). |
| `tar_turbo_gui.pyw` | Double-click launcher for Windows (no console). |
| `tar_turbo_prune.py` | Deletes folder files that a `diff --report` export marks as identical. |
| `tar_turbo_restore.py` | Copies archive members a `diff --report` export marks `only-in-tar` back into the folder. |
| `tar_turbo.ico` | Icon used by the `.bat` when building executables (optional). |
| `Build-Windows-EXE.bat` | PyInstaller build script. |
| `tar_turbo_indexer_byte_offset_extractor.py` | Compatibility shim for the old name/commands. |

Index files live next to the archive: `backup.tar.index.db` (and `.index.csv` if you
asked for one). If the archive is on a cloud/virtual mount that cannot host SQLite,
the index is written to `%LOCALAPPDATA%\TarTurbo\indexes` instead and resolved
transparently by every command and the GUI.
