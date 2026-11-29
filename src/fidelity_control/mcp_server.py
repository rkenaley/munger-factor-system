"""Fidelity Control Center - Model Context Protocol (MCP) Server.

Unified onto the 921-ticker Munger Factor Engine (`munger_api.py`) so AI agents,
CLI, and the Web Terminal receive identical COI-filtered signals and IRC §1222(3)
tax-lot reconciliation.
"""

from __future__ import annotations

import json
import logging
import sys
from typing import Any, Dict, List

from .config import DEFAULT_CONFIG_PATH
from .fidelity_connector import (
    generate_fidelity_deeplink,
    parse_fidelity_positions_csv,
    sync_config_with_fidelity,
)
from .munger_api import (
    generate_fidelity_orders_api,
    get_munger_status_api,
    reconcile_fidelity_api,
    run_munger_scan_api,
)

logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("fidelity-mcp")

TOOLS = [
    {
        "name": "get_portfolio_state",
        "description": "Returns reconciled Fidelity multi-account balances, cash, tax-lot holdings, and market session status.",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "run_daily_scan",
        "description": "Executes the unified 921-ticker Munger Factor scan (4-pillar conjunctive median hurdles + COI exclusions) and reconciles Fidelity positions.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "universe": {
                    "type": "string",
                    "description": "Universe scope: sp900 (default), sp500, combined, or nasdaq.",
                },
                "include_insider": {
                    "type": "boolean",
                    "description": "Whether to fetch live SEC Form 4 insider conviction multipliers (default: true).",
                },
            },
        },
    },
    {
        "name": "get_daily_orders",
        "description": "Returns today's COI-checked, IRC §1222(3) LTCG-aware order tickets formatted for Fidelity.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "account_filter": {
                    "type": "string",
                    "description": "Optional account name filter (e.g., 'Taxable', 'Roth', 'Traditional').",
                }
            },
        },
    },
    {
        "name": "check_munger_gating",
        "description": "Checks a security's Two-Tier Weekly SMA gating (SMA-50w/100w/200w) and 4-pillar Munger Factor score.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticker": {
                    "type": "string",
                    "description": "Stock ticker symbol (e.g., 'AVGO', 'MSFT', 'GOOGL').",
                }
            },
            "required": ["ticker"],
        },
    },
    {
        "name": "get_fidelity_deeplink",
        "description": "Generates direct web links to open the Fidelity Trade Ticket and Research Dashboard for a symbol.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticker": {
                    "type": "string",
                    "description": "Stock ticker symbol (e.g., 'VTI', 'NVDA', 'AVGO').",
                }
            },
            "required": ["ticker"],
        },
    },
    {
        "name": "sync_fidelity_positions",
        "description": "Ingests exported Fidelity Positions CSV text, syncs gitignored config.local.json, and reconciles tax lots.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "csv_text": {
                    "type": "string",
                    "description": "Raw text content of an exported Fidelity Portfolio Positions CSV file.",
                }
            },
            "required": ["csv_text"],
        },
    },
    {
        "name": "screen_munger_candidates",
        "description": "Screens the COI-filtered S&P 900 universe using the 4-pillar conjunctive Munger Factor Engine (Net Debt/EBITDA <= 2.5x).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "min_munger": {"type": "number", "description": "Minimum Munger score (default: 2.0)."},
                "min_sales5y": {"type": "number", "description": "Minimum 5-year sales growth % (default: 0.0)."},
                "min_roic": {"type": "number", "description": "Minimum ROIC % (default: 0.0)."},
                "max_pe": {"type": "number", "description": "Maximum P/E ratio (default: 80.0)."},
                "max_nd_ebitda": {"type": "number", "description": "Maximum Net Debt / EBITDA (default: 2.5)."},
                "include_insider": {"type": "boolean", "description": "Include Form 4 insider conviction (default: false for fast queries)."},
            },
        },
    },
]


