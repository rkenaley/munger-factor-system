"""Comprehensive unit & integration tests for AlpacaBroker, Alpaca config guards, and alpaca-bot CLI."""

from __future__ import annotations

import json
import os
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from unittest.mock import patch

import pandas as pd
import pytest

from alpaca_bot.cli import parse_args as alpaca_parse_args
from ibkr_bot.alpaca_broker import (
    AlpacaBroker,
    build_alpaca_equity_order_payload,
    build_alpaca_mleg_order_payload,
    format_occ_option_symbol,
    parse_occ_option_symbol,
)
from ibkr_bot.config import (
    ALPACA_LIVE_ENV_TOKEN_NAME,
    ALPACA_LIVE_ENV_TOKEN_VALUE,
    AccountType,
    BotConfig,
    BrokerType,
    ExecutionMode,
    TrancheConfig,
    build_alpaca_config,
)
from ibkr_bot.engine import DualTrancheBotEngine
from ibkr_bot.ledger import StateLedger
from ibkr_bot.models import (
    AssetClass,
    IntentType,
    MarketRegime,
    OpenSpreadPosition,
    OptionLegSpec,
    OrderIntent,
)


class FakeHTTPResponse:
    def __init__(self, status_code: int = 200, payload: Any = None, text: Optional[str] = None) -> None:
        self.status_code = status_code
        self._payload = payload
        if text is not None:
            self.text = text
        elif payload is None:
            self.text = ""
        else:
            self.text = json.dumps(payload)

    def json(self) -> Any:
        return self._payload


class FakeSession:
    """Deterministic mock `requests.Session` routing by (method, url_substring)."""

    def __init__(self, handler: Callable[[str, str, Dict[str, Any], Any], FakeHTTPResponse]) -> None:
        self.handler = handler
        self.calls: List[Dict[str, Any]] = []

    def request(
        self,
        method: str,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        params: Optional[Dict[str, Any]] = None,
        json: Any = None,
        timeout: Optional[float] = None,
    ) -> FakeHTTPResponse:
        self.calls.append({"method": method, "url": url, "params": params or {}, "json": json})
        return self.handler(method, url, params or {}, json)


def _sample_regime() -> MarketRegime:
    return MarketRegime(
        as_of=datetime.now(timezone.utc),
        spy_spot=600.0,
        xsp_spot=600.0,
        vix=24.0,
        vix3m=25.0,
        rv21_spy_pct=15.0,
        xsp_atm_iv30_pct=24.0,
        quote_age_seconds=5.0,
        prices={"SPY": 600.0, "XSP": 600.0, "ITOT": 130.0, "SCHB": 25.0, "SCHG": 28.0, "VUG": 400.0, "SGOV": 100.5},
    )


def _sample_open_xsp_intent(account_id: str = "PA12345678") -> OrderIntent:
    return OrderIntent(
        account_id=account_id,
        account_type=AccountType.TAXABLE,
        intent_type=IntentType.XSP_OPEN_CREDIT_SPREAD,
        asset_class=AssetClass.OPTION_COMBO,
        symbol="XSP",
        action="SELL",
        quantity=1,
        limit_price=0.95,
        estimated_mid_price=0.95,
        rationale="Test XSP open credit spread",
        trade_date=date(2026, 6, 1),
        legs=[
            OptionLegSpec(symbol="XSP", expiry="2026-07-17", strike=560.0, right="P", action="SELL", bid=1.60, ask=1.66, open_interest=500, delta=0.20),
            OptionLegSpec(symbol="XSP", expiry="2026-07-17", strike=550.0, right="P", action="BUY", bid=0.65, ask=0.71, open_interest=500, delta=0.12),
        ],
        spread_id=f"XSP-{account_id}-2026-07-17-560.00P-550.00P-2026-06-01",
        max_loss_total_usd=905.0,
        net_credit_per_share=0.95,
        dte_days=46,
    )


def _sample_close_xsp_intent(account_id: str = "PA12345678") -> OrderIntent:
    return OrderIntent(
        account_id=account_id,
        account_type=AccountType.TAXABLE,
        intent_type=IntentType.XSP_CLOSE_CREDIT_SPREAD,
        asset_class=AssetClass.OPTION_COMBO,
        symbol="XSP",
        action="BUY",
        quantity=1,
        limit_price=0.45,
        estimated_mid_price=0.45,
        rationale="50% take profit",
        trade_date=date(2026, 6, 20),
        is_risk_reducing=True,
        legs=[
            OptionLegSpec(symbol="XSP", expiry="2026-07-17", strike=560.0, right="P", action="BUY"),
            OptionLegSpec(symbol="XSP", expiry="2026-07-17", strike=550.0, right="P", action="SELL"),
        ],
        spread_id=f"XSP-{account_id}-2026-07-17-560.00P-550.00P-2026-06-01",
        metadata={"entry_credit": 0.95},
    )


