@echo off
rem tuya.cmd - control Tuya smart sockets on the LAN: runs Source\tuya.py with the project's own Python.
rem "tuya.cmd --help" and README.md list the commands. The Python comes from Utils\Bin\Windows\install.cmd.
setlocal
set "PY=%~dp0Utils\Bin\Windows\Python3\python.exe"
if not exist "%PY%" (
    echo {"ok": false, "error": "no Python in Utils/Bin/Windows/Python3: run Utils/Bin/Windows/install.cmd"}
    exit /b 2
)
"%PY%" -I "%~dp0Source\tuya.py" %*
exit /b %errorlevel%
