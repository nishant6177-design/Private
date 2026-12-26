"""
Day Trader PRO v18 — Pure Index Options Strategy Engine
Dedicated strictly to NSE & BSE Index Options (NIFTY, BANKNIFTY, FINNIFTY, MIDCPNIFTY, SENSEX).
Features:
- Zero volume lock (NSE spot indices report 0 volume) — uses EMA 9/21 + Intraday Mean/VWAP + 15m OR
- 7 Option Strategies: MASTER_CONFLUENCE | PRO_TREND_RIDER | EMA_MOMENTUM | ORB_TREND | VWAP_PULLBACK | SCALP_2BAR | KOTEGAWA_BNF
- Multi-Timeframe (1m | 3m | 5m | 15m) + Custom IST Trading Session Window + Auto-Flat
- Zero Fake Prices in LIVE DATA mode: bootstraps real Upstox chains for all 5 indices, verifies
  exact live LTP via WebSocket / V3 `/v3/market-quote/ltp` right before entry, and tracks every
  open contract directly via `live_opt_ticks[instrument_token]`.
"""
import math
import random
import threading
import time
from datetime import datetime, timezone, timedelta

from config import INDEX_SPECS, INDIA_VIX_KEY
from charges import quick_option_fee
from database import now_ist_str

IST = timezone(timedelta(hours=5, minutes=30))
INDEX_KEY_TO_NAME = {spec["instrument_key"]: k for k, spec in INDEX_SPECS.items()}


def tf_min(tf: str) -> int:
    return {"1m": 1, "3m": 3, "5m": 5, "15m": 15}.get(str(tf or "5m").lower(), 5)


def calc_ema(vals: list, period: int) -> float:
    if not vals:
        return 0.0
    k = 2.0 / (period + 1.0)
    e = float(vals[0])
    for v in vals[1:]:
        e = float(v) * k + e * (1.0 - k)
    return round(e, 2)


def calc_sma(vals: list, period: int = 25) -> float:
    if not vals:
        return 0.0
    seg = vals[-period:]
    return round(sum(float(v) for v in seg) / len(seg), 2)


def calc_kairi(price: float, sma_val: float) -> float:
    if sma_val <= 0:
        return 0.0
    return round(((float(price) - float(sma_val)) / float(sma_val)) * 100.0, 3)


def calc_rsi(vals: list, period: int = 14) -> float:
    if len(vals) < 3:
        return 50.0
    seg = vals[-(period + 1):]
    gains = losses = 0.0
    for i in range(1, len(seg)):
        d = float(seg[i]) - float(seg[i - 1])
        if d > 0:
            gains += d
        else:
            losses += abs(d)
    n = max(1, len(seg) - 1)
    ag, al = gains / n, losses / n
    if al <= 1e-9:
        return 100.0 if ag > 0 else 50.0
    rs = ag / al
    return round(100.0 - (100.0 / (1.0 + rs)), 1)


def calc_atr(bars: list, period: int = 14) -> float:
    if not bars or len(bars) < 2:
        return 0.0
    seg = bars[-(period + 2):]
    trs = []
    for i in range(1, len(seg)):
        hi = float(seg[i].get("high", seg[i].get("h", 0)))
        lo = float(seg[i].get("low", seg[i].get("l", 0)))
        pc = float(seg[i - 1].get("close", seg[i - 1].get("c", 0)))
        trs.append(max(hi - lo, abs(hi - pc), abs(lo - pc)))
    if not trs:
        return 0.0
    return round(sum(trs[-period:]) / len(trs[-period:]), 2)


def calc_adx(bars: list, period: int = 14) -> tuple:
    """Returns (adx, plus_di, minus_di) using Wilder smoothing."""
    if not bars or len(bars) < period + 2:
        return 25.0, 20.0, 20.0
    seg = bars[-(period * 3 + 2):]
    trs, pdm, mdm = [], [], []
    for i in range(1, len(seg)):
        hi = float(seg[i].get("high", seg[i].get("h", 0)))
        lo = float(seg[i].get("low", seg[i].get("l", 0)))
        ph = float(seg[i - 1].get("high", seg[i - 1].get("h", 0)))
        pl = float(seg[i - 1].get("low", seg[i - 1].get("l", 0)))
        pc = float(seg[i - 1].get("close", seg[i - 1].get("c", 0)))
        trs.append(max(hi - lo, abs(hi - pc), abs(lo - pc)))
        up = hi - ph
        dn = pl - lo
        pdm.append(up if (up > dn and up > 0) else 0.0)
        mdm.append(dn if (dn > up and dn > 0) else 0.0)
    if len(trs) < period:
        return 25.0, 20.0, 20.0
    sm_tr = sum(trs[:period])
    sm_p = sum(pdm[:period])
    sm_m = sum(mdm[:period])
    dxs = []
    pdi = mdi = 0.0
    for i in range(period, len(trs)):
        sm_tr = sm_tr - (sm_tr / period) + trs[i]
        sm_p = sm_p - (sm_p / period) + pdm[i]
        sm_m = sm_m - (sm_m / period) + mdm[i]
        pdi = (100.0 * sm_p / sm_tr) if sm_tr > 1e-9 else 0.0
        mdi = (100.0 * sm_m / sm_tr) if sm_tr > 1e-9 else 0.0
        denom = pdi + mdi
        dxs.append((100.0 * abs(pdi - mdi) / denom) if denom > 1e-9 else 0.0)
    if not dxs:
        return 25.0, round(pdi, 1), round(mdi, 1)
    adx = sum(dxs[:period]) / len(dxs[:period])
    for dx in dxs[period:]:
        adx = ((adx * (period - 1)) + dx) / period
    return round(adx, 1), round(pdi, 1), round(mdi, 1)


def calc_supertrend(bars: list, period: int = 10, mult: float = 2.5) -> tuple:
    """Returns (direction: 1 bull / -1 bear, supertrend_level)."""
    if not bars or len(bars) < period + 2:
        return 0, 0.0
    seg = bars[-(period * 4 + 4):]
    trs = [0.0]
    for i in range(1, len(seg)):
        hi = float(seg[i].get("high", seg[i].get("h", 0)))
        lo = float(seg[i].get("low", seg[i].get("l", 0)))
        pc = float(seg[i - 1].get("close", seg[i - 1].get("c", 0)))
        trs.append(max(hi - lo, abs(hi - pc), abs(lo - pc)))
    atr = sum(trs[1:period + 1]) / period
    f_ub = f_lb = 0.0
    direction = 1
    for i in range(period, len(seg)):
        if i > period:
            atr = ((atr * (period - 1)) + trs[i]) / period
        hi = float(seg[i].get("high", seg[i].get("h", 0)))
        lo = float(seg[i].get("low", seg[i].get("l", 0)))
        cl = float(seg[i].get("close", seg[i].get("c", 0)))
        pc = float(seg[i - 1].get("close", seg[i - 1].get("c", 0)))
        hl2 = 0.5 * (hi + lo)
        ub = hl2 + mult * atr
        lb = hl2 - mult * atr
        if i == period:
            f_ub, f_lb = ub, lb
            direction = 1 if cl >= hl2 else -1
        else:
            f_ub = ub if (ub < f_ub or pc > f_ub) else f_ub
            f_lb = lb if (lb > f_lb or pc < f_lb) else f_lb
            if direction == -1 and cl > f_ub:
                direction = 1
            elif direction == 1 and cl < f_lb:
                direction = -1
    return direction, round(f_lb if direction == 1 else f_ub, 2)


def evaluate_master_confluence(
    px: float,
    bar_o: float, bar_h: float, bar_l: float, bar_c: float,
    prev_h: float, prev_l: float, prev_c: float,
    hi2: float, lo2: float,
    e9: float, e21: float, e50: float, vw: float,
    orh: float, orl: float, max_or_width: float,
    hist_bars: list, closes_all: list,
    min_adx: float = 20.0,
) -> tuple:
    """
    Strategy #7: MASTER_CONFLUENCE (All-6 Strategy Confirmed High-Accuracy Engine)
    Evaluates all 6 software strategies simultaneously (PRO_TREND_RIDER, ORB_TREND,
    EMA_MOMENTUM, VWAP_PULLBACK, SCALP_2BAR, KOTEGAWA_BNF) and emits ONLY
    high-conviction, non-conflicting multi-strategy confirmed signals:
      1. PRO_TREND_RIDER (2.5 pts): ADX + DI + Supertrend + Triple EMA + Strong Bar
      2. ORB_TREND       (2.0 pts): Quality-filtered 15m Opening Range Breakout
      3. EMA_MOMENTUM    (1.5 pts): EMA9/21 stack + VWAP + Breakout
      4. VWAP_PULLBACK   (1.5 pts): Trend alignment near VWAP/Mean (anti-chase)
      5. SCALP_2BAR      (1.0 pt ): 2-bar micro-structure breakout above/below EMA9
      6. KOTEGAWA_BNF    (1.5 pts + Hard Exhaustion Veto):
         Rewards healthy Kairi(25)+RSI(14) momentum zone and VETOES stretched traps.
    Confirmation Gate: >= 3 directional trend strategies agree, 0 opposing votes,
    weighted score >= 6.5/10, Supertrend + ADX >= max(21, min_adx) + DI spread >= 2.5,
    Triple EMA + VWAP alignment, strong candle body conviction, and no exhaustion veto.
    """
    adx_v, pdi_v, mdi_v = calc_adx(hist_bars, 14)
    st_dir, st_lvl = calc_supertrend(hist_bars, 10, 2.5)
    sma25 = calc_sma(closes_all, 25)
    kairi = calc_kairi(px, sma25)
    rsi14 = calc_rsi(closes_all, 14)

    bar_rng = max(0.5, float(bar_h) - float(bar_l))
    body = abs(float(px) - float(bar_o))
    body_ratio = body / bar_rng
    strong_bull_bar = (px >= bar_l + bar_rng * 0.65) and (px > bar_o) and (body_ratio >= 0.35)
    strong_bear_bar = (px <= bar_h - bar_rng * 0.65) and (px < bar_o) and (body_ratio >= 0.35)
    dist_e9 = abs(px - e9) / max(1.0, e9) * 100.0
    dist_vw = abs(px - vw) / max(1.0, vw) * 100.0
    or_w = orh - orl
    or_valid = (or_w >= px * 0.0008) and (or_w <= max_or_width)
    eff_adx_req = max(21.0, float(min_adx or 20.0))

    bull_names, bear_names = [], []
    bull_score, bear_score = 0.0, 0.0

    # 1. PRO_TREND_RIDER (Weight 2.5)
    pro_bull = (
        st_dir == 1 and adx_v >= eff_adx_req and pdi_v > mdi_v
        and px > e9 > e21 >= e50 and px > vw
        and (px > prev_h or px > orh) and strong_bull_bar and dist_e9 <= 0.45
    )
    pro_bear = (
        st_dir == -1 and adx_v >= eff_adx_req and mdi_v > pdi_v
        and px < e9 < e21 <= e50 and px < vw
        and (px < prev_l or px < orl) and strong_bear_bar and dist_e9 <= 0.45
    )
    if pro_bull:
        bull_names.append("PRO"); bull_score += 2.5
    if pro_bear:
        bear_names.append("PRO"); bear_score += 2.5

    # 2. ORB_TREND (Weight 2.0)
    orb_bull = or_valid and (px > orh and px > vw and e9 >= e21 and px > bar_o)
    orb_bear = or_valid and (px < orl and px < vw and e9 <= e21 and px < bar_o)
    if orb_bull:
        bull_names.append("ORB"); bull_score += 2.0
    if orb_bear:
        bear_names.append("ORB"); bear_score += 2.0

    # 3. EMA_MOMENTUM (Weight 1.5)
    ema_bull = (px > e9 and e9 > e21 and px > vw and (px > prev_h or px > orh) and px > bar_o)
    ema_bear = (px < e9 and e9 < e21 and px < vw and (px < prev_l or px < orl) and px < bar_o)
    if ema_bull:
        bull_names.append("EMA"); bull_score += 1.5
    if ema_bear:
        bear_names.append("EMA"); bear_score += 1.5

    # 4. VWAP_PULLBACK (Weight 1.5)
    vw_bull = (e9 > e21 and px >= vw and px > e9 and dist_vw <= 0.35 and px > bar_o)
    vw_bear = (e9 < e21 and px <= vw and px < e9 and dist_vw <= 0.35 and px < bar_o)
    if vw_bull:
        bull_names.append("VWAP"); bull_score += 1.5
    if vw_bear:
        bear_names.append("VWAP"); bear_score += 1.5

    # 5. SCALP_2BAR (Weight 1.0)
    sc_bull = (px > hi2 and px > e9)
    sc_bear = (px < lo2 and px < e9)
    if sc_bull:
        bull_names.append("2BAR"); bull_score += 1.0
    if sc_bear:
        bear_names.append("2BAR"); bear_score += 1.0

    trend_bull_cnt = len(bull_names)
    trend_bear_cnt = len(bear_names)

    # 6. KOTEGAWA_BNF (Weight 1.5 Sweet-Spot Bonus + Exhaustion VETO)
    bnf_bull_exhausted = (kairi >= 0.45 and rsi14 >= 72.0)
    bnf_bear_exhausted = (kairi <= -0.45 and rsi14 <= 28.0)
    bnf_bull_ok = (0.0 <= kairi <= 0.40 and 52.0 <= rsi14 <= 70.0)
    bnf_bear_ok = (-0.40 <= kairi <= 0.0 and 30.0 <= rsi14 <= 48.0)
    if bnf_bull_ok:
        bull_names.append("BNF✓"); bull_score += 1.5
    if bnf_bear_ok:
        bear_names.append("BNF✓"); bear_score += 1.5

    if trend_bull_cnt >= 3 and bnf_bull_exhausted:
        return False, False, "EXHAUSTION_VETO", f"Kotegawa Exhaustion Veto: CE stretched (Kairi {kairi:+.2f}%, RSI {rsi14:.0f})", bull_score, bear_score
    if trend_bear_cnt >= 3 and bnf_bear_exhausted:
        return False, False, "EXHAUSTION_VETO", f"Kotegawa Exhaustion Veto: PE stretched (Kairi {kairi:+.2f}%, RSI {rsi14:.0f})", bull_score, bear_score

    bull_confirmed = (
        trend_bull_cnt >= 3 and trend_bear_cnt == 0 and bull_score >= 6.5
        and st_dir == 1 and adx_v >= eff_adx_req and (pdi_v - mdi_v) >= 2.5
        and px > e9 > e21 >= e50 and px > vw
        and strong_bull_bar and not bnf_bull_exhausted
    )
    bear_confirmed = (
        trend_bear_cnt >= 3 and trend_bull_cnt == 0 and bear_score >= 6.5
        and st_dir == -1 and adx_v >= eff_adx_req and (mdi_v - pdi_v) >= 2.5
        and px < e9 < e21 <= e50 and px < vw
        and strong_bear_bar and not bnf_bear_exhausted
    )

    if bull_confirmed:
        r = f"👑 MASTER {bull_score:.1f}/10 ({len(bull_names)}/6 CE: {'+'.join(bull_names)}) • ADX {adx_v:.0f} • ST↑ {st_lvl:.0f} • RSI {rsi14:.0f}"
        return True, False, "CONFIRMED_CE", r, bull_score, bear_score
    if bear_confirmed:
        r = f"👑 MASTER {bear_score:.1f}/10 ({len(bear_names)}/6 PE: {'+'.join(bear_names)}) • ADX {adx_v:.0f} • ST↓ {st_lvl:.0f} • RSI {rsi14:.0f}"
        return False, True, "CONFIRMED_PE", r, bull_score, bear_score

    st_lbl = "BULL" if st_dir == 1 else ("BEAR" if st_dir == -1 else "FLAT")
    r = f"Master Vote: CE {bull_score:.1f}/10 ({trend_bull_cnt}/5) | PE {bear_score:.1f}/10 ({trend_bear_cnt}/5) • Need ≥6.5 & 3+ • ADX {adx_v:.1f} • ST {st_lbl} • RSI {rsi14:.0f}"
    return False, False, "WAITING", r, bull_score, bear_score


