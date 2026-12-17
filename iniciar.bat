@echo off
setlocal
cd /d "%~dp0"
title Baixador do YouTube

if not exist ".venv\Scripts\python.exe" (
    echo Primeira execucao: preparando o ambiente, aguarde...
    where py >nul 2>nul && (py -3 -m venv .venv) || (python -m venv .venv)
    if not exist ".venv\Scripts\python.exe" (
        echo.
        echo Python nao encontrado. Instale com:  winget install Python.Python.3.13
        pause
        exit /b 1
    )
    ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q -r requirements.txt
)

rem O YouTube muda com frequencia: mantem o yt-dlp sempre atualizado.
echo Verificando atualizacoes do yt-dlp...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q --retries 0 --timeout 8 -U "yt-dlp[default]" >nul 2>nul

".venv\Scripts\python.exe" app.py %*
if errorlevel 1 pause
