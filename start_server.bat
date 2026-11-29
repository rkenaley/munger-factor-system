@echo off
echo Starting Fidelity Control Center on http://127.0.0.1:8505 ...
start "" /b cmd /c "timeout /t 2 /nobreak >nul & start http://127.0.0.1:8505"
uv run python -m fidelity_control.server
pause
