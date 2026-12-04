@echo off
rem Installs the tools of Utils\Bin\Windows that are not kept in git: runs the install.ps1 of every folder beside this
rem file that has one (since 2026-11-30: Python3), each installing its tool into its own folder and doing nothing when
rem it is up to date. Run it once after cloning and again after a pull that changes one of them (Utils\Bin\README.md).
rem
rem The parameters go to every install.ps1 as they are: -Force reinstalls, -Source <folder> installs without the
rem network from a folder holding what each of them would download. Exit code 1 when any of them failed.
rem A .cmd because Windows' default execution policy refuses .ps1 files.
setlocal
set failed=0
for /d %%D in ("%~dp0*") do (
    if exist "%%~D\install.ps1" (
        echo [%%~nxD]
        powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%%~D\install.ps1" %*
        if errorlevel 1 set failed=1
    )
)
exit /b %failed%
