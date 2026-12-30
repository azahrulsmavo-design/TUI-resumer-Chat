@echo off
setlocal
set "SRC=%~dp0"
for /f "usebackq delims=" %%D in (`powershell -NoProfile -Command "[Environment]::GetFolderPath('Desktop')"`) do set "DESKTOP=%%D"

cd /d "%SRC%"
python -m PyInstaller --noconfirm --clean --onefile --windowed --name "AGY-Resume" --icon "agy_resume.ico" --add-data "agy_resume.ico;." --paths "." "agy_resume_gui.py"

if errorlevel 1 exit /b %errorlevel%
copy /y "dist\AGY-Resume.exe" "%DESKTOP%\AGY-Resume.exe" >nul
echo Build selesai: "%DESKTOP%\AGY-Resume.exe"
endlocal
