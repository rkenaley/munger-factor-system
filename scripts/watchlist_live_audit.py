#!/usr/bin/env python3
"""Live Watchlist Munger Factor Audit with staleness check and clean sys.path resolution."""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import yfinance as yf

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from munger_engine import (
    check_data_freshness,
    compute_vectorized_munger_scores,
    load_or_generate_dataset,
    refresh_live_intraday_prices,
    sanitize_universe_fundamentals,
)


def main() -> None:
    close_df, gspc_close, fund_dict, eps_dict, _ = load_or_generate_dataset(ROOT_DIR / "data")

    # Refresh the full universe if stale so watchlist tickers are NEVER compared against stale peer prices!
    is_stale, lag_hours, latest_dt = check_data_freshness(close_df)
    if is_stale:
        print(f"[CIRCUIT BREAKER] Universe price cache stale ({lag_hours:.1f}h); refreshing full universe...")
        close_df, gspc_close = refresh_live_intraday_prices(
            close_df=close_df,
            gspc_close=gspc_close,
            save_path=ROOT_DIR / "data" / "historical_prices_1970_2026.pkl.xz",
        )

    watchlist = [
        "MLI", "EME", "ADBE", "GOOGL", "TSM", "NVDA",
        "AVGO", "FN", "ASML", "TER", "EOG", "AMP", "ETN", "CEG", "GRID", "MSFT",
        "FSLR", "NXT",
    ]

    # Fetch live spot quotes for display (never distorting cross-sectional peer dates)
    live_map: dict[str, float] = {}
    try:
        dl = yf.download(watchlist, period="5d", progress=False)
        if dl is not None and not dl.empty and "Close" in dl:
            close_part = dl["Close"]
            last_row = close_part.ffill().iloc[-1]
            if isinstance(last_row, pd.Series):
                for t in watchlist:
                    if t in last_row.index and pd.notna(last_row[t]):
                        live_map[t] = float(last_row[t])
    except Exception as exc:
        print(f"[WARN] Live yfinance quote fetch unavailable ({exc}); using cached closes.")

    eval_dates = close_df.index[-2:]
    dt_last = eval_dates[-1]

    scores_clean, _, _ = compute_vectorized_munger_scores(
        close_df=close_df,
        eval_dates=eval_dates,
        fund_dict=fund_dict,
        eps_dict=eps_dict,
        reporting_lag_days=45,
        allow_legacy_lookahead=False,
        winsorize_cross_section=True,
        enforce_full_cycle_profitability=True,
        use_cyclically_adjusted_ey=True,
    )
    clean_fund = sanitize_universe_fundamentals(fund_dict, eps_dict)

    def _safe_num(d: dict, key: str) -> float | None:
        v = d.get(key)
        if v is None or pd.isna(v):
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    rows = []
    for t in watchlist:
        spot = live_map.get(t)
        if spot is None and t in close_df.columns and pd.notna(close_df.loc[dt_last, t]):
            spot = float(close_df.loc[dt_last, t])
        clean_m = float(scores_clean.loc[dt_last, t]) if t in scores_clean.columns and pd.notna(scores_clean.loc[dt_last, t]) else None
        raw_f = fund_dict.get(t, {})
        c_f = clean_fund.get(t, {})
        roic_v = _safe_num(raw_f, "roic_proxy")
        s5y_v = _safe_num(c_f, "sales5y")
        pe_v = _safe_num(raw_f, "pe")
        nd_v = _safe_num(raw_f, "net_debt_to_ebitda")
        rows.append({
            "Ticker": t,
            "Live_$": round(spot, 2) if spot is not None else None,
            "Clean_M": round(clean_m, 2) if clean_m is not None else None,
            "ROIC_%": round(roic_v * 100.0, 1) if roic_v is not None else None,
            "Sales5Y_%": round(s5y_v, 1) if s5y_v is not None else None,
            "P/E": round(pe_v, 1) if pe_v is not None else None,
            "ND/EBITDA": round(nd_v, 2) if nd_v is not None else None,
        })

    df = pd.DataFrame(rows).sort_values(by="Clean_M", ascending=False, na_position="last")
    print(f"=== LIVE WATCHLIST MUNGER AUDIT ({dt_last.strftime('%Y-%m-%d')}) ===")
    print(df.to_string(index=False))


if __name__ == "__main__":
    main()
