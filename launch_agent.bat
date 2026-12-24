@echo off
setlocal EnableExtensions

set "AGENT_DIR=%~dp0"
if "%AGENT_DIR:~-1%"=="\" set "AGENT_DIR=%AGENT_DIR:~0,-1%"
set "AHK_SCRIPT=%AGENT_DIR%\ahk\bridge.ahk"
set "PY_SCRIPT=%AGENT_DIR%\core\main.py"
set "SESSION_FILE=%AGENT_DIR%\state\session.json"

set "FRESH=0"
set "GUI=0"
set "WORKSPACE_DIR="
set "MODE="
set "WORKFLOW="
set "SKILL="
set "MODEL="
set "LIST_SKILLS=0"
set "USE_MEMORY=0"
set "NO_MEMORY=0"
set "RUN_ROUTINE="

:parse_args
if "%~1"=="" goto args_done
if /i "%~1"=="--fresh" (
    set "FRESH=1"
    shift
    goto parse_args
)
if /i "%~1"=="--gui" (
    set "GUI=1"
    shift
    goto parse_args
)
if /i "%~1"=="--list-skills" (
    set "LIST_SKILLS=1"
    shift
    goto parse_args
)
if /i "%~1"=="--workspace" (
    if "%~2"=="" goto err_missing_ws
    for %%W in ("%~2") do set "WORKSPACE_DIR=%%~fW"
    shift
    shift
    goto parse_args
)
if /i "%~1"=="--mode" (
    if "%~2"=="" goto err_missing_mode
    set "MODE=%~2"
    shift
    shift
    goto parse_args
)
if /i "%~1"=="--workflow" (
    if "%~2"=="" goto err_missing_workflow
    set "WORKFLOW=%~2"
    shift
    shift
    goto parse_args
)
if /i "%~1"=="--skill" (
    if "%~2"=="" goto err_missing_skill
    set "SKILL=%~2"
    shift
    shift
    goto parse_args
)
if /i "%~1"=="--model" (
    if "%~2"=="" goto err_missing_model
    set "MODEL=%~2"
    shift
    shift
    goto parse_args
)
if /i "%~1"=="--use-memory" (
    set "USE_MEMORY=1"
    shift
    goto parse_args
)
if /i "%~1"=="--no-memory" (
    set "NO_MEMORY=1"
    shift
    goto parse_args
)
if /i "%~1"=="--run-routine" (
    if "%~2"=="" goto err_missing_routine
    set "RUN_ROUTINE=%~2"
    shift
    shift
    goto parse_args
)
echo [ERROR] Unknown argument: "%~1"
echo Usage: launch_agent.bat [--fresh] [--gui] [--workspace "C:\path\to\folder"] [--mode auto^|guarded^|read_only] [--workflow ask^|plan^|do] [--skill ^<name^>] [--model ^<id^>] [--use-memory^|--no-memory] [--run-routine ^<name^>] [--list-skills]
pause
exit /b 1

:err_missing_ws
echo [ERROR] Missing path after --workspace.
echo Usage: launch_agent.bat [--fresh] [--gui] [--workspace "C:\path\to\folder"] [--mode auto^|guarded^|read_only] [--workflow ask^|plan^|do] [--skill ^<name^>] [--model ^<id^>] [--use-memory^|--no-memory] [--run-routine ^<name^>] [--list-skills]
pause
exit /b 1

:err_missing_mode
echo [ERROR] Missing value after --mode.
echo Usage: launch_agent.bat [--fresh] [--gui] [--workspace "C:\path\to\folder"] [--mode auto^|guarded^|read_only] [--workflow ask^|plan^|do] [--skill ^<name^>] [--model ^<id^>] [--use-memory^|--no-memory] [--run-routine ^<name^>] [--list-skills]
pause
exit /b 1

:err_missing_workflow
echo [ERROR] Missing value after --workflow.
echo Usage: launch_agent.bat [--fresh] [--gui] [--workspace "C:\path\to\folder"] [--mode auto^|guarded^|read_only] [--workflow ask^|plan^|do] [--skill ^<name^>] [--model ^<id^>] [--use-memory^|--no-memory] [--run-routine ^<name^>] [--list-skills]
pause
exit /b 1

:err_missing_skill
echo [ERROR] Missing value after --skill.
echo Usage: launch_agent.bat [--fresh] [--gui] [--workspace "C:\path\to\folder"] [--mode auto^|guarded^|read_only] [--workflow ask^|plan^|do] [--skill ^<name^>] [--model ^<id^>] [--use-memory^|--no-memory] [--run-routine ^<name^>] [--list-skills]
pause
exit /b 1

