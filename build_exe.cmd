@echo off
setlocal
set "SRC=%~dp0"
for /f "usebackq delims=" %%D in (`powershell -NoProfile -Command "[Environment]::GetFolderPath('Desktop')"`) do set "DESKTOP=%%D"

cd /d "%SRC%"
python -m PyInstaller --noconfirm --clean --onefile --windowed --name "AI-TUI-Resumer" --icon "ai_tui_resumer.ico" --add-data "ai_tui_resumer.ico;." --paths "." "ai_tui_resumer_gui.py"

if errorlevel 1 exit /b %errorlevel%
copy /y "dist\AI-TUI-Resumer.exe" "%DESKTOP%\AI-TUI-Resumer.exe" >nul
echo Build selesai: "%DESKTOP%\AI-TUI-Resumer.exe"
endlocal
