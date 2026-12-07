@echo off
chcp 65001 >nul
cd /d D:\岁己歌切
echo 备用启动：如果 WorkBuddy 窗口关掉了，双击这个文件可以重新拉起守夜脚本。
echo 已经在跑（marker 存在）时会自动跳过，不会重复开工。
"C:\Users\Tsing\AppData\Local\Programs\Python\Python310\python.exe" tools\watch_srt_1207.py
pause
