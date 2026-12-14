@echo off
setlocal enabledelayedexpansion

:: ============================================================
:: Yuuu_MacroRecorder build script
:: Usage: double-click, or run "build.bat" from cmd
:: ============================================================

set "VENV_DIR=build_env"
set "MAIN_FILE=main.py"
set "APP_NAME=Yuuu_MacroRecorder"
set "ICON_FILE=icon.ico"

:: Path to the folder containing upx.exe. Leave empty to skip UPX.
set "UPX_DIR=C:\yu\programing\upx-5.3.1-win64"

echo ============================================================
echo [1/5] Checking/creating clean venv: %VENV_DIR%
echo ============================================================
if not exist "%VENV_DIR%\Scripts\activate.bat" (
    python -m venv "%VENV_DIR%"
    if errorlevel 1 (
        echo [ERROR] Failed to create venv. Is Python installed and on PATH?
        goto :end
    )
) else (
    echo Already exists, skipping.
)

call "%VENV_DIR%\Scripts\activate.bat"
if errorlevel 1 (
    echo [ERROR] Failed to activate venv.
    goto :end
)

echo.
echo ============================================================
echo [2/5] Installing build dependencies
echo ============================================================
python -m pip install --upgrade pip
pip install pynput pyautogui keyboard pyinstaller
if errorlevel 1 (
    echo [ERROR] Dependency install failed. Check network or package names.
    goto :end
)

echo.
echo ============================================================
echo [3/5] Cleaning previous build artifacts
echo ============================================================
if exist "build" rmdir /s /q "build"
if exist "dist" rmdir /s /q "dist"
if exist "%APP_NAME%.spec" del /q "%APP_NAME%.spec"

echo.
echo ============================================================
echo [4/5] Building (--onefile, UPX if configured)
echo ============================================================
set "ICON_ARG="
if exist "%ICON_FILE%" (
    set "ICON_ARG=--icon=%ICON_FILE%"
) else (
    echo [WARNING] Icon file "%ICON_FILE%" not found, building without custom icon.
)

if "%UPX_DIR%"=="" (
    echo UPX_DIR not set, skipping UPX compression.
    pyinstaller --onefile --windowed %ICON_ARG% --name "%APP_NAME%" "%MAIN_FILE%"
) else (
    if exist "%UPX_DIR%\upx.exe" (
        echo Using UPX at: %UPX_DIR%
        pyinstaller --onefile --windowed %ICON_ARG% --upx-dir="%UPX_DIR%" --name "%APP_NAME%" "%MAIN_FILE%"
    ) else (
        echo [WARNING] UPX_DIR set but upx.exe not found there. Building without UPX.
        pyinstaller --onefile --windowed %ICON_ARG% --name "%APP_NAME%" "%MAIN_FILE%"
    )
)

if errorlevel 1 (
    echo [ERROR] PyInstaller build failed. See log above.
    goto :end
)

echo.
echo ============================================================
echo [5/5] Done
echo ============================================================
echo Output exe: dist\%APP_NAME%.exe
if exist "dist\%APP_NAME%.exe" (
    for %%F in ("dist\%APP_NAME%.exe") do echo File size: %%~zF bytes
)

:end
echo.
call "%VENV_DIR%\Scripts\deactivate.bat" 2>nul
pause
