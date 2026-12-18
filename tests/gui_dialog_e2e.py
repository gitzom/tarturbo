"""End-to-end test of the packaged windowed GUI against an unindexed archive.

Launches dist/TarTurboGUI.exe with a fresh tar that has no index, clicks "Yes"
on the build dialog through Win32 messages, and waits for the main window title
to show the archive. Any error dialog is captured and reported as a failure.

Exit code 0 = archive opened; 1 = failure.
"""
import ctypes
import importlib.util
import os
import subprocess
import sys
import tempfile
import time
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Scenario archives (an unindexed tar) live here; override with
# TARTURBO_SCENARIO_DIR to point at your own folder.
SCENARIO_DIR = Path(os.environ.get("TARTURBO_SCENARIO_DIR")
                    or Path(tempfile.gettempdir()) / "tarturbo-selftest")
EXE = ROOT / "dist" / "TarTurboGUI.exe"
TAR = SCENARIO_DIR / "gui_fix_test.tar"
SOURCE = ROOT / "tar_turbo.py"

spec = importlib.util.spec_from_file_location("tar_turbo", SOURCE)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
for p in (mod.default_db_path(TAR), mod.fallback_db_path(TAR)):
    if p.is_file():
        p.unlink()
        print("removed stale index:", p)

user32 = ctypes.windll.user32
EnumProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

WM_CLICK = 0x00F5


def windows_of_interest():
    main, dialogs = [], []
    def cb(hwnd, lparam):
        n = user32.GetWindowTextLengthW(hwnd)
        if not n:
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        title = buf.value
        cls = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(hwnd, cls, 64)
        if title.startswith("TarTurbo"):
            (dialogs if cls.value == "#32770" else main).append((hwnd, title, cls.value))
        return True
    user32.EnumWindows(EnumProc(cb), 0)
    return main, dialogs


def dialog_controls(hwnd):
    out = []
    def cb(child, lparam):
        if user32.IsWindowVisible(child):
            cn = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(child, cn, 64)
            if cn.value in ("Button", "Static"):
                n = user32.GetWindowTextLengthW(child)
                t = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(child, t, n + 1)
                out.append((child, cn.value, t.value))
        return True
    user32.EnumChildWindows(hwnd, EnumProc(cb), 0)
    return out


proc = subprocess.Popen([str(EXE), str(TAR)])

deadline = time.time() + 150
clicked = False
while time.time() < deadline:
    time.sleep(0.5)
    main, dialogs = windows_of_interest()
    if dialogs:
        hwnd, title, _ = dialogs[0]
        controls = dialog_controls(hwnd)
        labels = {cls: txt for _, cls, txt in controls}
        buttons = [(h, txt) for h, cls, txt in controls if cls == "Button"]
        statics = [txt for h, cls, txt in controls if cls == "Static" and txt]
        if not clicked:
            print("dialog:", title, "buttons:", [b[1] for b in buttons], "text:", statics)
            yes = next((h for h, txt in buttons if txt.replace("&", "").lower() == "yes"), None)
            if yes is not None:
                user32.SendMessageW(yes, WM_CLICK, 0, 0)
                clicked = True
                print("clicked Yes")
            else:
                print("FAIL: error dialog instead of build prompt")
                print("static text:", statics)
                proc.kill()
                sys.exit(1)
    for hwnd, title, _ in main:
        if title.startswith("TarTurbo — ") or "— " in title:
            print("SUCCESS: main window title =", title)
            proc.kill()
            sys.exit(0)

print("FAIL: timed out; last titles:", [t for _, t, _ in windows_of_interest()[0]])
proc.kill()
sys.exit(1)
