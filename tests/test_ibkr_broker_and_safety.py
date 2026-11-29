"""Mock-IBKRBroker, failure-injection, dual-tranche, and adversarial safety tests for src/ibkr_bot."""

from __future__ import annotations

import math
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from ibkr_bot.broker import IBKRBroker
from ibkr_bot.config import AccountType, ExecutionMode, build_default_config
from ibkr_bot.engine import DualTrancheBotEngine, _exclusive_cycle_lock
from ibkr_bot.ledger import StateLedger
from ibkr_bot.models import (
    AccountSnapshot,
    AssetClass,
    ExecutionResult,
    IntentType,
    MarketRegime,
    OpenSpreadPosition,
    OptionLegSpec,
    OrderIntent,
    TaxLot,
)
from ibkr_bot.risk import RiskFirewall
from ibkr_bot.signals import generate_cash_sweep_sell_intent, generate_xsp_overlay_intent


def _regime(vix: float = 24.0, vix3m: float = 24.5, rv21: float = 16.0, spot: float = 600.0) -> MarketRegime:
    return MarketRegime(
        as_of=datetime.now(timezone.utc),
        spy_spot=spot,
        xsp_spot=spot,
        vix=vix,
        vix3m=vix3m,
        rv21_spy_pct=rv21,
        xsp_atm_iv30_pct=vix,
        tbill_yield_pct=4.20,
        quote_age_seconds=5.0,
        prices={
            "SPY": spot,
            "XSP": spot,
            "ITOT": 130.0,
            "SCHB": 23.0,
            "SCHG": 28.0,
            "VUG": 410.0,
            "SGOV": 100.5,
            "VOO": 550.0,
            "VGT": 630.0,
            "USFR": 50.4,
        },
    )


def _xsp_puts() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {"strike": 575.0, "bid": 4.20, "ask": 4.25, "openInterest": 1800, "impliedVolatility": 0.24, "contractSize": "REGULAR"},
            {"strike": 570.0, "bid": 3.45, "ask": 3.50, "openInterest": 2500, "impliedVolatility": 0.25, "contractSize": "REGULAR"},
            {"strike": 565.0, "bid": 2.75, "ask": 2.80, "openInterest": 2200, "impliedVolatility": 0.26, "contractSize": "REGULAR"},
            {"strike": 560.0, "bid": 2.15, "ask": 2.20, "openInterest": 3100, "impliedVolatility": 0.27, "contractSize": "REGULAR"},
            {"strike": 550.0, "bid": 1.10, "ask": 1.14, "openInterest": 2400, "impliedVolatility": 0.29, "contractSize": "REGULAR"},
        ]
    )


class _FakeIB:
    """Minimal in-memory mock of ib_async.IB for deterministic failure injection."""

    def __init__(self, managed_accounts: List[str] | None = None) -> None:
        self._connected = False
        self.RaiseRequestErrors = False
        self._managed = managed_accounts if managed_accounts is not None else ["DU_TAXABLE_SIM", "DU_ROTH_SIM"]
        self._summary: List[Any] = []
        self._positions: List[Any] = []
        self._open_trades: List[Any] = []
        self._fills: List[Any] = []
        self._tickers: List[Any] = []
        self._whatif = SimpleNamespace(
            status="PreSubmitted",
            initMarginChange="1000",
            initMarginAfter="5000",
            maintMarginChange="1000",
            equityWithLoanAfter="75000",
            commission="1.30",
            warningText="",
        )
        self._trade_factory = None
        self.cancelled: List[Any] = []
        self.placed: List[Any] = []

    def connect(self, **kwargs) -> None:
        self._connected = True

    def disconnect(self) -> None:
        self._connected = False

    def isConnected(self) -> bool:
        return self._connected

    def managedAccounts(self) -> List[str]:
        return list(self._managed)

    def accountSummary(self, acct: str) -> List[Any]:
        return list(self._summary)

    def positions(self, acct: str) -> List[Any]:
        return list(self._positions)

    def openTrades(self) -> List[Any]:
        return list(self._open_trades)

    def fills(self) -> List[Any]:
        return list(self._fills)

    def qualifyContracts(self, *contracts) -> List[Any]:
        out = []
        for idx, c in enumerate(contracts, start=1):
            c.conId = getattr(c, "conId", 0) or (10000 + idx)
            out.append(c)
        return out

    def reqTickers(self, *contracts) -> List[Any]:
        if callable(self._tickers):
            return self._tickers(*contracts)
        return list(self._tickers)

    def whatIfOrder(self, contract: Any, order: Any) -> Any:
        return self._whatif

    def placeOrder(self, contract: Any, order: Any) -> Any:
        self.placed.append((contract, order))
        return self._trade_factory(contract, order)

    def cancelOrder(self, order: Any) -> None:
        self.cancelled.append(order)

    def sleep(self, secs: float) -> None:
        return None