# ---------------------------------------------------------------------------
# 1. OCC Symbol & Order Payload Unit Tests
# ---------------------------------------------------------------------------


def test_occ_symbol_format_and_parse_roundtrip() -> None:
    occ = format_occ_option_symbol("XSP", "2026-07-17", "P", 560.0)
    assert occ == "XSP260717P00560000"
    assert parse_occ_option_symbol(occ) == ("XSP", "20260717", "P", 560.0)

    frac = format_occ_option_symbol("spy", "20260717", "c", 602.5)
    assert frac == "SPY260717C00602500"
    assert parse_occ_option_symbol(frac) == ("SPY", "20260717", "C", 602.5)
    assert parse_occ_option_symbol("NOT_OCC") is None


def test_alpaca_mleg_payload_exact_sign_and_position_intents() -> None:
    open_intent = _sample_open_xsp_intent()
    payload = build_alpaca_mleg_order_payload(open_intent)
    assert payload["order_class"] == "mleg"
    assert "symbol" not in payload and "side" not in payload
    assert payload["limit_price"] == "-0.95"  # NEGATIVE = minimum net CREDIT received!
    assert payload["qty"] == "1"
    assert payload["client_order_id"] == open_intent.idempotency_key
    assert payload["legs"] == [
        {"symbol": "XSP260717P00560000", "ratio_qty": "1", "side": "sell", "position_intent": "sell_to_open"},
        {"symbol": "XSP260717P00550000", "ratio_qty": "1", "side": "buy", "position_intent": "buy_to_open"},
    ]

    # Positive override on OPEN credit spread MUST fail closed
    with pytest.raises(ValueError, match="must be NEGATIVE"):
        build_alpaca_mleg_order_payload(open_intent, signed_limit_price_override=+0.50)

    close_intent = _sample_close_xsp_intent()
    close_payload = build_alpaca_mleg_order_payload(close_intent)
    assert close_payload["limit_price"] == "0.45"  # POSITIVE = maximum net DEBIT paid!
    assert close_payload["legs"] == [
        {"symbol": "XSP260717P00560000", "ratio_qty": "1", "side": "buy", "position_intent": "buy_to_close"},
        {"symbol": "XSP260717P00550000", "ratio_qty": "1", "side": "sell", "position_intent": "sell_to_close"},
    ]
    with pytest.raises(ValueError, match="must be POSITIVE"):
        build_alpaca_mleg_order_payload(close_intent, signed_limit_price_override=-0.10)


def test_alpaca_mleg_rejects_mismatched_expiries_and_equity_builder() -> None:
    bad = _sample_open_xsp_intent()
    bad.legs[1] = OptionLegSpec(symbol="XSP", expiry="2026-08-21", strike=550.0, right="P", action="BUY")
    with pytest.raises(ValueError, match="identical leg expirations"):
        build_alpaca_mleg_order_payload(bad)

    eq_intent = OrderIntent(
        account_id="PA12345678",
        account_type=AccountType.TAXABLE,
        intent_type=IntentType.CORE_BUY,
        asset_class=AssetClass.EQUITY,
        symbol="ITOT",
        action="BUY",
        quantity=10,
        limit_price=130.15,
        rationale="Core buy",
        trade_date=date(2026, 6, 1),
    )
    eq_payload = build_alpaca_equity_order_payload(eq_intent)
    assert eq_payload["symbol"] == "ITOT"
    assert eq_payload["side"] == "buy"
    assert eq_payload["qty"] == "10"
    assert eq_payload["limit_price"] == "130.15"
    assert eq_payload["client_order_id"] == eq_intent.idempotency_key


# ---------------------------------------------------------------------------
# 2. Config & Safety Boundary Tests
# ---------------------------------------------------------------------------


