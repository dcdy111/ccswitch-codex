@echo off
setlocal EnableExtensions
chcp 65001 >nul
title Codex History Manual Sync

set "SCRIPT=%~dp0codex_history_sync.py"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"
set "WAS_RUNNING=0"
set "READ_ONLY=0"
set "NO_RESTART=0"
set "NO_PAUSE=0"
set "CODEX_EXE_PATH="
set "CHATGPT_EXE_PATH="
set "PY_ARGS="

:parse_args
if "%~1"=="" goto args_done
if /I "%~1"=="--dry-run" set "READ_ONLY=1"
if /I "%~1"=="-h" set "READ_ONLY=1"
if /I "%~1"=="--help" set "READ_ONLY=1"
if /I "%~1"=="--no-restart" (
    set "NO_RESTART=1"
    shift
    goto parse_args
)
if /I "%~1"=="--no-pause" (
    set "NO_PAUSE=1"
    shift
    goto parse_args
)
set "PY_ARGS=%PY_ARGS% %1"
shift
goto parse_args

:args_done
echo ========================================
echo Codex History Manual Sync
echo ========================================
echo Switch to the target provider in CC Switch first.
echo.

if not exist "%SCRIPT%" goto script_missing

call :find_python
if errorlevel 1 (
    echo [ERROR] Python 3.8+ was not found.
    echo Please install Python 3.8 or newer and make sure python or py is in PATH.
    goto failed
)

if "%READ_ONLY%"=="1" goto run_readonly

call :detect_running
if "%WAS_RUNNING%"=="1" (
    echo Closing Codex before sync...
    call :close_codex
    if errorlevel 1 (
        echo [ERROR] Codex is still running. Please close Codex manually and try again.
        goto failed
    )
)

"%PYTHON_EXE%" %PYTHON_PREFIX% "%SCRIPT%"%PY_ARGS%
set "EXIT_CODE=%ERRORLEVEL%"
goto finish

:run_readonly
"%PYTHON_EXE%" %PYTHON_PREFIX% "%SCRIPT%"%PY_ARGS%
set "EXIT_CODE=%ERRORLEVEL%"
echo.
if "%EXIT_CODE%"=="0" echo [OK] Check completed.
if not "%EXIT_CODE%"=="0" echo [ERROR] Check failed. Exit code: %EXIT_CODE%
exit /b %EXIT_CODE%

:finish
if "%WAS_RUNNING%"=="1" if "%NO_RESTART%"=="0" call :relaunch_codex

echo.
if not "%EXIT_CODE%"=="0" goto sync_failed
echo [OK] History sync completed.
echo.
if "%NO_PAUSE%"=="0" pause
exit /b 0

:sync_failed
echo [ERROR] History sync failed. Exit code: %EXIT_CODE%
echo.
if "%NO_PAUSE%"=="0" pause
exit /b %EXIT_CODE%

:script_missing
echo [ERROR] Sync script was not found:
echo %SCRIPT%

:failed
echo.
if "%NO_PAUSE%"=="0" pause
exit /b 1

:find_python
set "PYTHON_EXE="
set "PYTHON_PREFIX="

where py.exe >nul 2>nul
if not errorlevel 1 (
    py.exe -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 8) else 1)" >nul 2>nul
    if not errorlevel 1 (
        set "PYTHON_EXE=py.exe"
        set "PYTHON_PREFIX=-3"
        exit /b 0
    )
)

for /f "delims=" %%P in ('where python.exe 2^>nul') do (
    "%%~P" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 8) else 1)" >nul 2>nul
    if not errorlevel 1 (
        set "PYTHON_EXE=%%~P"
        set "PYTHON_PREFIX="
        exit /b 0
    )
)
exit /b 1

:detect_running
set "WAS_RUNNING=0"
tasklist /FI "IMAGENAME eq ChatGPT.exe" 2>nul | find /I "ChatGPT.exe" >nul
if not errorlevel 1 set "WAS_RUNNING=1"
tasklist /FI "IMAGENAME eq Codex.exe" 2>nul | find /I "Codex.exe" >nul
if not errorlevel 1 set "WAS_RUNNING=1"
if "%WAS_RUNNING%"=="0" exit /b 0

for /f "usebackq delims=" %%E in (`powershell -NoProfile -Command "(Get-Process -Name 'Codex' -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Path)" 2^>nul`) do (
    set "CODEX_EXE_PATH=%%E"
)
for /f "usebackq delims=" %%E in (`powershell -NoProfile -Command "(Get-Process -Name 'ChatGPT' -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Path)" 2^>nul`) do (
    set "CHATGPT_EXE_PATH=%%E"
)
exit /b 0

:close_codex
taskkill /IM ChatGPT.exe >nul 2>nul
taskkill /IM Codex.exe >nul 2>nul

for /L %%I in (1,1,5) do (
    call :is_codex_running
    if errorlevel 1 exit /b 0
    timeout /t 1 /nobreak >nul
)

taskkill /IM ChatGPT.exe /F >nul 2>nul
taskkill /IM Codex.exe /F >nul 2>nul

for /L %%I in (1,1,5) do (
    call :is_codex_running
    if errorlevel 1 exit /b 0
    timeout /t 1 /nobreak >nul
)

call :is_codex_running
if errorlevel 1 exit /b 0
exit /b 1

:is_codex_running
tasklist /FI "IMAGENAME eq ChatGPT.exe" 2>nul | find /I "ChatGPT.exe" >nul
if not errorlevel 1 exit /b 0
tasklist /FI "IMAGENAME eq Codex.exe" 2>nul | find /I "Codex.exe" >nul
if not errorlevel 1 exit /b 0
exit /b 1

:relaunch_codex
set "APP_ID="
for /f "usebackq delims=" %%A in (`powershell -NoProfile -Command "(Get-StartApps | Where-Object { $_.AppID -like '*OpenAI.Codex*' } | Select-Object -First 1 -ExpandProperty AppID)" 2^>nul`) do (
    set "APP_ID=%%A"
)
if defined APP_ID (
    start "" explorer.exe "shell:AppsFolder\%APP_ID%"
    exit /b 0
)
if defined CODEX_EXE_PATH if exist "%CODEX_EXE_PATH%" (
    start "" "%CODEX_EXE_PATH%"
    exit /b 0
)
if defined CHATGPT_EXE_PATH if exist "%CHATGPT_EXE_PATH%" (
    start "" "%CHATGPT_EXE_PATH%"
    exit /b 0
)
echo [WARN] Could not automatically locate Codex to relaunch; please open Codex manually.
exit /b 0
