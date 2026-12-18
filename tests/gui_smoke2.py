"""GUI smoke test 2: the original failure path.

Archive on a mount that cannot host SQLite, with no index -> GUI asks to
build -> build_index must redirect the index to the local cache -> GUI opens it.

Dialogs are stubbed: askyesno answers YES, errors are printed.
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

spec = importlib.util.spec_from_file_location(
    "tar_turbo", ROOT / "tar_turbo.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

mod.messagebox.showerror = lambda *a, **k: print("DIALOG-ERROR:", a)
mod.messagebox.showinfo = lambda *a, **k: print("DIALOG-INFO:", a)
mod.messagebox.askyesno = lambda *a, **k: (print("DIALOG-ASK-YES:", a), True)[1]

archive = SCENARIO_DIR / "gui_build_test.tar"
print("index next to archive exists before:", mod.default_db_path(archive).is_file())
print("fallback exists before:", mod.fallback_db_path(archive).is_file())

app = mod.TarTurboApp(archive)
app.withdraw()
deadline = time.time() + 180
while time.time() < deadline:
    app.update()
    if app.db is not None and not app.busy:
        break
    time.sleep(0.05)

print("GUISMOKE2 db_open =", app.db is not None)
print("GUISMOKE2 busy =", app.busy)
print("GUISMOKE2 status =", app.status_label.cget("text") if hasattr(app, "status_label") else "n/a")
if app.db is not None:
    print("GUISMOKE2 entries =", app.db.meta_int("total_items"))
print("index next to archive exists after:", mod.default_db_path(archive).is_file())
print("fallback exists after:", mod.fallback_db_path(archive).is_file())
app.destroy()
print("GUISMOKE2 done")
