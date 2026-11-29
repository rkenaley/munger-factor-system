"""Automatic Local File-Watcher Daemon for Fidelity Exports.

Monitors the user's default Downloads folder and workspace directories for
newly exported Fidelity Portfolio_Positions_*.csv files. When detected,
the daemon automatically ingests, archives, and reconciles the tax lots
into the Munger Factor Engine in real-time.
"""

from __future__ import annotations

import copy
import logging
import shutil
import time
from datetime import datetime
from pathlib import Path
from threading import Lock, Thread
from typing import Any, Dict, List, Optional

logger = logging.getLogger("fidelity-watcher")

BASE_DIR = Path(__file__).resolve().parents[2]
DATA_DIR = BASE_DIR / "data"

WATCH_DIRS: List[Path] = [
    Path.home() / "Downloads",
    BASE_DIR / "data",
    BASE_DIR,
]

_WATCHER_THREAD: Optional[Thread] = None
_WATCHER_RUNNING = False
WATCHER_LOCK = Lock()

WATCHER_STATE: Dict[str, Any] = {
    "status": "IDLE",
    "active": False,
    "watch_dirs": [str(d) for d in WATCH_DIRS if d.exists()],
    "last_detected_file": None,
    "last_detected_time": None,
    "last_processed_mtime": 0.0,
    "lots_reconciled": 0,
    "total_accounts": 0,
    "total_value": 0.0,
    "message": "Watcher not started.",
}


def get_watcher_state_snapshot(public: bool = True) -> Dict[str, Any]:
    """Return a thread-safe copy of WATCHER_STATE (redacting local absolute paths for HTTP)."""
    with WATCHER_LOCK:
        snap = copy.deepcopy(WATCHER_STATE)
    if public:
        snap["watch_dirs_count"] = len(snap.get("watch_dirs", []))
        snap.pop("watch_dirs", None)
        snap.pop("last_detected_path", None)
    return snap


def is_valid_fidelity_csv(path: Path) -> bool:
    """Verifies that a CSV file has standard Fidelity export headers."""
    try:
        if not path.is_file() or path.stat().st_size < 50:
            return False
        name_low = path.name.lower()
        if "sample" in name_low or "latest" in name_low or name_low.startswith("_"):
            return False
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            sample = f.read(4096)
        sample_low = sample.lower()
        has_symbol = "symbol" in sample_low
        secondary_markers = (
            "account number",
            "account name",
            "current value",
            "current price",
            "last price",
            "quantity",
            "cost basis",
        )
        return has_symbol and sum(1 for m in secondary_markers if m in sample_low) >= 2
    except Exception:
        return False


def process_fidelity_csv_file(csv_path: Path) -> Optional[Dict[str, Any]]:
    """Ingests a detected Fidelity CSV file and triggers reconciliation."""
    try:
        with open(csv_path, "r", encoding="utf-8", errors="replace") as f:
            csv_text = f.read()

        # Archive copy into data/ only if file originated outside data/ (e.g. ~/Downloads)
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        latest_path = DATA_DIR / "Portfolio_Positions_latest.csv"

        try:
            if csv_path.resolve().parent != DATA_DIR.resolve():
                archive_name = f"Portfolio_Positions_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
                archive_path = DATA_DIR / archive_name
                shutil.copy2(csv_path, archive_path)
            if csv_path.resolve() != latest_path.resolve():
                shutil.copy2(csv_path, latest_path)
        except Exception as e:
            logger.warning("Could not create local archive copy of CSV: %s", e)

        # Trigger Munger reconciliation
        from .munger_api import reconcile_fidelity_api

        recon_result = reconcile_fidelity_api(csv_text)

        lots = recon_result.get("lots", [])
        lots_count = len(lots)
        summary = recon_result.get("summary", {})
        unique_accounts = {str(l.get("account", "")).strip() for l in lots if l.get("account")}
        detected_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        mtime = csv_path.stat().st_mtime

        with WATCHER_LOCK:
            WATCHER_STATE.update(
                {
                    "status": "ACTIVE_WATCHING",
                    "active": True,
                    "last_detected_file": csv_path.name,
                    "last_detected_path": str(csv_path),
                    "last_detected_time": detected_time,
                    "last_processed_mtime": mtime,
                    "lots_reconciled": lots_count,
                    "total_accounts": len(unique_accounts),
                    "total_value": summary.get("total_value", 0.0),
                    "message": f"Successfully ingested {csv_path.name}: {lots_count} tax lots reconciled.",
                    "recon_result": recon_result,
                }
            )

        print(
            f"\n[FIDELITY WATCHER] Automatically reconciled {csv_path.name} ({lots_count} tax lots) at {detected_time}."
        )
        return recon_result

    except Exception as e:
        logger.error("Error processing Fidelity CSV %s: %s", csv_path, e)
        with WATCHER_LOCK:
            WATCHER_STATE["message"] = f"Error processing {csv_path.name}: {e}"
        return None


