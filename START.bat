@echo off
rem Job Application Agent launcher. Never submits applications, never sends email to employers.
rem Usage: START.bat            (menu)
rem        START.bat daily      (full daily run)
rem        START.bat scan       (one quick incremental scan, no Codex)
setlocal
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
set PY=.venv\Scripts\python.exe
if not exist "%PY%" (
  echo The project virtual environment is missing: %CD%\.venv
  pause
  exit /b 1
)
set CHOICE=%1
if "%CHOICE%"=="" (
  echo.
  echo  Job Application Agent  -  nothing is ever submitted automatically
  echo  ----------------------------------------------------------------
  echo   1  Daily run: discover, rank, tailored resumes, packages, report
  echo   2  Quick scan for new jobs ^(no Codex, no resumes^)
  echo   3  Shortlist of 2027 new-grad roles
  echo   4  Status of applications
  echo   5  Daily report only
  echo   6  Source coverage report
  echo   7  Daily run WITHOUT resumes ^(discovery + ranking only^)
  echo.
  set /p CHOICE=Choose 1-7: 
)
if /i "%CHOICE%"=="daily" set CHOICE=1
if /i "%CHOICE%"=="scan" set CHOICE=2
if "%CHOICE%"=="1" "%PY%" -m job_agent daily
if "%CHOICE%"=="2" "%PY%" -m job_agent scan
if "%CHOICE%"=="3" "%PY%" -m job_agent shortlist
if "%CHOICE%"=="4" "%PY%" -m job_agent status
if "%CHOICE%"=="5" "%PY%" -m job_agent daily-report
if "%CHOICE%"=="6" "%PY%" -m job_agent source-report
if "%CHOICE%"=="7" "%PY%" -m job_agent daily --no-resumes
echo.
echo Done. Reports are in %CD%\reports
if "%1"=="" pause
endlocal
