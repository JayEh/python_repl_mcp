@echo off
setlocal

set "ROOT=%~dp0"
set "VENV_PYTHON=%ROOT%.venv\Scripts\python.exe"

if not exist "%VENV_PYTHON%" (
    1>&2 echo Missing workspace virtualenv interpreter: "%VENV_PYTHON%"
    1>&2 echo Create ".venv" in the workspace before using this launcher.
    exit /b 1
)

cd /d "%ROOT%" || exit /b 1

if defined PYTHONPATH (
    set "PYTHONPATH=%ROOT%src;%PYTHONPATH%"
) else (
    set "PYTHONPATH=%ROOT%src"
)

"%VENV_PYTHON%" -u -m copilot_python_repl_mcp %*
exit /b %ERRORLEVEL%
