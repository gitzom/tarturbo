#!/usr/bin/env python3
"""
TarTurbo GUI launcher (Windows: double-click, or drop a .tar file onto this file).

Kept separate from tar_turbo.py so Python starts it with pythonw.exe and no console
window. All logic lives in tar_turbo.py next to this file.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def main() -> int:
    try:
        from tar_turbo import run_gui
    except Exception as exc:  # pragma: no cover - only hit on a broken install
        try:
            import tkinter.messagebox as mb
            mb.showerror("TarTurbo", f"Could not start TarTurbo:\n{exc}\n\n"
                                     f"Keep tar_turbo.py in the same folder as this launcher.")
        except Exception:
            pass
        return 1
    run_gui(sys.argv[1] if len(sys.argv) > 1 else None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
