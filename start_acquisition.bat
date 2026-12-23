@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONUTF8=1

if exist ".venv\Scripts\python.exe" (
    set "PY_EXE=.venv\Scripts\python.exe"
) else (
    set "PY_EXE=python"
)

"%PY_EXE%" -X utf8 self_dataset_acq/software/mi_acquisition_app.py %*
if errorlevel 1 (
    echo.
    echo [提示] 程序异常退出，请查看上方报错信息。
    pause
)