def test_ibkr_connect_rejects_mismatched_managed_accounts(tmp_path: Path) -> None:
    cfg = build_default_config(mode=ExecutionMode.PAPER)
    cfg.db_path = tmp_path / "paper.sqlite3"
    broker = IBKRBroker(cfg)
    # Simulate IB Gateway on port 4002 accidentally logged into a LIVE account U999999!
    broker._ib = _FakeIB(managed_accounts=["U999999"])
    with pytest.raises(PermissionError, match="IBKR SESSION MISMATCH"):
        broker.connect()
    assert not broker._ib.isConnected()


def test_ibkr_snapshot_no_pos_double_count_and_roth_settled_cash_protected(tmp_path: Path) -> None:
    cfg = build_default_config(mode=ExecutionMode.PAPER)
    cfg.db_path = tmp_path / "paper.sqlite3"
    ledger = StateLedger(cfg.db_path, mode="paper")
    try:
        broker = IBKRBroker(cfg)
        fake_ib = _FakeIB()
        fake_ib._connected = True
        fake_ib._summary = [
            SimpleNamespace(account="DU_ROTH_SIM", currency="USD", tag="NetLiquidation", value="50000"),
            SimpleNamespace(account="DU_ROTH_SIM", currency="USD", tag="TotalCashValue", value="10000"),
            SimpleNamespace(account="DU_ROTH_SIM", currency="USD", tag="SettledCash", value="2000"),
            SimpleNamespace(account="DU_ROTH_SIM", currency="USD", tag="AvailableFunds", value="10000"),
        ]
        # ib_async live positions() already reflects the 10-share sell
        fake_ib._positions = [
            SimpleNamespace(
                account="DU_ROTH_SIM",
                contract=SimpleNamespace(secType="STK", symbol="VOO"),
                position=40.0,
                avgCost=500.0,
            )
        ]
        broker._ib = fake_ib
        roth_tranche = [t for t in cfg.tranches if t.account_type == AccountType.ROTH_IRA][0]

        # Record a T+0 equity sell of 10 VOO @ $550 -> $5,500 unsettled proceeds
        sell_intent = OrderIntent(
            account_id="DU_ROTH_SIM",
            account_type=AccountType.ROTH_IRA,
            intent_type=IntentType.CORE_REBALANCE_SELL,
            asset_class=AssetClass.EQUITY,
            symbol="VOO",
            action="SELL",
            quantity=10,
            limit_price=550.0,
            rationale="trim",
            trade_date=date(2026, 11, 25),
            is_risk_reducing=True,
        )
        broker._apply_cycle_fill_delta(sell_intent, filled=10, avg_px=550.0, comm=1.0)
        snap = broker.get_account_snapshot(roth_tranche, _regime(), ledger)

        # Position must stay 40.0 (NOT double-subtracted to 30.0!)
        assert snap.positions["VOO"] == 40.0
        # Unsettled T+0 sell proceeds must NOT inflate settled_cash_usd (stays 2000.0!)
        assert snap.settled_cash_usd == 2000.0
        assert snap.effective_cash_usd == 2000.0
    finally:
        ledger.close()


