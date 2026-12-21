@echo off
rem Builds dist\DGBuilder\DGBuilder.exe  (needs Python 3.10+ on PATH).  Not tested on Windows by the author.
setlocal
cd /d "%~dp0"
python -m venv .venv || goto :err
call .venv\Scripts\activate.bat || goto :err
python -m pip install --upgrade pip || goto :err
python -m pip install -r requirements.txt pyinstaller || goto :err
python -m dgb.make_ico dgbuilder.ico || goto :err
python -m PyInstaller --noconfirm --windowed --icon dgbuilder.ico --name DGBuilder --paths . --collect-submodules paramiko --collect-submodules dgb run_dgbuilder.py || goto :err
echo.
echo Done: dist\DGBuilder\DGBuilder.exe
goto :eof
:err
echo Build failed.
exit /b 1
