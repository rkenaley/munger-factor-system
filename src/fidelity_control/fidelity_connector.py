"""Fidelity Connector: Account CSV Ingestion, Deep-Linking, and Watchlist Formatting."""

from __future__ import annotations

import csv
import hashlib
import json
import re
from pathlib import Path
from typing import Any, Dict
from urllib.parse import quote

# Known Fidelity cash and money market symbols
FIDELITY_CASH_SYMBOLS = {
    "SPAXX", "FDRXX", "FCASH", "FDLXX", "SPRXX", "FZCXX", "FZDXX", "FZFXX",
    "FNSXX", "FTEXX", "FMPXX", "VMFXX", "VMMXX", "VMSXX", "SWVXX", "SNVXX",
    "CORE", "CASH", "USD", "HELD_IN_CASH", "HELD IN CASH", "PENDING ACTIVITY",
}

_OCC_OPTION_RE = re.compile(r"^-?[A-Z]{1,6}\d{6}[CP]\d+(?:\.\d+)?$")


def _is_option_symbol(raw_symbol: str, description: str = "") -> bool:
    sym = raw_symbol.strip().upper()
    desc_u = description.upper()
    if sym.startswith("-") and _OCC_OPTION_RE.match(sym):
        return True
    if _OCC_OPTION_RE.match(sym):
        return True
    if any(tok in desc_u for tok in (" CALL ", " PUT ")) and re.search(r"\b20\d{2}\b", desc_u):
        return True
    return False


def _redact_account_number(acc_num: str) -> str:
    """Return a non-identifying deterministic short token instead of persisting raw account numbers."""
    clean = str(acc_num or "").strip()
    if not clean:
        return ""
    digest = hashlib.sha256(clean.encode("utf-8")).hexdigest()[:8]
    return f"acct_{digest}"


def generate_fidelity_deeplink(ticker: str, action: str = "BUY") -> str:
    """Generates direct URL into Fidelity's web trading ticket."""
    clean_ticker = quote(str(ticker or "").upper().strip(), safe="")
    return f"https://digital.fidelity.com/ftgw/digital/trade-equity/index?symbol={clean_ticker}"


def generate_fidelity_research_link(ticker: str) -> str:
    """Generates direct URL to Fidelity's equity research dashboard."""
    clean_ticker = quote(str(ticker or "").upper().strip(), safe="")
    return f"https://digital.fidelity.com/prgw/digital/research/quote/dashboard/summary?symbol={clean_ticker}"


def parse_fidelity_positions_csv(csv_content: str | Path) -> Dict[str, Any]:
    """
    Parses an exported Fidelity Portfolio Positions CSV file or raw CSV text.

    Security: Only Path instances are opened from the filesystem; raw `str`
    inputs are ALWAYS parsed as CSV text (never resolved as local file paths).
    """
    if isinstance(csv_content, Path):
        with open(csv_content, "r", encoding="utf-8-sig", errors="replace") as f:
            lines = f.readlines()
    elif isinstance(csv_content, str):
        lines = csv_content.lstrip("\ufeff").splitlines()
    else:
        raise TypeError(f"Expected str or Path, got {type(csv_content).__name__}")

    # Find the header row (Fidelity CSVs often have disclaimer rows at top)
    header_idx = -1
    for idx, line in enumerate(lines):
        line_low = line.lower()
        if "symbol" in line_low and (
            "quantity" in line_low or "current value" in line_low or "account name" in line_low
        ):
            header_idx = idx
            break

    if header_idx == -1:
        for idx, line in enumerate(lines):
            line_low = line.lower()
            if "account number" in line_low or "symbol" in line_low:
                header_idx = idx
                break

    if header_idx == -1:
        raise ValueError("Could not detect valid Fidelity Positions CSV header row.")

    reader = csv.DictReader(lines[header_idx:])

    accounts: Dict[str, Dict[str, Any]] = {}
    total_net_worth = 0.0

    def to_float(val: Any) -> float:
        if val is None or val == "":
            return 0.0
        cleaned = str(val).replace("$", "").replace(",", "").replace("%", "").replace("+", "").strip()
        if not cleaned or cleaned.lower() in ("--", "n/a", "nan", "none", "pending"):
            return 0.0
        if cleaned.startswith("(") and cleaned.endswith(")"):
            cleaned = "-" + cleaned[1:-1]
        try:
            return float(cleaned)
        except ValueError:
            return 0.0

    for row in reader:
        if not row:
            continue
        r_low = {str(k).strip().lower(): v for k, v in row.items() if k is not None}

        # Fidelity footer starts with notes or empty symbol
        raw_sym = str(r_low.get("symbol") or "").strip().upper()
        if (
            not raw_sym
            or raw_sym in ("NONE", "NAN")
            or raw_sym.startswith("*")
            or "TOTAL" in raw_sym
            or "DISCLAIMER" in raw_sym
        ):
            continue
        symbol = raw_sym.replace("*", "").strip()

        acc_name = str(r_low.get("account name") or "Fidelity Account").strip()
        acc_num = str(r_low.get("account number") or "").strip()
        redacted_num = _redact_account_number(acc_num)
        acc_key = f"{acc_name}_{redacted_num}" if redacted_num else acc_name

        # Determine account tax type from name
        acc_lower = acc_name.lower()
        if "roth" in acc_lower:
            tax_type = "Roth"
        elif any(
            k in acc_lower
            for k in ("ira", "401", "403", "rollover", "traditional", "529", "hsa", "savings plan", "college")
        ):
            tax_type = "Traditional"
        else:
            tax_type = "Taxable"

        if acc_key not in accounts:
            accounts[acc_key] = {
                "name": acc_name,
                "account_ref": redacted_num,
                "tax_type": tax_type,
                "cash_usd": 0.0,
                "holdings": {},
                "total_value_usd": 0.0,
            }

        current_val = to_float(r_low.get("current value", 0))
        qty = to_float(r_low.get("quantity", 0))
        cost_basis = to_float(r_low.get("cost basis total", 0))
        if cost_basis <= 0.0:
            avg_basis = to_float(r_low.get("average cost basis", 0))
            if avg_basis > 0.0 and abs(qty) > 0.0:
                cost_basis = abs(qty) * avg_basis
        gain_loss = to_float(r_low.get("total gain/loss dollar", 0))
        desc_str = str(r_low.get("description") or symbol).strip()
        desc_upper = desc_str.upper()

        total_net_worth += current_val
        accounts[acc_key]["total_value_usd"] += current_val

        is_cash = (
            symbol in FIDELITY_CASH_SYMBOLS
            or (len(symbol) == 5 and symbol.endswith("XX"))
            or any(
                k in desc_upper
                for k in ("MONEY MARKET", "MMKT", "HELD IN FCASH", "CASH RESERVES", "PENDING ACTIVITY")
            )
        )
        if is_cash:
            accounts[acc_key]["cash_usd"] += current_val
        else:
            asset_class = "OPTION" if _is_option_symbol(raw_sym, desc_str) else "EQUITY"
            existing = accounts[acc_key]["holdings"].get(symbol)
            if existing is not None:
                # Aggregate multiple tax lots of the same symbol instead of overwriting
                existing["shares"] = round(float(existing["shares"]) + qty, 6)
                existing["est_value_usd"] = round(float(existing["est_value_usd"]) + current_val, 2)
                existing["cost_basis_usd"] = round(float(existing["cost_basis_usd"]) + cost_basis, 2)
                existing["unrealized_gain_usd"] = round(float(existing["unrealized_gain_usd"]) + gain_loss, 2)
            else:
                accounts[acc_key]["holdings"][symbol] = {
                    "shares": qty,
                    "est_value_usd": round(current_val, 2),
                    "cost_basis_usd": round(cost_basis, 2),
                    "unrealized_gain_usd": round(gain_loss, 2),
                    "description": desc_str,
                    "asset_class": asset_class,
                }

    return {
        "status": "SUCCESS",
        "accounts_found": len(accounts),
        "total_net_worth": round(total_net_worth, 2),
        "accounts": accounts,
    }


