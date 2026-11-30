@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo [LabSync] 正在启动局域网多主机协同服务...
python lan_launcher.py
pause
