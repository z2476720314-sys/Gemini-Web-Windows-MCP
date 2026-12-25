@echo off
setlocal
pushd "%~dp0"
set "PY=%~dp0.runtime\service-venv\Scripts\python.exe"

if not exist "%PY%" (
    echo Missing service interpreter: %PY%
    echo Run: uv venv .runtime\service-venv --python ^<python3.14^>
    goto failure
)

rem `start` launches the supervisor through pythonw.exe: no console is created.
rem This window belongs to the shell that typed the command and can be closed.
"%PY%" -B watchdog_ctl.py %*
set "RC=%ERRORLEVEL%"
popd
exit /b %RC%

:failure
popd
exit /b 1
