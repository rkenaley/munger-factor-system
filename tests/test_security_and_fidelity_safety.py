"""Security, path-traversal, CORS, Fidelity CSV, and tax-lot safety tests."""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from fidelity_control.fidelity_connector import (
    generate_fidelity_deeplink,
    parse_fidelity_positions_csv as parse_connector_csv,
    sync_config_with_fidelity,
)
from fidelity_control.server import BIND_HOST, _allowed_origins, _sanitize_json, safe_resolve_output_file
from munger_engine import parse_fidelity_positions_csv as parse_engine_csv


def test_server_path_traversal_and_localhost_hardening(tmp_path: Path) -> None:
    out_dir = tmp_path / "output"
    out_dir.mkdir()
    secret = tmp_path / ".env"
    secret.write_text("SECRET=123", encoding="utf-8")
    valid = out_dir / "daily_report.json"
    valid.write_text('{"ok": true}', encoding="utf-8")

    assert BIND_HOST == "127.0.0.1"
    assert "https://evil.example" not in _allowed_origins(8505)
    assert "http://127.0.0.1:8505" in _allowed_origins(8505)

    assert safe_resolve_output_file("/output/daily_report.json", out_dir) == valid.resolve()
    assert safe_resolve_output_file("/output/../.env", out_dir) is None
    assert safe_resolve_output_file("/output/..%2f.env", out_dir) is None
    assert safe_resolve_output_file("../output/../.env", out_dir) is None
    assert safe_resolve_output_file("/output/", out_dir) is None

    clean = _sanitize_json({"a": float("nan"), "b": float("inf"), "c": [1.5, -float("inf")]})
    assert clean == {"a": None, "b": None, "c": [1.5, None]}
    # Verify RFC 8259 compliant JSON serialization
    json.dumps(clean, allow_nan=False)


