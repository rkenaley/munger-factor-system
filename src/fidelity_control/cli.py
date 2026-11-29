"""Unified Command-Line Interface for the Munger Factor & Fidelity Control Center.

Backed directly by the 921-ticker Munger Factor Engine (`munger_api.py`) so CLI,
MCP server, and Web Terminal produce identical COI-filtered recommendations.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Optional

from .munger_api import (
    generate_fidelity_orders_api,
    get_munger_status_api,
    get_options_call_spreads_api,
    get_options_collars_api,
    reconcile_fidelity_api,
    run_munger_scan_api,
)


def print_banner(title: str) -> None:
    print("=" * 84)
    print(f" {title.upper()}")
    print("=" * 84)


def format_currency(val: float) -> str:
    return f"${val:,.2f}"


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fidelity-control",
        description="Munger Factor & Fidelity Control Center CLI (Unified 921-Ticker Engine)",
    )
    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    # 1. Status
    subparsers.add_parser("status", help="Show dataset freshness, constituent count, and NYSE session status")

    # 2. Run / Screen
    run_parser = subparsers.add_parser("run", help="Run unified Munger Factor scan + Fidelity tax-lot reconciliation")
    run_parser.add_argument("--universe", choices=["sp900", "sp500", "combined", "nasdaq"], default="sp900")
    run_parser.add_argument("--min-munger", type=float, default=2.0)
    run_parser.add_argument("--no-insider", action="store_true", help="Skip live SEC Form 4 insider fetch")
    run_parser.add_argument("--json", action="store_true", help="Output raw JSON")

    screen_parser = subparsers.add_parser("screen", help="Run 4-pillar Munger Factor Strike-Zone screener")
    screen_parser.add_argument("--universe", choices=["sp900", "sp500", "combined", "nasdaq"], default="sp900")
    screen_parser.add_argument("--min-munger", type=float, default=2.0)
    screen_parser.add_argument("--min-sales5y", type=float, default=0.0)
    screen_parser.add_argument("--min-roic", type=float, default=0.0)
    screen_parser.add_argument("--max-pe", type=float, default=80.0)
    screen_parser.add_argument("--max-nd-ebitda", type=float, default=2.5)
    screen_parser.add_argument("--no-insider", action="store_true")
    screen_parser.add_argument("--json", action="store_true")

    # 3. Daily trades / Fidelity reconciliation
    trades_parser = subparsers.add_parser("daily-trades", help="Reconcile Fidelity CSV lots and generate actionable order tickets")
    trades_parser.add_argument("--universe", choices=["sp900", "sp500", "combined", "nasdaq"], default="sp900")
    trades_parser.add_argument("--no-insider", action="store_true")
    trades_parser.add_argument("--json", action="store_true")

    # 4. Options (Call Spreads & Collars)
    opt_parser = subparsers.add_parser("options", help="Generate COI-filtered call spread and concentrated-position collar tickets")
    opt_parser.add_argument("--tickers", nargs="*", default=None, help="Optional candidate tickers for call spreads")
    opt_parser.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)

    if args.command == "status":
        st = get_munger_status_api()
        print(json.dumps(st, indent=2))
        return 0

    if args.command in ("run", None):
        scan = run_munger_scan_api({
            "universe": getattr(args, "universe", "sp900"),
            "min_munger": getattr(args, "min_munger", 2.0),
            "include_insider": not getattr(args, "no_insider", False),
        })
        recon = reconcile_fidelity_api()
        top_buys = [c["ticker"] for c in scan.get("candidates", []) if c.get("in_strike_zone")][:5]
        orders = generate_fidelity_orders_api({
            "reconciliation": recon,
            "buys": top_buys,
            "candidates": scan.get("candidates", []),
        })
        payload = {"scan_summary": {k: scan[k] for k in ("total_screened", "strike_zone_count", "near_miss_count", "coi_excluded_count") if k in scan}, "reconciliation": recon, "orders": orders}
        if getattr(args, "json", False):
            print(json.dumps(payload, indent=2, default=str))
            return 0
        print_banner("Munger Factor & Fidelity Control Center — Unified Cycle")
        print(f" Screened: {scan.get('total_screened', 0)} equities | Strike Zone: {scan.get('strike_zone_count', 0)} | COI Blocked: {scan.get('coi_excluded_count', 0)}")
        print(f" Fidelity Portfolio: {format_currency(float(recon.get('total_value', 0.0)))} across {len(recon.get('holdings', []))} lots | Cash: {format_currency(float(recon.get('available_cash', 0.0)))}")
        print(f" Actionable Order Tickets: {len(orders.get('orders', []))}")
        for o in orders.get("orders", []):
            print(f"  [{o.get('action')}] {o.get('ticker')} qty={o.get('quantity')} @ ${o.get('limit_price', 0):.2f} ({o.get('account', '')}) — {o.get('rationale', '')}")
        return 0

    if args.command == "screen":
        scan = run_munger_scan_api({
            "universe": args.universe,
            "min_munger": args.min_munger,
            "min_sales5y": args.min_sales5y,
            "min_roic": args.min_roic,
            "max_pe": args.max_pe,
            "max_de": args.max_nd_ebitda,
            "include_insider": not args.no_insider,
        })
        if args.json:
            print(json.dumps(scan, indent=2, default=str))
            return 0
        print_banner(f"Munger Factor Screener ({args.universe.upper()} | COI Filtered)")
        med = scan.get("medians", {})
        print(f" Medians: Sales5Y={med.get('sales5y', 0):.1f}% | ROIC={med.get('roic', 0):.1f}% | P/E={med.get('pe', 0):.1f} | ND/EBITDA={med.get('nd_ebitda', 0):.2f}x")
        print(f" Passing Strike Zone: {scan.get('strike_zone_count', 0)} / {scan.get('total_screened', 0)} (COI blocked: {scan.get('coi_excluded_count', 0)})\n")
        print(f" {'Ticker':<7} | {'M-Score':>7} | {'Price':>8} | {'Sales5Y':>7} | {'ROIC':>6} | {'P/E':>6} | {'ND/EB':>6} | {'Status'}")
        print("-" * 84)
        for c in [x for x in scan.get("candidates", []) if x.get("in_strike_zone")][:25]:
            print(
                f" {c['ticker']:<7} | {c.get('m_score', 0):>7.2f} | ${c.get('price', 0):>7.2f} | "
                f"{c.get('sales5y', 0):>6.1f}% | {c.get('roic', 0):>5.1f}% | {c.get('pe', 0):>6.1f} | "
                f"{c.get('nd_ebitda', 0):>5.2f}x | {c.get('status', '')}"
            )
        return 0

    if args.command == "daily-trades":
        scan = run_munger_scan_api({"universe": args.universe, "include_insider": not args.no_insider})
        recon = reconcile_fidelity_api()
        top_buys = [c["ticker"] for c in scan.get("candidates", []) if c.get("in_strike_zone")][:5]
        orders = generate_fidelity_orders_api({
            "reconciliation": recon,
            "buys": top_buys,
            "candidates": scan.get("candidates", []),
        })
        if args.json:
            print(json.dumps(orders, indent=2, default=str))
            return 0
        print_banner("Actionable Fidelity Order Tickets (COI & LTCG Checked)")
        for o in orders.get("orders", []):
            print(f" [{o.get('action')}] {o.get('ticker')} x {o.get('quantity')} @ ${o.get('limit_price', 0):.2f} | {o.get('account', '')}")
            print(f"    Rationale: {o.get('rationale', '')}")
        return 0

    if args.command == "options":
        recon = reconcile_fidelity_api()
        spreads = get_options_call_spreads_api(args.tickers)
        collars = get_options_collars_api(recon.get("holdings", []))
        if args.json:
            print(json.dumps({"call_spreads": spreads, "collars": collars}, indent=2, default=str))
            return 0
        print_banner("Munger Options Desk — Call Spreads & Concentrated Collars (COI Filtered)")
        print(f" Call Spread Candidates: {len(spreads.get('spreads', []))}")
        for sp in spreads.get("spreads", [])[:10]:
            print(f"  [CALL SPREAD] {sp.get('ticker')} {sp.get('long_strike')}C/{sp.get('short_strike')}C ({sp.get('dte')} DTE) debit=${sp.get('net_debit', 0):.2f} | Max ROC={sp.get('max_roc_pct', 0):.1f}%")
        print(f"\n Collar Recommendations: {len(collars.get('collars', []))}")
        for cl in collars.get("collars", [])[:10]:
            print(f"  [COLLAR] {cl.get('ticker')} {cl.get('contracts')}x {cl.get('put_strike')}P/{cl.get('call_strike')}C | Net={cl.get('net_cost_label', '')}")
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