def test_ibkr_live_spread_marks_rejects_negative_one_no_bid_sentinel(tmp_path: Path) -> None:
    cfg = build_default_config(mode=ExecutionMode.PAPER)
    broker = IBKRBroker(cfg)
    fake_ib = _FakeIB()
    fake_ib._connected = True
    broker._ib = fake_ib

    sp = OpenSpreadPosition(
        spread_id="XSP-DU_TAXABLE_SIM-2027-01-08-570.00P-560.00P-2026-11-24",
        account_id="DU_TAXABLE_SIM",
        account_type=AccountType.TAXABLE,
        symbol="XSP",
        expiry="2027-01-08",
        short_strike=570.0,
        long_strike=560.0,
        right="P",
        contracts=1,
        entry_credit=1.25,
        max_loss_total=875.0,
        opened_at=date(2026, 11, 24),
    )

    # IBKR -1.0 no-bid sentinel on long protective put MUST be rejected (never priced at $1.25 debit!)
    fake_ib._tickers = [
        SimpleNamespace(bid=0.15, ask=0.25),
        SimpleNamespace(bid=-1.0, ask=0.05),
    ]
    assert broker.get_live_spread_marks([sp]) == {}

    # Valid non-negative quotes produce accurate mid & natural debits
    fake_ib._tickers = [
        SimpleNamespace(bid=0.55, ask=0.65),
        SimpleNamespace(bid=0.10, ask=0.20),
    ]
    marks = broker.get_live_spread_marks([sp])
    assert marks == {sp.spread_id: (0.45, 0.55)}


def test_ibkr_cancel_timeout_marks_unknown_live_and_blocks_duplicate_retry(tmp_path: Path) -> None:
    cfg = build_default_config(mode=ExecutionMode.PAPER)
    cfg.db_path = tmp_path / "paper.sqlite3"
    cfg.ibkr.max_order_wait_seconds = 0.01
    cfg.ibkr.cancel_confirm_timeout_seconds = 0.01
    cfg.ibkr.adaptive_price_steps = 0

    ledger = StateLedger(cfg.db_path, mode="paper")
    try:
        broker = IBKRBroker(cfg)
        fake_ib = _FakeIB()
        fake_ib._connected = True
        # Trade never confirms cancel -> stays PendingCancel, isDone() == False!
        stuck_trade = SimpleNamespace(
            order=SimpleNamespace(orderId=777, orderRef="k"),
            orderStatus=SimpleNamespace(status="PendingCancel", filled=0, avgFillPrice=0.0),
            fills=[],
            isDone=lambda: False,
        )
        fake_ib._trade_factory = lambda c, o: stuck_trade
        broker._ib = fake_ib

        intent = OrderIntent(
            account_id="DU_TAXABLE_SIM",
            account_type=AccountType.TAXABLE,
            intent_type=IntentType.CORE_BUY,
            asset_class=AssetClass.EQUITY,
            symbol="ITOT",
            action="BUY",
            quantity=10,
            limit_price=130.0,
            rationale="core",
            trade_date=date(2026, 11, 25),
        )
        assert ledger.reserve_order(intent) is True
        res = broker.submit_order(intent, _regime())
        assert res.status == "UNKNOWN_LIVE"
        ledger.finalize_order(intent, res)

        # Idempotency MUST stay locked on UNKNOWN_LIVE so next run cannot duplicate a live order!
        assert ledger.has_active_or_completed_order(intent.idempotency_key) is True
        assert ledger.reserve_order(intent) is False
    finally:
        ledger.close()