def test_alpaca_config_blocks_roth_ira_and_segregates_paths() -> None:
    roth_tranche = TrancheConfig(
        account_id="PA_ROTH",
        account_type=AccountType.ROTH_IRA,
        initial_nav_usd=25_000.0,
        core_equity_targets={"VOO": 0.80},
        cash_sweep_etf="USFR",
        target_cash_reserve_pct=0.20,
    )
    with pytest.raises(ValueError, match="only supports taxable accounts"):
        BotConfig(broker=BrokerType.ALPACA, mode=ExecutionMode.DRY_RUN, tranches=[roth_tranche])

    cfg = build_alpaca_config(mode=ExecutionMode.DRY_RUN)
    assert cfg.broker == BrokerType.ALPACA
    assert cfg.report_prefix == "alpaca_bot"
    assert str(cfg.db_path).replace("\\", "/") == "output/alpaca_bot_dry_run.sqlite3"
    assert cfg.paper_soak_db_path.name == "alpaca_bot_paper.sqlite3"


def test_alpaca_live_safety_requires_token_and_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APCA_API_KEY_ID", raising=False)
    monkeypatch.delenv("APCA_API_SECRET_KEY", raising=False)
    monkeypatch.delenv("ALPACA_API_KEY", raising=False)
    monkeypatch.delenv("ALPACA_SECRET_KEY", raising=False)
    monkeypatch.delenv(ALPACA_LIVE_ENV_TOKEN_NAME, raising=False)

    cfg = build_alpaca_config(mode=ExecutionMode.LIVE, account_id="123456789")
    errs = cfg.validate_live_safety(paper_days_completed=0)
    joined = " | ".join(errs)
    assert "ALPACA AUTH BLOCK" in joined
    assert "--confirm-live" in joined
    assert ALPACA_LIVE_ENV_TOKEN_NAME in joined
    assert "Paper soak incomplete" in joined

    monkeypatch.setenv("APCA_API_KEY_ID", "PK_LIVE_KEY")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "PK_LIVE_SECRET")
    monkeypatch.setenv(ALPACA_LIVE_ENV_TOKEN_NAME, ALPACA_LIVE_ENV_TOKEN_VALUE)
    cfg_ok = build_alpaca_config(
        mode=ExecutionMode.LIVE,
        account_id="123456789",
        confirm_live=True,
        override_paper_soak=True,
    )
    assert cfg_ok.validate_live_safety(paper_days_completed=0) == []


# ---------------------------------------------------------------------------
# 3. AlpacaBroker Connect, Snapshot, Quotes, Marks, Chain & Order Tests
# ---------------------------------------------------------------------------


