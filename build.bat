@echo off
setlocal
echo ========================================
echo  Build do Coletor de Maquina (agente + instalador)
echo ========================================
echo.

cd /d "%~dp0"

echo [1/6] Limpando builds anteriores...
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist
if exist build_instalador rmdir /s /q build_instalador
if exist dist_instalador rmdir /s /q dist_instalador
if exist *.spec del *.spec

echo.
echo [2/6] Instalando dependencias...
pip install -r requirements.txt || goto :erro

echo.
echo [3/6] Compilando o agente...
pyinstaller --noconfirm --onefile --name coletor_maquina ^
    --add-data "config.json;." ^
    --hidden-import psutil ^
    --hidden-import psutil._psutil_windows ^
    --hidden-import psutil._psutil_linux ^
    --hidden-import psutil._psutil_osx ^
    --hidden-import socket ^
    --hidden-import uuid ^
    --hidden-import platform ^
    --hidden-import json ^
    --hidden-import datetime ^
    --hidden-import pika ^
    main.py || goto :erro

if not exist "dist\coletor_maquina.exe" goto :erro
copy /y config.json dist\config.json >nul

echo.
echo [4/6] Compilando o instalador (embutindo o agente)...
pyinstaller --noconfirm --onefile --name Instalador_Coletor_Maquina ^
    --add-data "dist\coletor_maquina.exe;." ^
    --add-data "config.json;." ^
    --distpath dist_instalador ^
    --workpath build_instalador ^
    instalador.py || goto :erro

echo.
echo [5/6] Copiando instalador para dist...
copy /y "dist_instalador\Instalador_Coletor_Maquina.exe" "dist\Instalador_Coletor_Maquina.exe" >nul || goto :erro

echo.
echo [6/6] Verificando resultado...
if not exist "dist\coletor_maquina.exe" goto :erro
if not exist "dist\Instalador_Coletor_Maquina.exe" goto :erro

echo.
echo ========================================
echo  BUILD CONCLUIDO COM SUCESSO!
echo ========================================
echo.
echo  Agente:     dist\coletor_maquina.exe
echo  Instalador: dist\Instalador_Coletor_Maquina.exe
echo  Config:     dist\config.json
echo.
echo  Para instalar (sem admin):
echo    dist\Instalador_Coletor_Maquina.exe
echo  Instalacao silenciosa:
echo    dist\Instalador_Coletor_Maquina.exe --silent --testar
echo.
pause
exit /b 0

:erro
echo.
echo [ERRO] Falha no build. Verifique as mensagens acima.
pause
exit /b 1
