@echo off
setlocal EnableExtensions

set "FRESH=0"
if /i "%~1"=="--fresh" set "FRESH=1"

set "AGENT_DIR=%~dp0"
if "%AGENT_DIR:~-1%"=="\" set "AGENT_DIR=%AGENT_DIR:~0,-1%"
set "AHK_SCRIPT=%AGENT_DIR%\ahk\bridge.ahk"
set "PY_SCRIPT=%AGENT_DIR%\core\main.py"
set "SESSION_FILE=%AGENT_DIR%\state\session.json"

set "AHK_EXE="
set "PY_EXE="
if exist "%AGENT_DIR%\local_paths.bat" call "%AGENT_DIR%\local_paths.bat"

if not defined AHK_EXE for %%I in (AutoHotkey64.exe) do if not "%%~$PATH:I"=="" set "AHK_EXE=%%~$PATH:I"
if not defined AHK_EXE if exist "%ProgramFiles%\AutoHotkey\v2\AutoHotkey64.exe" set "AHK_EXE=%ProgramFiles%\AutoHotkey\v2\AutoHotkey64.exe"
if not defined AHK_EXE if exist "%ProgramFiles(x86)%\AutoHotkey\v2\AutoHotkey64.exe" set "AHK_EXE=%ProgramFiles(x86)%\AutoHotkey\v2\AutoHotkey64.exe"
if not defined AHK_EXE if exist "%LocalAppData%\Programs\AutoHotkey\v2\AutoHotkey64.exe" set "AHK_EXE=%LocalAppData%\Programs\AutoHotkey\v2\AutoHotkey64.exe"

if not defined PY_EXE for %%I in (python.exe) do if not "%%~$PATH:I"=="" set "PY_EXE=%%~$PATH:I"
if not defined PY_EXE if exist "C:\msys64\mingw64\bin\python.exe" set "PY_EXE=C:\msys64\mingw64\bin\python.exe"

if not defined AHK_EXE (
    echo [ERROR] AutoHotkey v2 executable not found.
    echo.
    echo Fix 1 ^(recommended^): Add the FOLDER containing AutoHotkey64.exe to PATH
    echo       ^(NOT the .exe file itself^), e.g. C:\Program Files\AutoHotkey\v2
    echo       Then open a new cmd window and verify with: where AutoHotkey64.exe
    echo.
    echo Fix 2: Create local_paths.bat next to launch_agent.bat containing:
    echo       set "AHK_EXE=C:\Full\Path\To\AutoHotkey64.exe"
    echo.
    echo To find it: dir /s /b C:\AutoHotkey64.exe
    echo       ^(replace C:\ with another drive letter if installed elsewhere^)
    pause
    exit /b 1
)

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

if not defined PY_EXE (
    echo [ERROR] Python executable not found.
    echo.
    echo Fix 1 ^(recommended^): Add the FOLDER containing python.exe to PATH
    echo       ^(NOT the .exe file itself^), e.g. C:\Python312
    echo       Then open a new cmd window and verify with: where python.exe
    echo.
    echo Fix 2: Create local_paths.bat next to launch_agent.bat containing:
    echo       set "PY_EXE=C:\Full\Path\To\python.exe"
    echo.
    echo To find it: dir /s /b C:\python.exe
    echo       ^(replace C:\ with another drive letter if installed elsewhere^)
    echo       Ignore Microsoft Store stubs under WindowsApps\python.exe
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
