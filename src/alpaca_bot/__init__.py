"""
Alpaca Trading API v2 Tax-Aware Algorithmic Trading Bot (`alpaca_bot`).

Shares the hardened risk firewall, SQLite idempotent ledger, TLH engine,
COI exclusion enforcement, and VRP-gated European XSP Put Credit Spread
architecture with `ibkr_bot`, adapted natively for Alpaca's REST Trading API v2:
  - Taxable accounts ONLY (Alpaca does not support Roth IRAs).
  - Zero-commission core ETF compounding (ITOT/SCHB, SCHG/VUG, SGOV) + automated
    cross-index Tax-Loss Harvesting with IRS 61-day cross-broker wash-sale locks.
  - Optional Level 3 multi-leg (`order_class="mleg"`) European cash-settled XSP
    Put Credit Spreads with negative-credit/positive-debit signing.
  - Native `client_order_id` idempotency, atomic equity `PATCH` stepping, and
    fail-closed `UNKNOWN_LIVE` duplicate protection.
"""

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
    AlpacaConnectionConfig,
    BotConfig,
    BrokerType,
    ExecutionMode,
    build_alpaca_config,
)
from ibkr_bot.engine import DualTrancheBotEngine

__version__ = "1.0.0"

__all__ = [
    "AlpacaBroker",
    "AlpacaConnectionConfig",
    "ALPACA_LIVE_ENV_TOKEN_NAME",
    "ALPACA_LIVE_ENV_TOKEN_VALUE",
    "BotConfig",
    "BrokerType",
    "DualTrancheBotEngine",
    "ExecutionMode",
    "build_alpaca_config",
    "build_alpaca_equity_order_payload",
    "build_alpaca_mleg_order_payload",
    "format_occ_option_symbol",
    "parse_occ_option_symbol",
]