def find_latest_fidelity_file() -> Optional[Path]:
    """Scans all watch directories for the newest Fidelity Portfolio_Positions_*.csv."""
    candidates: List[Path] = []
    for d in WATCH_DIRS:
        if not d.exists() or not d.is_dir():
            continue
        try:
            for p in d.iterdir():
                if (
                    p.is_file()
                    and p.name.lower().startswith("portfolio_positions")
                    and p.suffix.lower() == ".csv"
                ):
                    if is_valid_fidelity_csv(p):
                        candidates.append(p)
        except Exception:
            continue

    if not candidates:
        return None

    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0]


def check_and_ingest_once() -> Optional[Dict[str, Any]]:
    """One-shot thread-safe check for new Fidelity CSV files."""
    latest = find_latest_fidelity_file()
    if not latest:
        return None

    mtime = latest.stat().st_mtime
    with WATCHER_LOCK:
        last_mtime = float(WATCHER_STATE.get("last_processed_mtime", 0.0))
        if mtime <= last_mtime:
            return None
        # Claim this mtime up front to prevent concurrent duplicate ingestion
        WATCHER_STATE["last_processed_mtime"] = mtime

    res = process_fidelity_csv_file(latest)
    if res is None:
        with WATCHER_LOCK:
            if WATCHER_STATE.get("last_processed_mtime") == mtime:
                WATCHER_STATE["last_processed_mtime"] = last_mtime
    return res


def _watcher_loop(poll_interval: float = 2.0) -> None:
    """Background polling loop for the watcher thread."""
    logger.info("Fidelity File-Watcher Daemon loop started (poll interval=%.1fs)", poll_interval)
    while _WATCHER_RUNNING:
        try:
            check_and_ingest_once()
        except Exception as e:
            logger.debug("Watcher loop iteration error: %s", e)
        time.sleep(poll_interval)


def start_fidelity_watcher(poll_interval: float = 2.0) -> None:
    """Spawns the background watcher daemon thread if not already running."""
    global _WATCHER_THREAD, _WATCHER_RUNNING
    if _WATCHER_RUNNING and _WATCHER_THREAD and _WATCHER_THREAD.is_alive():
        return

    _WATCHER_RUNNING = True
    with WATCHER_LOCK:
        WATCHER_STATE["active"] = True
        WATCHER_STATE["status"] = "ACTIVE_WATCHING"
        WATCHER_STATE["message"] = f"Watching {len(WATCHER_STATE['watch_dirs'])} directories for Fidelity exports..."

    check_and_ingest_once()

    _WATCHER_THREAD = Thread(
        target=_watcher_loop,
        args=(poll_interval,),
        daemon=True,
        name="FidelityWatcherDaemon",
    )
    _WATCHER_THREAD.start()
    print("[FIDELITY WATCHER] Automatic Local File-Watcher Daemon active. Monitoring Downloads folder...")


def stop_fidelity_watcher() -> None:
    """Stops the watcher daemon."""
    global _WATCHER_RUNNING
    _WATCHER_RUNNING = False
    with WATCHER_LOCK:
        WATCHER_STATE["active"] = False
        WATCHER_STATE["status"] = "STOPPED"
        WATCHER_STATE["message"] = "Watcher stopped."
