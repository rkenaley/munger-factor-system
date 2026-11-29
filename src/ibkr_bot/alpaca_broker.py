"""
Hardened Alpaca Trading API v2 + Market Data API v1beta1 broker adapter.

Provides full safety parity with IBKRBroker for Taxable algorithmic trading accounts:
  - Equities & ETFs via `/v2/orders` (limit orders, atomic `PATCH` adaptive stepping)
  - Multi-leg (`order_class="mleg"`) European cash-settled XSP Put Credit Spreads via
    Alpaca Level 3 options (verified on `connect()`)
  - Exact Alpaca `mleg` sign convention:
      * Opening a Put Credit Spread (`XSP_OPEN_CREDIT_SPREAD`):
          `limit_price` is NEGATIVE (minimum net credit received, e.g. `"-0.90"`),
          legs use `sell_to_open` (short put) + `buy_to_open` (long put).
      * Closing a Put Credit Spread (`XSP_CLOSE_CREDIT_SPREAD`):
          `limit_price` is POSITIVE (maximum net debit paid, e.g. `"0.45"`),
          legs use `buy_to_close` (short put) + `sell_to_close` (long put).
  - Native idempotency via `client_order_id == intent.idempotency_key` + pre-submit lookup
    via `GET /v2/orders:by_client_order_id`
  - Confirmed cancel polling & fail-closed `UNKNOWN_LIVE` status on cancel timeout or
    post-submit network exceptions (blocks duplicate retries)
  - Live equity quotes (`/v2/stocks/snapshots`), live option marks & XSP option chains
    (`/v2/options/contracts` + `/v1beta1/options/snapshots`)
  - Strict Paper vs. Live URL & account-prefix guards (`paper-api.alpaca.markets` vs
    `api.alpaca.markets`, `PA*` paper accounts blocked in LIVE mode)

Note: Alpaca Trading API does not support Roth IRA accounts; Roth tranches are blocked
at config validation time (`AccountType.TAXABLE` only).
"""

from __future__ import annotations

import math
import re
import time
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import requests

from .broker import BrokerInterface, compute_adaptive_step_bound
from .config import BotConfig, ExecutionMode, TrancheConfig
from .ledger import StateLedger
from .models import (
    AccountSnapshot,
    AssetClass,
    ExecutionResult,
    IntentType,
    MarketRegime,
    OpenSpreadPosition,
    OrderIntent,
)

OCC_SYMBOL_RE = re.compile(r"^([A-Z]{1,6})(\d{6})([CP])(\d{8})$")
TERMINAL_ORDER_STATUSES = {"filled", "canceled", "expired", "rejected", "suspended", "stopped"}
INDEX_ONLY_SYMBOLS = {"XSP", "SPX", "SPXW", "VIX", "VIXW", "VIX3M", "DJX"}


def _safe_float(raw: Any) -> Optional[float]:
    if raw is None or raw == "":
        return None
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def format_occ_option_symbol(symbol: str, expiry: str, right: str, strike: float) -> str:
    """
    Formats a compact OCC option contract symbol for Alpaca (e.g. `XSP260619P00580000`).
    Accepts `expiry` as `YYYY-MM-DD` or `YYYYMMDD`, `right` as `P`/`C`.
    """
    root = re.sub(r"[^A-Z]", "", symbol.upper().strip())
    if not root or len(root) > 6:
        raise ValueError(f"Invalid option root symbol: '{symbol}'")
    exp_digits = expiry.replace("-", "").strip()
    if len(exp_digits) != 8 or not exp_digits.isdigit():
        raise ValueError(f"Invalid option expiry '{expiry}' (expected YYYY-MM-DD or YYYYMMDD).")
    yymmdd = exp_digits[2:]
    r = right.upper().strip()
    if r not in {"P", "C"}:
        raise ValueError(f"Invalid option right '{right}' (expected 'P' or 'C').")
    if not math.isfinite(strike) or strike <= 0.0:
        raise ValueError(f"Invalid option strike: {strike}")
    strike_int = int(round(float(strike) * 1000.0))
    return f"{root}{yymmdd}{r}{strike_int:08d}"


def parse_occ_option_symbol(occ_symbol: str) -> Optional[Tuple[str, str, str, float]]:
    """
    Parses a compact OCC symbol like `XSP260619P00580000` into
    `(root_symbol, expiry_yyyymmdd, right, strike)` or returns `None`.
    """
    cleaned = occ_symbol.strip().upper().replace(" ", "")
    m = OCC_SYMBOL_RE.match(cleaned)
    if not m:
        return None
    root, yymmdd, right, strike_raw = m.groups()
    expiry_yyyymmdd = f"20{yymmdd}"
    strike = int(strike_raw) / 1000.0
    return root, expiry_yyyymmdd, right, strike


