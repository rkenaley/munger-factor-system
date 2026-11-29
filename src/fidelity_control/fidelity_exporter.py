"""Exporters for Fidelity CSV formats and JSON reporting (with formula-injection neutralization)."""

from __future__ import annotations

import csv
import json
import math
from pathlib import Path
from typing import Any, Dict, List

from .models import DailyTradeOrder, FidelityAlert, SecurityMetrics


def _csv_safe(val: Any) -> str:
    """Neutralize spreadsheet formula prefixes (=, +, -, @, tab, CR) on string cells."""
    s = str(val if val is not None else "")
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


def _sanitize_json(obj: Any) -> Any:
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_json(v) for v in obj]
    return obj


def export_fidelity_orders_csv(orders: List[DailyTradeOrder], output_dir: Path) -> Path:
    """Exports daily trade orders into a clean CSV formatted for Fidelity execution."""
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / "fidelity_daily_orders.csv"

    headers = [
        "Order ID", "Account Name", "Ticker", "Action", "Order Type",
        "Limit Price ($)", "Quantity", "Est Principal ($)", "Target Tier",
        "Urgency", "Fidelity Execution Instructions",
    ]

    with open(target, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        for o in orders:
            writer.writerow([
                _csv_safe(o.order_id),
                _csv_safe(o.account_name),
                _csv_safe(o.ticker),
                _csv_safe(o.action),
                _csv_safe(o.order_type),
                f"{o.limit_price:.2f}",
                o.quantity,
                f"{o.est_principal_usd:.2f}",
                _csv_safe(o.target_tier),
                _csv_safe(o.urgency),
                _csv_safe(o.fidelity_instructions),
            ])

    return target


def export_fidelity_alerts_csv(alerts: List[FidelityAlert], output_dir: Path) -> Path:
    """Exports technical and price alert levels for Fidelity Alert Center."""
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / "fidelity_alerts.csv"

    headers = ["Ticker", "Alert Type", "Trigger Level ($)", "Condition", "Purpose", "Status"]

    with open(target, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        for a in alerts:
            writer.writerow([
                _csv_safe(a.ticker),
                _csv_safe(a.alert_type),
                f"{a.trigger_level:.2f}",
                _csv_safe(a.condition),
                _csv_safe(a.purpose),
                "ACTIVE" if a.active else "TRIGGERED",
            ])

    return target


def export_fidelity_watchlist_csv(metrics_map: Dict[str, SecurityMetrics], output_dir: Path) -> Path:
    """Exports high-conviction watchlist with 52W drawdown and Munger SMA100w/200w gating."""
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / "fidelity_watchlist.csv"

    headers = [
        "Symbol", "Company Name", "Theme", "Current Price ($)", "52W Drawdown (%)",
        "vs 100W SMA (%)", "vs 200W SMA (%)", "Structural Regime", "Munger 200w Gating",
        "Buy Below ($)", "Trim Above ($)", "Master Signal",
    ]

    with open(target, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        for ticker, m in metrics_map.items():
            writer.writerow([
                _csv_safe(ticker),
                _csv_safe(m.name),
                _csv_safe(m.theme),
                f"{m.current_price:.2f}",
                f"{m.dd_52w_pct:.1f}",
                f"{m.dist_100w_pct:.1f}",
                f"{m.dist_200w_pct:.1f}",
                _csv_safe(m.structural_regime),
                _csv_safe("OPEN (BUY)" if m.munger_gating_open else f"CLOSED ({m.dist_200w_pct:.1f}%)"),
                f"{m.buy_below:.2f}",
                f"{m.trim_above:.2f}",
                _csv_safe(m.master_signal),
            ])

    return target


def export_unified_json(payload: Dict[str, Any], output_dir: Path) -> Path:
    """Exports unified state JSON consumed by the control center web dashboard."""
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / "daily_report.json"
    with open(target, "w", encoding="utf-8") as f:
        json.dump(_sanitize_json(payload), f, indent=2, allow_nan=False)
    return target