def test_dual_tranche_simultaneous_xsp_opens_do_not_overwrite_each_other(tmp_path: Path) -> None:
    # Both Taxable ($75k) and Roth ($50k) qualify for >= 1 XSP spread on the same day
    cfg = build_default_config(mode=ExecutionMode.DRY_RUN, taxable_nav_usd=75_000.0, roth_nav_usd=50_000.0)
    cfg.db_path = tmp_path / "dual_xsp.sqlite3"
    cfg.report_dir = tmp_path / "reports"
    cfg.risk.fidelity_csv_max_age_days = 365

    with DualTrancheBotEngine(cfg) as eng:
        # Run with rich VRP so both tranches open XSP spreads on 2026-11-25
        reg = _regime(vix=25.0, vix3m=25.5, rv21=15.0)
        chain = ("2027-01-08", 44, _xsp_puts(), False)
        t_tax = cfg.tranches[0]
        t_roth = cfg.tranches[1]
        snap_tax = AccountSnapshot(t_tax.account_id, t_tax.account_type, 75_000.0, 20_000.0, 20_000.0, 20_000.0)
        snap_roth = AccountSnapshot(t_roth.account_id, t_roth.account_type, 50_000.0, 20_000.0, 20_000.0, 20_000.0)

        i_tax, _ = generate_xsp_overlay_intent(cfg, t_tax, snap_tax, reg, date(2026, 11, 25), chain)
        i_roth, _ = generate_xsp_overlay_intent(cfg, t_roth, snap_roth, reg, date(2026, 11, 25), chain)
        assert i_tax is not None and i_roth is not None
        assert i_tax.spread_id != i_roth.spread_id

        eng._reconcile_post_fill(i_tax, ExecutionResult(i_tax.idempotency_key, "FILLED", "1", i_tax.quantity, i_tax.limit_price), date(2026, 11, 25))
        eng._reconcile_post_fill(i_roth, ExecutionResult(i_roth.idempotency_key, "FILLED", "2", i_roth.quantity, i_roth.limit_price), date(2026, 11, 25))

        assert len(eng.ledger.get_open_spreads(t_tax.account_id)) == 1
        assert len(eng.ledger.get_open_spreads(t_roth.account_id)) == 1


def test_partial_xsp_close_allows_same_day_remaining_close_and_sweep_sell_funds_debit(tmp_path: Path) -> None:
    cfg = build_default_config(mode=ExecutionMode.DRY_RUN)
    cfg.db_path = tmp_path / "partial_close.sqlite3"
    sp_legs = [
        OptionLegSpec("XSP", "2027-01-08", 570.0, "P", "BUY", is_european=True),
        OptionLegSpec("XSP", "2027-01-08", 560.0, "P", "SELL", is_european=True),
    ]
    c2 = OrderIntent("DU_TAXABLE_SIM", AccountType.TAXABLE, IntentType.XSP_CLOSE_CREDIT_SPREAD, AssetClass.OPTION_COMBO, "XSP", "BUY", 2, 2.50, "SL", date(2026, 11, 25), is_risk_reducing=True, legs=sp_legs, spread_id="SP1")
    c1 = OrderIntent("DU_TAXABLE_SIM", AccountType.TAXABLE, IntentType.XSP_CLOSE_CREDIT_SPREAD, AssetClass.OPTION_COMBO, "XSP", "BUY", 1, 2.55, "SL", date(2026, 11, 25), is_risk_reducing=True, legs=sp_legs, spread_id="SP1")
    # Remaining 1-contract close gets a distinct idempotency_key so it is NOT deadlocked!
    assert c2.idempotency_key != c1.idempotency_key

    # Cash sweep sell raises cash from SGOV when cash is too low for a $600 stop-loss debit
    tranche = cfg.tranches[0]
    snap = AccountSnapshot("DU_TAXABLE_SIM", AccountType.TAXABLE, 75_000.0, 505.0, 505.0, 505.0, positions={"SGOV": 100.0})
    sweep_sell = generate_cash_sweep_sell_intent(cfg, tranche, snap, _regime(), date(2026, 11, 25), required_cash_usd=600.0)
    assert sweep_sell is not None
    assert sweep_sell.intent_type == IntentType.CASH_SWEEP_SELL
    assert sweep_sell.symbol == "SGOV"
    assert sweep_sell.quantity >= 6


