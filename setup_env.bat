@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ============================================================
echo   EEG-fNIRS 同步采集软件 - 一键初始化 Python 虚拟环境
echo ============================================================

where python >nul 2>&1
if errorlevel 1 (
    echo [错误] 未检测到 python，请先从 https://www.python.org/downloads/ 安装 64位 Python 3.11~3.13，安装时务必勾选 Add python.exe to PATH。
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo [1/3] 正在创建虚拟环境 .venv ...
    python -m venv .venv
    if errorlevel 1 (
        echo [错误] 创建 .venv 失败。
        pause
        exit /b 1
    )
) else (
    echo [1/3] 已存在虚拟环境 .venv，跳过创建。
)

echo [2/3] 正在安装依赖包（优先使用清华镜像源）...
".venv\Scripts\python.exe" -m pip install --upgrade pip -i https://pypi.tuna.tsinghua.edu.cn/simple
".venv\Scripts\python.exe" -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
if errorlevel 1 (
    echo [提示] 镜像源失败，尝试官方源重新安装...
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
)

if not exist "data\self_collected\vendor\ndi_v1.3.2\DLL" (
    mkdir "data\self_collected\vendor\ndi_v1.3.2\DLL"
)

echo.
echo [3/3] 环境初始化完成！
echo 下一步：请将慧创 NDI V1.3.2 的 5 个 DLL 文件复制到：
echo   %cd%\data\self_collected\vendor\ndi_v1.3.2\DLL\
echo 之后双击 start_acquisition.bat 即可启动采集软件。
pause