def sync_config_with_fidelity(parsed_data: Dict[str, Any], config_path: Path) -> Dict[str, Any]:
    """
    Updates local configuration with imported Fidelity accounts/balances.
    Never writes raw Fidelity account numbers, and when pointed at the tracked
    config.json template, redirects persistence to gitignored config.local.json.
    """
    from .config import DEFAULT_CONFIG_PATH, DEFAULT_LOCAL_CONFIG_PATH

    read_path = Path(config_path)
    write_path = read_path
    if read_path.resolve() == DEFAULT_CONFIG_PATH.resolve():
        write_path = DEFAULT_LOCAL_CONFIG_PATH
        if DEFAULT_LOCAL_CONFIG_PATH.exists():
            read_path = DEFAULT_LOCAL_CONFIG_PATH

    with open(read_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    # Update accounts list (account_ref is already SHA-256 redacted; never persist raw account numbers)
    new_accounts = []
    for acc_key, acc_data in parsed_data["accounts"].items():
        acc_id = re.sub(r"[^a-z0-9_]+", "_", acc_key.lower()).strip("_")
        new_accounts.append(
            {
                "id": acc_id,
                "name": acc_data["name"],
                "broker": "Fidelity",
                "tax_type": acc_data["tax_type"],
                "current_cash_usd": round(float(acc_data["cash_usd"]), 2),
                "holdings": acc_data["holdings"],
            }
        )

    # Preserve non-Fidelity external assets across ANY existing Taxable account (not just id=='taxable_brokerage')
    carried_external_value = 0.0
    external_assets: Dict[str, Dict[str, Any]] = {}
    for acct in cfg.get("accounts", []):
        if str(acct.get("tax_type", "")).lower() == "taxable" or acct.get("id") == "taxable_brokerage":
            for sym in ("ROOTS", "BTC", "ETH"):
                if sym in acct.get("holdings", {}) and sym not in external_assets:
                    external_assets[sym] = acct["holdings"][sym]

    if external_assets:
        taxable_target = next((a for a in new_accounts if a["tax_type"] == "Taxable"), None)
        if taxable_target is not None:
            for sym, holding in external_assets.items():
                if sym not in taxable_target["holdings"]:
                    taxable_target["holdings"][sym] = holding
                    carried_external_value += float(holding.get("est_value_usd", 0.0) or 0.0)

    if new_accounts:
        cfg["accounts"] = new_accounts
        cfg.setdefault("investor_profile", {})["total_net_worth_target"] = round(
            float(parsed_data["total_net_worth"]) + carried_external_value, 2
        )

    with open(write_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)

    return cfg
