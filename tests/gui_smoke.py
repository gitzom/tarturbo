"""GUI smoke test: open an archive through the real Tk app path.

Dialogs are stubbed out so an unexpected error is printed instead of blocking.
The archive is read from $TARTURBO_SCENARIO_DIR (default: a scratch folder in
the system temp dir), so point that at your own test tars to reuse this.
"""
import importlib.util
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCENARIO_DIR = Path(os.environ.get("TARTURBO_SCENARIO_DIR")
                    or Path(tempfile.gettempdir()) / "tarturbo-selftest")

spec = importlib.util.spec_from_file_location(
    "tar_turbo", ROOT / "tar_turbo.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

mod.messagebox.showerror = lambda *a, **k: print("DIALOG-ERROR:", a)
mod.messagebox.showinfo = lambda *a, **k: print("DIALOG-INFO:", a)
mod.messagebox.askyesno = lambda *a, **k: (print("DIALOG-ASK:", a), False)[1]

app = mod.TarTurboApp(SCENARIO_DIR / "test.tar")
app.withdraw()
deadline = time.time() + 30
while time.time() < deadline:
    app.update()
    if app.db is not None:
        break
    time.sleep(0.05)

print("GUISMOKE db_open =", app.db is not None)
print("GUISMOKE archive =", app.archive)
if app.db is not None:
    print("GUISMOKE entries =", app.db.meta_int("total_items"))
    print("GUISMOKE index_path =", app.db_path if hasattr(app, "db_path") else "n/a")
app.destroy()
print("GUISMOKE done")