def test_risk_firewall_blocks_nan_split_anomaly_missing_csv_date_and_same_index_etf(tmp_path: Path) -> None:
    cfg = build_default_config(mode=ExecutionMode.DRY_RUN)
    cfg.db_path = tmp_path / "fw_safety.sqlite3"
    # Fidelity CSV with NO "Date downloaded" footer -> MUST fail closed on TLH_SELL!
    no_date_csv = tmp_path / "fidelity_no_footer.csv"
    no_date_csv.write_text(
        "Account number,Account name,Symbol,Description,Quantity,Current value\n"
        "Z1,INDIVIDUAL,SPY,SPDR S&P 500,10,$6000\n",
        encoding="utf-8",
    )
    cfg.risk.fidelity_positions_csv = no_date_csv

    ledger = StateLedger(cfg.db_path, mode="dry-run")
    try:
        fw = RiskFirewall(cfg, ledger)
        assert fw.fidelity_export_date is None

        # 1. Buying VOO in IBKR when Fidelity holds SPY (substantially identical S&P 500 ETF!) is blocked
        roth_buy = OrderIntent("DU_ROTH_SIM", AccountType.ROTH_IRA, IntentType.CORE_BUY, AssetClass.EQUITY, "VOO", "BUY", 5, 550.0, "core", date(2026, 11, 25))
        snap_r = AccountSnapshot("DU_ROTH_SIM", AccountType.ROTH_IRA, 25_000.0, 10_000.0, 10_000.0, 10_000.0)
        dec_voo = fw.evaluate(roth_buy, snap_r, _regime())
        assert not dec_voo.approved
        assert any("FIDELITY SEGREGATION GUARD" in r for r in dec_voo.reasons)

        # 2. TLH_SELL with missing footer date + split anomaly (IBKR avg_cost $32 vs SQLite $130) is blocked
        lot = TaxLot("LOT1", "DU_TAXABLE_SIM", AccountType.TAXABLE, "ITOT", 100.0, 130.0, date(2026, 10, 1))
        ledger.add_tax_lot(lot)
        tlh_sell = OrderIntent(
            "DU_TAXABLE_SIM",
            AccountType.TAXABLE,
            IntentType.TLH_SELL,
            AssetClass.EQUITY,
            "ITOT",
            "SELL",
            100,
            32.0,
            "split-false-tlh",
            date(2026, 11, 25),
            is_risk_reducing=True,
            lot_id="LOT1",
            lot_acquired_date=date(2026, 10, 1),
            lot_unrealized_pnl_usd=-9800.0,
        )
        snap_t = AccountSnapshot("DU_TAXABLE_SIM", AccountType.TAXABLE, 75_000.0, 10_000.0, 10_000.0, 10_000.0, positions={"ITOT": 100.0}, avg_cost={"ITOT": 32.50}, lots=[lot])
        dec_tlh = fw.evaluate(tlh_sell, snap_t, _regime())
        assert not dec_tlh.approved
        assert any("Date downloaded" in r for r in dec_tlh.reasons)
        assert any("SPLIT/BASIS ANOMALY" in r for r in dec_tlh.reasons)

        # 3. Bot-purchased 14-day lot is NOT self-blocked by its own originating BUY fill
        buy_int = OrderIntent("DU_TAXABLE_SIM", AccountType.TAXABLE, IntentType.CORE_BUY, AssetClass.EQUITY, "SCHG", "BUY", 50, 30.0, "core", date(2026, 11, 10))
        ledger.reserve_order(buy_int)
        ledger.finalize_order(buy_int, ExecutionResult(buy_int.idempotency_key, "FILLED", "10", 50, 30.0))
        lot_schg = TaxLot("LOT-SCHG", "DU_TAXABLE_SIM", AccountType.TAXABLE, "SCHG", 50.0, 30.0, date(2026, 11, 10))
        ledger.add_tax_lot(lot_schg)
        assert ledger.get_recent_acquisition("SCHG", date(2026, 11, 25), window_days=30, exclude_lot_id="LOT-SCHG") is None

        # 4. NaN delta / NaN bid fail-closed on XSP open
        nan_legs = [
            OptionLegSpec("XSP", "2027-01-08", 570.0, "P", "SELL", bid=math.nan, ask=3.50, open_interest=2500, delta=math.nan, is_european=True),
            OptionLegSpec("XSP", "2027-01-08", 560.0, "P", "BUY", bid=2.15, ask=2.20, open_interest=2500, delta=-0.12, is_european=True),
        ]
        nan_xsp = OrderIntent("DU_TAXABLE_SIM", AccountType.TAXABLE, IntentType.XSP_OPEN_CREDIT_SPREAD, AssetClass.OPTION_COMBO, "XSP", "BUY", 1, 1.25, "nan", date(2026, 11, 25), legs=nan_legs, spread_id="S-NAN", dte_days=45)
        dec_nan = fw.evaluate(nan_xsp, snap_t, _regime())
        assert not dec_nan.approved
        assert any("non-finite short put delta" in r for r in dec_nan.reasons)
    finally:
        ledger.close()


