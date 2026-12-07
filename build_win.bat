@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ==================================================
echo   马到成功 · Windows 防逆向单文件 EXE 一键打包
echo ==================================================
echo.

python --version >nul 2>&1
if errorlevel 1 (
    echo [错误] 未检测到 Python，请先在 Windows 虚拟机安装 Python 3.11+（勾选 Add to PATH）
    pause
    exit /b 1
)

echo [1/2] 正在安装客户端与 Nuitka 原生编译依赖...
python -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple --upgrade pip
python -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements_client.txt
if errorlevel 1 (
    echo [错误] 依赖安装失败，请检查网络连接
    pause
    exit /b 1
)

echo.
echo [2/2] 正在使用 Nuitka 编译为原生机器码 MatDaoPro.exe（首次编译会自动下载 MinGW64，请耐心等待几分钟）...
python build_protected.py --mode nuitka
if errorlevel 1 (
    echo [错误] 编译失败，请查看上方日志
    pause
    exit /b 1
)

echo.
echo ==================================================
echo   打包完成！成品位于: dist_nuitka\MatDaoPro.exe
echo ==================================================
explorer "%~dp0dist_nuitka"
pause