def test_alpaca_connect_enforces_level3_and_autobinds_account(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APCA_API_KEY_ID", "PK_PAPER")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "SECRET_PAPER")

    # Reject options_approved_level < 3 when XSP overlay enabled
    sess_lvl2 = FakeSession(
        lambda m, u, p, j: FakeHTTPResponse(
            200,
            {
                "account_number": "PA99887766",
                "status": "ACTIVE",
                "trading_blocked": False,
                "account_blocked": False,
                "options_approved_level": 2,
                "equity": "100000",
                "cash": "20000",
            },
        )
    )
    cfg = build_alpaca_config(mode=ExecutionMode.PAPER, account_id="ALPACA_AUTO", allow_xsp_overlay=True)
    broker = AlpacaBroker(cfg, session=sess_lvl2)
    with pytest.raises(PermissionError, match="options_approved_level >= 3"):
        broker.connect()

    # Succeed with level 3 and auto-bind ALPACA_AUTO -> PA99887766
    sess_lvl3 = FakeSession(
        lambda m, u, p, j: FakeHTTPResponse(
            200,
            {
                "account_number": "PA99887766",
                "status": "ACTIVE",
                "trading_blocked": False,
                "account_blocked": False,
                "options_approved_level": 3,
                "equity": "100000",
                "cash": "20000",
            },
        )
    )
    cfg3 = build_alpaca_config(mode=ExecutionMode.PAPER, account_id="ALPACA_AUTO", allow_xsp_overlay=True)
    broker3 = AlpacaBroker(cfg3, session=sess_lvl3)
    broker3.connect()
    assert cfg3.tranches[0].account_id == "PA99887766"


def test_alpaca_snapshot_live_quotes_marks_and_xsp_chain(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("APCA_API_KEY_ID", "PK_PAPER")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "SECRET_PAPER")

    def handler(method: str, url: str, params: Dict[str, Any], body: Any) -> FakeHTTPResponse:
        if url.endswith("/v2/account"):
            return FakeHTTPResponse(200, {
                "account_number": "PA11223344",
                "status": "ACTIVE",
                "trading_blocked": False,
                "account_blocked": False,
                "options_approved_level": 3,
                "equity": "105000.00",
                "cash": "25000.00",
                "non_marginable_buying_power": "25000.00",
            })
        if url.endswith("/v2/positions"):
            return FakeHTTPResponse(200, [
                {"symbol": "ITOT", "asset_class": "us_equity", "qty": "400", "side": "long", "avg_entry_price": "125.00"},
                {"symbol": "XSP260717P00560000", "asset_class": "us_option", "qty": "1", "side": "short", "avg_entry_price": "1.60"},
                {"symbol": "XSP260717P00550000", "asset_class": "us_option", "qty": "1", "side": "long", "avg_entry_price": "0.65"},
            ])
        if "/v2/stocks/snapshots" in url:
            return FakeHTTPResponse(200, {
                "SPY": {"latestQuote": {"bp": 601.00, "ap": 601.10}},
                "ITOT": {"latestQuote": {"bp": 131.00, "ap": 131.04}},
            })
        if url.endswith("/v2/options/contracts"):
            return FakeHTTPResponse(200, {
                "option_contracts": [
                    {"symbol": "XSP260717P00600000", "expiration_date": "2026-07-17", "strike_price": "600.0", "open_interest": "900", "size": "100", "style": "european"},
                    {"symbol": "XSP260717P00560000", "expiration_date": "2026-07-17", "strike_price": "560.0", "open_interest": "500", "size": "100", "style": "european"},
                    {"symbol": "XSP260717P00550000", "expiration_date": "2026-07-17", "strike_price": "550.0", "open_interest": "450", "size": "100", "style": "european"},
                ]
            })
        if "/v1beta1/options/snapshots" in url:
            return FakeHTTPResponse(200, {
                "snapshots": {
                    "XSP260717P00600000": {"latestQuote": {"bp": 10.10, "ap": 10.16}, "impliedVolatility": 0.23, "greeks": {"delta": -0.49}},
                    "XSP260717P00560000": {"latestQuote": {"bp": 1.60, "ap": 1.66}, "impliedVolatility": 0.25, "greeks": {"delta": -0.20}},
                    "XSP260717P00550000": {"latestQuote": {"bp": 0.66, "ap": 0.72}, "impliedVolatility": 0.26, "greeks": {"delta": -0.12}},
                }
            })
        return FakeHTTPResponse(404, {})

    cfg = build_alpaca_config(mode=ExecutionMode.PAPER, account_id="PA11223344")
    broker = AlpacaBroker(cfg, session=FakeSession(handler))
    broker.connect()

    ledger = StateLedger(tmp_path / "alpaca_test.sqlite3", mode="paper")
    regime = _sample_regime()
    try:
        snap = broker.get_account_snapshot(cfg.tranches[0], regime, ledger)
        assert snap.nav_usd == pytest.approx(105_000.0)
        assert snap.positions["ITOT"] == pytest.approx(400.0)
        assert len(snap.broker_option_positions) == 2
        short_leg = [p for p in snap.broker_option_positions if p["strike"] == 560.0][0]
        assert short_leg["position"] == pytest.approx(-1.0)  # side='short' converted to negative qty!

        broker.refresh_live_quotes(["SPY", "XSP", "ITOT", "VIX"], regime)
        assert regime.prices["ITOT"] == pytest.approx(131.02)
        assert regime.spy_spot == pytest.approx(601.05)
        assert regime.quote_age_seconds == 0.0

        sp = OpenSpreadPosition(
            spread_id="XSP-PA11223344-2026-07-17-560.00P-550.00P-2026-06-01",
            account_id="PA11223344",
            account_type=AccountType.TAXABLE,
            symbol="XSP",
            expiry="2026-07-17",
            short_strike=560.0,
            long_strike=550.0,
            right="P",
            contracts=1,
            entry_credit=0.95,
            max_loss_total=905.0,
            opened_at=date(2026, 6, 1),
        )
        marks = broker.get_live_spread_marks([sp])
        assert marks is not None and sp.spread_id in marks
        mid_dr, nat_dr = marks[sp.spread_id]
        assert mid_dr == pytest.approx(0.94, abs=0.01)  # 1.63 - 0.69
        assert nat_dr == pytest.approx(1.00, abs=0.01)  # 1.66 - 0.66

        chain = broker.fetch_live_xsp_chain(date(2026, 6, 1), regime)
        assert chain is not None
        exp, dte, df, is_proxy = chain
        assert exp == "2026-07-17" and dte == 46 and is_proxy is False
        assert len(df) == 3
        assert regime.xsp_atm_iv30_pct == pytest.approx(24.0, abs=2.0)
    finally:
        ledger.close()


def test_alpaca_submit_order_duplicate_guard_patch_step_and_cancel_timeout_unknown_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("APCA_API_KEY_ID", "PK_PAPER")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "SECRET_PAPER")

    # Case A: Pre-submit duplicate match via client_order_id -> SKIPPED_DUPLICATE
    cfg = build_alpaca_config(mode=ExecutionMode.PAPER, account_id="PA11223344")
    cfg.alpaca.max_order_wait_seconds = 0.05
    cfg.alpaca.cancel_confirm_timeout_seconds = 0.05

    def dup_handler(method: str, url: str, params: Dict[str, Any], body: Any) -> FakeHTTPResponse:
        if url.endswith("/v2/account"):
            return FakeHTTPResponse(200, {
                "account_number": "PA11223344", "status": "ACTIVE", "options_approved_level": 3, "equity": "100000", "cash": "20000"
            })
        if "by_client_order_id" in url:
            return FakeHTTPResponse(200, {"id": "ord-existing", "status": "accepted"})
        return FakeHTTPResponse(404, {})

    broker_dup = AlpacaBroker(cfg, session=FakeSession(dup_handler))
    broker_dup.connect()
    res_dup = broker_dup.submit_order(_sample_open_xsp_intent("PA11223344"), _sample_regime())
    assert res_dup.status == "SKIPPED_DUPLICATE"

    # Case B: Cancel timeout stays non-terminal -> UNKNOWN_LIVE (NEVER retryable CANCELLED!)
    def timeout_handler(method: str, url: str, params: Dict[str, Any], body: Any) -> FakeHTTPResponse:
        if url.endswith("/v2/account"):
            return FakeHTTPResponse(200, {
                "account_number": "PA11223344", "status": "ACTIVE", "options_approved_level": 3, "equity": "100000", "cash": "20000"
            })
        if "by_client_order_id" in url:
            return FakeHTTPResponse(404, {})
        if method == "POST" and url.endswith("/v2/orders"):
            return FakeHTTPResponse(200, {"id": "ord-stuck", "status": "new", "filled_qty": "0"})
        if method == "DELETE":
            return FakeHTTPResponse(204, {})
        if method == "GET" and "/v2/orders/ord-stuck" in url:
            return FakeHTTPResponse(200, {"id": "ord-stuck", "status": "pending_cancel", "filled_qty": "0"})
        return FakeHTTPResponse(404, {})

    broker_stuck = AlpacaBroker(cfg, session=FakeSession(timeout_handler))
    broker_stuck.connect()
    res_stuck = broker_stuck.submit_order(_sample_open_xsp_intent("PA11223344"), _sample_regime())
    assert res_stuck.status == "UNKNOWN_LIVE"

    # Case C: Equity PATCH adaptive stepping fills on step 1
    patch_calls: List[Dict[str, Any]] = []
    state = {"patched": False}

    def equity_handler(method: str, url: str, params: Dict[str, Any], body: Any) -> FakeHTTPResponse:
        if url.endswith("/v2/account"):
            return FakeHTTPResponse(200, {
                "account_number": "PA11223344", "status": "ACTIVE", "options_approved_level": 3, "equity": "100000", "cash": "20000"
            })
        if "by_client_order_id" in url:
            return FakeHTTPResponse(404, {})
        if method == "POST" and url.endswith("/v2/orders"):
            return FakeHTTPResponse(200, {"id": "eq-1", "status": "new", "filled_qty": "0"})
        if method == "PATCH" and url.endswith("/v2/orders/eq-1"):
            patch_calls.append(body)
            state["patched"] = True
            return FakeHTTPResponse(200, {"id": "eq-2", "status": "filled", "filled_qty": "10", "filled_avg_price": "130.01"})
        if method == "GET" and "/v2/orders/eq-2" in url:
            return FakeHTTPResponse(200, {"id": "eq-2", "status": "filled", "filled_qty": "10", "filled_avg_price": "130.01"})
        if method == "GET" and "/v2/orders/eq-1" in url:
            return FakeHTTPResponse(200, {"id": "eq-1", "status": "new", "filled_qty": "0"})
        return FakeHTTPResponse(404, {})

    broker_eq = AlpacaBroker(cfg, session=FakeSession(equity_handler))
    broker_eq.connect()
    eq_intent = OrderIntent(
        account_id="PA11223344",
        account_type=AccountType.TAXABLE,
        intent_type=IntentType.CORE_BUY,
        asset_class=AssetClass.EQUITY,
        symbol="ITOT",
        action="BUY",
        quantity=10,
        limit_price=130.00,
        estimated_mid_price=130.00,
        rationale="Core buy",
        trade_date=date(2026, 6, 1),
    )
    res_eq = broker_eq.submit_order(eq_intent, _sample_regime())
    assert res_eq.status == "FILLED"
    assert res_eq.filled_qty == 10
    assert res_eq.avg_fill_price == pytest.approx(130.01)
    assert res_eq.commission_usd == 0.0
    assert len(patch_calls) == 1 and patch_calls[0]["limit_price"] == "130.01"