:err_missing_model
echo [ERROR] Missing value after --model.
echo Usage: launch_agent.bat [--fresh] [--gui] [--workspace "C:\path\to\folder"] [--mode auto^|guarded^|read_only] [--workflow ask^|plan^|do] [--skill ^<name^>] [--model ^<id^>] [--use-memory^|--no-memory] [--run-routine ^<name^>] [--list-skills]
pause
exit /b 1

:err_missing_routine
echo [ERROR] Missing value after --run-routine.
echo Usage: launch_agent.bat [--fresh] [--gui] [--workspace "C:\path\to\folder"] [--mode auto^|guarded^|read_only] [--workflow ask^|plan^|do] [--skill ^<name^>] [--model ^<id^>] [--use-memory^|--no-memory] [--run-routine ^<name^>] [--list-skills]
pause
exit /b 1

:args_done
if "%USE_MEMORY%"=="1" if "%NO_MEMORY%"=="1" goto err_memory_conflict
if "%GUI%"=="1" if defined RUN_ROUTINE goto err_gui_routine_conflict
if "%LIST_SKILLS%"=="1" (
    if "%GUI%"=="1" goto err_gui_list_conflict
    if defined SKILL goto err_list_skills_conflict
    if defined RUN_ROUTINE goto err_list_skills_routine_conflict
    if "%USE_MEMORY%"=="1" goto err_list_skills_memory_conflict
    if "%NO_MEMORY%"=="1" goto err_list_skills_memory_conflict
    goto args_ready
)
goto ws_check

:err_memory_conflict
echo [ERROR] --use-memory cannot be combined with --no-memory.
pause
exit /b 1

:err_gui_routine_conflict
echo [ERROR] --gui cannot be combined with --run-routine.
pause
exit /b 1

:err_gui_list_conflict
echo [ERROR] --gui cannot be combined with --list-skills.
pause
exit /b 1

:err_list_skills_conflict
echo [ERROR] --list-skills cannot be combined with --skill.
pause
exit /b 1

:err_list_skills_routine_conflict
echo [ERROR] --list-skills cannot be combined with --run-routine.
pause
exit /b 1

:err_list_skills_memory_conflict
echo [ERROR] --list-skills cannot be combined with --use-memory or --no-memory.
pause
exit /b 1

:ws_check
if not defined WORKSPACE_DIR goto mode_check
if not exist "%WORKSPACE_DIR%\" goto workspace_missing
if not "%WORKSPACE_DIR:~-1%"=="\" goto mode_check
if "%WORKSPACE_DIR:~-2%"==":\" set "WORKSPACE_DIR=%WORKSPACE_DIR%."
if not "%WORKSPACE_DIR:~-1%"=="." set "WORKSPACE_DIR=%WORKSPACE_DIR:~0,-1%"
goto mode_check

:workspace_missing
echo [ERROR] Workspace folder does not exist: "%WORKSPACE_DIR%"
pause
exit /b 1

:mode_check
if not defined MODE goto workflow_check
if /i "%MODE%"=="auto" (
    set "MODE=auto"
    goto workflow_check
)
if /i "%MODE%"=="guarded" (
    set "MODE=guarded"
    goto workflow_check
)
if /i "%MODE%"=="read_only" (
    set "MODE=read_only"
    goto workflow_check
)
echo [ERROR] Invalid --mode value: "%MODE%" (expected auto, guarded, or read_only)
echo Usage: launch_agent.bat [--fresh] [--gui] [--workspace "C:\path\to\folder"] [--mode auto^|guarded^|read_only] [--workflow ask^|plan^|do] [--skill ^<name^>] [--model ^<id^>] [--use-memory^|--no-memory] [--run-routine ^<name^>] [--list-skills]
pause
exit /b 1

:workflow_check
if not defined WORKFLOW goto args_ready
if /i "%WORKFLOW%"=="ask" (
    set "WORKFLOW=ask"
    goto args_ready
)
if /i "%WORKFLOW%"=="plan" (
    set "WORKFLOW=plan"
    goto args_ready
)
if /i "%WORKFLOW%"=="do" (
    set "WORKFLOW=do"
    goto args_ready
)
echo [ERROR] Invalid --workflow value: "%WORKFLOW%" (expected ask, plan, or do)
echo Usage: launch_agent.bat [--fresh] [--gui] [--workspace "C:\path\to\folder"] [--mode auto^|guarded^|read_only] [--workflow ask^|plan^|do] [--skill ^<name^>] [--model ^<id^>] [--use-memory^|--no-memory] [--run-routine ^<name^>] [--list-skills]
pause
exit /b 1

