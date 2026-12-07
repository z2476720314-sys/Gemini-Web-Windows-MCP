@echo off
setlocal
pushd "%~dp0" || exit /b 1
set "MCP_MODE="
if /I "%~1"=="--background" (
    set "MCP_MODE=--background"
    shift
)
set "MCP_WORKSPACE=%~1"
if not defined MCP_WORKSPACE set "MCP_WORKSPACE=%~dp0workspace"
if not exist "%MCP_WORKSPACE%\" mkdir "%MCP_WORKSPACE%" || goto failure
set "MCP_PORT=18768"
if not "%~2"=="" set "MCP_PORT=%~2"
set "PYTHONUTF8=1"
set "FASTMCP_NO_BANNER=1"
if defined GEMINI_MCP_PYTHON (
    "%GEMINI_MCP_PYTHON%" -B bridge.py "%MCP_WORKSPACE%" --port "%MCP_PORT%" %MCP_MODE%
) else (
    where uv.exe >nul 2>&1 || (echo Install uv and add it to PATH, or set GEMINI_MCP_PYTHON. & goto failure)
    if not defined UV_CACHE_DIR set "UV_CACHE_DIR=%~dp0.runtime\uv-cache"
    if not defined UV_PYTHON_INSTALL_DIR set "UV_PYTHON_INSTALL_DIR=%~dp0.runtime\python"
    uv run --no-project --python 3.14 --with-requirements requirements.txt python -B bridge.py "%MCP_WORKSPACE%" --port "%MCP_PORT%" %MCP_MODE%
)
if errorlevel 1 goto failure
popd
exit /b 0

:failure
echo Gemini Web MCP could not start. See the message above.
popd
exit /b 1
