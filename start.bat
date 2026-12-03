@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist .env (
    copy .env.example .env >nul
    echo Создан файл .env. Откройте его и заполните BOT_TOKEN и ADMIN_IDS.
    notepad .env
    echo После сохранения файла запустите start.bat ещё раз.
    pause
    exit /b 0
)

if not exist .venv\Scripts\python.exe (
    echo Создание виртуального окружения...
    python -m venv .venv
    if errorlevel 1 goto error
)

call .venv\Scripts\activate.bat
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
if errorlevel 1 goto error

python bot.py
if errorlevel 1 goto error
exit /b 0

:error
echo.
echo Произошла ошибка. Проверьте Python, интернет и файл .env.
pause
