@echo off
setlocal

cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" convert.py --ui
) else (
    python convert.py --ui
)
