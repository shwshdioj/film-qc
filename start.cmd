@echo off
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" goto ready
python -m venv .venv
if errorlevel 1 goto failed
:ready
".venv\Scripts\python.exe" -c "import numpy,imageio_ffmpeg,faster_whisper,rapidocr_onnxruntime,opencc" >nul 2>nul
if errorlevel 1 (
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt
  if errorlevel 1 goto failed
)
".venv\Scripts\python.exe" -B server.py --open
if errorlevel 1 goto failed
exit /b 0
:failed
pause
exit /b 1