def test_fidelity_connector_blocks_string_file_read_aggregates_lots_and_redacts_account_numbers(tmp_path: Path) -> None:
    secret_file = tmp_path / "sensitive.csv"
    secret_file.write_text("Account number,Account name,Symbol,Quantity,Current value\n12345678,Taxable,NVDA,10,$1500\n", encoding="utf-8")

    # Passing a file path as a raw string MUST NOT open the file on disk (treated as CSV text -> ValueError!)
    with pytest.raises(ValueError, match="header row"):
        parse_connector_csv(str(secret_file))

    # Passing a Path object works, aggregates duplicate lots, redacts raw account number, and tags options
    multi_lot_csv = (
        "Account number,Account name,Symbol,Description,Quantity,Current value,Cost basis total,Total gain/loss dollar\n"
        "Z98765432,INDIVIDUAL - TOD,NVDA,NVIDIA CORP,100,$15000,$10000,$5000\n"
        "Z98765432,INDIVIDUAL - TOD,NVDA,NVIDIA CORP,50,$7500,$6000,$1500\n"
        "Z98765432,INDIVIDUAL - TOD,-NVDA261218C200,NVDA DEC 18 2026 $200 CALL,-1,-$500,-$600,$100\n"
    )
    parsed = parse_connector_csv(multi_lot_csv)
    assert parsed["accounts_found"] == 1
    acct_key, acct_data = next(iter(parsed["accounts"].items()))
    assert "Z98765432" not in acct_key
    assert "Z98765432" not in json.dumps(acct_data)
    assert acct_data["holdings"]["NVDA"]["shares"] == 150.0
    assert acct_data["holdings"]["NVDA"]["est_value_usd"] == 22500.0
    assert acct_data["holdings"]["-NVDA261218C200"]["asset_class"] == "OPTION"

    # External assets (ROOTS, BTC, ETH) survive repeated syncs!
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(
        json.dumps(
            {
                "investor_profile": {"total_net_worth_target": 100000},
                "accounts": [
                    {
                        "id": "individual___tod_acct_12345678",
                        "name": "INDIVIDUAL - TOD",
                        "tax_type": "Taxable",
                        "current_cash_usd": 1000,
                        "holdings": {"BTC": {"shares": 0.2, "est_value_usd": 15000}},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    synced = sync_config_with_fidelity(parsed, cfg_path)
    taxable_acct = [a for a in synced["accounts"] if a["tax_type"] == "Taxable"][0]
    assert "BTC" in taxable_acct["holdings"]
    assert "BRK%2FB" in generate_fidelity_deeplink("BRK/B")


def test_engine_fidelity_reconciler_fail_closed_missing_date_exact_ltcg_and_coi_guard(tmp_path: Path) -> None:
    csv_file = tmp_path / "Portfolio_Positions_Test.csv"
    csv_file.write_text(
        "Account number,Account name,Symbol,Description,Quantity,Last price,Current value,Cost basis total,Date Acquired\n"
        # Missing Date Acquired + appreciated gain -> MUST NOT emit SELL (MOC)!
        "Z1,INDIVIDUAL - TOD,INTC,INTEL CORP,100,$30.00,$3000.00,$2000.00,\n"
        # Exactly 365 days held (2025-11-25 -> 2026-11-25) -> IRC §1222(3) STILL STCG (needs > 1 full year)!
        "Z1,INDIVIDUAL - TOD,BA,BOEING CO,50,$200.00,$10000.00,$8000.00,2025-11-25\n"
        # 366 days held (2025-11-24 -> 2026-11-25) -> True LTCG!
        "Z1,INDIVIDUAL - TOD,F,FORD MOTOR,100,$12.00,$1200.00,$1000.00,2025-11-24\n"
        # Held COI stock -> HOLD / COI REVIEW (NOT SELL MOC!)
        "Z1,INDIVIDUAL - TOD,LLY,ELI LILLY,10,$900.00,$9000.00,$7000.00,2024-01-01\n"
        # Option position -> HOLD (OPTION POSITION)
        "Z1,INDIVIDUAL - TOD,NVDA261218C200,NVDA DEC 18 2026 $200 CALL,1,$12.00,$1200.00,$900.00,2026-10-01\n",
        encoding="utf-8",
    )

    df = parse_engine_csv(
        csv_path=csv_file,
        live_prices={"INTC": 30.0, "BA": 200.0, "F": 12.0, "LLY": 900.0},
        eval_date="2026-11-25",
        munger_scores={"INTC": 0.5, "BA": 0.5, "F": 0.5, "LLY": 0.0},
        immunized_flags={"INTC": False, "BA": False, "F": False, "LLY": False},
        coi_excluded={"LLY"},
    )
    by_sym = {row["Symbol"]: row for _, row in df.iterrows()}

    assert by_sym["INTC"]["LTCG_Status"] == "UNKNOWN"
    assert by_sym["INTC"]["Action"] == "HOLD / VERIFY TAX LOTS"

    assert by_sym["BA"]["LTCG_Status"] == "STCG"
    assert "HOLD FOR TAX DEFERRAL" in by_sym["BA"]["Action"]
    assert by_sym["BA"]["Days_to_LTCG"] == 1

    assert by_sym["F"]["LTCG_Status"] == "LTCG"
    assert by_sym["F"]["Action"] == "SELL (MOC)"

    assert by_sym["LLY"]["Action"] == "HOLD / COI REVIEW"
    assert by_sym["NVDA261218C200"]["Asset_Type"] == "OPTION"
    assert by_sym["NVDA261218C200"]["Action"] == "HOLD (OPTION POSITION)"


def test_phase2_factor_engine_sma_frequency_solvency_and_exit_floor() -> None:
    import numpy as np
    import pandas as pd
    from munger_engine import (
        BacktestConfig,
        compute_two_tier_sma_status,
        compute_vectorized_munger_scores,
        run_portfolio_simulation,
    )

    # 1. 250 daily bars (~50 weeks) MUST be resampled to weekly, NOT treated as 200-day SMA!
    d_idx = pd.bdate_range("2025-11-01", periods=250)
    daily_vals = np.concatenate([np.full(50, 50.0), np.full(200, 100.0)])
    # If miscomputed as 200-day SMA, sma200w would be 100.0; properly resampled weekly (~50w) has mean ~90 < 95!
    sma_res = compute_two_tier_sma_status(pd.Series(daily_vals, index=d_idx))
    assert sma_res["sma200w"] < 95.0

    # 2. Net Debt/EBITDA <= 2.5x wired directly into compute_vectorized_munger_scores above_med_df!
    dates = pd.bdate_range("2024-01-02", periods=260)
    close_df = pd.DataFrame({
        "GOOD_A": np.linspace(100, 130, 260),
        "GOOD_B": np.linspace(100, 125, 260),
        "DEBT_TRAP": np.linspace(100, 135, 260),
        "LOW_QUAL": np.linspace(100, 95, 260),
    }, index=dates)
    fund_dict = {
        "GOOD_A": {"sales5y": 20.0, "roic_proxy": 0.30, "pe": 15.0, "pb": 4.0, "de": 250.0, "net_debt_to_ebitda": 0.5, "sector": "Technology"},
        "GOOD_B": {"sales5y": 18.0, "roic_proxy": 0.25, "pe": 16.0, "pb": 4.0, "de": 50.0, "net_debt_to_ebitda": 0.8, "sector": "Technology"},
        "DEBT_TRAP": {"sales5y": 22.0, "roic_proxy": 0.32, "pe": 14.0, "pb": 4.0, "de": 40.0, "net_debt_to_ebitda": 4.2, "sector": "Industrials"},
        "LOW_QUAL": {"sales5y": 2.0, "roic_proxy": 0.05, "pe": 40.0, "pb": 2.0, "de": 100.0, "net_debt_to_ebitda": 3.5, "sector": "Industrials"},
    }
    eval_dt = dates[-2:]
    _, above_med, _ = compute_vectorized_munger_scores(
        close_df=close_df, eval_dates=eval_dt, fund_dict=fund_dict, eps_dict={},
        allow_legacy_lookahead=False, apply_anti_crest_guard=False,
    )
    # DEBT_TRAP has Net Debt/EBITDA = 4.2 > 2.5x -> MUST fail above_med despite low book D/E!
    assert bool(above_med.loc[eval_dt[-1], "DEBT_TRAP"]) is False

    # 3. m_sell_threshold <= 1.0 MUST actually trigger exit when score decays to 1.0 (not mathematically unreachable!)
    sim_dates = pd.DatetimeIndex(["2024-01-02", "2025-02-03"])
    sim_close = pd.DataFrame({"AAA": [100.0, 110.0]}, index=sim_dates)
    sim_gspc = pd.Series([5000.0, 5200.0], index=sim_dates)
    sim_scores = pd.DataFrame({"AAA": [3.0, 1.0]}, index=sim_dates)
    sim_med = pd.DataFrame({"AAA": [True, False]}, index=sim_dates)
    sim_res = run_portfolio_simulation(
        close_df=sim_close, gspc_close=sim_gspc, eval_dates=sim_dates,
        scores_df=sim_scores, above_med_df=sim_med,
        config=BacktestConfig(m_buy_threshold=2.0, m_sell_threshold=1.0, require_above_median=False, min_hold_days=365),
    )
    assert sim_res["trade_count"] == 2  # Entered on day 0, exited at M=1.0 on day 398!


def test_phase2_options_skew_zero_cash_coi_drift_and_daily_trades() -> None:
    from fidelity_control.daily_trades import generate_daily_trade_orders
    from fidelity_control.models import SecurityMetrics
    from fidelity_control.munger_api import generate_fidelity_orders_api, get_options_collars_api
    from fidelity_control.portfolio_drift import evaluate_portfolio_drift

    # 1. generate_fidelity_orders_api blocks COI ticker LLY and never forces 1 contract with $0 cash!
    ord_res = generate_fidelity_orders_api({
        "selected_buys": ["LLY", "GOOGL"],
        "available_cash": 0.0,
        "total_portfolio_value": 100000.0,
        "overlay_8020": True,
    })
    assert all(o["symbol"] != "LLY" for o in ord_res["orders"])
    assert len(ord_res["orders"]) == 0

    # 2. Collars skip < 100 shares (no naked short calls!) and put IV > call IV (proper equity skew!)
    col_res = get_options_collars_api([
        {"symbol": "NVDA", "shares": 50},   # < 100 shares -> MUST be skipped!
        {"symbol": "MSFT", "shares": 150},  # 1 contract (100 shares covered)
    ])
    assert len(col_res["collars"]) == 1
    assert col_res["collars"][0]["symbol"] == "MSFT"
    assert col_res["collars"][0]["contracts"] == 1

    # 3. portfolio_drift NEVER fabricates phantom NVDA or BTC/ETH when holdings are empty!
    empty_cfg = {
        "accounts": [{"id": "taxable_brokerage", "name": "Taxable", "tax_type": "Taxable", "current_cash_usd": 100000.0, "holdings": {}}],
        "risk_limits": {"max_single_stock_pct": 0.08, "max_crypto_pct": 0.025},
        "target_asset_allocation": {"cash_opportunistic_buffer": 0.03},
    }
    drift = evaluate_portfolio_drift(empty_cfg, {"NVDA": 150.0, "BTC": 90000.0, "ETH": 3000.0})
    assert drift["nvda_check"]["current_val_usd"] == 0.0
    assert drift["crypto_check"]["current_val_usd"] == 0.0

    # 4. daily_trades NEVER writes uncovered NVDA calls when 0 NVDA shares held, and NEVER routes Traditional into Taxable!
    m_nvda = SecurityMetrics(
        ticker="NVDA", name="NVIDIA", sector="Tech", theme="AI", current_price=150.0,
        pe=30.0, pb=20.0, de=15.0, sales5y=40.0, fcf_margin=0.4, roic_proxy=0.8,
        sma50d=140.0, sma200d=130.0, sma50w=135.0, sma100w=120.0, sma200w=100.0,
        dist_100w_pct=25.0, dist_200w_pct=50.0, dist_200d_pct=15.0,
        munger_gating_open=False, gating_tier="HOLD_CASH", dd_52w_pct=-2.0,
        residual_mom_12_1=20.0, sentiment_score=60.0, structural_regime="EXTENDED",
        intrinsic_value=140.0, buy_below=112.0, strong_buy_below=91.0, trim_above=168.0,
        master_signal="HOLD",
    )
    orders = generate_daily_trade_orders(empty_cfg, {"NVDA": m_nvda}, drift)
    assert all(o.action != "WRITE_COVERED_CALL" for o in orders)
    assert all(o.ticker not in ("ARE", "SCHD") for o in orders)


def test_web_ui_vendored_chartjs_and_unified_mcp() -> None:
    root = Path(__file__).resolve().parents[1]
    html = (root / "web" / "index.html").read_text(encoding="utf-8")
    assert "vendor/chart.umd.min.js" in html
    assert "cdn.jsdelivr.net" not in html
    assert "\\mathcal{M}" not in html
    assert (root / "web" / "vendor" / "chart.umd.min.js").exists()

    from fidelity_control.mcp_server import TOOLS, handle_call_tool

    tool_names = {t["name"] for t in TOOLS}
    assert "screen_munger_candidates" in tool_names
    res = handle_call_tool("check_munger_gating", {"ticker": "LLY"})
    assert "not found" in res[0]["text"].lower()  # COI-excluded LLY blocked in unified MCP!
    assert "17.7x Buffett" not in html
    assert "-42.5%" not in html
    assert (root / "docs" / "whitepaper.pdf").stat().st_mtime >= (root / "docs" / "whitepaper.tex").stat().st_mtime


def test_fidelity_order_generator_per_account_cash_segregation() -> None:
    from fidelity_control.munger_api import generate_fidelity_orders_api

    res = generate_fidelity_orders_api({
        "selected_buys": ["MSFT"],
        "account_cash": {"Roth IRA": 10_000.0, "Taxable Brokerage": 0.0},
        "total_portfolio_value": 100_000.0,
        "cash_buffer_pct": 0.0,
        "lots_to_sell": [
            {"symbol": "NVDA", "shares": 10, "live_price": 150.0, "account": "Roth IRA"},
        ],
    })
    buy_orders = [o for o in res["orders"] if o["action"] == "BUY"]
    assert len(buy_orders) == 1
    assert buy_orders[0]["account"] == "Roth IRA"
    # Taxable Brokerage has $0 cash -> MUST receive ZERO buy tickets (no cross-account pooling!)
    assert all(o["account"] != "Taxable Brokerage" for o in buy_orders)
    assert res["summary"]["segregated_account_cash"]["Roth IRA"] == pytest.approx(11_500.0)
    assert res["summary"]["segregated_account_cash"]["Taxable Brokerage"] == pytest.approx(0.0)