def build_alpaca_equity_order_payload(
    intent: OrderIntent, client_order_id: Optional[str] = None
) -> Dict[str, Any]:
    """Pure, unit-testable builder for Alpaca `/v2/orders` equity limit orders."""
    if intent.asset_class != AssetClass.EQUITY:
        raise ValueError("build_alpaca_equity_order_payload requires AssetClass.EQUITY.")
    if intent.quantity <= 0:
        raise ValueError(f"Order quantity must be positive, got {intent.quantity}.")
    if not math.isfinite(intent.limit_price) or intent.limit_price <= 0.0:
        raise ValueError(f"Order limit_price must be positive finite float, got {intent.limit_price}.")
    side = intent.action.lower().strip()
    if side not in {"buy", "sell"}:
        raise ValueError(f"Unsupported equity side: '{intent.action}'")
    return {
        "symbol": intent.symbol.upper().strip(),
        "qty": str(int(intent.quantity)),
        "side": side,
        "type": "limit",
        "time_in_force": "day",
        "limit_price": f"{round(float(intent.limit_price), 2):.2f}",
        "client_order_id": client_order_id or intent.idempotency_key,
    }


def build_alpaca_mleg_order_payload(
    intent: OrderIntent,
    signed_limit_price_override: Optional[float] = None,
    client_order_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Pure, unit-testable builder for Alpaca `/v2/orders` multi-leg (`order_class="mleg"`)
    credit spread orders. Enforces exact Alpaca sign & `position_intent` rules:
      - OPEN credit spread: NEGATIVE `limit_price` (net credit), `sell_to_open` + `buy_to_open`.
      - CLOSE credit spread: POSITIVE `limit_price` (net debit), `buy_to_close` + `sell_to_close`.
      - Same expiration across all legs (required by Alpaca for European index options).
    """
    if intent.asset_class != AssetClass.OPTION_COMBO:
        raise ValueError("build_alpaca_mleg_order_payload requires AssetClass.OPTION_COMBO.")
    if len(intent.legs) != 2:
        raise ValueError(f"Expected exactly 2 legs for vertical spread, got {len(intent.legs)}.")
    if intent.quantity <= 0:
        raise ValueError(f"Spread quantity must be positive, got {intent.quantity}.")
    if not math.isfinite(intent.limit_price) or intent.limit_price <= 0.0:
        raise ValueError(f"Intent limit_price must be positive finite float, got {intent.limit_price}.")

    price_2dp = round(float(intent.limit_price), 2)

    if intent.intent_type == IntentType.XSP_OPEN_CREDIT_SPREAD:
        s_legs = [l for l in intent.legs if l.action == "SELL" and l.right == "P"]
        l_legs = [l for l in intent.legs if l.action == "BUY" and l.right == "P"]
        if len(s_legs) != 1 or len(l_legs) != 1 or s_legs[0].strike <= l_legs[0].strike:
            raise ValueError("Invalid Put Credit Spread legs for OPEN intent.")
        if s_legs[0].ibkr_expiry != l_legs[0].ibkr_expiry:
            raise ValueError("Alpaca mleg index spreads require identical leg expirations.")

        signed_px = (
            round(float(signed_limit_price_override), 2)
            if signed_limit_price_override is not None
            else -price_2dp
        )
        if signed_px >= 0.0:
            raise ValueError(
                f"SAFETY BLOCK: Alpaca mleg OPEN credit spread limit_price must be NEGATIVE, got {signed_px:+.2f}."
            )
        short_occ = format_occ_option_symbol(s_legs[0].symbol, s_legs[0].expiry, "P", s_legs[0].strike)
        long_occ = format_occ_option_symbol(l_legs[0].symbol, l_legs[0].expiry, "P", l_legs[0].strike)
        return {
            "order_class": "mleg",
            "type": "limit",
            "time_in_force": "day",
            "qty": str(int(intent.quantity)),
            "limit_price": f"{signed_px:.2f}",
            "client_order_id": client_order_id or intent.idempotency_key,
            "legs": [
                {
                    "symbol": short_occ,
                    "ratio_qty": str(int(s_legs[0].ratio)),
                    "side": "sell",
                    "position_intent": "sell_to_open",
                },
                {
                    "symbol": long_occ,
                    "ratio_qty": str(int(l_legs[0].ratio)),
                    "side": "buy",
                    "position_intent": "buy_to_open",
                },
            ],
        }

    if intent.intent_type == IntentType.XSP_CLOSE_CREDIT_SPREAD:
        b_legs = [l for l in intent.legs if l.action == "BUY" and l.right == "P"]
        s_legs = [l for l in intent.legs if l.action == "SELL" and l.right == "P"]
        if len(b_legs) != 1 or len(s_legs) != 1 or b_legs[0].strike <= s_legs[0].strike:
            raise ValueError("Invalid Put Credit Spread legs for CLOSE intent.")
        if b_legs[0].ibkr_expiry != s_legs[0].ibkr_expiry:
            raise ValueError("Alpaca mleg index spreads require identical leg expirations.")

        signed_px = (
            round(float(signed_limit_price_override), 2)
            if signed_limit_price_override is not None
            else +price_2dp
        )
        if signed_px <= 0.0:
            raise ValueError(
                f"SAFETY BLOCK: Alpaca mleg CLOSE credit spread limit_price must be POSITIVE, got {signed_px:+.2f}."
            )
        buy_occ = format_occ_option_symbol(b_legs[0].symbol, b_legs[0].expiry, "P", b_legs[0].strike)
        sell_occ = format_occ_option_symbol(s_legs[0].symbol, s_legs[0].expiry, "P", s_legs[0].strike)
        return {
            "order_class": "mleg",
            "type": "limit",
            "time_in_force": "day",
            "qty": str(int(intent.quantity)),
            "limit_price": f"{signed_px:.2f}",
            "client_order_id": client_order_id or intent.idempotency_key,
            "legs": [
                {
                    "symbol": buy_occ,
                    "ratio_qty": str(int(b_legs[0].ratio)),
                    "side": "buy",
                    "position_intent": "buy_to_close",
                },
                {
                    "symbol": sell_occ,
                    "ratio_qty": str(int(s_legs[0].ratio)),
                    "side": "sell",
                    "position_intent": "sell_to_close",
                },
            ],
        }

    raise ValueError(f"Unsupported combo intent_type for Alpaca mleg: {intent.intent_type}")


class AlpacaBroker(BrokerInterface):
    """
    Hardened production Alpaca Trading API v2 adapter using `requests.Session`.
    Zero mandatory external SDK dependencies; full safety parity with IBKRBroker.
    """

    def __init__(
        self,
        config: BotConfig,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.config = config
        self._session = session or requests.Session()
        self._connected = False
        self._base_url = config.alpaca.resolve_base_url(config.mode)
        self._data_url = config.alpaca.data_base_url.rstrip("/")
        self._account_info: Dict[str, Any] = {}

    def _headers(self) -> Dict[str, str]:
        key, secret = self.config.alpaca.resolve_credentials()
        return {
            "APCA-API-KEY-ID": key,
            "APCA-API-SECRET-KEY": secret,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _request(
        self,
        method: str,
        url: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        allow_404: bool = False,
    ) -> Optional[Any]:
        resp = self._session.request(
            method=method.upper(),
            url=url,
            headers=self._headers(),
            params=params,
            json=json_body,
            timeout=self.config.alpaca.timeout_seconds,
        )
        if allow_404 and resp.status_code == 404:
            return None
        if resp.status_code == 204:
            return {}
        if resp.status_code >= 400:
            try:
                err_body = resp.json()
            except Exception:
                err_body = resp.text[:400]
            raise RuntimeError(f"Alpaca API {method} {url} failed ({resp.status_code}): {err_body}")
        if not resp.text.strip():
            return {}
        return resp.json()

    def connect(self) -> None:
        self.config.alpaca.validate_for_mode(self.config.mode)
        acct_errs = self.config.validate_mode_account_safety()
        if acct_errs:
            raise ValueError("; ".join(acct_errs))

        self._base_url = self.config.alpaca.resolve_base_url(self.config.mode)
        acct = self._request("GET", f"{self._base_url}/v2/account")
        if not isinstance(acct, dict) or not acct.get("account_number"):
            raise ConnectionError("Alpaca /v2/account returned an invalid payload.")

        status = str(acct.get("status", "")).upper()
        if status != "ACTIVE":
            raise PermissionError(f"ALPACA ACCOUNT BLOCK: Account status is '{status}' (must be ACTIVE).")
        if acct.get("trading_blocked") or acct.get("account_blocked"):
            raise PermissionError("ALPACA ACCOUNT BLOCK: Account has trading_blocked or account_blocked enabled.")

        acct_num = str(acct["account_number"]).strip()
        is_paper_acct = acct_num.upper().startswith("PA")
        if self.config.mode == ExecutionMode.LIVE and is_paper_acct:
            raise PermissionError(
                f"ALPACA LIVE SAFETY BLOCK: Connected account '{acct_num}' is a PAPER account (PA*)."
            )
        if self.config.mode == ExecutionMode.PAPER and not is_paper_acct:
            raise PermissionError(
                f"ALPACA PAPER SAFETY BLOCK: Connected account '{acct_num}' does not have paper prefix 'PA'."
            )

        # Verify configured tranche account_id matches connected Alpaca account (or auto-bind placeholder)
        for tr in self.config.tranches:
            if tr.account_id.upper() in {"ALPACA_AUTO", "PA_ALPACA_SIM", "ALPACA_TAXABLE"}:
                tr.account_id = acct_num
            elif tr.account_id != acct_num:
                raise PermissionError(
                    f"ALPACA SESSION MISMATCH: Configured account '{tr.account_id}' != connected '{acct_num}'."
                )

        # Verify Level 3 options approval if XSP overlay is enabled on any tranche
        any_xsp = any(t.allow_xsp_overlay for t in self.config.tranches)
        if any_xsp and self.config.alpaca.require_options_level_3:
            opt_level = int(_safe_float(acct.get("options_approved_level")) or 0)
            if opt_level < 3:
                raise PermissionError(
                    f"ALPACA OPTIONS LEVEL BLOCK: Multi-leg XSP credit spreads require options_approved_level >= 3 "
                    f"(account '{acct_num}' has level {opt_level}). Disable overlay with --disable-xsp-overlay or upgrade approval."
                )

        self._account_info = acct
        self._connected = True

    def disconnect(self) -> None:
        self._connected = False

    def get_daily_net_cash_flow(self, tranche: TrancheConfig, trade_date: date) -> float:
        """
        Fetches Alpaca external cash deposits (`CSD`) and withdrawals (`CSW`) for `trade_date`
        so routine funding/withdrawals never poison daily or 30-day drawdown circuit breakers.
        """
        if not self._connected:
            return 0.0
        try:
            activities = self._request(
                "GET",
                f"{self._base_url}/v2/account/activities",
                params={
                    "activity_types": "CSD,CSW",
                    "date": trade_date.isoformat(),
                },
            )
        except Exception:
            return 0.0
        if not isinstance(activities, list):
            return 0.0
        net_cf = 0.0
        for act in activities:
            if not isinstance(act, dict):
                continue
            atype = str(act.get("activity_type", "")).upper()
            amt = _safe_float(act.get("net_amount"))
            if amt is None:
                continue
            if atype == "CSD":
                net_cf += abs(amt)
            elif atype == "CSW":
                net_cf -= abs(amt)
        return round(net_cf, 2)

    def _fetch_account_info(self) -> Dict[str, Any]:
        acct = self._request("GET", f"{self._base_url}/v2/account")
        if not isinstance(acct, dict):
            raise RuntimeError("Alpaca /v2/account returned invalid response.")
        self._account_info = acct
        return acct

    def get_account_snapshot(
        self, tranche: TrancheConfig, regime: MarketRegime, ledger: StateLedger
    ) -> AccountSnapshot:
        if not self._connected:
            raise RuntimeError("AlpacaBroker is not connected.")

        acct = self._fetch_account_info()
        nav = _safe_float(acct.get("equity"))
        if nav is None or nav <= 0.0:
            raise RuntimeError(
                f"ALPACA FAIL-CLOSED: Missing valid equity/NAV for account '{tranche.account_id}'."
            )
        cash = _safe_float(acct.get("cash")) or 0.0
        # Prefer non_marginable_buying_power to avoid unintentional margin borrowing
        bp = _safe_float(acct.get("non_marginable_buying_power"))
        if bp is None:
            bp = _safe_float(acct.get("buying_power"))
        if bp is None:
            bp = max(0.0, cash)

        raw_positions = self._request("GET", f"{self._base_url}/v2/positions") or []
        positions: Dict[str, float] = {}
        avg_cost: Dict[str, float] = {}
        broker_opt_pos: List[Dict[str, Any]] = []

        for p in raw_positions:
            if not isinstance(p, dict):
                continue
            asset_cls = str(p.get("asset_class", "")).lower()
            raw_qty = _safe_float(p.get("qty")) or 0.0
            side = str(p.get("side", "long")).lower()
            signed_qty = -abs(raw_qty) if side == "short" else raw_qty
            if abs(signed_qty) <= 1e-9:
                continue

            if asset_cls == "us_option":
                parsed = parse_occ_option_symbol(str(p.get("symbol", "")))
                if parsed is not None:
                    root, exp_yyyymmdd, right, strike = parsed
                    broker_opt_pos.append({
                        "symbol": root,
                        "expiry": exp_yyyymmdd,
                        "strike": strike,
                        "right": right,
                        "position": signed_qty,
                        "occ_symbol": str(p.get("symbol", "")).upper(),
                    })
            else:
                sym = str(p.get("symbol", "")).upper().strip()
                if sym:
                    positions[sym] = signed_qty
                    avg_cost[sym] = _safe_float(p.get("avg_entry_price")) or 0.0

        return AccountSnapshot(
            account_id=tranche.account_id,
            account_type=tranche.account_type,
            nav_usd=nav,
            cash_usd=cash,
            settled_cash_usd=cash,
            buying_power_usd=max(0.0, bp),
            positions=positions,
            avg_cost=avg_cost,
            open_spreads=ledger.get_open_spreads(tranche.account_id),
            lots=ledger.get_open_tax_lots(tranche.account_id),
            broker_option_positions=broker_opt_pos,
        )

    def refresh_live_quotes(self, symbols: List[str], regime: MarketRegime) -> None:
        """Overlays live Alpaca equity/ETF snapshots onto MarketRegime before order sizing."""
        if not self._connected or not symbols:
            return
        eq_syms = [
            s for s in dict.fromkeys(sym.upper().strip() for sym in symbols if sym)
            if s not in INDEX_ONLY_SYMBOLS
        ]
        if not eq_syms:
            return
        try:
            data = self._request(
                "GET",
                f"{self._data_url}/v2/stocks/snapshots",
                params={
                    "symbols": ",".join(eq_syms),
                    "feed": self.config.alpaca.stock_feed,
                },
            )
        except Exception:
            return
        if not isinstance(data, dict):
            return

        updated = 0
        for sym, snap in data.items():
            if not isinstance(snap, dict):
                continue
            lq = snap.get("latestQuote") or {}
            lt = snap.get("latestTrade") or {}
            db = snap.get("dailyBar") or {}
            bid = _safe_float(lq.get("bp"))
            ask = _safe_float(lq.get("ap"))
            last = _safe_float(lt.get("p"))
            close = _safe_float(db.get("c"))
            px = None
            if bid is not None and ask is not None and bid > 0.0 and ask > 0.0 and ask >= bid:
                px = 0.5 * (bid + ask)
            elif last is not None and last > 0.0:
                px = last
            elif close is not None and close > 0.0:
                px = close
            if px is not None and math.isfinite(px) and px > 0.0:
                u_sym = sym.upper()
                regime.prices[u_sym] = round(px, 4)
                if u_sym == "SPY":
                    regime.spy_spot = round(px, 2)
                updated += 1
        if updated > 0:
            regime.quote_age_seconds = 0.0

    def get_live_spread_marks(
        self, open_spreads: List[OpenSpreadPosition]
    ) -> Optional[Dict[str, Tuple[float, float]]]:
        """Fetches live Alpaca OPRA/indicative option snapshots for every open spread."""
        if not open_spreads or not self._connected:
            return {}

        leg_pairs: List[Tuple[OpenSpreadPosition, str, str]] = []
        all_occ: List[str] = []
        for sp in open_spreads:
            try:
                s_occ = format_occ_option_symbol(sp.symbol, sp.expiry, sp.right, sp.short_strike)
                l_occ = format_occ_option_symbol(sp.symbol, sp.expiry, sp.right, sp.long_strike)
            except ValueError:
                continue
            leg_pairs.append((sp, s_occ, l_occ))
            all_occ.extend([s_occ, l_occ])

        if not all_occ:
            return {}

        snapshots: Dict[str, Any] = {}
        unique_occ = list(dict.fromkeys(all_occ))
        for i in range(0, len(unique_occ), 100):
            batch = unique_occ[i : i + 100]
            try:
                resp = self._request(
                    "GET",
                    f"{self._data_url}/v1beta1/options/snapshots",
                    params={
                        "symbols": ",".join(batch),
                        "feed": self.config.alpaca.options_feed,
                    },
                )
            except Exception:
                continue
            if isinstance(resp, dict):
                snaps = resp.get("snapshots", resp)
                if isinstance(snaps, dict):
                    snapshots.update(snaps)

        marks: Dict[str, Tuple[float, float]] = {}
        for sp, s_occ, l_occ in leg_pairs:
            s_snap = snapshots.get(s_occ)
            l_snap = snapshots.get(l_occ)
            if not isinstance(s_snap, dict) or not isinstance(l_snap, dict):
                continue
            sq = s_snap.get("latestQuote") or {}
            lq = l_snap.get("latestQuote") or {}
            s_bid, s_ask = _safe_float(sq.get("bp")), _safe_float(sq.get("ap"))
            l_bid, l_ask = _safe_float(lq.get("bp")), _safe_float(lq.get("ap"))
            if (
                None in (s_bid, s_ask, l_bid, l_ask)
                or s_bid < 0.0
                or l_bid < 0.0
                or s_ask <= 0.0
                or l_ask <= 0.0
                or s_ask < s_bid
                or l_ask < l_bid
            ):
                continue
            width = max(0.05, float(sp.short_strike) - float(sp.long_strike))
            s_mid = 0.5 * (s_bid + s_ask)
            l_mid = 0.5 * (l_bid + l_ask)
            mid_debit = max(0.01, min(width, s_mid - l_mid))
            nat_debit = max(0.01, min(width, s_ask - l_bid))
            marks[sp.spread_id] = (round(mid_debit, 2), round(nat_debit, 2))
        return marks

    def fetch_live_xsp_chain(
        self, trade_date: date, regime: MarketRegime
    ) -> Optional[Tuple[Optional[str], Optional[int], Optional[pd.DataFrame], bool]]:
        """
        Fetches live European XSP put option chain directly from Alpaca
        (`/v2/options/contracts` + `/v1beta1/options/snapshots`) so PAPER/LIVE runs
        never rely on stale Yahoo Finance option quotes.
        """
        if not self._connected:
            return None

        exp_gte = (trade_date + timedelta(days=self.config.xsp.min_dte)).isoformat()
        exp_lte = (trade_date + timedelta(days=self.config.xsp.max_dte)).isoformat()
        params: Dict[str, Any] = {
            "underlying_symbols": "XSP",
            "status": "active",
            "type": "put",
            "expiration_date_gte": exp_gte,
            "expiration_date_lte": exp_lte,
            "limit": 1000,
        }
        if regime.xsp_spot > 0.0:
            params["strike_price_gte"] = f"{max(1.0, regime.xsp_spot * 0.75):.2f}"
            params["strike_price_lte"] = f"{regime.xsp_spot * 1.05:.2f}"

        try:
            resp = self._request("GET", f"{self._base_url}/v2/options/contracts", params=params)
        except Exception:
            return None
        contracts = (resp or {}).get("option_contracts", []) if isinstance(resp, dict) else []
        if not contracts:
            return None

        by_exp: Dict[str, List[Dict[str, Any]]] = {}
        for c in contracts:
            if not isinstance(c, dict):
                continue
            exp_s = str(c.get("expiration_date", "")).strip()
            size_s = str(c.get("size", "100")).strip()
            style_s = str(c.get("style", "european")).lower()
            if not exp_s or size_s not in {"100", ""} or (style_s and style_s != "european"):
                continue
            by_exp.setdefault(exp_s, []).append(c)

        exp_order: List[Tuple[int, str, int]] = []
        for exp_s in by_exp:
            try:
                dte = (date.fromisoformat(exp_s) - trade_date).days
            except ValueError:
                continue
            if self.config.xsp.min_dte <= dte <= self.config.xsp.max_dte:
                exp_order.append((abs(dte - self.config.xsp.ideal_dte), exp_s, dte))
        exp_order.sort(key=lambda x: x[0])

        for _, chosen_exp, chosen_dte in exp_order:
            exp_contracts = by_exp[chosen_exp]
            occ_syms = [str(c.get("symbol", "")).upper() for c in exp_contracts if c.get("symbol")]
            if not occ_syms:
                continue

            snaps: Dict[str, Any] = {}
            for i in range(0, len(occ_syms), 100):
                batch = occ_syms[i : i + 100]
                try:
                    s_resp = self._request(
                        "GET",
                        f"{self._data_url}/v1beta1/options/snapshots",
                        params={
                            "symbols": ",".join(batch),
                            "feed": self.config.alpaca.options_feed,
                        },
                    )
                except Exception:
                    continue
                if isinstance(s_resp, dict):
                    s_map = s_resp.get("snapshots", s_resp)
                    if isinstance(s_map, dict):
                        snaps.update(s_map)

            rows: List[Dict[str, Any]] = []
            for c in exp_contracts:
                occ = str(c.get("symbol", "")).upper()
                strike = _safe_float(c.get("strike_price"))
                oi = int(_safe_float(c.get("open_interest")) or 0)
                snap = snaps.get(occ)
                if strike is None or not isinstance(snap, dict):
                    continue
                q = snap.get("latestQuote") or {}
                bid = _safe_float(q.get("bp"))
                ask = _safe_float(q.get("ap"))
                if bid is None or ask is None or bid <= 0.0 or ask <= 0.0 or ask < bid:
                    continue
                if oi < self.config.xsp.min_open_interest or (ask - bid) > self.config.xsp.max_leg_bid_ask_usd:
                    continue
                iv = _safe_float(snap.get("impliedVolatility"))
                greeks = snap.get("greeks") or {}
                delta = _safe_float(greeks.get("delta"))
                rows.append({
                    "contractSymbol": occ,
                    "strike": float(strike),
                    "bid": float(bid),
                    "ask": float(ask),
                    "openInterest": oi,
                    "impliedVolatility": float(iv) if (iv is not None and iv > 0.0) else float("nan"),
                    "delta": abs(float(delta)) if delta is not None else float("nan"),
                    "contractSize": "100",
                })
            if not rows:
                continue
            df = pd.DataFrame(rows)
            if regime.xsp_spot > 0.0 and df["impliedVolatility"].notna().any():
                df["_dist"] = (df["strike"] - regime.xsp_spot).abs()
                atm_iv = _safe_float(df.sort_values("_dist").head(2)["impliedVolatility"].mean())
                if atm_iv is not None:
                    atm_iv_pct = atm_iv * 100.0
                    if regime.vix > 0.0 and (0.60 * regime.vix <= atm_iv_pct <= 1.50 * regime.vix):
                        regime.xsp_atm_iv30_pct = round(atm_iv_pct, 2)
                df = df.drop(columns=["_dist"])
            return chosen_exp, chosen_dte, df, False

        return None

    def has_broker_order_with_client_id(self, client_order_id: str) -> Optional[Dict[str, Any]]:
        """Checks Alpaca `/v2/orders:by_client_order_id` for an existing live/filled order."""
        if not self._connected or not client_order_id:
            return None
        try:
            resp = self._request(
                "GET",
                f"{self._base_url}/v2/orders:by_client_order_id",
                params={"client_order_id": client_order_id},
                allow_404=True,
            )
            return resp if isinstance(resp, dict) and resp.get("id") else None
        except Exception:
            return None

    def _extract_fill_metrics(
        self, intent: OrderIntent, order_obj: Dict[str, Any]
    ) -> Tuple[int, float, bool]:
        """
        Extracts `(filled_qty, avg_fill_price, sign_anomaly)` from an Alpaca order object.
        For `mleg` credit spreads, handles negative `filled_avg_price` OR leg-level fills.
        """
        filled = int(round(_safe_float(order_obj.get("filled_qty")) or 0.0))
        if filled <= 0:
            return 0, 0.0, False

        raw_px = _safe_float(order_obj.get("filled_avg_price"))
        if intent.intent_type == IntentType.XSP_OPEN_CREDIT_SPREAD:
            if raw_px is not None and raw_px < 0.0:
                return filled, round(-raw_px, 4), False
            # Fallback: compute net credit from filled legs if top-level filled_avg_price is 0/None
            legs = order_obj.get("legs") or []
            sell_px = None
            buy_px = None
            for lg in legs:
                if not isinstance(lg, dict):
                    continue
                lpx = _safe_float(lg.get("filled_avg_price"))
                if lpx is None or lpx <= 0.0:
                    continue
                if str(lg.get("side", "")).lower() == "sell":
                    sell_px = lpx
                elif str(lg.get("side", "")).lower() == "buy":
                    buy_px = lpx
            if sell_px is not None and buy_px is not None and sell_px > buy_px:
                return filled, round(sell_px - buy_px, 4), False
            # Positive raw_px or missing fill price on credit spread -> flag sign anomaly, still track!
            fallback_px = round(float(intent.limit_price), 4) if (raw_px is None or raw_px == 0.0) else round(abs(raw_px), 4)
            return filled, fallback_px, True

        avg_px = round(abs(raw_px), 4) if raw_px is not None else round(float(intent.limit_price), 4)
        return filled, avg_px, False

    def _poll_order_until(
        self, order_id: str, wait_seconds: float
    ) -> Dict[str, Any]:
        deadline = time.time() + max(0.0, wait_seconds)
        latest: Dict[str, Any] = {}
        while True:
            resp = self._request("GET", f"{self._base_url}/v2/orders/{order_id}")
            if isinstance(resp, dict):
                latest = resp
                if str(resp.get("status", "")).lower() in TERMINAL_ORDER_STATUSES:
                    return latest
            if time.time() >= deadline:
                return latest
            time.sleep(min(0.5, max(0.05, deadline - time.time())))

    def _cancel_and_confirm(self, order_id: str) -> Dict[str, Any]:
        try:
            self._request("DELETE", f"{self._base_url}/v2/orders/{order_id}", allow_404=True)
        except Exception:
            pass
        return self._poll_order_until(order_id, self.config.alpaca.cancel_confirm_timeout_seconds)

    def submit_order(self, intent: OrderIntent, regime: MarketRegime) -> ExecutionResult:
        if not self._connected:
            raise RuntimeError("AlpacaBroker is not connected.")

        # 0. Pre-submit broker-side duplicate guard via native client_order_id
        existing = self.has_broker_order_with_client_id(intent.idempotency_key)
        if existing is not None:
            return ExecutionResult(
                idempotency_key=intent.idempotency_key,
                status="SKIPPED_DUPLICATE",
                broker_order_id=str(existing.get("id", "")),
                message=(
                    f"Alpaca duplicate guard matched existing client_order_id "
                    f"(id={existing.get('id')}, status={existing.get('status')})."
                ),
            )

        # 1. Pre-flight PDT & buying power check for non-risk-reducing orders
        if not intent.is_risk_reducing:
            acct = self._account_info or self._fetch_account_info()
            eq = _safe_float(acct.get("equity")) or 0.0
            dt_count = int(_safe_float(acct.get("daytrade_count")) or 0)
            is_pdt = bool(acct.get("pattern_day_trader", False))
            if self.config.alpaca.block_pdt_under_25k and eq < 25_000.0 and (is_pdt or dt_count >= 3):
                return ExecutionResult(
                    idempotency_key=intent.idempotency_key,
                    status="REJECTED",
                    message=(
                        f"ALPACA PDT SAFETY BLOCK: equity=${eq:,.2f} < $25,000 with "
                        f"pattern_day_trader={is_pdt}, daytrade_count={dt_count}."
                    ),
                )

        # 2. Build Alpaca order payload
        if intent.asset_class == AssetClass.EQUITY:
            payload = build_alpaca_equity_order_payload(intent)
            current_px = round(float(intent.limit_price), 2)
        elif intent.asset_class == AssetClass.OPTION_COMBO:
            payload = build_alpaca_mleg_order_payload(intent)
            current_px = float(payload["limit_price"])
        else:
            return ExecutionResult(
                idempotency_key=intent.idempotency_key,
                status="REJECTED",
                message=f"Unsupported asset_class for AlpacaBroker: {intent.asset_class}",
            )

        step_bound = compute_adaptive_step_bound(intent, self.config)
        raw_spec = dict(payload)
        raw_spec["adaptive_step_bound"] = step_bound

        is_stop_loss = str(intent.metadata.get("trigger", "")) == "2X_STOP_LOSS"
        step_delta = (
            max(self.config.alpaca.adaptive_step_dollars, 0.05)
            if is_stop_loss
            else self.config.alpaca.adaptive_step_dollars
        )
        n_steps = max(self.config.alpaca.adaptive_price_steps, 5) if is_stop_loss else self.config.alpaca.adaptive_price_steps
        step_wait = self.config.alpaca.max_order_wait_seconds / max(1, n_steps + 1)

        # 3. Submit order
        try:
            order_obj = self._request("POST", f"{self._base_url}/v2/orders", json_body=payload)
        except Exception as exc:
            # Check if order actually landed before marking REJECTED vs UNKNOWN_LIVE
            maybe_live = self.has_broker_order_with_client_id(intent.idempotency_key)
            if maybe_live is not None:
                filled_m, avg_m, _ = self._extract_fill_metrics(intent, maybe_live)
                return ExecutionResult(
                    idempotency_key=intent.idempotency_key,
                    status="UNKNOWN_LIVE",
                    broker_order_id=str(maybe_live.get("id", "")),
                    filled_qty=filled_m,
                    avg_fill_price=avg_m,
                    message=f"Alpaca POST error but order exists on broker ({exc}); marked UNKNOWN_LIVE.",
                    raw_order_spec=raw_spec,
                )
            return ExecutionResult(
                idempotency_key=intent.idempotency_key,
                status="REJECTED",
                message=f"Alpaca order submit failed before acceptance: {exc}",
                raw_order_spec=raw_spec,
            )

        if not isinstance(order_obj, dict) or not order_obj.get("id"):
            return ExecutionResult(
                idempotency_key=intent.idempotency_key,
                status="UNKNOWN_LIVE",
                message="Alpaca POST /v2/orders returned malformed response; marked UNKNOWN_LIVE.",
                raw_order_spec=raw_spec,
            )

        order_id = str(order_obj["id"])
        latest = order_obj

        # 4. Poll & hard-capped adaptive stepping
        try:
            for step_idx in range(n_steps + 1):
                latest = self._poll_order_until(order_id, step_wait)
                st = str(latest.get("status", "")).lower()
                if st in TERMINAL_ORDER_STATUSES:
                    break
                if step_idx >= n_steps:
                    break

                # Compute next hard-capped price
                if intent.asset_class == AssetClass.EQUITY:
                    proposed = round(current_px + (step_delta if intent.action == "BUY" else -step_delta), 2)
                    next_px = min(proposed, step_bound) if intent.action == "BUY" else max(proposed, step_bound)
                    if next_px != current_px:
                        replaced = self._request(
                            "PATCH",
                            f"{self._base_url}/v2/orders/{order_id}",
                            json_body={"limit_price": f"{next_px:.2f}"},
                        )
                        if isinstance(replaced, dict) and replaced.get("id"):
                            order_id = str(replaced["id"])
                            latest = replaced
                            current_px = next_px
                else:
                    # Alpaca does not support PATCH on mleg -> only step if cancel is 100% confirmed with 0 fills!
                    proposed = round(current_px + step_delta, 2)
                    next_px = min(proposed, step_bound)
                    if intent.intent_type == IntentType.XSP_OPEN_CREDIT_SPREAD and next_px >= 0.0:
                        next_px = current_px
                    if next_px != current_px:
                        cancelled_obj = self._cancel_and_confirm(order_id)
                        c_status = str(cancelled_obj.get("status", "")).lower()
                        c_filled = int(round(_safe_float(cancelled_obj.get("filled_qty")) or 0.0))
                        latest = cancelled_obj
                        if c_status != "canceled" or c_filled > 0:
                            # Never submit a second mleg order if the first wasn't cleanly canceled with 0 fills!
                            break
                        step_cid = f"{intent.idempotency_key}-s{step_idx + 1}"
                        new_payload = build_alpaca_mleg_order_payload(
                            intent,
                            signed_limit_price_override=next_px,
                            client_order_id=step_cid,
                        )
                        new_order = self._request("POST", f"{self._base_url}/v2/orders", json_body=new_payload)
                        if isinstance(new_order, dict) and new_order.get("id"):
                            order_id = str(new_order["id"])
                            latest = new_order
                            current_px = next_px
                        else:
                            break

            # 5. Confirmed cancel if still non-terminal
            if str(latest.get("status", "")).lower() not in TERMINAL_ORDER_STATUSES:
                latest = self._cancel_and_confirm(order_id)
        except Exception as exc:
            # Post-submit exception: attempt cancel, then fail-closed as UNKNOWN_LIVE!
            try:
                latest = self._cancel_and_confirm(order_id)
            except Exception:
                pass
            filled_err, avg_err, _ = self._extract_fill_metrics(intent, latest)
            return ExecutionResult(
                idempotency_key=intent.idempotency_key,
                status="UNKNOWN_LIVE",
                broker_order_id=order_id,
                filled_qty=filled_err,
                avg_fill_price=avg_err,
                message=f"Post-submit Alpaca exception ({exc}); marked UNKNOWN_LIVE to prevent duplicates.",
                raw_order_spec=raw_spec,
            )

        raw_status = str(latest.get("status", "unknown")).lower()
        filled, avg_px, sign_anomaly = self._extract_fill_metrics(intent, latest)

        if sign_anomaly and filled > 0:
            return ExecutionResult(
                idempotency_key=intent.idempotency_key,
                status="SIGN_ANOMALY_FILLED",
                broker_order_id=order_id,
                filled_qty=filled,
                avg_fill_price=avg_px,
                commission_usd=0.0,
                message=(
                    f"CRITICAL SIGN ANOMALY: Alpaca XSP OPEN filled with anomalous price "
                    f"(raw={latest.get('filled_avg_price')}); spread tracked for safety!"
                ),
                raw_order_spec=raw_spec,
            )

        if filled >= intent.quantity and filled > 0:
            final_status = "FILLED"
        elif filled > 0:
            final_status = "PARTIALLY_FILLED"
        elif raw_status in {"canceled", "expired"}:
            final_status = "CANCELLED"
        elif raw_status == "rejected":
            final_status = "REJECTED"
        else:
            # Non-terminal after cancel timeout -> NEVER coerce to retryable CANCELLED!
            final_status = "UNKNOWN_LIVE"

        # Alpaca equity orders are $0 commission; option orders are $0 commission (tiny pass-through regulatory fees)
        comm = 0.0
        mid = float(intent.estimated_mid_price or intent.limit_price)
        slip_bps = (abs(avg_px - mid) / max(0.01, mid)) * 10_000.0 if filled > 0 else 0.0
        return ExecutionResult(
            idempotency_key=intent.idempotency_key,
            status=final_status,
            broker_order_id=order_id,
            filled_qty=filled,
            avg_fill_price=avg_px,
            commission_usd=comm,
            slippage_bps=round(slip_bps, 2),
            message=(
                f"Alpaca order {order_id} terminal={final_status} (raw={raw_status}), "
                f"filled={filled}/{intent.quantity} @ {avg_px:.4f}"
            ),
            raw_order_spec=raw_spec,
        )
