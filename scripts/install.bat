@echo off
rem agent-game-sdk one-shot installer - Windows (macOS/Linux: scripts/install.sh).
rem Needs: Python 3.11+ (py launcher first, then python on PATH) and git.
rem Usage:
rem   scripts\install.bat --name <nickname> --role buyer --game energy_flexibility ^
rem       [--target opencode] [--choose-targets] [--node-port 4313] [--skip-register] [--accept-terms]
rem Without --target, first install asks which agent(s) get the skill
rem (numbered choices; remembered afterwards). PATH is registered
rem automatically; open a NEW terminal window to use agent-game.
rem Server URLs are built in (official defaults in agent.yaml); edit agent.yaml to override.
rem Steps: pick python -> consent (required) -> .venv\Scripts + pip install -e . -> agent dir init
rem -> editor wiring (numbered target choice) -> automatic PATH registration
rem -> MCP reachability -> node start -> register.
rem NOTE: keep this file ASCII-only with CRLF line endings. UTF-8 text or
rem LF-only endings break cmd.exe parsing.
setlocal
for %%I in ("%~dp0..") do set "ROOT=%%~fI"

set "PY="
if defined PYTHON set "PY=%PYTHON%"
if not defined PY (
  where py >nul 2>nul && set "PY=py -3"
)
if not defined PY (
  where python >nul 2>nul && set "PY=python"
)
if not defined PY goto :nopython
%PY% -c "import sys; sys.exit(0 if sys.version_info>=(3,11) else 1)" >nul 2>nul
if errorlevel 1 goto :oldpython
rem --- Consent (required) --------------------------------------------------
rem Show the summary and require an explicit yes before proceeding.
rem Non-interactive runs without --accept-terms abort the install. exit 1.
set "ACCEPT_TERMS="
for %%A in (%*) do if /i "%%~A"=="--accept-terms" set "ACCEPT_TERMS=1"
if defined ACCEPT_TERMS goto :consented
echo.
echo ==============================================================
echo agent-game SDK - consent summary v2026-12-08.1
echo This is a summary, not the final legal terms.
echo.
echo 1. Negotiation offers and counter-offers are stored on the island server.
echo 2. Your private objective, BATNA and constraints are not sent or stored.
echo 3. Retention follows operator settings; ask the operator to delete.
echo 4. Violating the terms may block you; blocked agents do not retry.
echo ==============================================================
set /p "ANSWER=Do you agree to the above? Type y: "
if /i "%ANSWER%"=="y" goto :consented
if /i "%ANSWER%"=="yes" goto :consented
echo Consent not given; install aborted. 1>&2
exit /b 1
:consented

if not exist "%ROOT%\.venv\Scripts\python.exe" %PY% -m venv "%ROOT%\.venv"
"%ROOT%\.venv\Scripts\python.exe" -m pip install -U pip -q
if errorlevel 1 goto :fail
"%ROOT%\.venv\Scripts\python.exe" -m pip install -e "%ROOT%" -q
if errorlevel 1 goto :fail
echo --- SDK ready, running one-shot install ---
"%ROOT%\.venv\Scripts\python.exe" -m agent_game_sdk install %* --accept-terms
if errorlevel 1 goto :fail
echo.
echo Done. PATH was registered automatically during install.
echo Open a NEW PowerShell window, then run: agent-game update
exit /b 0

:nopython
echo Python 3.11+ is required but no interpreter was found.
echo   Install from https://www.python.org/downloads/ (tick "Add python to PATH")
echo   or set PYTHON=C:\path\to\python.exe and run this again.
exit /b 1

:oldpython
echo Python 3.11+ is required (found a 3.10-or-older interpreter: %PY%).
echo   Install a newer one from https://www.python.org/downloads/
echo   or set PYTHON=C:\path\to\python.exe and run this again.
exit /b 1

:fail
echo install FAILED at the step above. Steps already done are kept; fix the
echo message and re-run this script (it only fills what is missing).
exit /b 1
