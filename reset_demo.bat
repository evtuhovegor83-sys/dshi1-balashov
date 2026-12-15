@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] Виртуальное окружение .venv не найдено.
    pause
    exit /b 1
)

echo [INFO] Сброс демо-базы и обновление дат прослушиваний...
del /f /q "data\dshi1.db" "data\dshi1.db-wal" "data\dshi1.db-shm" 2>nul
if exist "data\dshi1.db" (
    echo [ERROR] База занята запущенным сервером! Сначала закрой окно run.bat, затем запусти reset_demo.bat ещё раз.
    pause
    exit /b 1
)

".venv\Scripts\python.exe" seed.py
echo [OK] База обновлена к чистому стартовому состоянию! Теперь запускай run.bat.
pause
