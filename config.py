"""
Day Trader PRO v18.1 — Index Options-Only Algo Suite
Pure NSE/BSE Index Options Edition (Stocks completely removed).
Verified December 2026 Lot Sizes & Expiries (Dynamic lot-size sync from Upstox contracts included).
"""
import os

APP_NAME = "Day Trader PRO v18.10 — Index Options Web Studio"
APP_VERSION = "18.10.0-web"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.abspath(os.getenv("DT_DATA_DIR", os.path.join(BASE_DIR, ".web_data")))
os.makedirs(DATA_DIR, exist_ok=True)

HOST = os.getenv("DT_HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", os.getenv("DT_PORT", "8080")))
DB_PATH = os.path.join(DATA_DIR, "day_trader_v18.1_options.db")
TOKEN_FILE = os.path.join(DATA_DIR, "upstox_token.json")

# Verified December 2026 NSE & BSE Index Options Specifications
INDEX_SPECS = {
    "NIFTY": {
        "name": "NIFTY 50",
        "exchange": "NSE",
        "expiry_cycle": "Weekly (Tue)",
        "instrument_key": "NSE_INDEX|Nifty 50",
        "yahoo_symbol": "^NSEI",
        "lot_size": 65,
        "freeze_qty": 1800,
        "strike_step": 50,
        "round_step": 100,
        "round_buffer": 15.0,
        "max_or_width": 140.0,
        "default_spot": 25720.0,
        "default_iv": 13.4,
    },
    "BANKNIFTY": {
        "name": "BANK NIFTY",
        "exchange": "NSE",
        "expiry_cycle": "Monthly (Last Tue)",
        "instrument_key": "NSE_INDEX|Nifty Bank",
        "yahoo_symbol": "^NSEBANK",
        "lot_size": 30,
        "freeze_qty": 600,
        "strike_step": 100,
        "round_step": 500,
        "round_buffer": 40.0,
        "max_or_width": 340.0,
        "default_spot": 53200.0,
        "default_iv": 15.2,
    },
    "FINNIFTY": {
        "name": "FIN NIFTY",
        "exchange": "NSE",
        "expiry_cycle": "Monthly (Last Tue)",
        "instrument_key": "NSE_INDEX|Nifty Fin Service",
        "yahoo_symbol": "NIFTY_FIN_SERVICE.NS",
        "lot_size": 60,
        "freeze_qty": 1800,
        "strike_step": 50,
        "round_step": 100,
        "round_buffer": 15.0,
        "max_or_width": 140.0,
        "default_spot": 24450.0,
        "default_iv": 14.0,
    },
    "MIDCPNIFTY": {
        "name": "MIDCAP NIFTY",
        "exchange": "NSE",
        "expiry_cycle": "Monthly (Last Tue)",
        "instrument_key": "NSE_INDEX|NIFTY MID SELECT",
        "yahoo_symbol": "NIFTY_MID_SELECT.NS",
        "lot_size": 120,
        "freeze_qty": 2800,
        "strike_step": 25,
        "round_step": 100,
        "round_buffer": 12.0,
        "max_or_width": 110.0,
        "default_spot": 13250.0,
        "default_iv": 15.8,
    },
    "SENSEX": {
        "name": "BSE SENSEX",
        "exchange": "BSE",
        "expiry_cycle": "Weekly (Thu)",
        "instrument_key": "BSE_INDEX|SENSEX",
        "yahoo_symbol": "^BSESN",
        "lot_size": 20,  # Automatically uses 25 when Upstox returns Jan 2027+ expiry contracts
        "freeze_qty": 1000,
        "strike_step": 100,
        "round_step": 500,
        "round_buffer": 45.0,
        "max_or_width": 420.0,
        "default_spot": 83200.0,
        "default_iv": 13.2,
    },
}

INDIA_VIX_KEY = "NSE_INDEX|India VIX"
INDIA_VIX_YAHOO = "^INDIAVIX"

DEFAULT_SETTINGS = {
    # Index Options Capital & Risk Limits
    "opt_capital": 100000.0,
    "opt_cash_buffer_pct": 10.0,
    "opt_risk_per_trade": 3000.0,
    "opt_daily_target": 8000.0,
    "opt_daily_max_loss": 4500.0,
    "opt_max_open": 3,
    "opt_max_daily_trades": 8,
    "opt_max_whipsaw": 2,
    "opt_cooldown_bars": 2,

    # Index Options Strategy & Execution Rules
    "opt_strategy": "EMA_MOMENTUM",        # MASTER_CONFLUENCE | PRO_TREND_RIDER | EMA_MOMENTUM | ORB_TREND | VWAP_PULLBACK | SCALP_2BAR | KOTEGAWA_BNF
    "opt_timeframe": "5m",                 # 1m | 3m | 5m | 15m
    "opt_enabled_indices": ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX"],
    "opt_strike_offset": 0,                # -1=ITM1 | 0=ATM | 1=OTM1 | 2=OTM2
    "opt_lots": 1,                         # 0=Auto (fit risk cap) | 1..10=Fixed lots
    "opt_sl_pct": 12.0,
    "opt_min_rr": 1.5,
    "opt_target_rr": 2.0,
    "opt_partial_1r": True,
    "opt_trailing_sl": True,
    "opt_strict_vwap": True,
    "opt_round_guard": True,
    "opt_live_tick_trigger": True,
    "opt_adx_filter": True,
    "opt_min_adx": 20.0,
    "opt_skip_midday": True,
    "opt_or_quality_filter": True,

    # Trading Session Window (IST)
    "opt_start_ist": "09:20",
    "opt_cutoff_ist": "15:00",
    "opt_auto_flat_ist": "15:15",

    # Broker Execution & Alerts
    "allow_24x7_sim": True,
    "paper_slippage_bps": 0.0,             # 0 bps = exact 1-to-1 broker LTP parity in paper mode
    "market_protection": -1,               # Upstox V3: -1 = Auto, 1..25 = custom %
    "auto_slice": True,                    # Upstox V3 freeze-qty auto slicing
    "telegram_enabled": False,
    "telegram_bot_token": "",
    "telegram_chat_id": "",
}
