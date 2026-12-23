@echo off
rem ===========================================================================
rem  uptime-monitor - arranque en Windows con doble clic
rem  Arranca el monitor, la API y el dashboard, y abre el dashboard en el navegador.
rem  Para pararlo: cierra esta ventana o pulsa Ctrl+C.
rem  Requisitos: Python 3.12+ y uv  (pip install uv).
rem  El navegador se abre en el puerto 8080; si cambias UPTIME_API_PORT en .env,
rem  abre el dashboard a mano. UPTIME_NO_BROWSER=1 evita que se abra.
rem ===========================================================================
setlocal
title Uptime Monitor
cd /d "%~dp0..\.."

if not exist "config.yaml" (
    copy /y "config.example.yaml" "config.yaml" >nul
    echo Creado config.yaml a partir de config.example.yaml: pon ahi tus servicios.
)

set "UV=uv"
where uv >nul 2>nul || set "UV=python -m uv"

echo Comprobando config.yaml y dependencias...
%UV% run uptime-monitor validate-config
if errorlevel 1 goto :failed

if not defined UPTIME_NO_BROWSER start "" /min powershell -NoProfile -WindowStyle Hidden -Command "$u = 'http://127.0.0.1:8080/'; for ($i = 0; $i -lt 60; $i++) { try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 ($u + 'health') | Out-Null; Start-Process $u; break } catch { Start-Sleep 1 } }"

%UV% run uptime-monitor run
if errorlevel 1 goto :failed
exit /b 0

:failed
echo.
echo Algo ha fallado: lee el mensaje de arriba, corrige config.yaml o .env y vuelve a abrirlo.
pause
exit /b 1
