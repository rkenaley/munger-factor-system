"""Local HTTP Web Server & API for Fidelity Control Center (Hardened Localhost-Only)."""

from __future__ import annotations

import http.server
import json
import math
import socketserver
import time
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, unquote, urlparse

from .config import DEFAULT_CONFIG_PATH
from .control_center import run_pipeline
from .fidelity_connector import parse_fidelity_positions_csv, sync_config_with_fidelity

PORT = 8505
BIND_HOST = "127.0.0.1"
MAX_POST_BYTES = 10 * 1024 * 1024  # 10 MB hard cap against OOM DoS

BASE_DIR = Path(__file__).resolve().parents[2]
WEB_DIR = BASE_DIR / "web"
OUTPUT_DIR = BASE_DIR / "output"
BACKTEST_CACHE: Dict[str, Any] = {}


def _allowed_origins(port: int = PORT) -> set[str]:
    return {
        f"http://127.0.0.1:{port}",
        f"http://localhost:{port}",
    }


def _sanitize_json(obj: Any) -> Any:
    """Recursively replace non-finite floats (NaN/Inf) with None so JSON is RFC 8259 compliant."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_json(v) for v in obj]
    if isinstance(obj, tuple):
        return [_sanitize_json(v) for v in obj]
    return obj


def safe_resolve_output_file(request_path: str, output_dir: Path = OUTPUT_DIR) -> Optional[Path]:
    """
    Strictly resolve a requested /output/... path inside output_dir.
    Returns None on any path traversal attempt, directory target, or missing file.
    """
    raw_path = urlparse(request_path).path
    decoded = unquote(raw_path)
    if decoded.startswith("/output/"):
        rel = decoded[len("/output/") :]
    elif decoded.startswith("../output/"):
        rel = decoded[len("../output/") :]
    else:
        return None

    rel = rel.lstrip("/\\")
    if not rel or ".." in Path(rel).parts or "\x00" in rel:
        return None

    base_resolved = output_dir.resolve()
    try:
        candidate = (base_resolved / rel).resolve()
    except (OSError, ValueError):
        return None

    if not candidate.is_relative_to(base_resolved) or candidate == base_resolved:
        return None
    if not candidate.is_file():
        return None
    return candidate


class ControlCenterHandler(http.server.SimpleHTTPRequestHandler):
    """Custom HTTP handler serving the web UI and REST endpoints (localhost-only)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(WEB_DIR), **kwargs)

    def _server_port(self) -> int:
        try:
            return int(self.server.server_address[1])
        except Exception:
            return PORT

    def _is_origin_allowed(self) -> bool:
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return True
        return origin in _allowed_origins(self._server_port())

    def _send_json(self, payload: Any, status: int = 200) -> None:
        raw = json.dumps(_sanitize_json(payload), allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_bounded_body(self) -> Optional[bytes]:
        raw_len = self.headers.get("Content-Length", "0")
        try:
            content_length = int(raw_len)
        except (TypeError, ValueError):
            self._send_json({"status": "ERROR", "message": "Invalid Content-Length header."}, status=400)
            return None
        if content_length < 0:
            self._send_json({"status": "ERROR", "message": "Negative Content-Length header."}, status=400)
            return None
        if content_length > MAX_POST_BYTES:
            self._send_json(
                {"status": "ERROR", "message": f"Payload exceeds {MAX_POST_BYTES} byte limit."},
                status=413,
            )
            return None
        return self.rfile.read(content_length) if content_length > 0 else b""

    def end_headers(self):
        origin = (self.headers.get("Origin") or "").strip()
        if origin and origin in _allowed_origins(self._server_port()):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        super().end_headers()

    def do_OPTIONS(self):
        if not self._is_origin_allowed():
            self.send_error(403, "Cross-origin request denied")
            return
        self.send_response(204)
        self.end_headers()

    def do_GET(self):
        if not self._is_origin_allowed():
            self.send_error(403, "Cross-origin request denied")
            return

        parsed_url = urlparse(self.path)
        req_path = parsed_url.path

        if req_path in ("/", ""):
            self.path = "/index.html"
            return super().do_GET()

        # Strictly contained static file serving for /output/
        if req_path.startswith("/output/") or req_path.startswith("../output/"):
            target_file = safe_resolve_output_file(self.path, OUTPUT_DIR)
            if target_file is None:
                self.send_error(404, "Output file not found")
                return
            self.send_response(200)
            suffix = target_file.suffix.lower()
            if suffix == ".json":
                self.send_header("Content-Type", "application/json; charset=utf-8")
            elif suffix == ".csv":
                self.send_header("Content-Type", "text/csv; charset=utf-8")
            elif suffix == ".html":
                self.send_header("Content-Type", "text/html; charset=utf-8")
            else:
                self.send_header("Content-Type", "application/octet-stream")
            data = target_file.read_bytes()
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        # API: Get latest report
        if req_path == "/api/report":
            report_file = OUTPUT_DIR / "daily_report.json"
            if not report_file.exists():
                run_pipeline()
            data = report_file.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        # API: Run or retrieve backtest
        if req_path == "/api/backtest":
            from .backtester import run_screener_backtest

            query = parse_qs(parsed_url.query)
            mode = query.get("mode", ["relaxed"])[0]
            period = query.get("period", ["2y"])[0]
            try:
                cutoff = float(query.get("cutoff", ["10.0"])[0])
                if not math.isfinite(cutoff):
                    raise ValueError("non-finite cutoff")
            except ValueError:
                self._send_json({"status": "ERROR", "message": "Invalid cutoff parameter."}, status=400)
                return
            universe = query.get("universe", ["expanded"])[0]
            force = query.get("force", ["0"])[0] == "1"

            cache_key = f"{mode}_{period}_{cutoff}_{universe}"
            global BACKTEST_CACHE
            if not force and cache_key in BACKTEST_CACHE:
                res = BACKTEST_CACHE[cache_key]
            else:
                res = run_screener_backtest(
                    period=period, mode=mode, multiplier_cutoff=cutoff, universe=universe
                )
                BACKTEST_CACHE[cache_key] = res

            self._send_json(res, status=200)
            return

        # API: Options recommendations & collar tickets
        if req_path == "/api/options":
            from .options_engine import generate_options_recommendations

            report_file = OUTPUT_DIR / "daily_report.json"
            curr_prices: Dict[str, float] = {}
            if report_file.exists():
                try:
                    with open(report_file, "r", encoding="utf-8") as rf:
                        rep = json.load(rf)
                        raw_metrics = rep.get("metrics", {})
                        if isinstance(raw_metrics, dict):
                            for tk, m in raw_metrics.items():
                                if isinstance(m, dict):
                                    curr_prices[tk] = float(m.get("current_price", 100.0))
                        elif isinstance(raw_metrics, list):
                            for m in raw_metrics:
                                if isinstance(m, dict):
                                    curr_prices[m.get("ticker", "")] = float(m.get("current_price", 100.0))
                except Exception:
                    pass
            if not curr_prices or "NVDA" not in curr_prices:
                curr_prices.update(
                    {"NVDA": 140.0, "MSFT": 450.0, "GEV": 280.0, "AVGO": 200.0, "SNPS": 560.0}
                )

            res = generate_options_recommendations(curr_prices, {})
            self._send_json(res, status=200)
            return

        # API: Munger System Status & Freshness
        if req_path == "/api/munger/status":
            from .munger_api import get_munger_status_api

            self._send_json(get_munger_status_api(), status=200)
            return

        # API: Fidelity Automatic File-Watcher Status (thread-safe & path-redacted)
        if req_path == "/api/munger/watcher-status":
            from .watcher import get_watcher_state_snapshot

            self._send_json(get_watcher_state_snapshot(public=True), status=200)
            return

        # API: Munger Options Collars
        if req_path == "/api/munger/options-collars":
            from .munger_api import get_options_collars_api

            self._send_json(get_options_collars_api(), status=200)
            return

        # API: Munger 80/20 Options Bull Call Spreads (95C / 110C)
        if req_path == "/api/munger/options-spreads":
            from .munger_api import get_options_call_spreads_api

            self._send_json(get_options_call_spreads_api(), status=200)
            return

        # API: Munger 30-DTE Options VRP
        if req_path == "/api/munger/options-vrp":
            from .munger_api import get_options_vrp_entries_api

            self._send_json(get_options_vrp_entries_api(), status=200)
            return

        # API: Audited Buffett Showdown Dataset
        if req_path == "/api/munger/buffett-showdown":
            from .munger_api import get_buffett_showdown_api

            self._send_json(get_buffett_showdown_api(), status=200)
            return

        # API: Health check
        if req_path == "/api/health":
            self._send_json({"status": "ONLINE", "host": BIND_HOST, "port": self._server_port(), "version": "2.4.0"})
            return

        # Default static file serving from web/
        return super().do_GET()

    def do_POST(self):
        # Block cross-origin CSRF POSTs
        if not self._is_origin_allowed():
            self._send_json({"status": "ERROR", "message": "Cross-origin POST rejected."}, status=403)
            return

        req_path = urlparse(self.path).path

        # API: Munger Live Screener Scan
        if req_path == "/api/munger/scan":
            body = self._read_bounded_body()
            if body is None:
                return
            try:
                params = json.loads(body.decode("utf-8", errors="replace")) if body.strip() else {}
            except Exception:
                params = {}
            from .munger_api import run_munger_scan_api

            self._send_json(run_munger_scan_api(params), status=200)
            return

        # API: Munger Refresh Live Prices via yfinance
        if req_path == "/api/munger/refresh-prices":
            if self._read_bounded_body() is None:
                return
            from .munger_api import refresh_prices_api

            self._send_json(refresh_prices_api(), status=200)
            return

        # API: Munger Fidelity Tax-Lot Reconciliation
        if req_path == "/api/munger/reconcile-fidelity":
            raw_body = self._read_bounded_body()
            if raw_body is None:
                return
            body = raw_body.decode("utf-8", errors="replace")
            csv_text = None
            if body.strip().startswith("{"):
                try:
                    payload = json.loads(body)
                    csv_text = payload.get("csv_text")
                except Exception:
                    csv_text = body
            elif body.strip():
                csv_text = body
            from .munger_api import reconcile_fidelity_api

            self._send_json(reconcile_fidelity_api(csv_text), status=200)
            return

        # API: Force check Fidelity watcher directories now
        if req_path == "/api/munger/watcher-trigger":
            if self._read_bounded_body() is None:
                return
            from .watcher import check_and_ingest_once, get_watcher_state_snapshot

            ingest_res = check_and_ingest_once()
            self._send_json(
                {
                    "status": "SUCCESS",
                    "triggered": True,
                    "reconciled": ingest_res is not None,
                    "watcher_state": get_watcher_state_snapshot(public=True),
                    "recon_result": ingest_res,
                },
                status=200,
            )
            return

        # API: Munger Fidelity Order Generator
        if req_path == "/api/munger/generate-orders":
            raw_body = self._read_bounded_body()
            if raw_body is None:
                return
            try:
                params = json.loads(raw_body.decode("utf-8", errors="replace")) if raw_body.strip() else {}
            except Exception:
                params = {}
            from .munger_api import generate_fidelity_orders_api

            self._send_json(generate_fidelity_orders_api(params), status=200)
            return

        # API: Trigger live quantitative scan
        if req_path == "/api/run":
            if self._read_bounded_body() is None:
                return
            start_time = time.time()
            try:
                res = run_pipeline()
                elapsed = time.time() - start_time
                self._send_json(
                    {"status": "SUCCESS", "elapsed_seconds": round(elapsed, 2), "result": res},
                    status=200,
                )
            except Exception as e:
                self._send_json({"status": "ERROR", "message": str(e)}, status=500)
            return

        # API: Ingest Fidelity Positions CSV
        if req_path == "/api/import-fidelity":
            raw_body = self._read_bounded_body()
            if raw_body is None:
                return
            body = raw_body.decode("utf-8", errors="replace")
            try:
                if body.strip().startswith("{"):
                    data = json.loads(body)
                    csv_text = str(data.get("csv_text", ""))
                else:
                    csv_text = body

                parsed = parse_fidelity_positions_csv(csv_text)
                sync_config_with_fidelity(parsed, DEFAULT_CONFIG_PATH)
                res = run_pipeline()
                self._send_json(
                    {
                        "status": "SUCCESS",
                        "accounts_imported": parsed["accounts_found"],
                        "total_net_worth": parsed["total_net_worth"],
                        "pipeline_result": res,
                    },
                    status=200,
                )
            except Exception as e:
                self._send_json({"status": "ERROR", "message": str(e)}, status=400)
            return

        self.send_error(404, "Endpoint not found")


class ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


def start_server(port: int = PORT, host: str = BIND_HOST):
    """Starts the local control center web server bound to localhost only."""
    try:
        from .watcher import start_fidelity_watcher

        start_fidelity_watcher(poll_interval=2.0)
    except Exception as e:
        print(f"[WARN] Could not initialize Fidelity File-Watcher Daemon: {e}")

    with ThreadedTCPServer((host, port), ControlCenterHandler) as httpd:
        print("\n================================================================================")
        print(" FIDELITY CONTROL CENTER WEB TERMINAL ACTIVE (LOCALHOST-ONLY)")
        print(f" Web UI:       http://{host}:{port}")
        print(f" API Endpoint: http://{host}:{port}/api/run")
        print(" File Watcher: Monitoring ~/Downloads for Portfolio_Positions_*.csv")
        print("================================================================================\n")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nShutting down server...")
            httpd.shutdown()


if __name__ == "__main__":
    start_server()