def test_reconcile_partial_and_single_leg_manual_close_and_process_lock(tmp_path: Path) -> None:
    cfg = build_default_config(mode=ExecutionMode.PAPER)
    cfg.db_path = tmp_path / "rec.sqlite3"
    with DualTrancheBotEngine(cfg) as eng:
        sp_part = OpenSpreadPosition("SP-PART", "DU_TAXABLE_SIM", AccountType.TAXABLE, "XSP", "2027-01-08", 570.0, 560.0, "P", 2, 1.25, 1750.0, date(2026, 11, 20))
        sp_leg = OpenSpreadPosition("SP-LEG", "DU_TAXABLE_SIM", AccountType.TAXABLE, "XSP", "2027-01-08", 550.0, 540.0, "P", 1, 1.00, 900.0, date(2026, 11, 20))
        eng.ledger.record_open_spread(sp_part)
        eng.ledger.record_open_spread(sp_leg)

        snap = AccountSnapshot(
            "DU_TAXABLE_SIM",
            AccountType.TAXABLE,
            75_000.0,
            20_000.0,
            20_000.0,
            open_spreads=[sp_part, sp_leg],
            broker_option_positions=[
                # Partial manual close: 1 of 2 remains
                {"symbol": "XSP", "expiry": "20270108", "strike": 570.0, "right": "P", "position": -1.0},
                {"symbol": "XSP", "expiry": "20270108", "strike": 560.0, "right": "P", "position": 1.0},
                # Single-leg mismatch: short 550P open, long 540P missing!
                {"symbol": "XSP", "expiry": "20270108", "strike": 550.0, "right": "P", "position": -1.0},
            ],
        )
        notes = eng._reconcile_broker_options(cfg.tranches[0], snap, date(2026, 11, 25))
        open_after = eng.ledger.get_open_spreads("DU_TAXABLE_SIM")
        assert len(open_after) == 1
        assert open_after[0].spread_id == "SP-PART"
        assert open_after[0].contracts == 1
        assert any("MANUAL_INTERVENTION_REQUIRED" in n for n in notes)

    # Exclusive cycle lock blocks concurrent overlapping runs
    lock_file = tmp_path / "cycle.lock"
    with _exclusive_cycle_lock(lock_file):
        with pytest.raises(RuntimeError, match="CONCURRENT RUN BLOCKED"):
            with _exclusive_cycle_lock(lock_file):
                pass


