@echo off
cd /d "%~dp0"
where pythonw >nul 2>nul
if %ERRORLEVEL% equ 0 (
    start "" pythonw "%~dp0auto_start.py"
) else (
    start "" /B python "%~dp0auto_start.py"
)
exit /b 0
