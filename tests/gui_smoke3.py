"""Windowed-build smoke test: sys.stdout and sys.stderr are None, like pythonw.

Runs the real launcher path (tar_turbo.run_gui), answers YES to the build
dialog, and drives the event loop until the archive is open. All evidence is
written to a result file because no console streams exist.

The archive is read from $TARTURBO_SCENARIO_DIR (default: a scratch folder in
the system temp dir), so point that at your own test tars to reuse this.
"""
import importlib.util
import os
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCENARIO_DIR = Path(os.environ.get("TARTURBO_SCENARIO_DIR")
                    or Path(tempfile.gettempdir()) / "tarturbo-selftest")

RESULT = Path(tempfile.gettempdir()) / "tarturbo_tests" / "gui_smoke3_result.txt"
RESULT.parent.mkdir(parents=True, exist_ok=True)
log = open(RESULT, "w", encoding="utf-8")

# Faithful windowed startup: pythonw/--noconsole has no stdout or stderr.
import sys
sys.stdout = None
sys.stderr = None

import tkinter.messagebox as mb  # stub after import, before run_gui uses it

spec = importlib.util.spec_from_file_location(
    "tar_turbo", ROOT / "tar_turbo.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def stub(name, ret=None):
    def f(*a, **k):
        log.write(f"DIALOG-{name}: {a}\n")
        log.flush()
        return ret
    return f


mb.showerror = stub("ERROR")
mb.showinfo = stub("INFO")
mb.askyesno = stub("ASK-YES", True)

# 1) eprint must survive missing streams (this is what crashed the build).
try:
    mod.eprint("[TEST] eprint with no console")
    log.write("EPRINT-OK\n")
except Exception as exc:
    log.write(f"EPRINT-RAISED: {type(exc).__name__}: {exc}\n")

# 2) The real launcher path, with mainloop replaced by an update pump.
archive = SCENARIO_DIR / "gui_fix_test.tar"
RealApp = mod.TarTurboApp
opened = {}


class TestApp(RealApp):
    def mainloop(self):
        opened["app"] = self
        deadline = time.time() + 180
        while time.time() < deadline:
            self.update()
            if self.db is not None and not self.busy:
                break
            time.sleep(0.05)


mod.TarTurboApp = TestApp
try:
    mod.run_gui(archive)
    log.write("RUN_GUI-RETURNED\n")
except BaseException as exc:
    log.write(f"RUN_GUI-RAISED: {type(exc).__name__}: {exc}\n")

app = opened.get("app")
log.write(f"DB-OPEN: {app.db is not None if app else 'no-app'}\n")
if app is not None and app.db is not None:
    log.write(f"ENTRIES: {app.db.meta_int('total_items')}\n")
    app.destroy()

log.write(f"INDEX-NEXT-TO-ARCHIVE: {mod.default_db_path(archive).is_file()}\n")
log.write(f"FALLBACK-EXISTS: {mod.fallback_db_path(archive).is_file()}\n")
log.write("DONE\n")
log.close()
