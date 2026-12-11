@echo off
setlocal
echo ========================================
echo  Build do Servico de Ativos
echo ========================================
echo.

cd /d "%~dp0"

echo [1/4] Instalando dependencias...
pip install -r requirements.txt || goto :erro

echo.
echo [2/4] Limpando builds anteriores...
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist
if exist servico_ativos.spec del servico_ativos.spec

echo.
echo [3/4] Compilando executavel...
pyinstaller --noconfirm --onefile --name servico_ativos ^
    --hidden-import pika ^
    --hidden-import pymongo ^
    --hidden-import dns ^
    --hidden-import dns.resolver ^
    --hidden-import dns.asyncresolver ^
    --hidden-import socks ^
    --collect-submodules pymongo ^
    consumer.py || goto :erro

echo.
echo [4/4] Copiando configuracao...
if exist config.json copy /y config.json dist\config.json >nul
if not exist dist\config.json if exist config.example.json copy /y config.example.json dist\config.json >nul

if not exist dist\servico_ativos.exe goto :erro

echo.
echo ========================================
echo  BUILD CONCLUIDO!
echo ========================================
echo.
echo  Executavel: dist\servico_ativos.exe
echo  Config:     dist\config.json
echo.
pause
exit /b 0

:erro
echo.
echo [ERRO] Falha no build. Verifique as mensagens acima.
pause
exit /b 1
