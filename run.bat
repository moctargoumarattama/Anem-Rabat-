@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo ==================================================
echo   ANEM Rabat — Demarrage du serveur local
echo ==================================================
echo.

if not exist ".venv\Scripts\python.exe" (
    echo [1/3] Creation de l'environnement virtuel Python...
    python -m venv .venv
    if errorlevel 1 (
        echo ERREUR : Python 3 n'a pas ete trouve dans le PATH.
        pause
        exit /b 1
    )
    echo [2/3] Installation des dependances...
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo ERREUR : Echec de l'installation des dependances.
        pause
        exit /b 1
    )
)

if not exist "data\anemrabat.db" (
    echo [Init] Initialisation de la base SQLite et optimisation des medias...
    ".venv\Scripts\python.exe" seed.py
    if errorlevel 1 (
        echo ERREUR : Echec de l'initialisation seed.py.
        pause
        exit /b 1
    )
)

echo.
echo   Site public  : http://127.0.0.1:8000
echo   Back-office  : http://127.0.0.1:8000/admin
echo   Admin (dev)  : admin / anemrabat2026
echo.
echo   Appuyez sur Ctrl + C pour arreter le serveur.
echo ==================================================
echo.

:: Ouvre automatiquement le navigateur apres 2 secondes
start "" /b cmd /c "timeout /t 2 /nobreak >nul && start http://127.0.0.1:8000"

".venv\Scripts\python.exe" -m uvicorn main:app --host 127.0.0.1 --port 8000 --reload
if errorlevel 1 (
    echo.
    echo Le serveur s'est arrete avec une erreur.
    pause
)
endlocal
