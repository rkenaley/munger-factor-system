"""Dedicated CLI entry point (`alpaca-bot`) for the Alpaca Tax-Aware Algorithmic Trading Bot."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional

from ibkr_bot.config import ExecutionMode, build_alpaca_config
from ibkr_bot.engine import DualTrancheBotEngine


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="alpaca-bot",
        description=(
            "Tax-Aware Alpaca Algorithmic Trading Bot (Taxable accounts only; "
            "defaults strictly to dry-run). Uses APCA_API_KEY_ID & APCA_API_SECRET_KEY in paper/live."
        ),
    )
    p.add_argument(
        "--mode",
        choices=[m.value for m in ExecutionMode],
        default=ExecutionMode.DRY_RUN.value,
        help="Execution mode: dry-run (default local simulation), paper (paper-api.alpaca.markets), or live (api.alpaca.markets).",
    )
    p.add_argument(
        "--account",
        default="ALPACA_AUTO",
        help="Expected Alpaca account number (default ALPACA_AUTO auto-binds to connected account).",
    )
    p.add_argument(
        "--equity",
        type=float,
        default=100_000.0,
        help="Dry-run starting Taxable NAV ($).",
    )
    p.add_argument(
        "--state-tax-rate",
        type=float,
        default=0.0307,
        help="Marginal state income tax rate (default 0.0307).",
    )
    p.add_argument(
        "--stock-feed",
        choices=["iex", "sip"],
        default="iex",
        help="Alpaca stock market data feed: iex (free) or sip (paid).",
    )
    p.add_argument(
        "--options-feed",
        choices=["indicative", "opra"],
        default="indicative",
        help="Alpaca options market data feed: indicative (free) or opra (paid).",
    )
    p.add_argument(
        "--disable-xsp-overlay",
        action="store_true",
        help="Disable VRP-gated XSP credit spreads (run core ETF + TLH + SGOV sweep only; no Level 3 options required).",
    )
    p.add_argument(
        "--db-path",
        type=str,
        default=None,
        help="Override mode-segregated SQLite ledger path.",
    )
    p.add_argument(
        "--confirm-live",
        action="store_true",
        help="Required explicit opt-in flag for live mode (also requires ALPACA_LIVE_CONFIRM_TOKEN=DEPLOY_LIVE_ALPACA).",
    )
    p.add_argument(
        "--override-paper-soak",
        action="store_true",
        help="Override 90-day paper soak requirement.",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Print full JSON report to stdout.",
    )
    return p.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    cfg = build_alpaca_config(
        mode=ExecutionMode(args.mode),
        account_id=args.account,
        taxable_nav_usd=args.equity,
        state_tax_rate=args.state_tax_rate,
        stock_feed=args.stock_feed,
        options_feed=args.options_feed,
        allow_xsp_overlay=not args.disable_xsp_overlay,
        confirm_live=args.confirm_live,
        override_paper_soak=args.override_paper_soak,
    )
    if args.db_path:
        cfg.db_path = Path(args.db_path)

    with DualTrancheBotEngine(cfg) as engine:
        report = engine.run_cycle(write_reports=True)

    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        mkt = report["market_regime"]
        vrp_s = f"{mkt['vrp_vol_pts']:+.2f}" if mkt["vrp_vol_pts"] is not None else "N/A"
        rv_s = f"{mkt['rv21_spy_pct']:.2f}%" if mkt["rv21_spy_pct"] is not None else "N/A"
        tr_s = f"{mkt['vix_term_ratio']:.3f}" if mkt["vix_term_ratio"] is not None else "N/A"
        print("=" * 96)
        print(f" ALPACA TAX-AWARE BOT | {report['trade_date']} | MODE: {report['mode'].upper()}")
        print("=" * 96)
        print(
            f" Market: SPY=${mkt['spy_spot']:.2f} | XSP=${mkt['xsp_spot']:.2f} | "
            f"VIX={mkt['vix']:.2f} | VIX3M={mkt['vix3m']:.2f} (Ratio={tr_s}) | "
            f"RV21={rv_s} | VRP={vrp_s} pts"
        )
        print(
            f" Compliance: COI Blocked={report['compliance']['coi_blocked_count']} | "
            f"Fidelity Shadow={len(report['compliance']['fidelity_shadow_tickers'])} tickers "
            f"(CSV {report['compliance']['fidelity_export_date']}) | "
            f"Paper Soak={report['paper_soak']['paper_days_logged']}/90d"
        )
        for tr in report["tranches"]:
            print("-" * 96)
            print(
                f" [{tr['account_type']} | {tr['account_id']}] "
                f"NAV=${tr['post_nav_usd']:,.2f} | Cash=${tr['post_cash_usd']:,.2f} | "
                f"Positions={tr['post_positions']} | OpenXSP={tr['open_spreads_count']}"
            )
            print(f"   XSP Gate : {tr['xsp_gate_status']}")
            for ex in tr["executed"]:
                print(
                    f"   [EXEC {ex['status']}] {ex['intent_type']} {ex['action']} "
                    f"{ex['filled_qty']} {ex['symbol']} @ ${ex['avg_fill_price']:.2f} "
                    f"(comm ${ex['commission_usd']:.2f}) -> {ex['rationale']}"
                )
            for rj in tr["rejected"]:
                print(f"   [BLOCKED] {rj['intent_type']} {rj['symbol']} -> {'; '.join(rj['reasons'])}")
        print("=" * 96)
        print(f" Reports written to: {cfg.resolve_path(cfg.report_dir) / 'alpaca_bot_report.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