def test_alpaca_end_to_end_dry_run_and_cli_parsing(tmp_path: Path) -> None:
    args = alpaca_parse_args(["--mode", "dry-run", "--equity", "100000", "--stock-feed", "sip", "--disable-xsp-overlay"])
    assert args.mode == "dry-run"
    assert args.equity == 100_000.0
    assert args.stock_feed == "sip"
    assert args.disable_xsp_overlay is True

    cfg = build_alpaca_config(mode=ExecutionMode.DRY_RUN, account_id="PA_SIM", taxable_nav_usd=100_000.0)
    cfg.db_path = tmp_path / "alpaca_dry.sqlite3"
    cfg.report_dir = tmp_path / "reports"
    cfg.risk.require_fidelity_csv_for_tlh = False

    with DualTrancheBotEngine(cfg) as eng:
        rep = eng.run_cycle(
            trade_date=date(2026, 6, 1),
            regime=_sample_regime(),
            xsp_chain_tuple=(None, None, None, False),
            write_reports=True,
        )

    assert rep["broker"] == "alpaca"
    assert rep["mode"] == "dry-run"
    assert len(rep["tranches"]) == 1
    tr = rep["tranches"][0]
    assert tr["account_type"] == "TAXABLE"
    assert len(tr["executed"]) >= 2  # Core buys + SGOV cash sweep
    # Verify Alpaca $0 simulated commission
    assert all(ex["commission_usd"] == 0.0 for ex in tr["executed"])
    assert (tmp_path / "reports" / "alpaca_bot_report.json").exists()
    assert (tmp_path / "reports" / "alpaca_bot_report.md").exists()


