@echo off
chcp 65001 >nul
cd /d %~dp0
echo === 安装依赖（首次运行） ===
pip install -r requirements.txt pyinstaller
if not exist "bin\ffmpeg.exe" (
  for /f "delims=" %%i in ('where ffmpeg 2^>nul') do (
    if not exist "bin" mkdir bin
    copy /y "%%i" "bin\ffmpeg.exe" >nul
    goto :gotff
  )
)
:gotff
if not exist "bin\ffmpeg.exe" echo [提示] 未找到 ffmpeg.exe：请把 ffmpeg 放到 bin\ffmpeg.exe（否则采样体检无法解码音频）
echo === 冻结 EXE ===
pyinstaller song-keeper-win.spec --noconfirm
echo.
echo 完成：产物在 dist\音乐标签优选\ 目录，双击「音乐标签优选.exe」运行
pause
