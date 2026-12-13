@echo off
cd /d "%~dp0"
echo Starting CamLink Cross-Network Max-Quality HTTPS Camera Tool...
python run.py --open %*
pause
