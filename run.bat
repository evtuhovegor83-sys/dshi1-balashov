@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [INFO] Виртуальное окружение .venv не найдено — ищу Python 3...
    set "PY_CMD="

    py -3 --version >nul 2>&1
    if !errorlevel! equ 0 (
        set "PY_CMD=py -3"
    )

    if "!PY_CMD!"=="" (
        python --version >nul 2>&1
        if !errorlevel! equ 0 (
            set "PY_CMD=python"
        )
    )

    if "!PY_CMD!"=="" (
        for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*" "C:\Python3*" "C:\Program Files\Python3*") do (
            if exist "%%~D\python.exe" set "PY_CMD=%%~D\python.exe"
        )
    )

    if "!PY_CMD!"=="" (
        echo.
        echo [ERROR] Python 3 не найден на этом компьютере!
        echo 1. Скачайте Python 3.12 или 3.13 с сайта https://www.python.org/downloads/
        echo 2. При установке ОБЯЗАТЕЛЬНО поставьте галочку "Add python.exe to PATH".
        echo 3. После установки снова запустите run.bat.
        echo.
        pause
        exit /b 1
    )

    echo [INFO] Найден Python: !PY_CMD! — создаю .venv...
    if "!PY_CMD!"=="py -3" (
        py -3 -m venv .venv
    ) else (
        "!PY_CMD!" -m venv .venv
    )
    if not exist ".venv\Scripts\python.exe" (
        echo [ERROR] Не удалось создать виртуальное окружение .venv.
        pause
        exit /b 1
    )

    echo [INFO] Устанавливаю зависимости приложения (нужен интернет на 15-30 сек)...
    ".venv\Scripts\python.exe" -m pip install --upgrade pip >nul 2>&1
    ".venv\Scripts\pip.exe" install fastapi "uvicorn[standard]" sqlalchemy jinja2 python-multipart argon2-cffi
    if errorlevel 1 (
        echo [ERROR] Не удалось установить зависимости. Проверьте подключение к интернету.
        pause
        exit /b 1
    )
)

if not exist "data\dshi1.db" (
    echo [INFO] Первичный запуск: создаю базу данных и свежие даты прослушиваний...
    ".venv\Scripts\python.exe" seed.py
    if errorlevel 1 (
        echo [ERROR] Ошибка инициализации базы данных.
        pause
        exit /b 1
    )
)

echo.
echo [OK] Запуск портала ГУ ДО «ДШИ № 1» г. Балашова: http://127.0.0.1:8000
echo [INFO] Чтобы остановить сервер, закройте это окно или нажмите Ctrl+C.
echo.
start /b "" cmd /c "timeout /t 2 /nobreak >nul && start http://127.0.0.1:8000"
".venv\Scripts\python.exe" -m uvicorn app.main:app --host 127.0.0.1 --port 8000
