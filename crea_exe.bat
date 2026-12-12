@echo off
cd /d "%~dp0"
echo === Creazione di Backup PC.exe ===
where py >nul 2>nul
if errorlevel 1 (
  echo Python non trovato. Installa Python 3 da python.org con "tcl/tk and IDLE" e "py launcher", poi rilancia.
  pause
  exit /b 1
)
py -m pip install --upgrade pyinstaller
if errorlevel 1 goto errore
py -m PyInstaller --noconfirm --clean --onefile --windowed --name "Backup PC" --icon "backup_icona.ico" --add-data "backup_icona.ico;." backup_pc.pyw
if errorlevel 1 goto errore
echo.
echo Fatto: dist\Backup PC.exe
pause
exit /b 0
:errore
echo Errore nella creazione dell exe.
pause
exit /b 1
