"""
Day Trader PRO v18.9 — Verified 2026 Upstox & NSE/BSE Index Options Charges Engine
Rates (Post-April 1, 2026 Finance Act):
- Upstox Brokerage: Flat ₹20 per executed order (₹40 round-trip)
- STT: 0.15% on sell-side premium (rounded to nearest rupee per exchange rules)
- Exchange Txn: NSE Options 0.03553% | BSE Options 0.00325% on premium turnover
- IPFT: 0.0005% (NSE) | SEBI: 0.0001% | Stamp Duty: 0.003% buy-side | GST: 18%
"""


def calculate_option_charges(buy_price: float, sell_price: float, qty: int, exchange: str = "NSE") -> dict:
    qty = max(1, int(qty))
    buy_val = max(0.0, float(buy_price)) * qty
    sell_val = max(0.0, float(sell_price)) * qty
    turnover = buy_val + sell_val
    exch = (exchange or "NSE").upper()

    brokerage = (20.0 if buy_val > 0 else 0.0) + (20.0 if sell_val > 0 else 0.0)
    stt = float(round(sell_val * 0.0015))
    exchange_txn = turnover * (0.0000325 if exch == "BSE" else 0.0003553)
    ipft = turnover * (0.0 if exch == "BSE" else 0.000005)
    sebi = turnover * 0.000001
    stamp = buy_val * 0.00003
    gst = 0.18 * (brokerage + exchange_txn + ipft + sebi)
    total = brokerage + stt + exchange_txn + ipft + sebi + stamp + gst

    return {
        "exchange": exch,
        "turnover": round(turnover, 2),
        "brokerage": round(brokerage, 2),
        "stt": round(stt, 2),
        "exchange_txn": round(exchange_txn, 2),
        "ipft": round(ipft, 2),
        "sebi": round(sebi, 2),
        "stamp_duty": round(stamp, 2),
        "gst": round(gst, 2),
        "total": round(total, 2),
        "breakeven_pts": round(total / qty, 4) if qty > 0 else 0.0,
    }


def quick_option_fee(entry: float, exit_px: float, qty: int, side: str = "BUY", exchange: str = "NSE") -> float:
    buy_px = entry if side.upper() == "BUY" else exit_px
    sell_px = exit_px if side.upper() == "BUY" else entry
    return calculate_option_charges(buy_px, sell_px, qty, exchange)["total"]