def test_ibkr_fetch_live_xsp_chain_filters_sentinels_and_sets_iv() -> None:
    cfg = build_default_config(mode=ExecutionMode.PAPER)
    broker = IBKRBroker(cfg)

    class _ChainFakeIB:
        def isConnected(self) -> bool:
            return True

        def qualifyContracts(self, *contracts):
            out = []
            for idx, c in enumerate(contracts, start=100):
                c.conId = idx
                out.append(c)
            return out

        def reqSecDefOptParams(self, sym, fut, sec_type, con_id):
            return [
                SimpleNamespace(
                    tradingClass="XSP",
                    multiplier="100",
                    expirations={"20270108", "20261130"},
                    strikes={560.0, 570.0, 600.0},
                )
            ]

        def reqTickers(self, *contracts):
            res = []
            for c in contracts:
                k = float(c.strike)
                if k == 560.0:
                    # IBKR -1.0 no-bid sentinel -> MUST be filtered out!
                    res.append(SimpleNamespace(contract=c, bid=-1.0, ask=0.70, putOpenInterest=500, modelGreeks=SimpleNamespace(impliedVol=0.25, delta=-0.12)))
                elif k == 570.0:
                    res.append(SimpleNamespace(contract=c, bid=1.60, ask=1.66, putOpenInterest=600, modelGreeks=SimpleNamespace(impliedVol=0.24, delta=-0.20)))
                else:
                    res.append(SimpleNamespace(contract=c, bid=10.00, ask=10.06, putOpenInterest=900, modelGreeks=SimpleNamespace(impliedVol=0.23, delta=-0.49)))
            return res

    broker._ib = _ChainFakeIB()
    reg = _regime(vix=24.0, vix3m=25.0, rv21=15.0)
    reg.xsp_atm_iv30_pct = None
    chain = broker.fetch_live_xsp_chain(date(2026, 11, 25), reg)
    assert chain is not None
    exp, dte, df, is_proxy = chain
    assert exp == "2027-01-08" and dte == 44 and is_proxy is False
    assert set(df["strike"].tolist()) == {570.0, 600.0}  # 560.0 sentinel rejected!
    assert reg.xsp_atm_iv30_pct == pytest.approx(23.5, abs=1.0)


def test_startup_equity_bootstrap_and_durable_tlh_buy_crash_recovery(tmp_path: Path) -> None:
    cfg = build_default_config(mode=ExecutionMode.PAPER)
    cfg.db_path = tmp_path / "eq_rec.sqlite3"
    cfg.risk.require_fidelity_csv_for_tlh = False
    reg = _regime()

    with DualTrancheBotEngine(cfg) as eng:
        # 1. Pre-existing untracked broker shares -> bootstrapped with conservative acquired_at=run_date
        snap_pre = AccountSnapshot(
            "DU_TAXABLE_SIM",
            AccountType.TAXABLE,
            75_000.0,
            20_000.0,
            20_000.0,
            positions={"ITOT": 50.0},
            avg_cost={"ITOT": 128.50},
            lots=[],
        )
        notes = eng._reconcile_broker_equities(cfg.tranches[0], snap_pre, reg, date(2026, 11, 25))
        assert any("Bootstrapped 50 untracked broker shares of ITOT" in n for n in notes)
        lots = eng.ledger.get_open_tax_lots("DU_TAXABLE_SIM", "ITOT")
        assert len(lots) == 1 and lots[0].quantity == 50.0 and lots[0].acquired_at == date(2026, 11, 25)

        # 2. Manual liquidation outside bot (broker qty=0) -> closes stale SQLite lot!
        snap_zero = AccountSnapshot(
            "DU_TAXABLE_SIM",
            AccountType.TAXABLE,
            75_000.0,
            26_000.0,
            26_000.0,
            positions={},
            lots=lots,
        )
        notes2 = eng._reconcile_broker_equities(cfg.tranches[0], snap_zero, reg, date(2026, 11, 26))
        assert any("MANUAL_CLOSED equity ITOT" in n for n in notes2)
        assert eng.ledger.get_open_tax_lots("DU_TAXABLE_SIM", "ITOT") == []

        # 3. Durable pending_tlh_buys queue: simulate crash right after TLH_SELL filled!
        eng.ledger.record_pending_tlh_buy(
            account_id="DU_TAXABLE_SIM",
            source_lot_id="LOT-CRASHED-1",
            source_symbol="ITOT",
            replacement_symbol="SCHB",
            proceeds_usd=5000.0,
            trade_date=date(2026, 11, 25),
        )
        pending = eng.ledger.get_pending_tlh_buys("DU_TAXABLE_SIM")
        assert len(pending) == 1 and pending[0]["replacement_symbol"] == "SCHB"
        eng.ledger.complete_pending_tlh_buy("DU_TAXABLE_SIM", "LOT-CRASHED-1")
        assert eng.ledger.get_pending_tlh_buys("DU_TAXABLE_SIM") == []
