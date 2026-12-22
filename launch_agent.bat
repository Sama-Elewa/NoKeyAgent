@echo off
setlocal EnableExtensions

set "FRESH=0"
if /i "%~1"=="--fresh" set "FRESH=1"

set "AHK_EXE=G:\Program-files-OLD\AutoHotkey\v2\AutoHotkey64.exe"
set "AHK_SCRIPT=G:\Agent\ahk\bridge.ahk"
set "PY_EXE=C:\msys64\mingw64\bin\python.exe"
set "PY_SCRIPT=G:\Agent\core\main.py"
set "AGENT_DIR=G:\Agent"
set "SESSION_FILE=G:\Agent\state\session.json"

if not exist "%AHK_EXE%" (
    echo [ERROR] AutoHotkey v2 executable not found: %AHK_EXE%
	pause
    exit /b 1
)

if not exist "%AHK_SCRIPT%" (
    echo [ERROR] AutoHotkey bridge script not found: %AHK_SCRIPT%
	pause
    exit /b 1
)

if not exist "%PY_EXE%" (
    echo [ERROR] Python executable not found: %PY_EXE%
	pause
    exit /b 1
)

if not exist "%PY_SCRIPT%" (
    echo [ERROR] Python orchestrator script not found: %PY_SCRIPT%
	pause
    exit /b 1
)

if "%FRESH%"=="1" (
    if exist "%SESSION_FILE%" (
        del /f /q "%SESSION_FILE%" >nul 2>&1
        if exist "%SESSION_FILE%" (
            echo [ERROR] Failed to remove session file: %SESSION_FILE%
			pause
            exit /b 1
        ) else (
            echo [INFO] Removed session file: %SESSION_FILE%
        )
    ) else (
        echo [INFO] No session file to remove: %SESSION_FILE%
    )
)

echo [INFO] Starting AutoHotkey v2 bridge...
start "Agent AHK Bridge" "%AHK_EXE%" "%AHK_SCRIPT%"

timeout /t 2 /nobreak >nul

echo [INFO] Starting Python orchestrator...
start "Agent Orchestrator" /d "%AGENT_DIR%" cmd /k ""%PY_EXE%" "%PY_SCRIPT%""

exit /b 0
