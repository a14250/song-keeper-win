@echo off
chcp 65001 >nul
cd /d %~dp0
echo === 安装依赖（首次运行） ===
pip install -r requirements.txt pyinstaller
echo === 冻结 EXE ===
pyinstaller song-keeper-win.spec --noconfirm
echo.
echo 完成：产物在 dist\音乐标签优选\ 目录，双击「音乐标签优选.exe」运行
pause
