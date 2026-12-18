@echo off
REM ============================================================================
REM  Build standalone Windows executables for TarTurbo.
REM    dist\TarTurbo.exe     - console build, full command line
REM    dist\TarTurboGUI.exe  - windowed build, double-click / drop a .tar on it
REM
REM  Needs PyInstaller once:  py -m pip install pyinstaller
REM  The icon is optional: any of tar_turbo.ico / tarrturbo.ico / app_icon.ico
REM  next to this script is used; with none present the build still succeeds.
REM ============================================================================
setlocal EnableExtensions
cd /d "%~dp0"

REM Stale generated specs would pin the old icon path; they are throwaway files.
del /q TarTurbo.spec TarTurboGUI.spec 2>nul

REM --- locate PyInstaller: PATH, then the py launcher, then plain python -----
set "PYI="
where pyinstaller >nul 2>nul && set "PYI=pyinstaller"
if not defined PYI (
    py -m PyInstaller --version >nul 2>nul && set "PYI=py -m PyInstaller"
)
if not defined PYI (
    python -m PyInstaller --version >nul 2>nul && set "PYI=python -m PyInstaller"
)
if not defined PYI (
    echo PyInstaller is not installed. Install it once with:
    echo     py -m pip install pyinstaller
    exit /b 1
)

REM --- icon is cosmetic: never let it break the build ------------------------
set "ICON="
if exist "tar_turbo.ico" set "ICON=--icon tar_turbo.ico"
if not defined ICON if exist "tarrturbo.ico" set "ICON=--icon tarrturbo.ico"
if not defined ICON if exist "app_icon.ico" set "ICON=--icon app_icon.ico"
if not defined ICON echo [i] No .ico file found next to this script - building without an icon.

if not exist "tar_turbo.py" (
    echo tar_turbo.py is missing - keep this .bat in the same folder as the tool.
    exit /b 1
)
if not exist "tar_turbo_gui.pyw" (
    echo tar_turbo_gui.pyw is missing - it is needed for the windowed TarTurboGUI.exe.
    exit /b 1
)

echo.
echo Building dist\TarTurbo.exe ...
%PYI% --noconfirm --clean --onefile --name TarTurbo %ICON% tar_turbo.py
if errorlevel 1 goto failed

echo.
echo Building dist\TarTurboGUI.exe ...
%PYI% --noconfirm --clean --onefile --noconsole --name TarTurboGUI %ICON% tar_turbo_gui.pyw
if errorlevel 1 goto failed

echo.
echo Done:
echo     dist\TarTurbo.exe      CLI - index / ls / search / diff / verify / extract / open / gui
echo     dist\TarTurboGUI.exe   GUI - double-click, or drop a .tar file onto it
exit /b 0

:failed
echo.
echo Build failed - see the messages above.
exit /b 1
