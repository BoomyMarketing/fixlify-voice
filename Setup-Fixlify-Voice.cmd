@echo off
setlocal
cd /d "%~dp0" || exit /b 1
where py.exe >nul 2>nul || goto :missing
py -3.11 -I -S -B "%~dp0portable.py" setup
if errorlevel 1 goto :failed
pause
exit /b 0
:missing
echo Install Python 3.11 x64 with the Python launcher. See README.md.
:failed
echo Fixlify Voice did not complete this step.
pause
exit /b 1
