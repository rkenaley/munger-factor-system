# Launch Fidelity Control Center Web Server (localhost-only) and open browser once listening
Write-Host "Starting Fidelity Control Center Web Terminal on http://127.0.0.1:8505 ..." -ForegroundColor Cyan
Start-Job -ScriptBlock {
    for ($i = 0; $i -lt 30; $i++) {
        try {
            $resp = Invoke-WebRequest -Uri "http://127.0.0.1:8505/api/health" -UseBasicParsing -TimeoutSec 1
            if ($resp.StatusCode -eq 200) {
                Start-Process "http://127.0.0.1:8505"
                break
            }
        } catch {}
        Start-Sleep -Milliseconds 500
    }
} | Out-Null
uv run python -m fidelity_control.server
