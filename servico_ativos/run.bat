@echo off
setlocal
cd /d "%~dp0"

if exist "servico_ativos.exe" (
    "servico_ativos.exe" --config "config.json"
) else (
    python consumer.py --config "config.json"
)

if errorlevel 1 (
    echo.
    echo [ERRO] O servico terminou com falha. Verifique consumer.log.
    pause
)