:args_ready
set "AHK_EXE="
set "PY_EXE="
if exist "%AGENT_DIR%\local_paths.bat" call "%AGENT_DIR%\local_paths.bat"

if not defined AHK_EXE for %%I in (AutoHotkey64.exe) do if not "%%~$PATH:I"=="" set "AHK_EXE=%%~$PATH:I"
if not defined AHK_EXE if exist "%ProgramFiles%\AutoHotkey\v2\AutoHotkey64.exe" set "AHK_EXE=%ProgramFiles%\AutoHotkey\v2\AutoHotkey64.exe"
if not defined AHK_EXE if exist "%ProgramFiles(x86)%\AutoHotkey\v2\AutoHotkey64.exe" set "AHK_EXE=%ProgramFiles(x86)%\AutoHotkey\v2\AutoHotkey64.exe"
if not defined AHK_EXE if exist "%LocalAppData%\Programs\AutoHotkey\v2\AutoHotkey64.exe" set "AHK_EXE=%LocalAppData%\Programs\AutoHotkey\v2\AutoHotkey64.exe"

if not defined PY_EXE for %%I in (python.exe) do if not "%%~$PATH:I"=="" set "PY_EXE=%%~$PATH:I"
if not defined PY_EXE if exist "C:\msys64\mingw64\bin\python.exe" set "PY_EXE=C:\msys64\mingw64\bin\python.exe"

if "%LIST_SKILLS%"=="1" (
    if not defined PY_EXE (
        echo [ERROR] Python executable not found.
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
    "%PY_EXE%" "%PY_SCRIPT%" --list-skills
    exit /b %errorlevel%
)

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

set "WIN_TITLE=Agent Orchestrator"
if "%GUI%"=="1" set "WIN_TITLE=NoKeyAgent GUI"

if defined WORKSPACE_DIR echo [INFO] Workspace: "%WORKSPACE_DIR%"
if defined MODE echo [INFO] Mode: %MODE%
if defined WORKFLOW echo [INFO] Workflow: %WORKFLOW%
if defined SKILL echo [INFO] Skill: %SKILL%
if defined MODEL echo [INFO] Model: %MODEL%
if "%USE_MEMORY%"=="1" echo [INFO] Memory: enabled
if "%NO_MEMORY%"=="1" echo [INFO] Memory: disabled
if defined RUN_ROUTINE echo [INFO] Routine: %RUN_ROUTINE%

set "RUNNER_PS1=%AGENT_DIR%\ahk_python_runner.ps1"
set "RUNNER_ARGS=-AhkExe "%AHK_EXE%" -AhkScript "%AHK_SCRIPT%" -PyExe "%PY_EXE%" -PyScript "%PY_SCRIPT%""
if "%GUI%"=="1" set "RUNNER_ARGS=%RUNNER_ARGS% -Gui"
if defined WORKSPACE_DIR set "RUNNER_ARGS=%RUNNER_ARGS% -Workspace "%WORKSPACE_DIR%""
if defined MODE set "RUNNER_ARGS=%RUNNER_ARGS% -Mode "%MODE%""
if defined WORKFLOW set "RUNNER_ARGS=%RUNNER_ARGS% -Workflow "%WORKFLOW%""
if defined SKILL set "RUNNER_ARGS=%RUNNER_ARGS% -Skill "%SKILL%""
if defined MODEL set "RUNNER_ARGS=%RUNNER_ARGS% -Model "%MODEL%""
if "%USE_MEMORY%"=="1" set "RUNNER_ARGS=%RUNNER_ARGS% -UseMemory"
if "%NO_MEMORY%"=="1" set "RUNNER_ARGS=%RUNNER_ARGS% -NoMemory"
if defined RUN_ROUTINE set "RUNNER_ARGS=%RUNNER_ARGS% -RunRoutine "%RUN_ROUTINE%"

start "%WIN_TITLE%" /d "%AGENT_DIR%" cmd /k powershell -NoProfile -ExecutionPolicy Bypass -File "%RUNNER_PS1%" %RUNNER_ARGS%
exit /b 0