def handle_call_tool(name: str, arguments: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Handles tool execution for MCP backed by the unified 921-ticker Munger API."""
    try:
        if name == "get_portfolio_state":
            status = get_munger_status_api()
            recon = reconcile_fidelity_api()
            return [{"type": "text", "text": json.dumps({"status": status, "reconciliation": recon}, indent=2, default=str)}]

        elif name == "run_daily_scan":
            scan = run_munger_scan_api({
                "universe": arguments.get("universe", "sp900"),
                "include_insider": bool(arguments.get("include_insider", True)),
            })
            recon = reconcile_fidelity_api()
            top = [c["ticker"] for c in scan.get("candidates", []) if c.get("in_strike_zone")][:10]
            return [{
                "type": "text",
                "text": (
                    f"Unified Munger Scan complete ({scan.get('total_screened', 0)} equities screened; "
                    f"{scan.get('coi_excluded_count', 0)} COI-excluded).\n"
                    f"Strike Zone ({scan.get('strike_zone_count', 0)}): {', '.join(top) or 'None'}\n"
                    f"Fidelity Reconciled Value: ${float(recon.get('total_value', 0.0)):,.2f} "
                    f"(Available Cash: ${float(recon.get('available_cash', 0.0)):,.2f})"
                ),
            }]

        elif name == "get_daily_orders":
            scan = run_munger_scan_api({"universe": "sp900", "include_insider": False})
            recon = reconcile_fidelity_api()
            top_buys = [c["ticker"] for c in scan.get("candidates", []) if c.get("in_strike_zone")][:5]
            order_resp = generate_fidelity_orders_api({
                "reconciliation": recon,
                "buys": top_buys,
                "candidates": scan.get("candidates", []),
            })
            orders = order_resp.get("orders", [])
            acc_filter = str(arguments.get("account_filter", "")).lower().strip()
            if acc_filter:
                orders = [o for o in orders if acc_filter in str(o.get("account", "")).lower()]
            return [{"type": "text", "text": json.dumps(orders, indent=2, default=str)}]

        elif name == "check_munger_gating":
            ticker = str(arguments.get("ticker", "")).upper().strip()
            scan = run_munger_scan_api({"universe": "sp900", "include_insider": False})
            match = next((c for c in scan.get("candidates", []) if c.get("ticker") == ticker), None)
            if not match:
                return [{"type": "text", "text": f"Ticker {ticker} not found in active COI-filtered universe."}]
            return [{
                "type": "text",
                "text": (
                    f"Munger Factor & SMA Gating for {ticker} ({match.get('name', '')}):\n"
                    f"• Price: ${match.get('price', 0):.2f} | M-Score: {match.get('m_score', 0):.2f}\n"
                    f"• 4-Pillar Status: {match.get('status', 'WATCH')} (All Medians: {match.get('all_med', False)})\n"
                    f"• Growth5Y: {match.get('sales5y', 0):.1f}% | ROIC: {match.get('roic', 0):.1f}% | "
                    f"P/E: {match.get('pe', 0):.1f} | ND/EBITDA: {match.get('nd_ebitda', 0):.2f}x\n"
                    f"• SMA Gating Tier: {match.get('gating_tier', 'N/A')} "
                    f"(vs 100W: {match.get('dist_100w_pct', 0):+.1f}%, vs 200W: {match.get('dist_200w_pct', 0):+.1f}%)"
                ),
            }]

        elif name == "get_fidelity_deeplink":
            ticker = str(arguments.get("ticker", "")).upper().strip()
            trade_link = generate_fidelity_deeplink(ticker)
            research_link = f"https://digital.fidelity.com/prgw/digital/research/quote/dashboard/summary?symbol={ticker}"
            return [{
                "type": "text",
                "text": f"Fidelity Links for {ticker}:\n• Trade Ticket: {trade_link}\n• Research Dashboard: {research_link}",
            }]

        elif name == "sync_fidelity_positions":
            csv_text = str(arguments.get("csv_text", ""))
            parsed = parse_fidelity_positions_csv(csv_text)
            sync_config_with_fidelity(parsed, DEFAULT_CONFIG_PATH)
            recon = reconcile_fidelity_api(csv_text=csv_text)
            return [{
                "type": "text",
                "text": (
                    f"Synced Fidelity accounts to gitignored config.local.json. "
                    f"Accounts: {parsed['accounts_found']} | Total Value: ${parsed['total_net_worth']:,.2f} | "
                    f"Reconciled Lots: {len(recon.get('holdings', []))}."
                ),
            }]

        elif name in ("screen_munger_candidates", "screen_extremizing_candidates"):
            scan = run_munger_scan_api({
                "universe": "sp900",
                "min_munger": float(arguments.get("min_munger", 2.0)),
                "min_sales5y": float(arguments.get("min_sales5y", arguments.get("sales_growth_min", 0.0))),
                "min_roic": float(arguments.get("min_roic", 0.0)),
                "max_pe": float(arguments.get("max_pe", 80.0)),
                "max_de": float(arguments.get("max_nd_ebitda", arguments.get("max_de_limit", 2.5))),
                "include_insider": bool(arguments.get("include_insider", False)),
            })
            passing = [c for c in scan.get("candidates", []) if c.get("in_strike_zone")][:25]
            return [{
                "type": "text",
                "text": json.dumps({
                    "medians": scan.get("medians", {}),
                    "total_screened": scan.get("total_screened", 0),
                    "strike_zone_count": scan.get("strike_zone_count", 0),
                    "coi_excluded_count": scan.get("coi_excluded_count", 0),
                    "passing_candidates": passing,
                }, indent=2, default=str),
            }]

        else:
            return [{"type": "text", "text": f"Error: Unknown tool '{name}'"}]

    except Exception as e:
        logger.exception("Error executing MCP tool")
        return [{"type": "text", "text": f"Error executing tool '{name}': {str(e)}"}]


def run_stdio_server() -> None:
    """Runs the standard MCP stdio JSON-RPC 2.0 loop."""
    logger.info("Starting Unified Munger / Fidelity Control Center MCP Server over stdio...")

    while True:
        try:
            line = sys.stdin.readline()
            if not line:
                break
            msg = json.loads(line)
            msg_id = msg.get("id")
            method = msg.get("method")
            params = msg.get("params", {})

            if method == "initialize":
                response = {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "serverInfo": {"name": "fidelity-control-center", "version": "2.4.0"},
                        "capabilities": {"tools": {}},
                    },
                }
            elif method == "tools/list":
                response = {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}
            elif method == "tools/call":
                tool_name = params.get("name")
                tool_args = params.get("arguments", {})
                content = handle_call_tool(tool_name, tool_args)
                response = {"jsonrpc": "2.0", "id": msg_id, "result": {"content": content}}
            elif method == "notifications/initialized":
                continue
            else:
                response = {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32601, "message": f"Method '{method}' not found"},
                }

            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()

        except Exception:
            logger.exception("Error in MCP stdio loop")


if __name__ == "__main__":
    run_stdio_server()
