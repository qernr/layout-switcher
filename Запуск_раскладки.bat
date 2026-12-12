@echo off
chcp 65001 >nul
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
    echo Python not found. Install Python 3.10+ from python.org and tick "Add python.exe to PATH".
    pause
    exit /b 1
)

python -c "import wordfreq" >nul 2>nul
if errorlevel 1 (
    echo Installing wordfreq, please wait...
    python -m pip install "wordfreq>=3.1"
    if errorlevel 1 (
        echo Failed to install wordfreq.
        pause
        exit /b 1
    )
)

python layout_switcher.py %*
if "%~1"=="" pause
