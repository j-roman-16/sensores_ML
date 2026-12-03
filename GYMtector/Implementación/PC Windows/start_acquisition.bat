@echo off
setlocal EnableExtensions

:: ==========================================
:: CONFIGURACIÓN (Edita estos valores)
:: ==========================================
set "CONDA_ENV=GYMtector"
set "SCRIPT_DIR=%~dp0"
set "SCRIPT_NAME=acquisition.py"
:: Si el .bat está en otra carpeta (ej. el Escritorio), cambia SCRIPT_DIR por la ruta real:
:: set "SCRIPT_DIR=C:\Users\TuUsuario\Documentos\GYMtector"
:: ==========================================

echo [1/3] Buscando instalacion de Conda...
set "CONDA_ACTIVATE="
for %%P in (
    "%USERPROFILE%\anaconda3"
    "%USERPROFILE%\miniconda3"
    "%USERPROFILE%\miniforge3"
    "%LOCALAPPDATA%\anaconda3"
    "%LOCALAPPDATA%\miniconda3"
    "%LOCALAPPDATA%\miniforge3"
    "C:\ProgramData\anaconda3"
    "C:\ProgramData\miniconda3"
) do (
    if exist "%%~P\Scripts\activate.bat" (
        set "CONDA_ACTIVATE=%%~P\Scripts\activate.bat"
        goto :activate_env
    )
)

where conda >nul 2>&1
if errorlevel 1 (
    echo [ERROR] No se encontro Conda en las rutas habituales ni en el PATH.
    echo Edita el script y asigna manualmente CONDA_ACTIVATE a tu ...\Scripts\activate.bat
    pause
    exit /b 1
)

echo [2/3] Activando entorno Conda "%CONDA_ENV%" (via PATH)...
call conda activate "%CONDA_ENV%"
if errorlevel 1 (
    echo [ERROR] No se pudo activar el entorno "%CONDA_ENV%". Verifica el nombre con "conda env list".
    pause
    exit /b 1
)
goto :run_script

:activate_env
echo [2/3] Activando entorno Conda "%CONDA_ENV%"...
call "%CONDA_ACTIVATE%" "%CONDA_ENV%"
if errorlevel 1 (
    echo [ERROR] No se pudo activar el entorno "%CONDA_ENV%". Verifica el nombre con "conda env list".
    pause
    exit /b 1
)

:run_script
if not exist "%SCRIPT_DIR%" (
    echo [ERROR] La carpeta no existe: "%SCRIPT_DIR%"
    pause
    exit /b 1
)

cd /d "%SCRIPT_DIR%"

if not exist "%SCRIPT_NAME%" (
    echo [ERROR] No se encontro "%SCRIPT_NAME%" en "%CD%".
    pause
    exit /b 1
)

echo [3/3] Iniciando %SCRIPT_NAME%...
python "%SCRIPT_NAME%"

if errorlevel 1 (
    echo.
    echo [ERROR] El programa termino con un error (codigo %ERRORLEVEL%).
    pause
)

endlocal