def test_alpaca_daily_net_cash_flow_activities(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("APCA_API_KEY_ID", "PK_PAPER")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "SECRET_PAPER")

    def cf_handler(method: str, url: str, params: Dict[str, Any], body: Any) -> FakeHTTPResponse:
        if url.endswith("/v2/account"):
            return FakeHTTPResponse(200, {
                "account_number": "PA11223344", "status": "ACTIVE", "options_approved_level": 3, "equity": "100000", "cash": "20000"
            })
        if "/v2/account/activities" in url:
            return FakeHTTPResponse(200, [
                {"activity_type": "CSD", "net_amount": "10000.00"},
                {"activity_type": "CSW", "net_amount": "2500.00"},
            ])
        return FakeHTTPResponse(404, {})

    cfg = build_alpaca_config(mode=ExecutionMode.PAPER, account_id="PA11223344")
    broker = AlpacaBroker(cfg, session=FakeSession(cf_handler))
    broker.connect()
    net_cf = broker.get_daily_net_cash_flow(cfg.tranches[0], date(2026, 6, 1))
    assert net_cf == pytest.approx(7500.0)

    # Verify ledger preserves recorded net_cash_flow_usd on repeat same-day run with 0.0
    ledger = StateLedger(tmp_path / "cf.sqlite3", mode="paper")
    try:
        ledger.record_daily_nav(date(2026, 6, 1), "PA11223344", 107_500.0, 27_500.0, 0.0, net_cash_flow_usd=net_cf)
        ledger.record_daily_nav(date(2026, 6, 1), "PA11223344", 107_600.0, 27_500.0, 0.0, net_cash_flow_usd=0.0)
        row = ledger._conn.execute(
            "SELECT net_cash_flow_usd FROM daily_nav WHERE account_id = 'PA11223344' AND trade_date = '2026-06-01'"
        ).fetchone()
        assert float(row["net_cash_flow_usd"]) == pytest.approx(7500.0)
    finally:
        ledger.close()
