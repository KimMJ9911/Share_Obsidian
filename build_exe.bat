@echo off
rem Builds Obsidian Share GUI into a single exe.
rem Requirements: Python 3.x installed and on PATH, Git for Windows installed.

cd /d "%~dp0"

echo [1/3] Installing required packages (pyyaml, keyring, pyinstaller)...
python -m pip install --upgrade pip pyyaml keyring pyinstaller
if errorlevel 1 goto :error

echo [2/3] Building with PyInstaller...
python -m PyInstaller --onefile --windowed --name "ObsidianShare" --noconfirm obsidian_share_gui.py
if errorlevel 1 goto :error

echo [3/3] Done.
echo Output: dist\ObsidianShare.exe
echo.
echo Settings are saved automatically per user. No config file is needed.
echo (An existing config.yaml next to the exe can be imported on first run.)
pause
exit /b 0

:error
echo.
echo Build failed. Check the log above for details.
pause
exit /b 1
