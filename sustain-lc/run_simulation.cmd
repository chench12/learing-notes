@echo off
setlocal
set "TEMP=D:\LC-Opt-runtime\tmp"
set "TMP=%TEMP%"
call D:\Anaconda\condabin\conda.bat activate D:\LC-Opt-runtime\env
if errorlevel 1 exit /b 1
cd /d "%~dp0sustain-lc"
python "%~dp0smoke_test.py"
exit /b %errorlevel%
