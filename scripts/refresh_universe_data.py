#!/usr/bin/env python3
"""
Repeatable, multithreaded fundamentals & quarterly EPS refresher for the Munger Factor universe.

Refreshes `data/sp900_universe.json` (and propagates updates to `sp100_nasdaq100_universe.json`,
`sp500_universe.json`, and `sp400_universe.json`), clamping extreme `sales5y` outliers to `[-50%, 65%]`,
computing buyback-immune `net_debt_to_ebitda`, and writing atomically so interrupted runs never
corrupt cached JSON files.

Examples:
    uv run python scripts/refresh_universe_data.py --sanitize-only
    uv run python scripts/refresh_universe_data.py --workers 12
    uv run python scripts/refresh_universe_data.py --limit 50 --dry-run
    uv run python scripts/refresh_universe_data.py --include-eps
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yfinance as yf

ROOT_DIR = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT_DIR / "data"
SP900_PATH = DATA_DIR / "sp900_universe.json"
SUBSET_FILES = [
    DATA_DIR / "sp100_nasdaq100_universe.json",
    DATA_DIR / "sp500_universe.json",
    DATA_DIR / "sp400_universe.json",
]
EPS_PATH = DATA_DIR / "historical_quarterly_eps.json"


def _finite(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, ensure_ascii=False)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def sanitize_record(rec: Dict[str, Any]) -> Dict[str, Any]:
    """Clamps extreme outliers and normalizes numeric fields without dropping metadata."""
    out = dict(rec)
    s5 = _finite(out.get("sales5y"))
    if s5 is not None:
        out["sales5y"] = round(max(-50.0, min(65.0, s5)), 2)

    roic = _finite(out.get("roic_proxy"))
    if roic is not None:
        out["roic_proxy"] = round(max(-1.0, min(1.5, roic)), 4)

    nd = _finite(out.get("net_debt_to_ebitda"))
    if nd is not None:
        out["net_debt_to_ebitda"] = round(max(-10.0, min(25.0, nd)), 2)

    pe = _finite(out.get("pe"))
    if pe is not None and pe > 0.0:
        out["pe"] = round(min(500.0, pe), 2)

    pb = _finite(out.get("pb"))
    if pb is not None:
        out["pb"] = round(max(-50.0, min(200.0, pb)), 2)

    de = _finite(out.get("de"))
    if de is not None and de >= 0.0:
        out["de"] = round(min(2000.0, de), 2)

    return out


def fetch_ticker_fundamentals(ticker: str, existing: Dict[str, Any]) -> Tuple[str, Dict[str, Any], bool]:
    """Fetches updated Yahoo Finance fundamentals for one ticker, falling back to `existing` per-field."""
    rec = dict(existing)
    try:
        info = yf.Ticker(ticker).info or {}
    except Exception:
        return ticker, sanitize_record(rec), False

    if not isinstance(info, dict) or len(info) < 5:
        return ticker, sanitize_record(rec), False

    pe = _finite(info.get("trailingPE")) or _finite(info.get("forwardPE"))
    if pe is not None and 0.5 <= pe <= 500.0:
        rec["pe"] = round(pe, 2)

    pb = _finite(info.get("priceToBook"))
    if pb is not None and -50.0 <= pb <= 200.0:
        rec["pb"] = round(pb, 2)

    de = _finite(info.get("debtToEquity"))
    if de is not None and de >= 0.0:
        rec["de"] = round(de, 2)

    rev_g = _finite(info.get("revenueGrowth"))
    if rev_g is not None:
        # Blend latest YoY growth with existing 5Y sales CAGR (30/70) to preserve multi-year stability
        existing_s5 = _finite(rec.get("sales5y"))
        rev_g_pct = max(-50.0, min(65.0, rev_g * 100.0))
        if existing_s5 is not None:
            blended = 0.70 * max(-50.0, min(65.0, existing_s5)) + 0.30 * rev_g_pct
            rec["sales5y"] = round(blended, 2)
        else:
            rec["sales5y"] = round(rev_g_pct, 2)

    total_debt = _finite(info.get("totalDebt"))
    total_cash = _finite(info.get("totalCash"))
    ebitda = _finite(info.get("ebitda"))
    mkt_cap = _finite(info.get("marketCap"))
    fcf = _finite(info.get("freeCashflow"))
    tot_rev = _finite(info.get("totalRevenue"))
    roe = _finite(info.get("returnOnEquity"))
    roa = _finite(info.get("returnOnAssets"))

    if total_debt is not None:
        rec["total_debt"] = int(round(total_debt))
    if total_cash is not None:
        rec["total_cash"] = int(round(total_cash))
    if ebitda is not None:
        rec["ebitda"] = int(round(ebitda))
    if mkt_cap is not None and mkt_cap > 0.0:
        rec["marketCap"] = int(round(mkt_cap))

    if total_debt is not None and total_cash is not None and ebitda is not None and ebitda > 0.0:
        rec["net_debt_to_ebitda"] = round((total_debt - total_cash) / ebitda, 2)

    if fcf is not None and tot_rev is not None and tot_rev > 0.0:
        rec["fcf_margin"] = round(max(-1.0, min(1.0, fcf / tot_rev)), 3)

    if roe is not None and roa is not None:
        # Conservative ROIC surrogate blended from ROA and ROE
        rec["roic_proxy"] = round(max(-1.0, min(1.5, 0.5 * roe + 0.5 * roa)), 4)
    elif roa is not None:
        rec["roic_proxy"] = round(max(-1.0, min(1.5, roa * 1.4)), 4)

    rec["refreshed_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return ticker, sanitize_record(rec), True


def refresh_quarterly_eps(tickers: List[str], workers: int = 8) -> int:
    """Refreshes or backfills quarterly EPS entries in `data/historical_quarterly_eps.json`."""
    eps_data: Dict[str, Dict[str, float]] = {}
    if EPS_PATH.exists():
        eps_data = json.loads(EPS_PATH.read_text(encoding="utf-8"))

    def _fetch_one(tk: str) -> Tuple[str, Dict[str, float]]:
        out: Dict[str, float] = dict(eps_data.get(tk, {}))
        try:
            q_inc = yf.Ticker(tk).quarterly_income_stmt
            if q_inc is not None and not q_inc.empty:
                for row_name in ("Diluted EPS", "Basic EPS"):
                    if row_name in q_inc.index:
                        ser = q_inc.loc[row_name].dropna()
                        for dt_col, val in ser.items():
                            f = _finite(val)
                            if f is not None:
                                dt_str = str(dt_col)[:10]
                                out[dt_str] = round(f, 4)
                        break
        except Exception:
            pass
        return tk, dict(sorted(out.items()))

    updated = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        for tk, merged in ex.map(_fetch_one, tickers):
            if merged and merged != eps_data.get(tk):
                eps_data[tk] = merged
                updated += 1

    if updated > 0:
        _atomic_write_json(EPS_PATH, dict(sorted(eps_data.items())))
    return updated


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Refresh & sanitize Munger Factor universe fundamentals and EPS.")
    p.add_argument("--workers", type=int, default=12, help="Concurrent Yahoo Finance fetch workers (default: 12).")
    p.add_argument("--limit", type=int, default=0, help="Optional cap on number of tickers to fetch (0 = all).")
    p.add_argument("--sanitize-only", action="store_true", help="Sanitize existing JSON outliers offline without network calls.")
    p.add_argument("--include-eps", action="store_true", help="Also refresh quarterly EPS entries in historical_quarterly_eps.json.")
    p.add_argument("--dry-run", action="store_true", help="Preview changes without overwriting JSON files.")
    args = p.parse_args(argv)

    if not SP900_PATH.exists():
        print(f"ERROR: Missing {SP900_PATH}", file=sys.stderr)
        return 1

    sp900: Dict[str, Dict[str, Any]] = json.loads(SP900_PATH.read_text(encoding="utf-8"))
    tickers = list(sp900.keys())
    if args.limit > 0:
        tickers = tickers[: args.limit]

    t0 = time.time()
    updated_count = 0

    if args.sanitize_only:
        for tk in sp900:
            sp900[tk] = sanitize_record(sp900[tk])
        updated_count = len(sp900)
        print(f"Sanitized {updated_count} records offline in {time.time() - t0:.2f}s.")
    else:
        print(f"Refreshing {len(tickers)} S&P 900 tickers with {args.workers} workers...")
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
            futs = {ex.submit(fetch_ticker_fundamentals, tk, sp900[tk]): tk for tk in tickers}
            done = 0
            for fut in concurrent.futures.as_completed(futs):
                tk, rec, ok = fut.result()
                sp900[tk] = rec
                if ok:
                    updated_count += 1
                done += 1
                if done % 150 == 0 or done == len(tickers):
                    print(f"  Progress: {done}/{len(tickers)} ({updated_count} live updates, {time.time() - t0:.1f}s)")

    if not args.dry_run:
        _atomic_write_json(SP900_PATH, sp900)
        # Propagate refreshed records to subset universe JSONs so all universes stay synchronized!
        for sub_path in SUBSET_FILES:
            if not sub_path.exists():
                continue
            sub_data = json.loads(sub_path.read_text(encoding="utf-8"))
            if isinstance(sub_data, dict):
                changed = 0
                for tk in list(sub_data.keys()):
                    if tk in sp900:
                        merged = dict(sub_data[tk])
                        merged.update(sp900[tk])
                        sub_data[tk] = sanitize_record(merged)
                        changed += 1
                    else:
                        sub_data[tk] = sanitize_record(sub_data[tk])
                _atomic_write_json(sub_path, sub_data)
                print(f"  Synchronized {changed} records -> {sub_path.name}")

        if args.include_eps and not args.sanitize_only:
            eps_upd = refresh_quarterly_eps(tickers, workers=min(8, max(1, args.workers)))
            print(f"  Updated quarterly EPS for {eps_upd} tickers -> {EPS_PATH.name}")
    else:
        print("[DRY-RUN] Skipped writing JSON files.")

    print(f"Completed in {time.time() - t0:.1f}s ({updated_count}/{len(tickers)} refreshed).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
