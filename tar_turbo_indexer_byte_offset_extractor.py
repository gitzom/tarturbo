#!/usr/bin/env python3
"""
Compatibility launcher for the old script name.

TarTurbo 2.0 lives in tar_turbo.py (same folder). This file exists so existing
commands and shortcuts keep working:

    python tar_turbo_indexer_byte_offset_extractor.py index backup.tar
    python tar_turbo_indexer_byte_offset_extractor.py extract backup.tar --path docs --out out

Every old subcommand (index/search/extract/stats) is still accepted by the new CLI,
along with new ones: ls, diff, verify, open, gui.
"""

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)

try:
    from tar_turbo import main
except ImportError as exc:  # pragma: no cover
    sys.stderr.write(
        f"[ERROR] Could not import tar_turbo.py from {_HERE}: {exc}\n"
        f"Keep both files in the same folder.\n")
    raise SystemExit(1)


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
