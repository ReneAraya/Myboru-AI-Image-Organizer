@echo off
setlocal
pushd "%~dp0" || exit /b 1
if not exist ".venv\Scripts\pythonw.exe" (
    echo No se encontro .venv. Sigue las instrucciones del README.md.
    pause
    popd
    exit /b 1
)
start "" "%~dp0.venv\Scripts\pythonw.exe" -B -m animelibrary
popd