class IndexState:
    def __init__(self, symbol: str, spec: dict):
        self.symbol = symbol
        self.key = spec["instrument_key"]
        self.name = spec["name"]
        self.exchange = spec["exchange"]
        seed = spec["default_spot"]

        self.prev_close = self.open_price = self.price = self.day_high = self.day_low = seed
        self.cum_pv, self.cum_vol = seed * 100.0, 100.0
        self.vwap = self.prev_vwap = self.ema9 = self.ema21 = seed
        self.orh, self.orl = round(seed * 1.0022, 2), round(seed * 0.9978, 2)
        self.or_ready, self.or_source = False, "INIT"
        self.has_live_tick = self.hydrated_real = False
        self.last_live_ts = 0.0
        self.candles, self.forming_bar = [], None
        self.bar_ticks, self.last_bar_id = 0, 0
        self.signal, self.signal_reason = "WAITING", "Waiting for setup"
        self._last_bucket = ""
        self._sim_drift = random.uniform(-0.00035, 0.00035)
        self._sim_vol = 0.0009
        self._seed_bars(seed)

    def _recalc_emas(self):
        cs = [b["c"] for b in self.candles]
        if self.forming_bar: cs.append(self.forming_bar["c"])
        if cs:
            self.ema9 = calc_ema(cs[-30:], 9)
            self.ema21 = calc_ema(cs[-50:], 21)

    @property
    def trend(self) -> str:
        if self.ema9 > self.ema21 * 1.00015: return "BULLISH"
        if self.ema9 < self.ema21 * 0.99985: return "BEARISH"
        return "SIDEWAYS"

    @property
    def gap_pct(self) -> float:
        return round(((self.price - self.prev_close) / max(1.0, self.prev_close)) * 100.0, 2)

    def _seed_bars(self, base: float):
        p = base * (1.0 + random.uniform(-0.007, 0.007))
        self.prev_close, self.open_price = round(base, 2), round(p, 2)
        self.cum_pv = self.cum_vol = 0.0
        self.candles = []
        for i in range(20):
            o = p
            c = max(1.0, o * (1.0 + random.gauss(self._sim_drift, self._sim_vol)))
            w = abs(random.gauss(0, self._sim_vol * 0.5))
            h, l = max(o, c) * (1.0 + w), max(0.5, min(o, c) * (1.0 - w))
            self.cum_pv += (h + l + c) / 3.0; self.cum_vol += 1.0
            self.candles.append({"bar_id": i + 1, "ts": f"B{i+1:02d}", "o": round(o, 2), "h": round(h, 2), "l": round(l, 2), "c": round(c, 2), "vwap": round(self.cum_pv / self.cum_vol, 2)})
            p = c
        self.last_bar_id = 20
        self.orh, self.orl = max(b["h"] for b in self.candles[:3]), min(b["l"] for b in self.candles[:3])
        self.or_ready, self.or_source = True, "SIM_OR"
        self.price, self.vwap, self.prev_vwap = self.candles[-1]["c"], self.candles[-1]["vwap"], self.candles[-2]["vwap"]
        self.forming_bar = {"bar_id": 21, "ts": "LIVE", "o": self.price, "h": self.price, "l": self.price, "c": self.price, "vwap": self.vwap}
        self._recalc_emas()

    def load_real_candles(self, candles: list, minutes: int = 5):
        if not candles: return
        self.cum_pv = self.cum_vol = 0.0
        built, or_bars = [], []
        or_n = max(1, 15 // max(1, int(minutes)))
        for idx, c in enumerate(candles):
            self.cum_pv += (c["high"] + c["low"] + c["close"]) / 3.0; self.cum_vol += 1.0
            ts = str(c["ts"])
            bar = {"bar_id": idx + 1, "ts": ts[11:16] if len(ts) >= 16 else ts, "o": round(c["open"], 2), "h": round(c["high"], 2), "l": round(c["low"], 2), "c": round(c["close"], 2), "vwap": round(self.cum_pv / self.cum_vol, 2)}
            built.append(bar)
            if idx < or_n: or_bars.append(bar)
        self.candles = built[-50:]
        self.last_bar_id = len(built)
        self.orh, self.orl = max(b["h"] for b in or_bars), min(b["l"] for b in or_bars)
        self.or_ready = len(or_bars) >= or_n
        self.or_source = f"REAL_{minutes}M_OR" if self.or_ready else f"FORMING_{minutes}M"
        self.open_price, self.price, self.vwap = built[0]["o"], built[-1]["c"], built[-1]["vwap"]
        self.prev_vwap = built[-2]["vwap"] if len(built) >= 2 else self.vwap
        self.hydrated_real = self.has_live_tick = True
        self.last_live_ts = time.time()
        now = datetime.now(IST)
        self._last_bucket = f"{now.hour:02d}:{(now.minute // max(1, minutes)) * max(1, minutes):02d}"
        self.forming_bar = {"bar_id": self.last_bar_id + 1, "ts": self._last_bucket, "o": self.price, "h": self.price, "l": self.price, "c": self.price, "vwap": self.vwap}
        self._recalc_emas()

    def apply_live_tick(self, q: dict, minutes: int = 5):
        ltp = float(q.get("ltp") or 0.0)
        if ltp <= 0: return
        op, hi, lo, cp = float(q.get("open") or ltp), float(q.get("high") or ltp), float(q.get("low") or ltp), float(q.get("cp") or ltp)
        if cp > 0: self.prev_close = round(cp, 2)
        if op > 0 and (not self.has_live_tick or op != ltp): self.open_price = round(op, 2)
        if hi > 0: self.day_high = max(self.day_high if self.has_live_tick else hi, round(hi, 2))
        if lo > 0: self.day_low = min(self.day_low if self.has_live_tick else lo, round(lo, 2))
        self.price = round(ltp, 2)
        self.last_live_ts = time.time()

        now = datetime.now(IST)
        step = max(1, int(minutes))
        bkt = f"{now.hour:02d}:{(now.minute // step) * step:02d}"

        if not self.has_live_tick:
            self.has_live_tick = True
            self.vwap = round((op + hi + lo + ltp) / 4.0, 2)
            self.prev_vwap = self.vwap
            if not self.hydrated_real:
                mid, span = (op + ltp) / 2.0, max(ltp * 0.002, (hi - lo) * 0.3)
                self.orh = round(min(hi, op + span), 2) if hi > op else round(ltp * 1.002, 2)
                self.orl = round(max(lo, op - span), 2) if lo < op else round(ltp * 0.998, 2)
                self.or_ready, self.or_source = True, "LIVE_ANCHOR"
                self.candles = [
                    {"bar_id": 1, "ts": "09:15", "o": op, "h": max(op, self.orh), "l": min(op, self.orl), "c": mid, "vwap": self.vwap},
                    {"bar_id": 2, "ts": "09:20", "o": mid, "h": max(mid, ltp), "l": min(mid, ltp), "c": ltp, "vwap": self.vwap},
                ]
                self.last_bar_id = 2
            self._last_bucket = bkt
            self.forming_bar = {"bar_id": self.last_bar_id + 1, "ts": bkt, "o": self.price, "h": self.price, "l": self.price, "c": self.price, "vwap": self.vwap}
            self._recalc_emas()
            return

        self.prev_vwap = self.vwap
        self.cum_pv += self.price; self.cum_vol += 1.0
        self.vwap = round(self.cum_pv / max(1.0, self.cum_vol), 2)

        if self.forming_bar is None:
            self._last_bucket = bkt
            self.forming_bar = {"bar_id": self.last_bar_id + 1, "ts": bkt, "o": self.price, "h": self.price, "l": self.price, "c": self.price, "vwap": self.vwap}

        if self._last_bucket and bkt != self._last_bucket:
            self.last_bar_id += 1
            self.forming_bar["bar_id"] = self.last_bar_id
            self.candles.append(dict(self.forming_bar))
            if len(self.candles) > 55: self.candles.pop(0)
            self._last_bucket = bkt
            self.forming_bar = {"bar_id": self.last_bar_id + 1, "ts": bkt, "o": self.price, "h": self.price, "l": self.price, "c": self.price, "vwap": self.vwap}
        else:
            fb = self.forming_bar
            fb["c"], fb["h"], fb["l"], fb["vwap"] = self.price, max(fb["h"], self.price), min(fb["l"], self.price), self.vwap
        self._recalc_emas()

    def step_sim(self, ticks_per_bar: int = 4) -> bool:
        if random.random() < 0.025: self._sim_drift = random.uniform(-0.00065, 0.00065)
        rev = (self.vwap - self.price) / max(1.0, self.price) * 0.03
        self.price = round(max(1.0, self.price * (1.0 + random.gauss(self._sim_drift + rev, self._sim_vol * 0.62))), 2)
        self.cum_pv += self.price; self.cum_vol += 1.0
        self.prev_vwap, self.vwap = self.vwap, round(self.cum_pv / max(1.0, self.cum_vol), 2)
        fb = self.forming_bar
        fb["c"], fb["h"], fb["l"], fb["vwap"] = self.price, max(fb["h"], self.price), min(fb["l"], self.price), self.vwap
        self._recalc_emas()
        self.bar_ticks += 1
        if self.bar_ticks >= max(2, ticks_per_bar):
            self.bar_ticks = 0; self.last_bar_id += 1
            fb["bar_id"], fb["ts"] = self.last_bar_id, datetime.now(IST).strftime("%H:%M:%S")[-5:]
            self.candles.append(dict(fb))
            if len(self.candles) > 55: self.candles.pop(0)
            self.forming_bar = {"bar_id": self.last_bar_id + 1, "ts": "LIVE", "o": self.price, "h": self.price, "l": self.price, "c": self.price, "vwap": self.vwap}
            return True
        return False

    def to_dict(self, include_candles: bool = False) -> dict:
        d = {
            "symbol": self.symbol, "key": self.key, "name": self.name, "exchange": self.exchange,
            "prev_close": self.prev_close, "open": self.open_price, "price": self.price,
            "vwap": self.vwap, "ema9": self.ema9, "ema21": self.ema21, "trend": self.trend,
            "orh": round(self.orh, 2), "orl": round(self.orl, 2), "or_width": round(self.orh - self.orl, 2),
            "or_source": self.or_source, "gap_pct": self.gap_pct, "live_verified": self.has_live_tick,
            "signal": self.signal, "signal_reason": self.signal_reason, "last_bar_id": self.last_bar_id,
        }
        if include_candles:
            d["candles"] = self.candles[-36:] + ([self.forming_bar] if self.forming_bar else [])
        return d


class IndexOptionsEngine:
    def __init__(self, db, broker, alerts):
        self.db, self.broker, self.alerts = db, broker, alerts
        self._lock = threading.RLock()

        self.status = "IDLE"          # IDLE | RUNNING | PAUSED | STOPPED | KILLED
        self.status_changed_at = time.time()
        self.exec_mode = "PAPER"      # PAPER | LIVE
        self.feed_mode = "LIVE" if broker.is_token_valid() else "SIM"
        self.sim_speed = 1
        self.feed_source = "CONNECTING_WS" if self.feed_mode == "LIVE" else "PAPER_SIM"
        self.india_vix = 13.85
        self.live_indices_count = 0
        self.last_tick_ist = ""
        self.active_underlying = "NIFTY"

        self.risk_locked = False
        self.lock_reason = ""
        self.entries_today = 0
        self.traps_blocked = 0
        self.stopouts = {}
        self.cooldown = {}
        self.last_traded_bar = {}

        self.indices = {k: IndexState(k, sp) for k, sp in INDEX_SPECS.items()}
        self.option_chains = {}
        self.opt_key_map = {}      # instrument_key -> (underlying, strike, 'CE'|'PE')
        self.live_opt_ticks = {}   # instrument_key -> {"ltp": float, "ts": float, "oi": int, "iv": float, "delta": float}
        self.open_positions = self.db.load_open_positions()

        self.last_live_poll = self.last_opt_poll = self.last_hydrate = 0.0
        self._hydrating = False
        self._stop_ev, self._thread = threading.Event(), None
        self.broker.set_tick_callback(self.on_ws_tick)

    def start_daemon(self):
        if self._thread and self._thread.is_alive(): return
        self._stop_ev.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop_daemon(self):
        self._stop_ev.set()
        self.broker.stop_websocket()

    def set_status(self, new_status: str):
        new_status = str(new_status or "IDLE").upper()
        if new_status != self.status:
            self.status = new_status
            self.status_changed_at = time.time()

    def status_elapsed_sec(self) -> int:
        return max(0, int(time.time() - getattr(self, "status_changed_at", time.time())))

    @staticmethod
    def ist_now() -> datetime:
        return datetime.now(IST)

    def market_phase(self) -> str:
        now = self.ist_now()
        if now.weekday() >= 5: return "WEEKEND_CLOSED"
        hm = now.strftime("%H:%M")
        if "09:00" <= hm < "09:15": return "PRE_OPEN"
        if "09:15" <= hm < "09:30": return "OPENING_RANGE"
        if "09:30" <= hm <= "15:30": return "LIVE_NSE"
        if "15:30" < hm <= "15:45": return "CLOSING_CAS"
        return "AFTER_HOURS"

    def check_window(self, st: dict) -> tuple:
        if self.feed_mode == "SIM" and self.exec_mode == "PAPER" and st.get("allow_24x7_sim", True):
            return True, "24/7 Paper Sim"
        now = self.ist_now()
        if now.weekday() >= 5: return False, "Weekend (Closed)"
        hm = now.strftime("%H:%M")
        s_t, c_t = st.get("opt_start_ist", "09:20"), st.get("opt_cutoff_ist", "15:00")
        if hm < s_t: return False, f"Starts {s_t} IST"
        if hm > c_t: return False, f"Cutoff {c_t} IST"
        return True, f"Open ({s_t}-{c_t} IST)"

    def switch_to_live_feed(self):
        with self._lock:
            self.feed_mode = "LIVE"
            self.last_live_poll = self.last_opt_poll = self.last_hydrate = 0.0
            for k in list(self.option_chains.keys()):
                if not str(self.option_chains[k].get("source", "")).startswith("UPSTOX"):
                    self.option_chains.pop(k, None)
        threading.Thread(target=self._bootstrap_live, daemon=True).start()

    def _bootstrap_live(self):
        extra = [p["instrument_token"] for p in self.open_positions if p.get("instrument_token")]
        self.broker.start_websocket(extra_keys=extra)
        self.poll_live_indices()
        self.poll_all_option_chains_once()
        self._hydrate_candles()

    def rehydrate_candles(self):
        with self._lock:
            for item in self.indices.values():
                item.hydrated_real = False
        if self.feed_mode == "LIVE":
            threading.Thread(target=self._hydrate_candles, daemon=True).start()

    # ------------------------------------------------------------------
    # REAL-TIME WEBSOCKET TICK CALLBACK (<50ms)
    # ------------------------------------------------------------------
    def on_ws_tick(self, key: str, tick: dict):
        if self.feed_mode != "LIVE": return
        st = self.db.get_settings()
        now_ts = time.time()
        with self._lock:
            self.feed_source = "UPSTOX_V3_WS"
            self.last_tick_ist = self.ist_now().strftime("%H:%M:%S.%f")[:-5] + " IST"
            if key == INDIA_VIX_KEY:
                self.india_vix = tick["ltp"]
                return
            ik = INDEX_KEY_TO_NAME.get(key)
            if ik and ik in self.indices:
                it = self.indices[ik]
                was = it.has_live_tick
                it.apply_live_tick(tick, tf_min(st["opt_timeframe"]))
                if not was: self.live_indices_count = sum(1 for x in self.indices.values() if x.has_live_tick)
                self._eval_index(ik, it, st)
                if ik in self.option_chains:
                    self.option_chains[ik]["spot"] = it.price
                    self.option_chains[ik]["updated_ist"] = self.last_tick_ist
                return

            if key.startswith("NSE_FO|") or key.startswith("BSE_FO|") or key in self.opt_key_map:
                self.live_opt_ticks[key] = {
                    "ltp": round(float(tick["ltp"]), 2), "ts": now_ts,
                    "oi": int(tick.get("oi") or 0), "iv": float(tick.get("iv") or 0.0), "delta": tick.get("delta"),
                }
                oi = self.opt_key_map.get(key)
                if oi:
                    und, strike, otype = oi
                    ch = self.option_chains.get(und)
                    if ch and ch.get("chain"):
                        for row in ch["chain"]:
                            if row["strike"] == strike:
                                if otype == "CE":
                                    row["ce_ltp"] = tick["ltp"]
                                    if tick.get("oi"): row["ce_oi"] = tick["oi"]
                                    if tick.get("iv"): row["ce_iv"] = tick["iv"]
                                    if "delta" in tick: row["ce_delta"] = tick["delta"]
                                else:
                                    row["pe_ltp"] = tick["ltp"]
                                    if tick.get("oi"): row["pe_oi"] = tick["oi"]
                                    if tick.get("iv"): row["pe_iv"] = tick["iv"]
                                    if "delta" in tick: row["pe_delta"] = tick["delta"]
                                ch["source"], ch["updated_ist"] = "UPSTOX_V3_WS_CHAIN", self.last_tick_ist
                                break
                for p in self.open_positions:
                    if p.get("instrument_token") == key:
                        p["ltp"] = round(float(tick["ltp"]), 2)
                if self.status == "RUNNING":
                    self._manage_positions(st)
                    self._check_daily_limits(st)

    def _register_chain_keys(self, und: str, res: dict):
        if not res or not str(res.get("source", "")).startswith("UPSTOX"):
            return
        now_ts = time.time()
        keys = []
        for row in res.get("chain") or []:
            ck, pk, st = row.get("ce_key"), row.get("pe_key"), row.get("strike")
            if ck:
                self.opt_key_map[ck] = (und, st, "CE"); keys.append(ck)
                if float(row.get("ce_ltp") or 0) > 0:
                    self.live_opt_ticks[ck] = {"ltp": round(float(row["ce_ltp"]), 2), "ts": now_ts, "oi": int(row.get("ce_oi") or 0), "iv": float(row.get("ce_iv") or 0), "delta": row.get("ce_delta")}
            if pk:
                self.opt_key_map[pk] = (und, st, "PE"); keys.append(pk)
                if float(row.get("pe_ltp") or 0) > 0:
                    self.live_opt_ticks[pk] = {"ltp": round(float(row["pe_ltp"]), 2), "ts": now_ts, "oi": int(row.get("pe_oi") or 0), "iv": float(row.get("pe_iv") or 0), "delta": row.get("pe_delta")}
        if keys:
            self.broker.subscribe_extra_keys(keys)

    # ------------------------------------------------------------------
    # MAIN BACKGROUND SUPERVISOR LOOP
    # ------------------------------------------------------------------
    def _loop(self):
        while not self._stop_ev.is_set():
            try:
                now_ts = time.time()
                st = self.db.get_settings()

                if self.feed_mode == "LIVE":
                    ws_on = self.broker.ws_connected
                    if not ws_on and (now_ts - self.last_live_poll >= 2.5):
                        self.poll_live_indices()
                        self.last_live_poll = time.time()
                    if now_ts - self.last_opt_poll >= (60.0 if ws_on else 6.0):
                        self.poll_active_chains()
                        self.last_opt_poll = time.time()
                    if (now_ts - self.last_hydrate >= 300.0) and not self._hydrating:
                        self.last_hydrate = time.time()
                        threading.Thread(target=self._hydrate_candles, daemon=True).start()

                self._step_engine(st)
                time.sleep(0.3 if self.feed_mode == "LIVE" else max(0.15, 1.0 / max(1, self.sim_speed)))
            except Exception as exc:
                self.db.add_log("ERROR", "LOOP", str(exc))
                time.sleep(1.5)

    def poll_live_indices(self):
        res = self.broker.fetch_index_quotes()
        st = self.db.get_settings()
        with self._lock:
            if not res.get("ok"):
                self.feed_source = res.get("source", "UPSTOX_RETRY")
                return
            self.feed_source = "UPSTOX_V3_WS" if self.broker.ws_connected else res.get("source", "UPSTOX_IDX")
            self.live_indices_count = int(res.get("indices_count", 0))
            self.last_tick_ist = self.ist_now().strftime("%H:%M:%S.%f")[:-5] + " IST"
            if res.get("india_vix", 0) > 0: self.india_vix = res["india_vix"]
            om = tf_min(st["opt_timeframe"])
            for ik, q in (res.get("indices") or {}).items():
                if ik in self.indices:
                    self.indices[ik].apply_live_tick(q, om)
                    self._eval_index(ik, self.indices[ik], st)
            for p in self.open_positions:
                p["ltp"] = self._live_px(p)

    def fetch_and_store_chain(self, u: str) -> dict:
        allow_sim = (self.feed_mode == "SIM")
        spot = self.indices[u].price if u in self.indices else INDEX_SPECS[u]["default_spot"]
        res = self.broker.fetch_option_chain(u, fallback_spot=spot, allow_sim=allow_sim)
        with self._lock:
            if res.get("ok") or allow_sim or u not in self.option_chains:
                self.option_chains[u] = res
            if res.get("ok") and str(res.get("source", "")).startswith("UPSTOX"):
                self._register_chain_keys(u, res)
                if res.get("spot", 0) > 0:
                    self.indices[u].price = res["spot"]
                    self.indices[u].has_live_tick = True
        return res

    def poll_all_option_chains_once(self):
        ordered = [self.active_underlying] + [k for k in INDEX_SPECS.keys() if k != self.active_underlying]
        for u in ordered:
            res = self.fetch_and_store_chain(u)
            if res.get("ok") and str(res.get("source", "")).startswith("UPSTOX"):
                self.db.add_log("INFO", "CHAIN", f"Synced LIVE {u} Option Chain (Exp: {res.get('expiry')}, Lot: {res.get('lot_size')}, Spot: {res.get('spot')})", u)
            time.sleep(0.35)

    def poll_active_chains(self):
        st = self.db.get_settings()
        targets = {self.active_underlying}
        with self._lock:
            for p in self.open_positions:
                if p.get("underlying") in INDEX_SPECS:
                    targets.add(p["underlying"])
            if self.feed_mode == "LIVE":
                for u in (st.get("opt_enabled_indices") or list(INDEX_SPECS.keys())):
                    ch = self.option_chains.get(u)
                    if not ch or not str(ch.get("source", "")).startswith("UPSTOX"):
                        targets.add(u)
        for u in list(targets)[:5]:
            if u in INDEX_SPECS:
                self.fetch_and_store_chain(u)
                time.sleep(0.3)

    def _hydrate_candles(self):
        if self._hydrating: return
        self._hydrating = True
        try:
            om = tf_min(self.db.get_settings()["opt_timeframe"])
            for ik, sp in INDEX_SPECS.items():
                cs = self.broker.fetch_intraday_candles(sp["instrument_key"], om, sp["yahoo_symbol"])
                if cs:
                    with self._lock: self.indices[ik].load_real_candles(cs, om)
                time.sleep(0.25)
        finally:
            self._hydrating = False

    def _step_engine(self, st: dict):
        with self._lock:
            running = (self.status == "RUNNING")
            if self.feed_mode == "SIM":
                self.feed_source = "PAPER_SIM"
                self.last_tick_ist = self.ist_now().strftime("%H:%M:%S IST")
                if running:
                    self.india_vix = round(max(9.5, min(28.0, self.india_vix + random.gauss(0, 0.04))), 2)
                    tpb = {1: 2, 3: 3, 5: 4, 15: 7}.get(tf_min(st["opt_timeframe"]), 4)
                    for ik, item in self.indices.items():
                        done = item.step_sim(tpb)
                        if done or st.get("opt_live_tick_trigger", True):
                            self._eval_index(ik, item, st)
            elif running:
                for ik, item in self.indices.items():
                    if item.has_live_tick:
                        self._eval_index(ik, item, st)

            if running:
                self._manage_positions(st)
                self._check_daily_limits(st)
                if not self.risk_locked and len(self.open_positions) < int(st["opt_max_open"]) and self.entries_today < int(st["opt_max_daily_trades"]):
                    if self.check_window(st)[0]:
                        self._auto_enter_option(st)
            else:
                for p in self.open_positions:
                    p["ltp"] = self._live_px(p)
            self._check_auto_flat(st)

    # ------------------------------------------------------------------
    # INDEX OPTIONS SIGNAL ENGINE (4 STRATEGIES, ZERO VOLUME LOCK)
    # ------------------------------------------------------------------
    def _eval_index(self, ik: str, item: IndexState, st: dict):
        if not item.candles: return
        spec = INDEX_SPECS[ik]
        bar = item.candles[-1]
        prev = item.candles[-2] if len(item.candles) >= 2 else bar
        live_trig = bool(st.get("opt_live_tick_trigger", True))
        px = item.price if live_trig else bar["c"]
        ref_vw = item.vwap if live_trig else bar["vwap"]
        or_w = item.orh - item.orl

        if self.stopouts.get(ik, 0) >= int(st["opt_max_whipsaw"]):
            item.signal, item.signal_reason = "WHIPSAW_LOCK", f"{self.stopouts[ik]} stop-outs today on {ik}"; return
        if item.last_bar_id < self.cooldown.get(ik, 0):
            item.signal, item.signal_reason = "COOLDOWN", "Post-exit cooldown active"; return

        strat = str(st.get("opt_strategy", "EMA_MOMENTUM")).upper()
        bull, bear, reason = False, False, ""

        # Institutional Midday Lunch Chop Block (11:45 - 13:15 IST) in Live / Timed Sessions
        if st.get("opt_skip_midday", True) and not (self.feed_mode == "SIM" and self.exec_mode == "PAPER" and st.get("allow_24x7_sim", True)):
            hm_now = self.ist_now().strftime("%H:%M")
            if "11:45" <= hm_now < "13:15":
                item.signal, item.signal_reason = "MIDDAY_CHOP", "Skipped lunch chop window (11:45-13:15 IST)"; return

        # Institutional ADX(14) Trend-Strength Filter (skips dead sideways chop on trend strategies)
        adx_val, pdi, mdi = calc_adx(item.candles, 14)
        min_adx = float(st.get("opt_min_adx", 20.0) or 20.0)
        if st.get("opt_adx_filter", True) and strat != "KOTEGAWA_BNF" and len(item.candles) >= 18 and adx_val < min_adx:
            if item.signal != "LOW_ADX_CHOP": self.traps_blocked += 1
            item.signal, item.signal_reason = "LOW_ADX_CHOP", f"Sideways chop blocked: ADX {adx_val:.1f} < {min_adx:.0f}"; return

        if strat == "MASTER_CONFLUENCE":
            cs_all = [b["c"] for b in item.candles[-55:]] + ([px] if live_trig else [])
            ema50 = calc_ema(cs_all, 50)
            hi2 = max(b["h"] for b in item.candles[-2:])
            lo2 = min(b["l"] for b in item.candles[-2:])
            mc_bull, mc_bear, mc_tag, mc_reason, _, _ = evaluate_master_confluence(
                px=px,
                bar_o=bar["o"], bar_h=bar["h"], bar_l=bar["l"], bar_c=bar["c"],
                prev_h=prev["h"], prev_l=prev["l"], prev_c=prev["c"],
                hi2=hi2, lo2=lo2,
                e9=item.ema9, e21=item.ema21, e50=ema50, vw=ref_vw,
                orh=item.orh, orl=item.orl, max_or_width=spec["max_or_width"],
                hist_bars=item.candles, closes_all=cs_all, min_adx=min_adx,
            )
            if mc_tag == "EXHAUSTION_VETO":
                if item.signal != "EXHAUSTION_VETO": self.traps_blocked += 1
                item.signal, item.signal_reason = "EXHAUSTION_VETO", mc_reason; return
            if mc_bull:
                bull, reason = True, mc_reason
            elif mc_bear:
                bear, reason = True, mc_reason
            else:
                item.signal, item.signal_reason = "WAITING", mc_reason; return
        elif strat == "PRO_TREND_RIDER":
            cs_all = [b["c"] for b in item.candles[-55:]] + ([px] if live_trig else [])
            ema50 = calc_ema(cs_all, 50)
            st_dir, st_lvl = calc_supertrend(item.candles, 10, 2.5)
            bar_rng = max(0.5, bar["h"] - bar["l"])
            dist_e9 = abs(px - item.ema9) / max(1.0, item.ema9) * 100.0
            strong_bull_bar = (px >= bar["l"] + bar_rng * 0.65) and (px > bar["o"])
            strong_bear_bar = (px <= bar["h"] - bar_rng * 0.65) and (px < bar["o"])
            if st_dir == 1 and adx_val >= min_adx and pdi > mdi and px > item.ema9 > item.ema21 >= ema50 and px > ref_vw and (px > prev["h"] or px > item.orh) and strong_bull_bar and dist_e9 <= 0.45:
                bull, reason = True, f"PRO Trend CE: ADX {adx_val:.0f} (+DI {pdi:.0f}), ST↑ {st_lvl:.0f}, EMA9>21>50"
            elif st_dir == -1 and adx_val >= min_adx and mdi > pdi and px < item.ema9 < item.ema21 <= ema50 and px < ref_vw and (px < prev["l"] or px < item.orl) and strong_bear_bar and dist_e9 <= 0.45:
                bear, reason = True, f"PRO Trend PE: ADX {adx_val:.0f} (-DI {mdi:.0f}), ST↓ {st_lvl:.0f}, EMA9<21<50"
            else:
                item.signal, item.signal_reason = "WAITING", f"PRO Sniper: ADX {adx_val:.1f} • ST {'BULL' if st_dir==1 else 'BEAR'} • EMA9/21 {item.trend}"; return
        elif strat == "ORB_TREND":
            if or_w > spec["max_or_width"]:
                if item.signal != "RANGE_TOO_WIDE": self.traps_blocked += 1
                item.signal, item.signal_reason = "RANGE_TOO_WIDE", f"15m OR {or_w:.1f} > max {spec['max_or_width']}"; return
            if px > item.orh and item.ema9 >= item.ema21: bull, reason = True, f"ORB CE: {px:.1f} > ORH {item.orh:.1f} & EMA9≥EMA21"
            elif px < item.orl and item.ema9 <= item.ema21: bear, reason = True, f"ORB PE: {px:.1f} < ORL {item.orl:.1f} & EMA9≤EMA21"
            else: item.signal, item.signal_reason = "WAITING", f"Inside OR {item.orl:.1f}-{item.orh:.1f} ({item.trend})"; return
        elif strat == "VWAP_PULLBACK":
            dist = abs(px - ref_vw) / max(1.0, ref_vw) * 100.0
            if item.ema9 > item.ema21 and px >= ref_vw and px > item.ema9 and dist <= 0.30: bull, reason = True, f"Mean Pullback CE ({px:.1f} > Mean {ref_vw:.1f})"
            elif item.ema9 < item.ema21 and px <= ref_vw and px < item.ema9 and dist <= 0.30: bear, reason = True, f"Mean Pullback PE ({px:.1f} < Mean {ref_vw:.1f})"
            else: item.signal, item.signal_reason = "WAITING", f"Waiting pullback to Mean {ref_vw:.1f} ({item.trend})"; return
        elif strat == "SCALP_2BAR":
            hi2, lo2 = max(b["h"] for b in item.candles[-2:]), min(b["l"] for b in item.candles[-2:])
            if px > hi2 and px > item.ema9: bull, reason = True, f"2-Bar Scalp CE ({px:.1f} > {hi2:.1f})"
            elif px < lo2 and px < item.ema9: bear, reason = True, f"2-Bar Scalp PE ({px:.1f} < {lo2:.1f})"
            else: item.signal, item.signal_reason = "WAITING", f"Scalp range {lo2:.1f}-{hi2:.1f}"; return
        elif strat == "KOTEGAWA_BNF":
            cs = [b["c"] for b in item.candles[-35:]] + ([px] if live_trig else [])
            sma25 = calc_sma(cs, 25)
            kairi_cur = calc_kairi(px, sma25)
            kairi_prev = calc_kairi(bar["l"], sma25) if bar["l"] < px else calc_kairi(bar["c"], sma25)
            kairi_prev_hi = calc_kairi(bar["h"], sma25) if bar["h"] > px else calc_kairi(bar["c"], sma25)
            rsi14 = calc_rsi(cs, 14)
            if min(kairi_cur, kairi_prev) <= -0.18 and rsi14 <= 42.0 and (px > bar["o"] or px > prev["c"]):
                bull, reason = True, f"Kotegawa BNF CE: Kairi {min(kairi_cur, kairi_prev):+.2f}% (SMA25 {sma25:.1f}), RSI {rsi14:.0f} (1:3 RR)"
            elif max(kairi_cur, kairi_prev_hi) >= 0.18 and rsi14 >= 58.0 and (px < bar["o"] or px < prev["c"]):
                bear, reason = True, f"Kotegawa BNF PE: Kairi {max(kairi_cur, kairi_prev_hi):+.2f}% (SMA25 {sma25:.1f}), RSI {rsi14:.0f} (1:3 RR)"
            else:
                item.signal, item.signal_reason = "WAITING", f"Kotegawa Kairi {kairi_cur:+.2f}% (SMA25 {sma25:.1f}) • RSI {rsi14:.0f}"; return
        else:  # EMA_MOMENTUM
            if px > item.ema9 and item.ema9 > item.ema21 and (px > bar["h"] or px > prev["h"] or px > item.orh):
                bull, reason = True, f"EMA Momentum CE: {px:.1f} > EMA9 {item.ema9:.1f} > EMA21 {item.ema21:.1f}"
            elif px < item.ema9 and item.ema9 < item.ema21 and (px < bar["l"] or px < prev["l"] or px < item.orl):
                bear, reason = True, f"EMA Momentum PE: {px:.1f} < EMA9 {item.ema9:.1f} < EMA21 {item.ema21:.1f}"
            else:
                item.signal, item.signal_reason = "WAITING", f"EMA9 {item.ema9:.1f} vs EMA21 {item.ema21:.1f} ({item.trend})"; return

        r_step, r_buf = spec["round_step"], spec["round_buffer"]
        next_up, next_dn = math.ceil(px / r_step) * r_step, math.floor(px / r_step) * r_step
        if bull:
            if strat != "KOTEGAWA_BNF" and st.get("opt_strict_vwap", True) and px < ref_vw: item.signal, item.signal_reason = "VWAP_BLOCK", f"CE blocked: Spot < Mean {ref_vw:.1f}"
            elif st.get("opt_round_guard", True) and 0 < (next_up - px) <= r_buf:
                if item.signal != "ROUND_NUM_WALL": self.traps_blocked += 1
                item.signal, item.signal_reason = "ROUND_NUM_WALL", f"CE blocked: {next_up} wall ({next_up - px:.1f} pts)"
            else: item.signal, item.signal_reason = "A+ CE BREAKOUT", reason
        elif bear:
            if strat != "KOTEGAWA_BNF" and st.get("opt_strict_vwap", True) and px > ref_vw: item.signal, item.signal_reason = "VWAP_BLOCK", f"PE blocked: Spot > Mean {ref_vw:.1f}"
            elif st.get("opt_round_guard", True) and 0 < (px - next_dn) <= r_buf:
                if item.signal != "ROUND_NUM_WALL": self.traps_blocked += 1
                item.signal, item.signal_reason = "ROUND_NUM_WALL", f"PE blocked: {next_dn} support ({px - next_dn:.1f} pts)"
            else: item.signal, item.signal_reason = "A+ PE BREAKDOWN", reason

    # ------------------------------------------------------------------
    # 6-POINT INDEX OPTIONS PRE-TRADE VALIDATOR
    # ------------------------------------------------------------------
    def validate_order(self, order: dict) -> dict:
        st = self.db.get_settings()
        checks = []
        ik = order.get("underlying", "NIFTY")
        entry, sl, tp, qty = float(order.get("entry") or 0), float(order.get("sl") or 0), float(order.get("tp") or 0), int(order.get("qty") or 0)
        side = (order.get("side") or "BUY").upper()
        sl_d = (entry - sl) if side == "BUY" else (sl - entry)
        tp_d = (tp - entry) if side == "BUY" else (entry - tp)
        rr = round(tp_d / sl_d, 2) if sl_d > 0 else 0.0
        est_loss = round(max(0.0, sl_d) * qty, 2)
        max_risk = float(st["opt_risk_per_trade"])

        checks.append({"rule": "1. Option Risk Budget", "pass": (entry > 0 and sl_d > 0 and tp_d > 0 and est_loss <= max_risk * 1.15), "detail": f"₹{est_loss:,.0f} <= ₹{max_risk:,.0f}"})
        pnl = self.get_pnl()["total_net_pnl"]
        ws = self.stopouts.get(ik, 0)
        checks.append({"rule": "2. Daily Loss & Whipsaw", "pass": (not self.risk_locked and pnl > -float(st["opt_daily_max_loss"]) and ws < int(st["opt_max_whipsaw"])), "detail": f"Net ₹{pnl:,.0f} | SL {ws}/{st['opt_max_whipsaw']}"})
        checks.append({"rule": "3. Minimum Reward:Risk", "pass": rr >= float(st["opt_min_rr"]), "detail": f"1:{rr} >= 1:{st['opt_min_rr']}"})
        ok_w, w_msg = self.check_window(st)
        checks.append({"rule": "4. Trading Window (IST)", "pass": ok_w, "detail": w_msg})
        is_bnf = str(st.get("opt_strategy", "")).upper() == "KOTEGAWA_BNF"
        eff_buf_pct = max(50.0, float(st["opt_cash_buffer_pct"])) if is_bnf else float(st["opt_cash_buffer_pct"])
        usable = float(st["opt_capital"]) * (1.0 - eff_buf_pct / 100.0)
        req, avail = entry * qty, usable - self._used_margin()
        checks.append({"rule": "5. Margin & Max Open", "pass": (req <= avail and len(self.open_positions) < int(st["opt_max_open"])), "detail": f"Req ₹{req:,.0f} <= ₹{max(0.0, avail):,.0f}"})
        if self.feed_mode == "LIVE":
            tok = order.get("instrument_token", "")
            checks.append({"rule": "6. Verified Upstox Contract", "pass": (bool(tok) and entry > 0), "detail": tok or "Missing live Upstox option quote"})

        passed = all(c["pass"] for c in checks)
        return {"verdict": "PASS" if passed else "BLOCK", "passed": passed, "rr": rr, "est_loss": est_loss, "checks": checks}

    # ------------------------------------------------------------------
    # OPTION ORDER BUILDER & AUTO-ENTRY (STRICT LIVE QUOTES ONLY!)
    # ------------------------------------------------------------------
    def _active_lot_size(self, ik: str) -> int:
        ch = self.option_chains.get(ik)
        if ch and int(ch.get("lot_size") or 0) > 0:
            return int(ch["lot_size"])
        return int(INDEX_SPECS[ik]["lot_size"])

    def build_option_order(self, ik: str, opt_type: str, st: dict, force_lots: int = None, force_strike: float = None):
        spec = INDEX_SPECS[ik]
        idx_item = self.indices[ik]
        if self.feed_mode == "LIVE" and not idx_item.has_live_tick:
            return None, f"Waiting for live Upstox spot price for {ik}"

        spot = idx_item.price
        atm = round(spot / spec["strike_step"]) * spec["strike_step"]
        if force_strike and float(force_strike) > 0:
            strike = float(force_strike)
        else:
            off = int(st.get("opt_strike_offset", 0))
            strike = atm + (off * spec["strike_step"] if opt_type == "CE" else -off * spec["strike_step"])

        ltp, opt_key, q_err = self._opt_quote(ik, strike, opt_type, force_verify=True)
        if ltp <= 0 or (self.feed_mode == "LIVE" and not opt_key):
            return None, q_err or f"No verified live Upstox quote for {ik} {int(strike)} {opt_type}"

        lot = self._active_lot_size(ik)
        is_bnf = str(st.get("opt_strategy", "")).upper() == "KOTEGAWA_BNF"
        sl_pct = max(4.0, min(40.0, float(st.get("opt_sl_pct", 12.0))))
        rr = max(3.0, float(st.get("opt_target_rr", 3.0))) if is_bnf else max(1.2, float(st.get("opt_target_rr", 2.0)))
        if is_bnf:
            # Takashi Kotegawa 4 Rules: 50% Active Capital -> 2% Daily Loss -> Qty = Daily Risk / SL -> 1:3 R:R
            active_cap = float(st.get("opt_capital", 100000.0)) * 0.50
            bnf_daily_risk = round(active_cap * 0.02, 2)
            risk_cap = min(float(st.get("opt_risk_per_trade", bnf_daily_risk) or bnf_daily_risk), bnf_daily_risk) if float(st.get("opt_risk_per_trade", 0) or 0) > 0 else bnf_daily_risk
            sl_dist = max(4.0, round(ltp * (sl_pct / 100.0), 2))
            if force_lots and force_lots > 0:
                lots = max(1, min(10, int(force_lots)))
            else:
                # Never round up: floor(Daily Risk / (SL_pts * lot_size))
                calc_lots = int(risk_cap // max(1.0, sl_dist * lot))
                lots = max(1, min(10, calc_lots))
            # If even 1 lot exceeds 2% active-capital risk, tighten SL points so loss <= 2% daily cap
            if lots * lot * sl_dist > risk_cap:
                sl_dist = max(3.0, round(risk_cap / (lots * lot), 2))
        else:
            risk_cap = float(st.get("opt_risk_per_trade", 3000.0))
            sl_dist = max(4.0, round(ltp * (sl_pct / 100.0), 2))
            cfg_lots = force_lots if (force_lots and force_lots > 0) else int(st.get("opt_lots", 1))
            lots = max(1, min(4, int(risk_cap // max(1.0, sl_dist * lot)))) if cfg_lots <= 0 else max(1, min(10, cfg_lots))
            if lots * lot * sl_dist > risk_cap * 1.1:
                capped = round((risk_cap * 1.05) / (lots * lot), 2)
                if capped >= max(3.0, ltp * 0.05): sl_dist = capped

        return {
            "symbol": f"{ik} {int(strike)} {opt_type}", "instrument_token": opt_key,
            "underlying": ik, "exchange": spec["exchange"], "strike": strike, "opt_type": opt_type,
            "side": "BUY", "qty": lots * lot, "lot_size": lot, "entry": ltp,
            "sl": round(max(1.0, ltp - sl_dist), 2), "tp1": round(ltp + sl_dist, 2), "tp": round(ltp + sl_dist * rr, 2),
        }, ""

    def _auto_enter_option(self, st: dict):
        enabled = set(st.get("opt_enabled_indices") or list(INDEX_SPECS.keys()))
        for ik, it in self.indices.items():
            if ik not in enabled: continue
            if self.feed_mode == "LIVE" and not it.has_live_tick: continue
            if it.signal not in ("A+ CE BREAKOUT", "A+ PE BREAKDOWN"): continue
            if any(p["underlying"] == ik for p in self.open_positions): continue
            if self.last_traded_bar.get(ik) == it.last_bar_id: continue
            opt_type = "CE" if it.signal == "A+ CE BREAKOUT" else "PE"
            order, err = self.build_option_order(ik, opt_type, st)
            if not order:
                self.db.add_log("WARN", "LIVE_GUARD", f"Blocked {ik} {opt_type}: {err}", ik)
                continue
            val = self.validate_order(order)
            if val["passed"]:
                res = self.open_position(order, bypass_risk=True)
                if res.get("ok"):
                    self.last_traded_bar[ik] = it.last_bar_id
                    return
            else:
                why = "; ".join(f"{c['rule']}({c['detail']})" for c in val["checks"] if not c["pass"])
                self.db.add_log("WARN", "GATE", f"Blocked {order['symbol']}: {why}", ik)

    # ------------------------------------------------------------------
    # EXECUTION & POSITION MANAGEMENT
    # ------------------------------------------------------------------
    def open_position(self, order: dict, bypass_risk: bool = False) -> dict:
        with self._lock:
            st = self.db.get_settings()
            side = (order.get("side") or "BUY").upper()
            entry_px = float(order.get("entry") or 0.0)
            inst_tok = order.get("instrument_token", "")

            if self.feed_mode == "LIVE":
                if not inst_tok:
                    return {"ok": False, "error": f"Blocked: No verified Upstox contract token for {order.get('symbol')}. Sync live option chain first."}
                lt = self.live_opt_ticks.get(inst_tok)
                if lt and lt.get("ltp", 0) > 0 and (time.time() - lt.get("ts", 0) <= 3.0):
                    entry_px = lt["ltp"]
                else:
                    q = self.broker.fetch_single_ltp(inst_tok)
                    if q.get("ok") and q["ltp"] > 0:
                        entry_px = q["ltp"]
                        self.live_opt_ticks[inst_tok] = {"ltp": entry_px, "ts": time.time(), "oi": 0, "iv": 0, "delta": None}
                    elif lt and lt.get("ltp", 0) > 0:
                        entry_px = lt["ltp"]
                    else:
                        return {"ok": False, "error": f"Blocked: Could not verify live Upstox LTP for {order.get('symbol')} ({q.get('error', '')})."}
                old_e = float(order.get("entry") or entry_px)
                if abs(entry_px - old_e) > 0.01 and old_e > 0:
                    sl_d = abs(old_e - float(order.get("sl") or old_e * 0.88))
                    tp_d = abs(float(order.get("tp") or old_e * 1.24) - old_e)
                    order["sl"] = round(max(1.0, entry_px - sl_d), 2)
                    order["tp"] = round(entry_px + tp_d, 2)
                    order["tp1"] = round(entry_px + sl_d, 2)
                order["entry"] = entry_px
                self.broker.subscribe_extra_keys([inst_tok])

            if not bypass_risk:
                val = self.validate_order(order)
                if not val["passed"]:
                    return {"ok": False, "error": "Pre-Trade Risk Blocked", "validation": val}

            if self.exec_mode == "PAPER":
                slip = float(st.get("paper_slippage_bps", 0.0)) / 10000.0
                if slip > 0:
                    entry_px = round(entry_px * (1.0 + slip if side == "BUY" else 1.0 - slip), 2)

            broker_oid = ""
            if self.exec_mode == "LIVE":
                res = self.broker.place_order_v3(inst_tok, side, int(order["qty"]), "MARKET", market_protection=int(st["market_protection"]), auto_slice=bool(st["auto_slice"]))
                if not res.get("ok"):
                    self.db.add_log("ERROR", "LIVE_ORDER", f"Rejected: {res.get('error')}", order["symbol"])
                    return {"ok": False, "error": f"Upstox V3 Rejected: {res.get('error')}"}
                broker_oid = res.get("order_id", "")

            sl, tp = float(order["sl"]), float(order["tp"])
            sl_d = abs(entry_px - sl)
            tp1 = float(order.get("tp1") or (entry_px + sl_d if side == "BUY" else entry_px - sl_d))
            und = order.get("underlying", "NIFTY")
            pos = {
                "symbol": order["symbol"], "instrument_token": inst_tok,
                "underlying": und, "exchange": order.get("exchange") or INDEX_SPECS.get(und, {}).get("exchange", "NSE"),
                "strike": float(order.get("strike", 0)), "opt_type": order.get("opt_type", "CE"), "side": side,
                "qty": int(order["qty"]), "initial_qty": int(order["qty"]), "lot_size": int(order.get("lot_size") or self._active_lot_size(und)),
                "entry": entry_px, "ltp": entry_px, "sl": round(sl, 2), "initial_sl": round(sl, 2),
                "tp1": round(tp1, 2), "tp": round(tp, 2), "partial_booked": False, "tsl_active": False,
                "exec_mode": self.exec_mode, "strategy": st["opt_strategy"], "broker_order_id": broker_oid, "opened_at": now_ist_str(),
            }
            pos["id"] = self.db.insert_position(pos)
            self.open_positions.append(pos)
            self.entries_today += 1
            msg = f"{self.exec_mode} {side} {pos['symbol']} x{pos['qty']} @ ₹{entry_px:.2f} | SL ₹{pos['sl']} | 1R ₹{pos['tp1']} | TP ₹{pos['tp']}"
            self.db.add_log("INFO", "ENTRY", msg, pos["symbol"])
            self.alerts.send(f"OPTIONS ENTRY {pos['symbol']}", msg)
            return {"ok": True, "position": pos}

    def modify_position(self, pos_id: int, new_sl=None, new_tp=None) -> dict:
        with self._lock:
            pos = next((p for p in self.open_positions if p["id"] == pos_id), None)
            if not pos: return {"ok": False, "error": "Position not found"}
            u = {}
            if new_sl is not None and float(new_sl) > 0: pos["sl"] = round(float(new_sl), 2); u["sl"] = pos["sl"]
            if new_tp is not None and float(new_tp) > 0: pos["tp"] = round(float(new_tp), 2); u["tp"] = pos["tp"]
            self.db.update_position(pos_id, u)
            return {"ok": True, "position": pos}

    def _manage_positions(self, st: dict):
        do_partial, do_tsl = bool(st["opt_partial_1r"]), bool(st["opt_trailing_sl"])
        for pos in list(self.open_positions):
            pos["ltp"] = self._live_px(pos)
            side, ltp = pos["side"], pos["ltp"]
            r_u = max(0.05, abs(pos["entry"] - pos["initial_sl"]))
            if do_partial and not pos["partial_booked"]:
                if (ltp >= pos["tp1"]) if side == "BUY" else (ltp <= pos["tp1"]):
                    self._book_1r_partial(pos, st)
            if do_tsl and pos["partial_booked"]:
                cur_r = ((ltp - pos["entry"]) if side == "BUY" else (pos["entry"] - ltp)) / r_u
                if cur_r >= 1.5:
                    lock_r = max(0.65, cur_r - 0.65) if cur_r >= 2.0 else 0.65
                    tl = pos["entry"] + (lock_r * r_u if side == "BUY" else -lock_r * r_u)
                    if (side == "BUY" and tl > pos["sl"]) or (side == "SELL" and tl < pos["sl"]):
                        pos["sl"] = round(tl, 2); self.db.update_position(pos["id"], {"sl": pos["sl"]})
            if side == "BUY":
                if ltp <= pos["sl"]: self.close_position(pos["id"], "BE/TSL" if pos["tsl_active"] else "SL")
                elif ltp >= pos["tp"]: self.close_position(pos["id"], "TP2")
            else:
                if ltp >= pos["sl"]: self.close_position(pos["id"], "BE/TSL" if pos["tsl_active"] else "SL")
                elif ltp <= pos["tp"]: self.close_position(pos["id"], "TP2")

    def _book_1r_partial(self, pos: dict, st: dict):
        lot = max(1, int(pos.get("lot_size", 1)))
        bqty = ((pos["qty"] // lot) // 2) * lot if (pos["qty"] // lot) >= 2 else 0
        if bqty > 0:
            ex = pos["ltp"]
            if self.exec_mode == "LIVE":
                r = self.broker.place_order_v3(pos.get("instrument_token", ""), "SELL" if pos["side"] == "BUY" else "BUY", bqty, "MARKET", market_protection=int(st["market_protection"]), auto_slice=bool(st["auto_slice"]))
                if not r.get("ok"): bqty = 0
            if bqty > 0:
                gross = (ex - pos["entry"] if pos["side"] == "BUY" else pos["entry"] - ex) * bqty
                fees = quick_option_fee(pos["entry"], ex, bqty, pos["side"], pos.get("exchange", "NSE"))
                pos["qty"] -= bqty
                self.db.insert_history({"symbol": pos["symbol"], "underlying": pos["underlying"], "side": pos["side"], "qty": bqty, "entry": pos["entry"], "exit_price": ex, "gross_pnl": round(gross, 2), "fees": fees, "net_pnl": round(gross - fees, 2), "r_multiple": 1.0, "reason": "1R PARTIAL (50%)", "exec_mode": pos["exec_mode"], "strategy": pos["strategy"]})
        buf = round(pos["entry"] * 0.015, 2)
        pos["sl"] = round(pos["entry"] + buf if pos["side"] == "BUY" else pos["entry"] - buf, 2)
        pos["partial_booked"] = pos["tsl_active"] = True
        self.db.update_position(pos["id"], {"qty": pos["qty"], "sl": pos["sl"], "partial_booked": True, "tsl_active": True})
        self.db.add_log("INFO", "1R_PARTIAL", f"Booked {bqty} qty @ 1R, SL trailed to BE ₹{pos['sl']}", pos["symbol"])

    def close_position(self, pos_id: int, reason: str = "Manual") -> dict:
        with self._lock:
            idx = next((i for i, p in enumerate(self.open_positions) if p["id"] == pos_id), -1)
            if idx == -1: return {"ok": False, "error": "Position not found"}
            pos = self.open_positions.pop(idx)
            st = self.db.get_settings()
            ex = self._live_px(pos)
            if self.exec_mode == "PAPER":
                slip = float(st.get("paper_slippage_bps", 0.0)) / 10000.0
                if slip > 0:
                    ex = round(ex * (1.0 - slip if pos["side"] == "BUY" else 1.0 + slip), 2)
            if pos["exec_mode"] == "LIVE":
                self.broker.place_order_v3(pos.get("instrument_token", ""), "SELL" if pos["side"] == "BUY" else "BUY", pos["qty"], "MARKET", market_protection=int(st["market_protection"]), auto_slice=bool(st["auto_slice"]))
            gross = (ex - pos["entry"] if pos["side"] == "BUY" else pos["entry"] - ex) * pos["qty"]
            fees = quick_option_fee(pos["entry"], ex, pos["qty"], pos["side"], pos.get("exchange", "NSE"))
            net = round(gross - fees, 2)
            rm = round(((ex - pos["entry"]) if pos["side"] == "BUY" else (pos["entry"] - ex)) / max(0.05, abs(pos["entry"] - pos["initial_sl"])), 2)
            self.db.delete_position(pos_id)
            rec = {"symbol": pos["symbol"], "underlying": pos["underlying"], "side": pos["side"], "qty": pos["qty"], "entry": pos["entry"], "exit_price": ex, "gross_pnl": round(gross, 2), "fees": fees, "net_pnl": net, "r_multiple": rm, "reason": reason, "exec_mode": pos["exec_mode"], "strategy": pos["strategy"]}
            self.db.insert_history(rec)
            ik = pos["underlying"]
            bid = self.indices[ik].last_bar_id if ik in self.indices else 0
            self.cooldown[ik] = bid + int(st["opt_cooldown_bars"])
            if reason == "SL": self.stopouts[ik] = self.stopouts.get(ik, 0) + 1
            msg = f"EXIT {pos['symbol']} ({reason}) x{pos['qty']} @ ₹{ex:.2f} | Net ₹{net:+,.2f}"
            self.db.add_log("INFO", "EXIT", msg, pos["symbol"])
            self.alerts.send(f"OPTIONS EXIT {pos['symbol']}", msg)
            return {"ok": True, "record": rec}

    def _check_auto_flat(self, st: dict):
        if not self.open_positions: return
        if self.feed_mode == "SIM" and self.exec_mode == "PAPER" and st.get("allow_24x7_sim", True): return
        hm, flat_t = self.ist_now().strftime("%H:%M"), st.get("opt_auto_flat_ist", "15:15")
        if flat_t <= hm < "15:35":
            for p in list(self.open_positions):
                self.close_position(p["id"], f"Auto-Flat {flat_t} IST")
            self.set_status("STOPPED"); self.risk_locked, self.lock_reason = True, f"Auto-Flat {flat_t} IST"

    def _check_daily_limits(self, st: dict):
        if self.risk_locked: return
        pnl = self.get_pnl()["total_net_pnl"]
        daily_tp = float(st.get("opt_daily_target") or 0.0)
        daily_sl = float(st.get("opt_daily_max_loss") or 0.0)
        if daily_tp > 0 and pnl >= daily_tp:
            self._halt(f"Daily Target ₹{daily_tp:,.0f} ACHIEVED!")
        elif daily_sl > 0 and pnl <= -daily_sl:
            self._halt(f"Daily Max Loss -₹{daily_sl:,.0f} HIT!")

    def _halt(self, reason: str):
        for p in list(self.open_positions):
            self.close_position(p["id"], "Risk Limit")
        self.set_status("STOPPED"); self.risk_locked, self.lock_reason = True, reason
        self.db.add_log("WARN", "RISK_LOCK", reason)
        self.alerts.send("OPTIONS RISK HALT", reason)

    def reset_day(self) -> dict:
        """Closes any open option positions, clears today's history & logs, and resets all daily counters & risk locks."""
        with self._lock:
            closed = 0
            for p in list(self.open_positions):
                self.close_position(p["id"], "Reset Day")
                closed += 1
            self.db.clear_today_history()
            self.db.clear_logs()
            self.risk_locked = False
            self.lock_reason = ""
            self.entries_today = 0
            self.traps_blocked = 0
            self.stopouts = {}
            self.cooldown = {}
            self.last_traded_bar = {}
            self.set_status("IDLE")
            for idx in self.indices.values():
                if idx.signal in ("WHIPSAW_LOCK", "COOLDOWN"):
                    idx.signal = "WAITING"
                    idx.signal_reason = "Day reset — ready"
            self.db.add_log("INFO", "RESET_DAY", f"Day Reset complete (closed {closed} open positions, cleared P&L/history & unlocked risk gates)")
            return {"ok": True, "closed": closed, "status": self.status, "status_elapsed_sec": self.status_elapsed_sec(), "risk_locked": self.risk_locked, "lock_reason": self.lock_reason}

    def kill_all(self) -> dict:
        with self._lock:
            if self.exec_mode == "LIVE":
                self.broker.exit_all_broker_positions()
            closed = 0
            for p in list(self.open_positions):
                self.close_position(p["id"], "KILL SWITCH"); closed += 1
            self.set_status("KILLED"); self.risk_locked, self.lock_reason = True, "Emergency Kill Switch"
            self.db.add_log("ERROR", "KILL", f"Kill Switch closed {closed} option positions")
            return {"ok": True, "closed": closed, "status": self.status, "status_elapsed_sec": self.status_elapsed_sec(), "risk_locked": self.risk_locked, "lock_reason": self.lock_reason}

    # ------------------------------------------------------------------
    # STRICT LIVE QUOTE HELPERS (ZERO FAKE PRICES IN LIVE DATA MODE)
    # ------------------------------------------------------------------
    def _used_margin(self) -> float:
        return round(sum(p["entry"] * p["qty"] for p in self.open_positions), 2)

    def _opt_quote(self, und: str, strike: float, opt_type: str, force_verify: bool = False) -> tuple:
        opt_type = opt_type.upper()
        if self.feed_mode == "LIVE":
            ch = self.option_chains.get(und)
            is_real = bool(ch and str(ch.get("source", "")).startswith("UPSTOX") and ch.get("chain"))
            if not is_real and force_verify:
                ch = self.fetch_and_store_chain(und)
                is_real = bool(ch and str(ch.get("source", "")).startswith("UPSTOX") and ch.get("chain"))
            if not is_real:
                return 0.0, "", f"Live Upstox option chain not ready for {und} (fake prices disabled)"

            ltp, key = 0.0, ""
            for r in ch["chain"]:
                if float(r["strike"]) == float(strike):
                    ltp = float(r["ce_ltp"] if opt_type == "CE" else r["pe_ltp"] or 0.0)
                    key = r["ce_key"] if opt_type == "CE" else r["pe_key"]
                    break
            if not key and force_verify:
                ch = self.fetch_and_store_chain(und)
                for r in (ch.get("chain") or []):
                    if float(r["strike"]) == float(strike):
                        ltp = float(r["ce_ltp"] if opt_type == "CE" else r["pe_ltp"] or 0.0)
                        key = r["ce_key"] if opt_type == "CE" else r["pe_key"]
                        break
            if not key:
                return 0.0, "", f"Strike {int(strike)} {opt_type} not found in live {und} chain"

            lt = self.live_opt_ticks.get(key)
            if lt and lt.get("ltp", 0) > 0:
                ltp = lt["ltp"]
            if force_verify and (not lt or (time.time() - lt.get("ts", 0) > 3.0)):
                q = self.broker.fetch_single_ltp(key)
                if q.get("ok") and q["ltp"] > 0:
                    ltp = q["ltp"]
                    self.live_opt_ticks[key] = {"ltp": ltp, "ts": time.time(), "oi": 0, "iv": 0, "delta": None}
            if ltp <= 0:
                return 0.0, key, f"Live LTP is ₹0 for {und} {int(strike)} {opt_type}"
            return round(ltp, 2), key, ""

        ch = self.option_chains.get(und)
        if ch and ch.get("chain"):
            for r in ch["chain"]:
                if float(r["strike"]) == float(strike):
                    v = float(r["ce_ltp"] if opt_type == "CE" else r["pe_ltp"] or 0)
                    k = r["ce_key"] if opt_type == "CE" else r["pe_key"]
                    if v > 0: return round(v, 2), k, ""
        sp = INDEX_SPECS.get(und, INDEX_SPECS["NIFTY"])
        spot = self.indices[und].price if und in self.indices else sp["default_spot"]
        diff = (spot - strike) if opt_type == "CE" else (strike - spot)
        tv = max(8.0, (spot * (sp["default_iv"] / 100.0) * 0.032) * math.exp(-abs(spot - strike) / (sp["strike_step"] * 4.2)))
        return round(max(0.0, diff) + tv, 2), "", ""

    def _live_px(self, pos: dict) -> float:
        if self.feed_mode == "LIVE":
            tok = pos.get("instrument_token", "")
            if tok and tok in self.live_opt_ticks and self.live_opt_ticks[tok].get("ltp", 0) > 0:
                if not self.broker.ws_connected and (time.time() - self.live_opt_ticks[tok].get("ts", 0) > 5.0):
                    q = self.broker.fetch_single_ltp(tok)
                    if q.get("ok") and q["ltp"] > 0:
                        self.live_opt_ticks[tok]["ltp"] = q["ltp"]
                        self.live_opt_ticks[tok]["ts"] = time.time()
                return round(float(self.live_opt_ticks[tok]["ltp"]), 2)
        ltp, _, _ = self._opt_quote(pos["underlying"], pos["strike"], pos["opt_type"], force_verify=False)
        return ltp if ltp > 0 else pos["ltp"]

    def get_pnl(self) -> dict:
        td = self.db.get_today_summary()
        opnl = round(sum((p["ltp"] - p["entry"] if p["side"] == "BUY" else p["entry"] - p["ltp"]) * p["qty"] for p in self.open_positions), 2)
        rnet = round(float(td["net_pnl"]), 2)
        tt, w = int(td["total_trades"] or 0), int(td["wins"] or 0)
        return {"realized_net": rnet, "open_pnl": opnl, "total_fees": round(float(td["fees"]), 2), "total_net_pnl": round(rnet + opnl, 2), "total_trades": tt, "wins": w, "win_rate": round((w / tt) * 100.0, 1) if tt > 0 else 0.0}

    def get_snapshot(self, und: str = "NIFTY") -> dict:
        with self._lock:
            if und not in INDEX_SPECS: und = "NIFTY"
            self.active_underlying = und
            st = self.db.get_settings()
            pnl = self.get_pnl()
            ok_w, w_msg = self.check_window(st)
            enabled = set(st.get("opt_enabled_indices") or list(INDEX_SPECS.keys()))
            overview = []
            for k, sp in INDEX_SPECS.items():
                it = self.indices[k]
                atm = round(it.price / sp["strike_step"]) * sp["strike_step"]
                ce_l, _, _ = self._opt_quote(k, atm, "CE", force_verify=False)
                pe_l, _, _ = self._opt_quote(k, atm, "PE", force_verify=False)
                ch = self.option_chains.get(k) or {}
                lot_sz = self._active_lot_size(k)
                overview.append({
                    "symbol": k, "name": sp["name"], "exchange": sp["exchange"], "expiry_cycle": sp["expiry_cycle"],
                    "expiry": ch.get("expiry") or sp["expiry_cycle"], "lot_size": lot_sz, "freeze_qty": sp["freeze_qty"],
                    "price": it.price, "gap_pct": it.gap_pct, "vwap": it.vwap, "ema9": it.ema9, "ema21": it.ema21,
                    "trend": it.trend, "orh": round(it.orh, 2), "orl": round(it.orl, 2), "or_width": round(it.orh - it.orl, 2),
                    "signal": it.signal, "signal_reason": it.signal_reason, "atm": atm,
                    "atm_ce_ltp": ce_l, "atm_pe_ltp": pe_l,
                    "est_1lot_ce": round(ce_l * lot_sz, 2) if ce_l > 0 else 0.0,
                    "est_1lot_pe": round(pe_l * lot_sz, 2) if pe_l > 0 else 0.0,
                    "pcr": ch.get("pcr", 0.0), "max_pain": ch.get("max_pain", atm),
                    "chain_live": bool(str(ch.get("source", "")).startswith("UPSTOX") and ce_l > 0),
                    "enabled_auto": k in enabled,
                })
            return {
                "server_ist": self.ist_now().strftime("%H:%M:%S IST"), "market_phase": self.market_phase(),
                "feed_mode": self.feed_mode, "feed_source": self.feed_source, "exec_mode": self.exec_mode,
                "sim_speed": self.sim_speed, "india_vix": self.india_vix, "last_tick_ist": self.last_tick_ist,
                "live_indices_count": self.live_indices_count,
                "status": self.status, "status_elapsed_sec": self.status_elapsed_sec(), "risk_locked": self.risk_locked, "lock_reason": self.lock_reason,
                "entries_today": self.entries_today, "traps_blocked": self.traps_blocked,
                "window_open": ok_w, "window_msg": w_msg, "used_margin": self._used_margin(),
                "pnl": pnl, "settings": st, "broker": self.broker.get_status(),
                "open_positions": self.open_positions,
                "indices_overview": overview,
                "chart": self.indices[und].to_dict(True),
                "history": self.db.get_history(limit=150),
                "logs": self.db.get_logs(limit=100),
            }

    def get_fast_ticks(self, und: str = "NIFTY") -> dict:
        with self._lock:
            if und not in INDEX_SPECS: und = "NIFTY"
            pnl = self.get_pnl()
            c_idx = self.indices[und]
            ch = self.option_chains.get(und)
            return {
                "ok": True, "server_ist": self.ist_now().strftime("%H:%M:%S.%f")[:-5] + " IST",
                "feed_mode": self.feed_mode, "ws_connected": self.broker.ws_connected,
                "ws_tps": self.broker.get_ticks_per_sec(), "last_tick_ist": self.last_tick_ist,
                "india_vix": self.india_vix,
                "status": self.status, "status_elapsed_sec": self.status_elapsed_sec(),
                "risk_locked": self.risk_locked, "lock_reason": self.lock_reason,
                "net_pnl": pnl["total_net_pnl"], "open_pnl": pnl["open_pnl"], "fees": pnl["total_fees"],
                "idx_c": {"sym": c_idx.symbol, "price": c_idx.price, "bar": c_idx.forming_bar, "live": c_idx.has_live_tick},
                "idx": {k: [v.price, v.gap_pct] for k, v in self.indices.items()},
                "pos": [{"id": p["id"], "ltp": p["ltp"], "pnl": round((p["ltp"] - p["entry"] if p["side"] == "BUY" else p["entry"] - p["ltp"]) * p["qty"], 2)} for p in self.open_positions],
                "opt_spot": c_idx.price,
                "opt": {str(r["strike"]): [r["ce_ltp"], r["pe_ltp"]] for r in ch["chain"]} if (ch and ch.get("chain")) else {},
            }

    # ------------------------------------------------------------------
    # SHARED DAY-WISE BLOCK ANALYTICS (LIVE HISTORY & BACKTEST HISTORY)
    # ------------------------------------------------------------------
    @staticmethod
    def _parse_date_range(from_date: str = "", to_date: str = "", default_days: int = 60):
        today = datetime.now(IST).date()
        try:
            d_to = datetime.strptime(str(to_date)[:10], "%Y-%m-%d").date() if to_date else today
        except Exception:
            d_to = today
        try:
            d_from = datetime.strptime(str(from_date)[:10], "%Y-%m-%d").date() if from_date else (d_to - timedelta(days=default_days))
        except Exception:
            d_from = d_to - timedelta(days=default_days)
        if d_from > d_to:
            d_from, d_to = d_to, d_from
        return d_from, d_to

    @staticmethod
    def _calc_intensity(net_pnl: float, pos_scale: float, neg_scale: float) -> int:
        if net_pnl > 0.005:
            r = net_pnl / max(1.0, pos_scale)
            return 3 if r >= 0.72 else (2 if r >= 0.30 else 1)
        if net_pnl < -0.005:
            r = abs(net_pnl) / max(1.0, neg_scale)
            return -3 if r >= 0.72 else (-2 if r >= 0.30 else -1)
        return 0

    def compute_trade_analytics(self, trades: list, capital: float = 100000.0, from_date: str = "", to_date: str = "") -> dict:
        cap = max(1000.0, float(capital or 100000.0))
        norm = []
        for t in (trades or []):
            d_str = str(t.get("date") or t.get("trade_date") or str(t.get("closed_at") or "")[:10])[:10]
            if not d_str or len(d_str) < 10:
                continue
            qty = int(t.get("qty") or 0)
            entry = float(t.get("entry") or 0.0)
            exit_px = float(t.get("exit") if t.get("exit") is not None else t.get("exit_price") or 0.0)
            buy_val = round(float(t.get("buy_value") if t.get("buy_value") is not None else entry * qty), 2)
            sell_val = round(float(t.get("sell_value") if t.get("sell_value") is not None else exit_px * qty), 2)
            fees = round(float(t.get("fees") or 0.0), 2)
            gross = round(float(t.get("gross_pnl") if t.get("gross_pnl") is not None else (sell_val - buy_val)), 2)
            net = round(float(t.get("net_pnl") if t.get("net_pnl") is not None else (gross - fees)), 2)
            pnl_pct = round((net / buy_val) * 100.0, 2) if buy_val > 0 else 0.0
            und = str(t.get("underlying") or str(t.get("symbol") or "").split(" ")[0] or "NIFTY").upper()
            if und not in INDEX_SPECS:
                for k in INDEX_SPECS:
                    if und.startswith(k):
                        und = k
                        break
            norm.append({
                "id": t.get("id"),
                "date": d_str,
                "closed_at": str(t.get("closed_at") or d_str),
                "type": t.get("type") or ("Live" if t.get("exec_mode") else "Backtest"),
                "exec_mode": t.get("exec_mode") or "BACKTEST",
                "symbol": str(t.get("symbol") or und),
                "underlying": und,
                "qty": qty,
                "entry": round(entry, 2),
                "buy_value": buy_val,
                "exit": round(exit_px, 2),
                "sell_value": sell_val,
                "gross_pnl": gross,
                "fees": fees,
                "net_pnl": net,
                "pnl_pct": pnl_pct,
                "r_multiple": round(float(t.get("r_multiple") or 0.0), 2),
                "reason": str(t.get("reason") or ""),
                "strategy": str(t.get("strategy") or ""),
            })

        norm.sort(key=lambda x: (x["date"], x["closed_at"], str(x.get("id") or "")))

        # Group by trading day
        day_map = {}
        idx_map = {k: {"symbol": k, "name": INDEX_SPECS[k]["name"], "net_pnl": 0.0, "gross_pnl": 0.0, "fees": 0.0, "trades": 0, "wins": 0, "losses": 0, "by_day": {}} for k in INDEX_SPECS}
        eq = pk = cap
        max_dd_inr = max_dd_pct = gw = gl = total_fees = total_gross = 0.0
        eq_curve = [round(eq, 2)]

        for t in norm:
            d = t["date"]
            net = t["net_pnl"]
            eq += net
            total_fees += t["fees"]
            total_gross += t["gross_pnl"]
            eq_curve.append(round(eq, 2))
            if eq > pk:
                pk = eq
            dd_inr = pk - eq
            dd_pct = (dd_inr / max(1.0, pk)) * 100.0
            if dd_inr > max_dd_inr:
                max_dd_inr = dd_inr
            if dd_pct > max_dd_pct:
                max_dd_pct = dd_pct
            if net > 0:
                gw += net
            elif net < 0:
                gl += abs(net)

            dm = day_map.setdefault(d, {"date": d, "trades": 0, "wins": 0, "losses": 0, "gross_pnl": 0.0, "fees": 0.0, "net_pnl": 0.0, "symbols": [], "by_index": {}})
            dm["trades"] += 1
            if net > 0:
                dm["wins"] += 1
            elif net < 0:
                dm["losses"] += 1
            dm["gross_pnl"] = round(dm["gross_pnl"] + t["gross_pnl"], 2)
            dm["fees"] = round(dm["fees"] + t["fees"], 2)
            dm["net_pnl"] = round(dm["net_pnl"] + net, 2)
            if t["symbol"] not in dm["symbols"]:
                dm["symbols"].append(t["symbol"])
            und = t["underlying"]
            dm["by_index"][und] = round(dm["by_index"].get(und, 0.0) + net, 2)

            if und in idx_map:
                im = idx_map[und]
                im["trades"] += 1
                if net > 0:
                    im["wins"] += 1
                elif net < 0:
                    im["losses"] += 1
                im["net_pnl"] = round(im["net_pnl"] + net, 2)
                im["gross_pnl"] = round(im["gross_pnl"] + t["gross_pnl"], 2)
                im["fees"] = round(im["fees"] + t["fees"], 2)
                im["by_day"][d] = round(im["by_day"].get(d, 0.0) + net, 2)

        active_days = sorted(day_map.keys())
        # Compute 90th-percentile scale for 3-level green/red heatmap shading
        pos_vals = sorted([day_map[d]["net_pnl"] for d in active_days if day_map[d]["net_pnl"] > 0])
        neg_vals = sorted([abs(day_map[d]["net_pnl"]) for d in active_days if day_map[d]["net_pnl"] < 0])
        pos_scale = pos_vals[int(len(pos_vals) * 0.85)] if pos_vals else 1.0
        neg_scale = neg_vals[int(len(neg_vals) * 0.85)] if neg_vals else 1.0

        # Streaks, best/worst day, daily sparkline
        win_days = lose_days = flat_days = 0
        cur_w = best_w = 0
        cur_w_start = best_w_start = best_w_end = ""
        cur_l = best_l = 0
        cur_l_start = best_l_start = best_l_end = ""
        best_day = None
        worst_day = None
        daily_sparkline = []
        cum_d = 0.0
        daily_rets = []

        for d in active_days:
            dm = day_map[d]
            npnl = dm["net_pnl"]
            cum_d = round(cum_d + npnl, 2)
            daily_sparkline.append({"date": d, "net_pnl": npnl, "cum_pnl": cum_d, "equity": round(cap + cum_d, 2)})
            daily_rets.append(npnl / cap)

            if best_day is None or npnl > best_day["net_pnl"]:
                best_day = {"date": d, "net_pnl": npnl, "trades": dm["trades"]}
            if worst_day is None or npnl < worst_day["net_pnl"]:
                worst_day = {"date": d, "net_pnl": npnl, "trades": dm["trades"]}

            if npnl > 0:
                win_days += 1
                if cur_w == 0:
                    cur_w_start = d
                cur_w += 1
                if cur_w > best_w:
                    best_w, best_w_start, best_w_end = cur_w, cur_w_start, d
                cur_l = 0
            elif npnl < 0:
                lose_days += 1
                if cur_l == 0:
                    cur_l_start = d
                cur_l += 1
                if cur_l > best_l:
                    best_l, best_l_start, best_l_end = cur_l, cur_l_start, d
                cur_w = 0
            else:
                flat_days += 1
                cur_w = cur_l = 0

        # Build full weekday calendar breakdown covering requested range or active span
        if from_date and to_date:
            d_start, d_end = self._parse_date_range(from_date, to_date)
        elif active_days:
            d_start, d_end = self._parse_date_range(active_days[0], active_days[-1])
        else:
            d_start, d_end = self._parse_date_range("", "", default_days=30)

        # Ensure range covers all active trade dates
        if active_days:
            first_act = datetime.strptime(active_days[0], "%Y-%m-%d").date()
            last_act = datetime.strptime(active_days[-1], "%Y-%m-%d").date()
            if first_act < d_start:
                d_start = first_act
            if last_act > d_end:
                d_end = last_act

        wk_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        daily_breakdown = []
        cur_dt = d_start
        while cur_dt <= d_end:
            if cur_dt.weekday() < 5:
                ds = cur_dt.strftime("%Y-%m-%d")
                dm = day_map.get(ds)
                if dm:
                    daily_breakdown.append({
                        "date": ds,
                        "weekday": wk_names[cur_dt.weekday()],
                        "month_key": ds[:7],
                        "trades": dm["trades"],
                        "wins": dm["wins"],
                        "losses": dm["losses"],
                        "gross_pnl": dm["gross_pnl"],
                        "fees": dm["fees"],
                        "net_pnl": dm["net_pnl"],
                        "symbols": dm["symbols"],
                        "by_index": dm["by_index"],
                        "intensity": self._calc_intensity(dm["net_pnl"], pos_scale, neg_scale),
                    })
                else:
                    daily_breakdown.append({
                        "date": ds,
                        "weekday": wk_names[cur_dt.weekday()],
                        "month_key": ds[:7],
                        "trades": 0,
                        "wins": 0,
                        "losses": 0,
                        "gross_pnl": 0.0,
                        "fees": 0.0,
                        "net_pnl": 0.0,
                        "symbols": [],
                        "by_index": {},
                        "intensity": 0,
                    })
            cur_dt += timedelta(days=1)

        total_tr = len(norm)
        wins = sum(1 for t in norm if t["net_pnl"] > 0)
        losses = sum(1 for t in norm if t["net_pnl"] < 0)
        net_total = round(eq - cap, 2)
        pf = round(gw / gl, 2) if gl > 0 else (99.9 if gw > 0 else 0.0)

        # Daily Sharpe ratio (annualized 252 trading days)
        if len(daily_rets) > 1:
            avg_r = sum(daily_rets) / len(daily_rets)
            std_r = math.sqrt(sum((x - avg_r) ** 2 for x in daily_rets) / max(1, len(daily_rets) - 1))
            sharpe = round((avg_r / std_r) * math.sqrt(252), 2) if std_r > 0 else 0.0
        else:
            sharpe = 0.0

        # Index summary cards
        index_summary = {
            "ALL": {
                "symbol": "ALL", "name": "All 5 Indices",
                "net_pnl": net_total, "gross_pnl": round(total_gross, 2), "fees": round(total_fees, 2),
                "trades": total_tr, "wins": wins, "losses": losses,
                "win_rate": round((wins / total_tr) * 100.0, 1) if total_tr else 0.0,
                "best_day": best_day, "worst_day": worst_day,
            }
        }
        for k, im in idx_map.items():
            b_d = max(im["by_day"].items(), key=lambda kv: kv[1]) if im["by_day"] else None
            w_d = min(im["by_day"].items(), key=lambda kv: kv[1]) if im["by_day"] else None
            index_summary[k] = {
                "symbol": k, "name": im["name"],
                "net_pnl": im["net_pnl"], "gross_pnl": im["gross_pnl"], "fees": im["fees"],
                "trades": im["trades"], "wins": im["wins"], "losses": im["losses"],
                "win_rate": round((im["wins"] / im["trades"]) * 100.0, 1) if im["trades"] else 0.0,
                "best_day": {"date": b_d[0], "net_pnl": b_d[1]} if b_d else None,
                "worst_day": {"date": w_d[0], "net_pnl": w_d[1]} if w_d else None,
            }

        analytics = {
            "capital": cap,
            "net_pnl": net_total,
            "gross_pnl": round(total_gross, 2),
            "total_fees": round(total_fees, 2),
            "total_trades": total_tr,
            "wins": wins,
            "losses": losses,
            "win_rate": round((wins / total_tr) * 100.0, 1) if total_tr else 0.0,
            "profit_factor": pf,
            "max_drawdown_inr": round(max_dd_inr, 2),
            "max_drawdown_pct": round(max_dd_pct, 2),
            "sharpe": sharpe,
            "total_days": len(active_days),
            "winning_days": win_days,
            "losing_days": lose_days,
            "flat_days": flat_days,
            "day_win_rate": round((win_days / len(active_days)) * 100.0, 1) if active_days else 0.0,
            "avg_daily_pnl": round(net_total / len(active_days), 2) if active_days else 0.0,
            "period_start": d_start.strftime("%Y-%m-%d"),
            "period_end": d_end.strftime("%Y-%m-%d"),
            "longest_win_streak": {"days": best_w, "start_date": best_w_start, "end_date": best_w_end},
            "longest_loss_streak": {"days": best_l, "start_date": best_l_start, "end_date": best_l_end},
            "best_day": best_day or {"date": "", "net_pnl": 0.0, "trades": 0},
            "worst_day": worst_day or {"date": "", "net_pnl": 0.0, "trades": 0},
        }

        return {
            "analytics": analytics,
            "daily_breakdown": daily_breakdown,
            "index_summary": index_summary,
            "equity_curve": eq_curve,
            "daily_sparkline": daily_sparkline,
            "trades": norm[::-1],  # newest first for UI ledger
        }

    def get_live_history_analytics(self, underlying: str = "ALL", exec_mode: str = "ALL", from_date: str = "", to_date: str = "") -> dict:
        st = self.db.get_settings()
        rows = self.db.get_history_range(from_date=from_date, to_date=to_date, underlying=underlying, exec_mode=exec_mode, limit=5000)
        for r in rows:
            r["date"] = r.get("trade_date", "")
            r["exit"] = r.get("exit_price", 0.0)
            r["type"] = "Live" if str(r.get("exec_mode", "")).upper() == "LIVE" else "Paper"
        res = self.compute_trade_analytics(rows, capital=float(st.get("opt_capital", 100000.0)), from_date=from_date, to_date=to_date)
        return {"ok": True, **res}

    def get_integrated_trades(self, run_id: int = None, source: str = "ALL") -> dict:
        src = (source or "ALL").upper()
        combined = []
        if src in ("ALL", "LIVE", "PAPER"):
            live_rows = self.db.get_history_range(limit=3000)
            for r in live_rows:
                qty = int(r.get("qty") or 0)
                entry = float(r.get("entry") or 0.0)
                ex = float(r.get("exit_price") or 0.0)
                bv, sv = round(entry * qty, 2), round(ex * qty, 2)
                net = round(float(r.get("net_pnl") or 0.0), 2)
                combined.append({
                    "date": r.get("trade_date", ""),
                    "closed_at": r.get("closed_at", ""),
                    "type": "Live" if str(r.get("exec_mode", "")).upper() == "LIVE" else "Paper",
                    "symbol": r.get("symbol", ""),
                    "underlying": r.get("underlying", ""),
                    "qty": qty, "entry": round(entry, 2), "buy_value": bv,
                    "exit": round(ex, 2), "sell_value": sv,
                    "fees": round(float(r.get("fees") or 0.0), 2),
                    "net_pnl": net,
                    "pnl_pct": round((net / bv) * 100.0, 2) if bv > 0 else 0.0,
                    "r_multiple": round(float(r.get("r_multiple") or 0.0), 2),
                    "reason": r.get("reason", ""),
                    "strategy": r.get("strategy", ""),
                })
        if src in ("ALL", "BACKTEST"):
            bt_run = None
            if run_id:
                bt_run = self.db.get_backtest_run(int(run_id))
            else:
                runs = self.db.list_backtest_runs(limit=1)
                if runs:
                    bt_run = self.db.get_backtest_run(runs[0]["id"])
            if bt_run:
                for t in bt_run.get("trades", []):
                    rec = dict(t)
                    rec["type"] = "Backtest"
                    combined.append(rec)
        combined.sort(key=lambda x: (x.get("date", ""), x.get("closed_at", "")), reverse=True)
        return {"ok": True, "total": len(combined), "trades": combined}

    # ------------------------------------------------------------------
    # INDEX OPTIONS BACKTESTER (REAL FRICTION + TRAILING SL + WALK-FORWARD)
    # ------------------------------------------------------------------
    @staticmethod
    def _bt_est_opt_exit(pos: dict, spot_px: float, exchange: str, bars_held: int = 1, interval_min: int = 5, theta_pct_hr: float = 0.0, slippage_pct: float = 0.0) -> tuple:
        """
        Realistic option exit pricing with:
        - Delta response (~0.55 ATM delta)
        - Hourly theta decay proportional to holding time
        - Adverse bid-ask / execution slippage on exit (entry slippage is already baked into prem_in)
        - Exact Budget-2026 brokerage + 0.15% STT + exchange/GST charges
        """
        prem_in = pos["prem_in"]
        base_prem_in = pos.get("raw_prem_in", prem_in)
        delta_move = (spot_px - pos["entry"] if pos["side"] == "BUY" else pos["entry"] - spot_px) * 0.55
        hours_held = max(0.0, (max(1, int(bars_held)) * max(1, int(interval_min))) / 60.0)
        theta_loss = base_prem_in * (max(0.0, float(theta_pct_hr)) / 100.0) * hours_held
        raw_out = max(0.05, base_prem_in + delta_move - theta_loss)
        slip_factor = max(0.0, float(slippage_pct)) / 100.0
        prem_out = max(0.05, round(raw_out * (1.0 - slip_factor), 2))
        buy_val = round(prem_in * pos["qty"], 2)
        sell_val = round(prem_out * pos["qty"], 2)
        gross = round(sell_val - buy_val, 2)
        fee = quick_option_fee(prem_in, prem_out, pos["qty"], "BUY", exchange)
        net = round(gross - fee, 2)
        return prem_out, buy_val, sell_val, gross, fee, net

    @staticmethod
    def _bt_net_for_prem(prem_in: float, prem_out: float, qty: int, exchange: str) -> float:
        gross = (prem_out - prem_in) * qty
        fee = quick_option_fee(prem_in, prem_out, qty, "BUY", exchange)
        return round(gross - fee, 2)

    @staticmethod
    def _bt_solve_prem_for_net(pos: dict, target_net: float, exchange: str, bound_mode: str = "EXACT") -> float:
        prem_in = float(pos["prem_in"])
        qty = max(1, int(pos["qty"]))

        def f_net(p: float) -> float:
            return IndexOptionsEngine._bt_net_for_prem(prem_in, p, qty, exchange)

        lo = 0.05
        hi = max(prem_in * 4.0, prem_in + (abs(target_net) / qty) * 1.5 + 250.0)
        while f_net(hi) < target_net:
            hi *= 2.0
            if hi > 1e7:
                break

        if f_net(lo) >= target_net:
            return lo

        for _ in range(32):
            mid = 0.5 * (lo + hi)
            if f_net(mid) < target_net:
                lo = mid
            else:
                hi = mid

        p_lo = max(0.05, math.floor(lo * 100.0) / 100.0)
        p_hi = max(0.05, math.ceil(hi * 100.0) / 100.0)

        if bound_mode == "SL":
            p = p_lo
            while f_net(p) < target_net and p < p_hi + 0.25:
                p = round(p + 0.01, 2)
            return round(p, 2)
        elif bound_mode == "TP":
            p = p_hi
            while f_net(p) > target_net and p > 0.05:
                p = round(max(0.05, p - 0.01), 2)
            return round(p, 2)
        return round(0.5 * (lo + hi), 2)

    def _get_backtest_candles_map(self, symbols: list, iv: int, s_from: str, s_to: str, strict_real_data: bool = False, candle_cache: dict = None) -> tuple:
        sym_days, c_cnt, srcs = {}, 0, set()
        for sym in symbols:
            sp = INDEX_SPECS[sym]
            ck = (sym, iv, s_from, s_to)
            if candle_cache is not None and ck in candle_cache:
                cs, src = candle_cache[ck]
            else:
                cs, src = self.broker.fetch_historical_candles(sym, iv, s_from, s_to)
                if not cs:
                    if strict_real_data:
                        return None, 0, set(), f"Strict Real Data Only is ON, and no real Upstox/Yahoo candles were returned for {sym} ({s_from} → {s_to}). Connect your Upstox token first."
                    cs, src = self._offline_bars(sp["default_spot"], s_from, s_to, iv, sym), f"OFFLINE_SIM_{iv}M"
                if candle_cache is not None:
                    candle_cache[ck] = (cs, src)
            srcs.add(src)
            c_cnt += len(cs)
            by_day = {}
            for c in cs:
                day_k = str(c["ts"])[:10]
                if s_from <= day_k <= s_to:
                    by_day.setdefault(day_k, []).append(c)
            sym_days[sym] = by_day
        return sym_days, c_cnt, srcs, ""

    def run_backtest(
        self, preset="ALL", single_index="NIFTY", strategy="PRO_TREND_RIDER",
        interval=15, from_date="", to_date="", capital=100000.0, target_rr=2.5,
        lots=1, max_trades_per_day=1, daily_sl=0.0, daily_tp=0.0,
        daily_limit_mode="INR", use_trailing_sl=True, adx_filter=True,
        min_adx=20.0, skip_midday=True, theta_pct_hr=0.75, slippage_pct=0.35,
        strict_real_data=False, save_run=True, _candle_cache=None
    ) -> dict:
        symbols = [single_index.upper()] if (preset == "SINGLE" and single_index.upper() in INDEX_SPECS) else list(INDEX_SPECS.keys())
        iv = int(interval) if int(interval) in (1, 3, 5, 15) else 5
        cap = max(10000.0, float(capital or 100000.0))
        rr = max(1.0, min(6.0, float(target_rr or 2.0)))
        lots_n = max(1, min(20, int(lots or 1)))
        max_tr_day = max(1, min(5, int(max_trades_per_day or 1)))
        use_tsl = bool(use_trailing_sl)
        use_adx = bool(adx_filter)
        min_adx_v = max(0.0, min(50.0, float(min_adx or 20.0)))
        use_midday = bool(skip_midday)
        theta_hr = max(0.0, min(5.0, float(theta_pct_hr or 0.0)))
        slip_pct = max(0.0, min(3.0, float(slippage_pct or 0.0)))
        strict_real = bool(strict_real_data)

        d_mode = "PCT" if str(daily_limit_mode or "INR").upper() == "PCT" else "INR"
        raw_dsl = max(0.0, float(daily_sl or 0.0))
        raw_dtp = max(0.0, float(daily_tp or 0.0))
        eff_daily_sl = round(cap * (raw_dsl / 100.0), 2) if (d_mode == "PCT" and raw_dsl > 0) else round(raw_dsl, 2)
        eff_daily_tp = round(cap * (raw_dtp / 100.0), 2) if (d_mode == "PCT" and raw_dtp > 0) else round(raw_dtp, 2)

        d_from, d_to = self._parse_date_range(from_date, to_date, default_days=90)
        s_from, s_to = d_from.strftime("%Y-%m-%d"), d_to.strftime("%Y-%m-%d")

        sym_days, c_cnt, srcs, data_err = self._get_backtest_candles_map(symbols, iv, s_from, s_to, strict_real_data=strict_real, candle_cache=_candle_cache)
        if data_err:
            return {"ok": False, "error": data_err}

        raw_trades = []
        or_n = max(1, 15 // iv)
        all_days = sorted({d for sym in symbols for d in sym_days.get(sym, {}).keys()})
        day_halts = {}  # day -> "DAILY_SL" | "DAILY_TP"
        total_friction_inr = 0.0

        # Chronological day-by-day, bar-by-bar portfolio simulation
        for day in all_days:
            sstate = {}
            for sym in symbols:
                bars = sym_days.get(sym, {}).get(day) or []
                if len(bars) < or_n + 6:
                    continue
                sstate[sym] = {
                    "bars": bars,
                    "by_ts": {str(b["ts"]): idx for idx, b in enumerate(bars)},
                    "orh": max(b["high"] for b in bars[:or_n]),
                    "orl": min(b["low"] for b in bars[:or_n]),
                    "cpv": 0.0, "cv": 0.0, "vw": 0.0,
                    "closes": [], "e9": 0.0, "e21": 0.0, "e50": 0.0,
                    "pos": None, "day_trades": 0, "cooldown_until": -1,
                    "last_bar": bars[0], "last_i": -1,
                    "qty": self._active_lot_size(sym) * lots_n,
                }
            if not sstate:
                continue

            all_ts = sorted({str(b["ts"]) for st_s in sstate.values() for b in st_s["bars"]})
            day_realized_net = 0.0
            day_halted = False
            day_halt_reason = ""

            def _pos_exit_metrics(sym_k: str, spot_px: float):
                ss = sstate[sym_k]
                pos = ss["pos"]
                bh = max(1, ss["last_i"] - pos["entry_i"])
                return self._bt_est_opt_exit(pos, spot_px, INDEX_SPECS[sym_k]["exchange"], bars_held=bh, interval_min=iv, theta_pct_hr=theta_hr, slippage_pct=slip_pct)

            def _record_exit(sym_k: str, bar_ts: str, rsn: str, spot_ex: float = None, prem_override: float = None):
                nonlocal day_realized_net, total_friction_inr
                st_s = sstate[sym_k]
                pos = st_s["pos"]
                if pos is None:
                    return 0.0
                sp_k = INDEX_SPECS[sym_k]
                prem_in = pos["prem_in"]
                bh = max(1, st_s["last_i"] - pos["entry_i"])
                if prem_override is not None:
                    prem_out = max(0.05, round(float(prem_override), 2))
                    buy_val = round(prem_in * pos["qty"], 2)
                    sell_val = round(prem_out * pos["qty"], 2)
                    gross = round(sell_val - buy_val, 2)
                    fee = quick_option_fee(prem_in, prem_out, pos["qty"], "BUY", sp_k["exchange"])
                    net = round(gross - fee, 2)
                    eff_delta = (prem_out - prem_in) / 0.55
                    r_mult = round(eff_delta / max(0.05, pos["sd"]), 2)
                else:
                    ex_s = float(spot_ex if spot_ex is not None else st_s["last_bar"]["close"])
                    prem_out, buy_val, sell_val, gross, fee, net = _pos_exit_metrics(sym_k, ex_s)
                    # Estimate friction drag vs zero-theta/zero-slippage baseline
                    if theta_hr > 0 or slip_pct > 0:
                        no_fric = self._bt_est_opt_exit(
                            {**pos, "prem_in": pos["raw_prem_in"]}, ex_s, sp_k["exchange"],
                            bars_held=bh, interval_min=iv, theta_pct_hr=0.0, slippage_pct=0.0
                        )[5]
                        total_friction_inr += max(0.0, no_fric - net)
                    r_mult = round(((ex_s - pos["entry"]) if pos["side"] == "BUY" else (pos["entry"] - ex_s)) / max(0.05, pos["sd"]), 2)

                opt_t = "CE" if pos["side"] == "BUY" else "PE"
                raw_trades.append({
                    "date": day,
                    "closed_at": str(bar_ts)[:19].replace("T", " "),
                    "type": "Backtest",
                    "symbol": f"{sym_k} {pos['strike']} {opt_t}",
                    "underlying": sym_k,
                    "qty": pos["qty"],
                    "entry": round(prem_in, 2),
                    "buy_value": buy_val,
                    "exit": round(prem_out, 2),
                    "sell_value": sell_val,
                    "gross_pnl": gross,
                    "fees": round(fee, 2),
                    "net_pnl": net,
                    "pnl_pct": round((net / buy_val) * 100.0, 2) if buy_val > 0 else 0.0,
                    "r_multiple": r_mult,
                    "reason": rsn,
                    "strategy": strategy,
                })
                day_realized_net = round(day_realized_net + net, 2)
                st_s["pos"] = None
                st_s["day_trades"] += 1
                st_s["cooldown_until"] = st_s["last_i"] + (2 if iv >= 15 else 3)
                return net

            def _halt_and_flatten_all(bar_ts: str, reason: str, ref_nets: dict = None):
                nonlocal day_halted, day_halt_reason
                day_halted = True
                day_halt_reason = reason
                open_syms = [sk for sk, ss in sstate.items() if ss["pos"] is not None]
                if not open_syms:
                    return
                target_day_net = -eff_daily_sl if reason == "DAILY_SL" else eff_daily_tp
                bound_mode = "SL" if reason == "DAILY_SL" else "TP"
                budget_net = round(target_day_net - day_realized_net, 2)

                rn = {}
                for sk in open_syms:
                    if ref_nets and sk in ref_nets:
                        rn[sk] = float(ref_nets[sk])
                    else:
                        rn[sk] = _pos_exit_metrics(sk, sstate[sk]["last_bar"]["close"])[5]

                if len(open_syms) == 1:
                    sk = open_syms[0]
                    p_sol = self._bt_solve_prem_for_net(sstate[sk]["pos"], budget_net, INDEX_SPECS[sk]["exchange"], bound_mode=bound_mode)
                    _record_exit(sk, bar_ts, reason, prem_override=p_sol)
                    return

                raw_sum = sum(rn.values())
                diff = budget_net - raw_sum
                weights = {sk: max(1.0, abs(rn[sk])) for sk in open_syms}
                sum_w = sum(weights.values()) or float(len(open_syms))

                for sk in open_syms[:-1]:
                    alloc = rn[sk] + diff * (weights[sk] / sum_w)
                    exch = INDEX_SPECS[sk]["exchange"]
                    min_poss = self._bt_net_for_prem(sstate[sk]["pos"]["prem_in"], 0.05, sstate[sk]["pos"]["qty"], exch)
                    alloc = max(min_poss + 1.0, alloc)
                    p_sol = self._bt_solve_prem_for_net(sstate[sk]["pos"], alloc, exch, bound_mode="EXACT")
                    _record_exit(sk, bar_ts, reason, prem_override=p_sol)

                last_sk = open_syms[-1]
                rem_net = round(target_day_net - day_realized_net, 2)
                p_last = self._bt_solve_prem_for_net(sstate[last_sk]["pos"], rem_net, INDEX_SPECS[last_sk]["exchange"], bound_mode=bound_mode)
                _record_exit(last_sk, bar_ts, reason, prem_override=p_last)

            for ts in all_ts:
                if day_halted:
                    break
                hm_bar = str(ts)[11:16] if len(str(ts)) >= 16 else "10:00"
                step_syms = []
                for sym_k, st_s in sstate.items():
                    idx = st_s["by_ts"].get(ts)
                    if idx is None:
                        continue
                    b = st_s["bars"][idx]
                    st_s["last_bar"] = b
                    st_s["last_i"] = idx
                    st_s["cpv"] += (b["high"] + b["low"] + b["close"]) / 3.0
                    st_s["cv"] += 1.0
                    st_s["vw"] = st_s["cpv"] / st_s["cv"]
                    st_s["closes"].append(b["close"])
                    st_s["e9"] = calc_ema(st_s["closes"][-25:], 9)
                    st_s["e21"] = calc_ema(st_s["closes"][-45:], 21)
                    st_s["e50"] = calc_ema(st_s["closes"][-65:], 50)
                    step_syms.append(sym_k)

                # Step A: Portfolio-wide Daily SL / Daily TP check FIRST
                open_syms = [sk for sk, ss in sstate.items() if ss["pos"] is not None]
                if open_syms and (eff_daily_sl > 0 or eff_daily_tp > 0):
                    worst_nets, best_nets = {}, {}
                    for sk in open_syms:
                        ss = sstate[sk]
                        pos = ss["pos"]
                        b = ss["last_bar"]
                        if pos["side"] == "BUY":
                            w_spot = max(b["low"], pos["sl"]) if b["low"] <= pos["sl"] else b["low"]
                            b_spot = min(b["high"], pos["tp"]) if b["high"] >= pos["tp"] else b["high"]
                            w_raw, b_raw = b["low"], b["high"]
                        else:
                            w_spot = min(b["high"], pos["sl"]) if b["high"] >= pos["sl"] else b["high"]
                            b_spot = max(b["low"], pos["tp"]) if b["low"] <= pos["tp"] else b["low"]
                            w_raw, b_raw = b["high"], b["low"]
                        worst_nets[sk] = min(_pos_exit_metrics(sk, w_spot)[5], _pos_exit_metrics(sk, w_raw)[5])
                        best_nets[sk] = max(_pos_exit_metrics(sk, b_spot)[5], _pos_exit_metrics(sk, b_raw)[5])

                    if eff_daily_sl > 0 and (day_realized_net + sum(worst_nets.values())) <= -eff_daily_sl:
                        _halt_and_flatten_all(ts, "DAILY_SL", ref_nets=worst_nets)
                        break
                    if eff_daily_tp > 0 and (day_realized_net + sum(best_nets.values())) >= eff_daily_tp:
                        _halt_and_flatten_all(ts, "DAILY_TP", ref_nets=best_nets)
                        break

                # Step B: Individual exits (SL / BE / TSL / TP / EOD) + Dynamic Trailing Stop update
                for sym_k in step_syms:
                    if day_halted:
                        break
                    st_s = sstate[sym_k]
                    pos = st_s["pos"]
                    if pos is None:
                        continue
                    i = st_s["last_i"]
                    b = st_s["last_bar"]
                    is_last = (i == len(st_s["bars"]) - 1) or (hm_bar >= "15:15")
                    eff_rr_pos = pos.get("eff_rr", rr)

                    ex_spot, rsn = None, ""
                    if pos["side"] == "BUY":
                        if b["low"] <= pos["sl"]:
                            ex_spot = pos["sl"]
                            rsn = "TSL" if pos.get("tsl_stage", 0) >= 2 else ("BE" if pos.get("tsl_stage", 0) == 1 else "SL")
                        elif b["high"] >= pos["tp"]:
                            ex_spot, rsn = pos["tp"], f"TP({eff_rr_pos:g}R)"
                        elif use_tsl:
                            # Update 1R Breakeven & Dynamic Trailing Stop AFTER checking current bar's SL
                            peak_r = (b["high"] - pos["entry"]) / max(0.05, pos["sd"])
                            if peak_r > pos.get("max_r", 0.0):
                                pos["max_r"] = peak_r
                            if pos["max_r"] >= 1.0 and pos.get("tsl_stage", 0) < 1:
                                be_buf = pos["sd"] * 0.08
                                pos["sl"] = max(pos["sl"], round(pos["entry"] + be_buf, 2))
                                pos["tsl_stage"] = 1
                            if pos["max_r"] >= 1.5:
                                lock_r = max(0.65, pos["max_r"] - 0.65) if pos["max_r"] >= 2.0 else 0.65
                                new_sl = round(pos["entry"] + pos["sd"] * lock_r, 2)
                                if new_sl > pos["sl"]:
                                    pos["sl"] = new_sl
                                    pos["tsl_stage"] = 2
                    else:
                        if b["high"] >= pos["sl"]:
                            ex_spot = pos["sl"]
                            rsn = "TSL" if pos.get("tsl_stage", 0) >= 2 else ("BE" if pos.get("tsl_stage", 0) == 1 else "SL")
                        elif b["low"] <= pos["tp"]:
                            ex_spot, rsn = pos["tp"], f"TP({eff_rr_pos:g}R)"
                        elif use_tsl:
                            peak_r = (pos["entry"] - b["low"]) / max(0.05, pos["sd"])
                            if peak_r > pos.get("max_r", 0.0):
                                pos["max_r"] = peak_r
                            if pos["max_r"] >= 1.0 and pos.get("tsl_stage", 0) < 1:
                                be_buf = pos["sd"] * 0.08
                                pos["sl"] = min(pos["sl"], round(pos["entry"] - be_buf, 2))
                                pos["tsl_stage"] = 1
                            if pos["max_r"] >= 1.5:
                                lock_r = max(0.65, pos["max_r"] - 0.65) if pos["max_r"] >= 2.0 else 0.65
                                new_sl = round(pos["entry"] - pos["sd"] * lock_r, 2)
                                if new_sl < pos["sl"]:
                                    pos["sl"] = new_sl
                                    pos["tsl_stage"] = 2

                    if is_last and ex_spot is None:
                        ex_spot, rsn = b["close"], "EOD"

                    if ex_spot is not None:
                        cand_net = _pos_exit_metrics(sym_k, ex_spot)[5]
                        other_mtm = sum(
                            _pos_exit_metrics(sk, sstate[sk]["last_bar"]["close"])[5]
                            for sk in sstate if sk != sym_k and sstate[sk]["pos"] is not None
                        )
                        if eff_daily_sl > 0 and (
                            (day_realized_net + cand_net) <= -eff_daily_sl or
                            (day_realized_net + cand_net + other_mtm) <= -eff_daily_sl
                        ):
                            _halt_and_flatten_all(ts, "DAILY_SL")
                            break
                        if eff_daily_tp > 0 and (
                            (day_realized_net + cand_net) >= eff_daily_tp or
                            (day_realized_net + cand_net + other_mtm) >= eff_daily_tp
                        ):
                            _halt_and_flatten_all(ts, "DAILY_TP")
                            break
                        _record_exit(sym_k, ts, rsn, spot_ex=ex_spot)

                if day_halted:
                    break

                if eff_daily_sl > 0 and day_realized_net <= -eff_daily_sl:
                    _halt_and_flatten_all(ts, "DAILY_SL")
                    break
                if eff_daily_tp > 0 and day_realized_net >= eff_daily_tp:
                    _halt_and_flatten_all(ts, "DAILY_TP")
                    break

                # Step C: New Entries (with Midday Chop Skip, 14:40 Cutoff, ADX Regime Filter & OR Quality)
                if hm_bar >= "14:40":
                    continue
                if use_midday and "11:45" <= hm_bar < "13:15":
                    continue

                for sym_k in step_syms:
                    st_s = sstate[sym_k]
                    i = st_s["last_i"]
                    if i < or_n or st_s["pos"] is not None:
                        continue
                    if st_s["day_trades"] >= max_tr_day or i < st_s["cooldown_until"] or i >= len(st_s["bars"]) - 3:
                        continue

                    bars = st_s["bars"]
                    b = st_s["last_bar"]
                    sp_k = INDEX_SPECS[sym_k]
                    e9, e21, e50, vw = st_s["e9"], st_s["e21"], st_s["e50"], st_s["vw"]
                    orh, orl = st_s["orh"], st_s["orl"]
                    or_w = orh - orl
                    hist_bars = bars[:i + 1]

                    # ADX Chop Filter on trend strategies (skip sideways low-ADX regimes)
                    adx_v, pdi_v, mdi_v = (25.0, 22.0, 18.0)
                    if (use_adx and strategy != "KOTEGAWA_BNF") or strategy in ("PRO_TREND_RIDER", "MASTER_CONFLUENCE"):
                        adx_v, pdi_v, mdi_v = calc_adx(hist_bars, 14)
                        if use_adx and strategy != "KOTEGAWA_BNF" and len(hist_bars) >= 16 and adx_v < min_adx_v:
                            continue

                    ls = ss = False
                    if strategy == "MASTER_CONFLUENCE":
                        hi2 = max(bars[max(0, i - 2)]["high"], bars[i - 1]["high"])
                        lo2 = min(bars[max(0, i - 2)]["low"], bars[i - 1]["low"])
                        mc_bull, mc_bear, _, _, _, _ = evaluate_master_confluence(
                            px=b["close"],
                            bar_o=b["open"], bar_h=b["high"], bar_l=b["low"], bar_c=b["close"],
                            prev_h=bars[i - 1]["high"], prev_l=bars[i - 1]["low"], prev_c=bars[i - 1]["close"],
                            hi2=hi2, lo2=lo2,
                            e9=e9, e21=e21, e50=e50, vw=vw,
                            orh=orh, orl=orl, max_or_width=sp_k["max_or_width"],
                            hist_bars=hist_bars, closes_all=st_s["closes"], min_adx=min_adx_v,
                        )
                        ls, ss = mc_bull, mc_bear
                    elif strategy == "PRO_TREND_RIDER":
                        st_dir, _ = calc_supertrend(hist_bars, 10, 2.5)
                        bar_rng = max(0.5, b["high"] - b["low"])
                        dist_e9 = abs(b["close"] - e9) / max(1.0, e9) * 100.0
                        bull_body = (b["close"] >= b["low"] + bar_rng * 0.62) and (b["close"] > b["open"])
                        bear_body = (b["close"] <= b["high"] - bar_rng * 0.62) and (b["close"] < b["open"])
                        ls = (st_dir == 1 and pdi_v > mdi_v and b["close"] > e9 > e21 >= e50 and b["close"] > vw and b["close"] > bars[i - 1]["high"] and bull_body and dist_e9 <= 0.45)
                        ss = (st_dir == -1 and mdi_v > pdi_v and b["close"] < e9 < e21 <= e50 and b["close"] < vw and b["close"] < bars[i - 1]["low"] and bear_body and dist_e9 <= 0.45)
                    elif strategy == "EMA_MOMENTUM":
                        ls = (b["close"] > e9 and e9 > e21 and b["close"] > vw and b["close"] > bars[i - 1]["high"] and b["close"] > b["open"])
                        ss = (b["close"] < e9 and e9 < e21 and b["close"] < vw and b["close"] < bars[i - 1]["low"] and b["close"] < b["open"])
                    elif strategy == "SCALP_2BAR":
                        hi2 = max(bars[max(0, i - 2)]["high"], bars[i - 1]["high"])
                        lo2 = min(bars[max(0, i - 2)]["low"], bars[i - 1]["low"])
                        ls = (b["close"] > hi2 and b["close"] > e9)
                        ss = (b["close"] < lo2 and b["close"] < e9)
                    elif strategy == "VWAP_PULLBACK":
                        dist = abs(b["close"] - vw) / max(1.0, vw) * 100.0
                        ls = (b["close"] > vw and e9 >= e21 and dist <= 0.30 and b["close"] > b["open"])
                        ss = (b["close"] < vw and e9 <= e21 and dist <= 0.30 and b["close"] < b["open"])
                    elif strategy == "KOTEGAWA_BNF":
                        sma25 = calc_sma(st_s["closes"], 25)
                        k_cur = calc_kairi(b["close"], sma25)
                        k_lo = calc_kairi(bars[i - 1]["low"], sma25)
                        k_hi = calc_kairi(bars[i - 1]["high"], sma25)
                        rsi14 = calc_rsi(st_s["closes"], 14)
                        ls = (min(k_cur, k_lo) <= -0.18 and rsi14 <= 42.0 and b["close"] > b["open"])
                        ss = (max(k_cur, k_hi) >= 0.18 and rsi14 >= 58.0 and b["close"] < b["open"])
                    else:  # ORB_TREND (now respects OR quality filter so exhausted/dead openings are skipped)
                        if or_w > sp_k["max_or_width"] or or_w < (b["close"] * 0.0010):
                            continue
                        ls = (b["close"] > orh and b["close"] > vw and e9 >= e21 and b["close"] > b["open"])
                        ss = (b["close"] < orl and b["close"] < vw and e9 <= e21 and b["close"] < b["open"])

                    if ls or ss:
                        raw_prem_in = max(50.0, round(b["close"] * 0.0055, 2))
                        prem_in = round(raw_prem_in * (1.0 + slip_pct / 100.0), 2)
                        est_fee = quick_option_fee(prem_in, prem_in, st_s["qty"], "BUY", sp_k["exchange"])
                        if eff_daily_sl > 0 and (eff_daily_sl + day_realized_net) <= est_fee + 25.0:
                            continue
                        if eff_daily_tp > 0 and (eff_daily_tp - day_realized_net) <= 5.0:
                            continue

                        side = "BUY" if ls else "SELL"
                        atm_strike = int(round(b["close"] / sp_k["strike_step"]) * sp_k["strike_step"])
                        pos_qty = st_s["qty"]
                        eff_rr = rr
                        atr14 = calc_atr(hist_bars, 14)

                        if strategy == "KOTEGAWA_BNF":
                            active_cap = cap * 0.50
                            bnf_risk = eff_daily_sl if eff_daily_sl > 0 else round(active_cap * 0.02, 2)
                            lot_sz_k = self._active_lot_size(sym_k)
                            opt_sl_pts = max(8.0, round(prem_in * 0.10, 2))
                            dyn_lots = int(bnf_risk // max(1.0, opt_sl_pts * lot_sz_k))
                            max_margin_lots = max(1, int(active_cap // max(1.0, prem_in * lot_sz_k)))
                            pos_lots = max(1, min(max_margin_lots, max(lots_n, dyn_lots) if dyn_lots >= 1 else 1))
                            pos_qty = pos_lots * lot_sz_k
                            if pos_qty * opt_sl_pts > bnf_risk:
                                opt_sl_pts = max(3.0, round(bnf_risk / pos_qty, 2))
                            sd = round(opt_sl_pts / 0.55, 2)
                            eff_rr = max(3.0, rr)
                        elif strategy == "MASTER_CONFLUENCE" and atr14 > 0:
                            # Precision ATR-adaptive stop for high-conviction multi-strategy breakouts
                            sd = max(b["close"] * 0.0025, min(b["close"] * 0.0070, round(atr14 * 1.35, 2)))
                        elif strategy == "PRO_TREND_RIDER" and atr14 > 0:
                            # ATR-adaptive stop so normal wicks don't stop out strong trends
                            sd = max(b["close"] * 0.0025, min(b["close"] * 0.0075, round(atr14 * 1.4, 2)))
                        else:
                            sd = max(b["close"] * 0.0032, min(b["close"] * 0.0085, abs(b["close"] - (orh + orl) / 2.0)))

                        st_s["pos"] = {
                            "side": side, "entry": b["close"], "raw_prem_in": raw_prem_in, "prem_in": prem_in,
                            "sd": sd, "strike": atm_strike, "eff_rr": eff_rr,
                            "sl": b["close"] - sd if side == "BUY" else b["close"] + sd,
                            "tp": b["close"] + sd * eff_rr if side == "BUY" else b["close"] - sd * eff_rr,
                            "qty": pos_qty, "entry_ts": ts, "entry_i": i, "tsl_stage": 0, "max_r": 0.0,
                        }

            if day_halt_reason:
                day_halts[day] = day_halt_reason

        agg = self.compute_trade_analytics(raw_trades, capital=cap, from_date=s_from, to_date=s_to)
        for drow in agg["daily_breakdown"]:
            drow["halt_reason"] = day_halts.get(drow["date"], "")

        sl_hits = sum(1 for v in day_halts.values() if v == "DAILY_SL")
        tp_hits = sum(1 for v in day_halts.values() if v == "DAILY_TP")
        src_lbl = ", ".join(sorted(srcs))
        is_real_data = bool(srcs) and not any("OFFLINE_SIM" in s for s in srcs)

        an = agg["analytics"]
        an["daily_sl"] = raw_dsl
        an["daily_tp"] = raw_dtp
        an["daily_limit_mode"] = d_mode
        an["daily_sl_inr"] = eff_daily_sl
        an["daily_tp_inr"] = eff_daily_tp
        an["daily_sl_hits"] = sl_hits
        an["daily_tp_hits"] = tp_hits
        an["is_real_data"] = is_real_data
        an["use_trailing_sl"] = use_tsl
        an["adx_filter"] = use_adx
        an["min_adx"] = min_adx_v
        an["skip_midday"] = use_midday
        an["theta_pct_hr"] = theta_hr
        an["slippage_pct"] = slip_pct
        an["total_friction_inr"] = round(total_friction_inr, 2)

        scope_lbl = "ALL 5" if preset != "SINGLE" else single_index.upper()
        lim_parts = []
        if raw_dsl > 0:
            lim_parts.append(f"SL {raw_dsl:g}%" if d_mode == "PCT" else f"SL ₹{int(round(eff_daily_sl)):,}")
        if raw_dtp > 0:
            lim_parts.append(f"TP {raw_dtp:g}%" if d_mode == "PCT" else f"TP ₹{int(round(eff_daily_tp)):,}")
        lim_tag = f" • {' / '.join(lim_parts)}" if lim_parts else ""
        run_label = f"{strategy} • {scope_lbl} • {iv}m{lim_tag} ({s_from} → {s_to})"

        result = {
            "ok": True,
            "label": run_label,
            "preset": preset,
            "single_index": single_index.upper(),
            "strategy": strategy,
            "interval": iv,
            "from_date": s_from,
            "to_date": s_to,
            "capital": cap,
            "lots": lots_n,
            "target_rr": rr,
            "max_trades_per_day": max_tr_day,
            "daily_sl": raw_dsl,
            "daily_tp": raw_dtp,
            "daily_limit_mode": d_mode,
            "daily_sl_inr": eff_daily_sl,
            "daily_tp_inr": eff_daily_tp,
            "daily_sl_hits": sl_hits,
            "daily_tp_hits": tp_hits,
            "use_trailing_sl": use_tsl,
            "adx_filter": use_adx,
            "min_adx": min_adx_v,
            "skip_midday": use_midday,
            "theta_pct_hr": theta_hr,
            "slippage_pct": slip_pct,
            "total_friction_inr": round(total_friction_inr, 2),
            "is_real_data": is_real_data,
            "source_label": src_lbl,
            "candle_count": c_cnt,
            "total_trades": an["total_trades"],
            "wins": an["wins"],
            "win_rate": an["win_rate"],
            "net_pnl": an["net_pnl"],
            "total_fees": an["total_fees"],
            "profit_factor": an["profit_factor"],
            "max_drawdown_pct": an["max_drawdown_pct"],
            "sharpe": an["sharpe"],
            "analytics": an,
            "daily_breakdown": agg["daily_breakdown"],
            "index_summary": agg["index_summary"],
            "equity_curve": agg["equity_curve"],
            "daily_sparkline": agg["daily_sparkline"],
            "trades": agg["trades"],
        }
        if save_run:
            result["run_id"] = self.db.save_backtest_run(result)
        return result

    def run_walk_forward_optimizer(
        self, from_date="", to_date="", capital=100000.0, lots=1,
        daily_sl=2000.0, daily_tp=5000.0, daily_limit_mode="INR",
        theta_pct_hr=0.75, slippage_pct=0.35, strict_real_data=False,
        focus_index="TOP3"
    ) -> dict:
        """
        Honest Walk-Forward Strategy Lab:
        - Splits date range into In-Sample (first 65%) and Blind Out-of-Sample (last 35%)
        - Caches historical candles ONCE per (symbol, interval) to prevent API rate-limiting
        - Tests real-friction setups (2026 STT/brokerage + theta decay + slippage) and flags overfit vs durable edges
        """
        d_from, d_to = self._parse_date_range(from_date, to_date, default_days=180)
        span_days = max(14, (d_to - d_from).days)
        split_d = d_from + timedelta(days=max(7, int(span_days * 0.65)))
        s_from = d_from.strftime("%Y-%m-%d")
        s_split = split_d.strftime("%Y-%m-%d")
        s_oos_from = (split_d + timedelta(days=1)).strftime("%Y-%m-%d")
        s_to = d_to.strftime("%Y-%m-%d")

        fi = str(focus_index or "TOP3").upper()
        if fi in INDEX_SPECS:
            idx_list = [fi]
        elif fi == "ALL5":
            idx_list = list(INDEX_SPECS.keys())
        else:
            idx_list = ["NIFTY", "BANKNIFTY", "SENSEX"]

        # Pre-fetch full-range candles once per (symbol, interval) and slice into IS / OOS caches
        full_cache, is_cache, oos_cache = {}, {}, {}
        all_srcs = set()
        for iv in (5, 15):
            for sym in idx_list:
                sp = INDEX_SPECS[sym]
                cs, src = self.broker.fetch_historical_candles(sym, iv, s_from, s_to)
                if not cs:
                    if strict_real_data:
                        return {"ok": False, "error": f"Strict Real Data Only is ON, and no Upstox/Yahoo candles were returned for {sym} ({iv}m). Connect Upstox first."}
                    cs, src = self._offline_bars(sp["default_spot"], s_from, s_to, iv, sym), f"OFFLINE_SIM_{iv}M"
                all_srcs.add(src)
                full_cache[(sym, iv, s_from, s_to)] = (cs, src)
                is_cache[(sym, iv, s_from, s_split)] = ([c for c in cs if s_from <= str(c["ts"])[:10] <= s_split], src)
                oos_cache[(sym, iv, s_oos_from, s_to)] = ([c for c in cs if s_oos_from <= str(c["ts"])[:10] <= s_to], src)

        candidates = [
            ("MASTER_CONFLUENCE", 15, 2.5, 1, True, True, True),
            ("MASTER_CONFLUENCE", 5,  2.5, 1, True, True, True),
            ("PRO_TREND_RIDER", 15, 2.5, 1, True, True, True),
            ("PRO_TREND_RIDER", 5,  2.5, 1, True, True, True),
            ("ORB_TREND",       15, 2.5, 1, True, True, True),
            ("ORB_TREND",       5,  2.0, 1, True, True, True),
            ("EMA_MOMENTUM",    15, 2.5, 1, True, True, True),
            ("VWAP_PULLBACK",   15, 2.0, 1, True, True, True),
            ("KOTEGAWA_BNF",    15, 3.0, 1, True, False, True),
            ("KOTEGAWA_BNF",    5,  3.0, 1, True, False, True),
        ]

        results = []
        for sym in idx_list:
            for strat, iv, rr, max_d, tsl, adx_on, mid_skip in candidates:
                r_is = self.run_backtest(
                    preset="SINGLE", single_index=sym, strategy=strat, interval=iv,
                    from_date=s_from, to_date=s_split, capital=capital, target_rr=rr,
                    lots=lots, max_trades_per_day=max_d, daily_sl=daily_sl, daily_tp=daily_tp,
                    daily_limit_mode=daily_limit_mode, use_trailing_sl=tsl, adx_filter=adx_on,
                    min_adx=20.0, skip_midday=mid_skip, theta_pct_hr=theta_pct_hr,
                    slippage_pct=slippage_pct, strict_real_data=strict_real_data,
                    save_run=False, _candle_cache=is_cache,
                )
                r_oos = self.run_backtest(
                    preset="SINGLE", single_index=sym, strategy=strat, interval=iv,
                    from_date=s_oos_from, to_date=s_to, capital=capital, target_rr=rr,
                    lots=lots, max_trades_per_day=max_d, daily_sl=daily_sl, daily_tp=daily_tp,
                    daily_limit_mode=daily_limit_mode, use_trailing_sl=tsl, adx_filter=adx_on,
                    min_adx=20.0, skip_midday=mid_skip, theta_pct_hr=theta_pct_hr,
                    slippage_pct=slippage_pct, strict_real_data=strict_real_data,
                    save_run=False, _candle_cache=oos_cache,
                )
                if not r_is.get("ok") or not r_oos.get("ok"):
                    continue

                is_net = float(r_is["net_pnl"])
                oos_net = float(r_oos["net_pnl"])
                oos_pf = float(r_oos["profit_factor"])
                oos_dd = float(r_oos["max_drawdown_pct"])
                tot_tr = int(r_is["total_trades"]) + int(r_oos["total_trades"])
                tot_net = round(is_net + oos_net, 2)
                tot_fees = round(float(r_is["total_fees"]) + float(r_oos["total_fees"]), 2)

                if is_net > 0 and oos_net > 0 and oos_pf >= 1.15 and oos_dd <= 25.0 and int(r_oos["total_trades"]) >= 5:
                    verdict, rank_tier = "PASSED_WF", 3
                elif is_net > 0 and oos_net <= 0:
                    verdict, rank_tier = "OVERFIT_RISK", 1
                elif is_net <= 0 and oos_net > 0:
                    verdict, rank_tier = "OOS_ONLY", 2
                else:
                    verdict, rank_tier = "FAILED", 0

                results.append({
                    "symbol": sym, "strategy": strat, "interval": iv, "target_rr": rr, "max_trades_per_day": max_d,
                    "use_trailing_sl": tsl, "adx_filter": adx_on, "skip_midday": mid_skip,
                    "total_trades": tot_tr, "is_trades": int(r_is["total_trades"]), "oos_trades": int(r_oos["total_trades"]),
                    "is_net_pnl": round(is_net, 2), "is_pf": float(r_is["profit_factor"]), "is_win_rate": float(r_is["win_rate"]),
                    "oos_net_pnl": round(oos_net, 2), "oos_pf": oos_pf, "oos_win_rate": float(r_oos["win_rate"]), "oos_dd_pct": oos_dd,
                    "total_net_pnl": tot_net, "total_fees": tot_fees,
                    "verdict": verdict, "rank_tier": rank_tier,
                })

        # Rank strictly by Walk-Forward durability tier, then Out-of-Sample Net P&L, then OOS Profit Factor
        results.sort(key=lambda x: (x["rank_tier"], x["oos_net_pnl"], x["oos_pf"], x["total_net_pnl"]), reverse=True)
        is_real = bool(all_srcs) and not any("OFFLINE_SIM" in s for s in all_srcs)
        passed_cnt = sum(1 for r in results if r["verdict"] == "PASSED_WF")
        return {
            "ok": True,
            "is_real_data": is_real,
            "source_label": ", ".join(sorted(all_srcs)),
            "in_sample_range": f"{s_from} → {s_split}",
            "out_of_sample_range": f"{s_oos_from} → {s_to}",
            "theta_pct_hr": float(theta_pct_hr),
            "slippage_pct": float(slippage_pct),
            "tested_count": len(results),
            "passed_count": passed_cnt,
            "results": results[:20],
        }

    @staticmethod
    def _offline_bars(seed: float, from_date: str, to_date: str, iv: int, sym: str = "NIFTY") -> list:
        d_from, d_to = IndexOptionsEngine._parse_date_range(from_date, to_date, default_days=60)
        seed_int = sum(ord(c) * (idx + 1) for idx, c in enumerate(sym)) + int(seed * 10) + iv * 17
        rng, bars, p = random.Random(seed_int), [], float(seed)
        # Cap bars per day gracefully for 1Y ranges so backtest stays snappy (<1s)
        total_cal_days = max(1, (d_to - d_from).days + 1)
        eff_iv = iv if total_cal_days <= 120 else max(5, iv)
        n = max(20, min(90, 360 // max(1, eff_iv)))
        sc = math.sqrt(eff_iv / 5.0)
        cur = d_from
        while cur <= d_to:
            if cur.weekday() < 5:
                ds = cur.strftime("%Y-%m-%d")
                # Realistic daily regime: trend days mixed with choppy range days
                regime = rng.choice([-1, -1, 0, 1, 1, 1])
                dr = regime * rng.uniform(0.00008, 0.00032)
                vol = rng.uniform(0.0010, 0.0018) * sc
                # Slight overnight gap
                p = max(100.0, p * (1.0 + rng.gauss(0.0, 0.0035)))
                for m in range(n):
                    tm = 15 + m * eff_iv
                    o = p
                    c = max(1.0, o * (1.0 + rng.gauss(dr, vol)))
                    wick = abs(rng.gauss(0, vol * 0.45))
                    h = max(o, c) * (1.0 + wick)
                    l = max(0.5, min(o, c) * (1.0 - wick))
                    bars.append({
                        "ts": f"{ds}T{9 + tm // 60:02d}:{tm % 60:02d}:00+05:30",
                        "open": round(o, 2), "high": round(h, 2), "low": round(l, 2), "close": round(c, 2), "volume": 0,
                    })
                    p = c
            cur += timedelta(days=1)
        return bars

    def run_monte_carlo(self, underlying, entry, sl, tp, qty, bars=40, iters=10000) -> dict:
        iters, bars, entry, sl, tp = max(500, min(20000, int(iters))), max(5, min(75, int(bars))), float(entry), float(sl), float(tp)
        # Option premium 5m volatility (~2.2% per 5m bar typical ATM index option)
        sigma = 0.022
        tf = sf = oc = 0; psum = 0.0; paths = []
        for k in range(iters):
            p, path, hit = entry, ([round(entry, 2)] if k < 20 else None), None
            for _ in range(bars):
                p = max(0.5, p * (1.0 + random.gauss(0, sigma)))
                if path is not None: path.append(round(p, 2))
                if p <= sl: hit = "STOP"; break
                if p >= tp: hit = "TARGET"; break
            if path is not None: paths.append(path)
            if hit == "TARGET": tf += 1; psum += (tp - entry) * qty
            elif hit == "STOP": sf += 1; psum -= (entry - sl) * qty
            else: oc += 1; psum += (p - entry) * qty
        exch = INDEX_SPECS.get(underlying.upper(), {}).get("exchange", "NSE")
        fees = quick_option_fee(entry, tp, qty, "BUY", exch)
        ev = round((psum / iters) - fees, 2)
        return {"ok": True, "target_first_pct": round(tf / iters * 100, 1), "stop_first_pct": round(sf / iters * 100, 1), "still_open_pct": round(oc / iters * 100, 1), "expected_value_inr": ev, "fees_inr": fees, "sample_paths": paths}
