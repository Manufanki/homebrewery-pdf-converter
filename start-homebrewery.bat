@echo off
setlocal

cd /d "%~dp0homebrewery"
if errorlevel 1 (
    echo [ERROR] Could not find the "homebrewery" directory.
    pause
    exit /b 1
)

echo Starting local Homebrewery instance (file-storage mode)...
call npm.cmd run start:files

if errorlevel 1 (
    echo.
    echo [ERROR] Homebrewery exited with an error.
    pause
)
