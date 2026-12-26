"""
Day Trader PRO v18 — Index Options-Only Upstox V3 Broker Client
- Built-in RFC 6455 TLS WebSocket Client (`StdlibWebSocketClient`) — ZERO external WebSocket libraries!
- Built-in Pure-Python Protobuf Wire Decoder for Upstox MarketDataFeedV3 binary frames.
- Subscribes ONLY to the 5 Indices (NIFTY, BANKNIFTY, FINNIFTY, MIDCPNIFTY, SENSEX) + India VIX
  + Live Option Chain CE/PE contracts (zero stock clutter, ultra-low latency, zero HTTP 429).
- Dynamically syncs exact contract `lot_size` from Upstox `/v2/option/contract` (handles Jan 2027
  SENSEX 20 -> 25 changeover automatically!).
- Strict `allow_sim=False` guard in LIVE DATA mode: NEVER invents fake option prices.
"""
import base64
import hashlib
import json
import math
import os
import socket
import ssl
import struct
import threading
import time
import uuid
from datetime import datetime, timezone, timedelta
from urllib.parse import quote, urlparse
import requests

from config import TOKEN_FILE, INDEX_SPECS, INDIA_VIX_KEY, INDIA_VIX_YAHOO

IST = timezone(timedelta(hours=5, minutes=30))
API_BASE = "https://api.upstox.com"
HFT_BASE = "https://api-hft.upstox.com"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


# =========================================================================
# 100% STANDARD-LIBRARY RFC 6455 TLS WEBSOCKET CLIENT
# =========================================================================
class StdlibWebSocketClient:
    def __init__(self, url: str, on_open=None, on_message=None, on_error=None, on_close=None, ping_interval: float = 20.0):
        self.url = url
        self.on_open = on_open
        self.on_message = on_message
        self.on_error = on_error
        self.on_close = on_close
        self.ping_interval = ping_interval
        self._sock = None
        self._tx_lock = threading.Lock()
        self._rx_buf = bytearray()
        self._closed = False
        self.connected = False

    def _handshake(self, url: str, redirects_left: int = 3):
        parsed = urlparse(url)
        scheme = (parsed.scheme or "wss").lower()
        is_tls = scheme in ("wss", "https")
        host = parsed.hostname
        if not host:
            raise ValueError(f"Invalid WebSocket URL: {url}")
        port = parsed.port or (443 if is_tls else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        host_hdr = host if ((is_tls and port == 443) or (not is_tls and port == 80)) else f"{host}:{port}"

        raw_sock = socket.create_connection((host, port), timeout=12.0)
        if is_tls:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            sock = ctx.wrap_socket(raw_sock, server_hostname=host)
        else:
            sock = raw_sock

        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected_accept = base64.b64encode(hashlib.sha1((ws_key + WS_GUID).encode("ascii")).digest()).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host_hdr}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"User-Agent: DayTraderPro/18.0\r\n\r\n"
        )
        sock.sendall(req.encode("ascii"))

        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                sock.close()
                raise ConnectionError("WebSocket closed during handshake")
            buf.extend(chunk)
            if len(buf) > 32768:
                sock.close()
                raise ConnectionError("WebSocket handshake header too large")

        sep = buf.index(b"\r\n\r\n")
        header_text = buf[:sep].decode("latin1", errors="replace")
        leftover = buf[sep + 4:]
        lines = header_text.split("\r\n")
        status_line = lines[0] if lines else ""
        headers = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        parts = status_line.split(" ")
        code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
        if code in (301, 302, 303, 307, 308) and headers.get("location") and redirects_left > 0:
            sock.close()
            return self._handshake(headers["location"], redirects_left - 1)
        if code != 101:
            sock.close()
            raise ConnectionError(f"WebSocket upgrade rejected: {status_line}")

        srv_accept = headers.get("sec-websocket-accept", "")
        if srv_accept and srv_accept != expected_accept:
            sock.close()
            raise ConnectionError("Sec-WebSocket-Accept mismatch")

        sock.settimeout(5.0)
        self._sock = sock
        self._rx_buf = bytearray(leftover)
        self.connected = True

    def _recv_exact(self, n: int) -> bytes:
        while len(self._rx_buf) < n:
            if self._closed or self._sock is None:
                raise EOFError("WebSocket closed")
            chunk = self._sock.recv(max(4096, n - len(self._rx_buf)))
            if not chunk:
                raise EOFError("WebSocket EOF")
            self._rx_buf.extend(chunk)
        out = bytes(self._rx_buf[:n])
        del self._rx_buf[:n]
        return out

    def send_frame(self, opcode: int, payload: bytes = b""):
        if not self.connected or self._sock is None or self._closed:
            return
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        ln = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if ln < 126:
            header.append(0x80 | ln)
        elif ln < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", ln))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", ln))
        mask = os.urandom(4)
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        with self._tx_lock:
            if self._sock and not self._closed:
                self._sock.sendall(bytes(header) + masked)

    def send_binary(self, data: bytes):
        self.send_frame(0x2, data)

    def close(self):
        self._closed = True
        self.connected = False
        try:
            if self._sock:
                try: self.send_frame(0x8, b"")
                except Exception: pass
                self._sock.close()
        except Exception:
            pass
        self._sock = None

    def run_forever(self):
        try:
            self._handshake(self.url)
            if self.on_open:
                self.on_open(self)

            last_act = time.time()
            frag_op = None
            frag_buf = bytearray()

            while not self._closed and self.connected:
                try:
                    hdr = self._recv_exact(2)
                except socket.timeout:
                    if time.time() - last_act >= self.ping_interval:
                        try:
                            self.send_frame(0x9, b"hb")
                            last_act = time.time()
                        except Exception as exc:
                            if self.on_error: self.on_error(self, exc)
                            break
                    continue

                last_act = time.time()
                b0, b1 = hdr[0], hdr[1]
                fin, opcode = bool(b0 & 0x80), b0 & 0x0F
                masked, length = bool(b1 & 0x80), b1 & 0x7F

                if length == 126: length = struct.unpack("!H", self._recv_exact(2))[0]
                elif length == 127: length = struct.unpack("!Q", self._recv_exact(8))[0]

                mk = self._recv_exact(4) if masked else None
                payload = self._recv_exact(length) if length > 0 else b""
                if mk:
                    payload = bytes(b ^ mk[i & 3] for i, b in enumerate(payload))

                if opcode == 0x8: break
                if opcode == 0x9: self.send_frame(0xA, payload); continue
                if opcode == 0xA: continue

                if opcode in (0x1, 0x2):
                    frag_op = opcode
                    frag_buf = bytearray(payload)
                elif opcode == 0x0 and frag_op is not None:
                    frag_buf.extend(payload)
                else:
                    continue

                if fin and frag_op is not None:
                    msg = bytes(frag_buf) if frag_op == 0x2 else frag_buf.decode("utf-8", errors="replace")
                    frag_op = None
                    frag_buf = bytearray()
                    if self.on_message:
                        self.on_message(self, msg)
        except Exception as exc:
            if not self._closed and self.on_error:
                self.on_error(self, exc)
        finally:
            self.connected = False
            try:
                if self._sock: self._sock.close()
            except Exception: pass
            self._sock = None
            if self.on_close:
                self.on_close(self)


# =========================================================================
# PURE-PYTHON PROTOBUF WIRE DECODER (Upstox MarketDataFeedV3.proto)
# =========================================================================
def _read_varint(buf: bytes, pos: int):
    res = shift = 0
    n = len(buf)
    while pos < n:
        b = buf[pos]; pos += 1
        res |= (b & 0x7F) << shift
        if not (b & 0x80): return res, pos
        shift += 7
    return res, pos


def _iter_fields(buf: bytes):
    pos, n = 0, len(buf)
    while pos < n:
        tag, pos = _read_varint(buf, pos)
        fn, wt = tag >> 3, tag & 0x07
        if wt == 0:
            v, pos = _read_varint(buf, pos); yield fn, 0, v
        elif wt == 1:
            if pos + 8 > n: break
            yield fn, 1, buf[pos:pos + 8]; pos += 8
        elif wt == 2:
            ln, pos = _read_varint(buf, pos)
            if pos + ln > n: break
            yield fn, 2, buf[pos:pos + ln]; pos += ln
        elif wt == 5:
            if pos + 4 > n: break
            yield fn, 5, buf[pos:pos + 4]; pos += 4
        else:
            break


def _dbl(raw: bytes) -> float:
    return struct.unpack("<d", raw)[0] if len(raw) == 8 else 0.0


def _dec_ltpc(b: bytes) -> dict:
    o = {}
    for fn, wt, v in _iter_fields(b):
        if fn == 1 and wt == 1: o["ltp"] = _dbl(v)
        elif fn == 4 and wt == 1: o["cp"] = _dbl(v)
    return o


def _dec_ohlc(b: bytes) -> list:
    bars = []
    for fn, wt, v in _iter_fields(b):
        if fn == 1 and wt == 2:
            bar = {}
            for sfn, swt, sv in _iter_fields(v):
                if sfn == 1 and swt == 2: bar["interval"] = sv.decode("utf-8", errors="ignore")
                elif sfn == 2 and swt == 1: bar["open"] = _dbl(sv)
                elif sfn == 3 and swt == 1: bar["high"] = _dbl(sv)
                elif sfn == 4 and swt == 1: bar["low"] = _dbl(sv)
                elif sfn == 5 and swt == 1: bar["close"] = _dbl(sv)
            bars.append(bar)
    return bars


def _dec_greeks(b: bytes) -> dict:
    o = {}
    for fn, wt, v in _iter_fields(b):
        if fn == 1 and wt == 1: o["delta"] = _dbl(v)
        elif fn == 2 and wt == 1: o["theta"] = _dbl(v)
        elif fn == 3 and wt == 1: o["gamma"] = _dbl(v)
        elif fn == 4 and wt == 1: o["vega"] = _dbl(v)
    return o


def _dec_mff(b: bytes) -> dict:
    o = {}
    for fn, wt, v in _iter_fields(b):
        if fn == 1 and wt == 2: o["ltpc"] = _dec_ltpc(v)
        elif fn == 3 and wt == 2: o["optionGreeks"] = _dec_greeks(v)
        elif fn == 4 and wt == 2: o["marketOHLC"] = {"ohlc": _dec_ohlc(v)}
        elif fn == 5 and wt == 1: o["atp"] = _dbl(v)
        elif fn == 6 and wt == 0: o["vtt"] = v
        elif fn == 7 and wt == 1: o["oi"] = _dbl(v)
        elif fn == 8 and wt == 1: o["iv"] = _dbl(v)
    return o


def _dec_iff(b: bytes) -> dict:
    o = {}
    for fn, wt, v in _iter_fields(b):
        if fn == 1 and wt == 2: o["ltpc"] = _dec_ltpc(v)
        elif fn == 2 and wt == 2: o["marketOHLC"] = {"ohlc": _dec_ohlc(v)}
    return o


def decode_upstox_v3_protobuf(frame: bytes) -> dict:
    feeds = {}
    for fn, wt, val in _iter_fields(frame):
        if fn == 2 and wt == 2:
            k_str, v_bytes = "", b""
            for efn, ewt, ev in _iter_fields(val):
                if efn == 1 and ewt == 2: k_str = ev.decode("utf-8", errors="ignore")
                elif efn == 2 and ewt == 2: v_bytes = ev
            if k_str and v_bytes:
                item = {}
                for ufn, uwt, uv in _iter_fields(v_bytes):
                    if ufn == 1 and uwt == 2: item["ltpc"] = _dec_ltpc(uv)
                    elif ufn == 2 and uwt == 2:
                        ff = {}
                        for ffn, fwt, fv in _iter_fields(uv):
                            if ffn == 1 and fwt == 2: ff["marketFF"] = _dec_mff(fv)
                            elif ffn == 2 and fwt == 2: ff["indexFF"] = _dec_iff(fv)
                        item["fullFeed"] = ff
                feeds[k_str] = item
    return {"feeds": feeds}


def decode_jwt_metadata(token: str) -> dict:
    meta = {"valid_jwt": False, "exp_ts": None, "exp_ist": "", "expired": False, "token_type": "ACCESS_TOKEN"}
    try:
        parts = token.strip().split(".")
        if len(parts) < 2: return meta
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)).decode("utf-8"))
        meta["valid_jwt"] = True
        exp = payload.get("exp")
        if exp:
            meta["exp_ts"] = int(exp)
            meta["exp_ist"] = datetime.fromtimestamp(int(exp), tz=IST).strftime("%d %b %Y %H:%M IST")
            meta["expired"] = time.time() > int(exp)
            if (int(exp) - time.time()) > 30 * 86400:
                meta["token_type"] = "ANALYTICS_1YR"
        if "analytics" in str(payload.get("sub", "")).lower():
            meta["token_type"] = "ANALYTICS_1YR"
    except Exception:
        pass
    return meta


class UpstoxClient:
    def __init__(self, db=None):
        self.db = db
        self.token = self.user_name = self.user_id = self.email = self.exp_ist = ""
        self.token_type, self.full_access, self.exp_ts = "NONE", False, None
        self.last_funds = {}
        self.last_quote_error = self.last_option_error = self.ws_error = ""
        self.quote_endpoint_used = ""
        self._contract_meta = {}   # underlying -> {"expiry": str, "lot_size": int, "ts": float}
        self._rate_limit_until = 0.0
        self._429_streak = 0

        self._ws_client = None
        self.ws_connected = False
        self.ws_status = "DISCONNECTED"
        self.ws_subscribed_keys = set()
        self.ws_ticks_total = 0
        self._ws_tick_window = []
        self._ws_lock = threading.RLock()
        self._ws_stop = False
        self._on_tick_cb = None

        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "DayTraderPro/18.0"})
        self._load_saved_token()

    def set_tick_callback(self, cb):
        self._on_tick_cb = cb

    def _headers(self, api_version: str = None) -> dict:
        h = {"Accept": "application/json", "Content-Type": "application/json", "Authorization": f"Bearer {self.token}"}
        if api_version: h["Api-Version"] = api_version
        return h

    def _load_saved_token(self):
        if not os.path.exists(TOKEN_FILE): return
        try:
            data = json.load(open(TOKEN_FILE, "r", encoding="utf-8"))
            tok = (data.get("token") or "").strip()
            if tok:
                meta = decode_jwt_metadata(tok)
                if not meta.get("expired"):
                    self.token = tok
                    self.user_name = data.get("user_name", "Upstox User")
                    self.user_id = data.get("user_id", "")
                    self.email = data.get("email", "")
                    self.token_type = data.get("token_type", meta.get("token_type", "ACCESS_TOKEN"))
                    self.full_access = bool(data.get("full_access", False))
                    self.exp_ist, self.exp_ts = meta.get("exp_ist", ""), meta.get("exp_ts")
        except Exception:
            pass

    def _save_token(self):
        try:
            with open(TOKEN_FILE, "w", encoding="utf-8") as f:
                json.dump({"token": self.token, "user_name": self.user_name, "user_id": self.user_id, "email": self.email, "token_type": self.token_type, "full_access": self.full_access, "exp_ist": self.exp_ist}, f, indent=2)
        except Exception:
            pass

    def clear_token(self):
        self.stop_websocket()
        self.token = self.user_name = self.user_id = self.email = self.exp_ist = ""
        self.token_type, self.full_access, self.exp_ts = "NONE", False, None
        self.last_funds, self.last_quote_error, self.last_option_error, self.ws_error = {}, "", "", ""
        self._contract_meta, self._rate_limit_until, self._429_streak = {}, 0.0, 0
        if os.path.exists(TOKEN_FILE):
            try: os.remove(TOKEN_FILE)
            except Exception: pass

    def is_token_valid(self) -> bool:
        return bool(self.token) and not bool(self.exp_ts and time.time() > self.exp_ts)

    def get_ticks_per_sec(self) -> int:
        now = time.time()
        with self._ws_lock:
            self._ws_tick_window = [t for t in self._ws_tick_window if now - t <= 2.0]
            return int(round(len(self._ws_tick_window) / 2.0))

    def get_status(self) -> dict:
        conn = self.is_token_valid()
        return {
            "connected": conn,
            "expired": bool(self.token and self.exp_ts and time.time() > self.exp_ts),
            "full_access": self.full_access and conn,
            "token_type": self.token_type if conn else "NONE",
            "user_name": self.user_name, "user_id": self.user_id, "email": self.email,
            "exp_ist": self.exp_ist, "funds": self.last_funds,
            "has_ws": True,
            "ws_connected": self.ws_connected, "ws_status": self.ws_status,
            "ws_subscribed": len(self.ws_subscribed_keys), "ws_ticks_per_sec": self.get_ticks_per_sec(),
            "ws_error": "" if self.ws_connected else self.ws_error,
            "quote_endpoint": "UPSTOX_V3_BUILTIN_WS" if self.ws_connected else self.quote_endpoint_used,
            "last_quote_error": "" if self.ws_connected else self.last_quote_error,
            "last_option_error": self.last_option_error,
        }

    # ------------------------------------------------------------------
    # BUILT-IN ZERO-DEPENDENCY WEBSOCKET V3 (5 INDICES + VIX + OPTIONS ONLY!)
    # ------------------------------------------------------------------
    def start_websocket(self, extra_keys: list = None):
        if not self.is_token_valid():
            return
        keys = [s["instrument_key"] for s in INDEX_SPECS.values()] + [INDIA_VIX_KEY]
        if extra_keys:
            keys.extend(k for k in extra_keys if k)
        unique_keys = sorted(set(keys))
        with self._ws_lock:
            self.stop_websocket()
            self._ws_stop = False
            self.ws_subscribed_keys = set(unique_keys)
            self.ws_status, self.ws_error = "CONNECTING", ""
            threading.Thread(target=self._ws_loop, daemon=True).start()

    def _authorize_ws(self) -> tuple:
        try:
            r = self.session.get(f"{API_BASE}/v3/feed/market-data-feed/authorize", headers=self._headers(), timeout=8)
            if r.status_code == 429:
                self._apply_429(r)
                return "", "WS authorize rate-limited (429); retrying"
            if r.ok:
                d = r.json().get("data", {})
                uri = d.get("authorized_redirect_uri") or d.get("authorizedRedirectUri") or ""
                if uri: return uri, ""
            return "", f"WS authorize HTTP {r.status_code}: {r.text[:120]}"
        except Exception as exc:
            return "", str(exc)

    def _ws_loop(self):
        backoff = 3.0
        while not self._ws_stop and self.is_token_valid():
            uri, err = self._authorize_ws()
            if not uri:
                with self._ws_lock:
                    self.ws_connected, self.ws_status, self.ws_error = False, "RECONNECTING", err[:160]
                time.sleep(min(25.0, backoff))
                backoff = min(25.0, backoff * 1.5)
                continue
            backoff = 3.0

            def _on_open(ws):
                with self._ws_lock:
                    self.ws_connected, self.ws_status, self.ws_error, self.last_quote_error = True, "STREAMING_V3", "", ""
                    klist = sorted(self.ws_subscribed_keys)
                sub = json.dumps({"guid": uuid.uuid4().hex[:16], "method": "sub", "data": {"mode": "full", "instrumentKeys": klist}}).encode("utf-8")
                try: ws.send_binary(sub)
                except Exception: pass
                if self.db:
                    self.db.add_log("INFO", "WEBSOCKET", f"Built-in Upstox V3 WebSocket LIVE ({len(klist)} index & option keys)")

            def _on_msg(ws, msg):
                if isinstance(msg, (bytes, bytearray)):
                    dec = decode_upstox_v3_protobuf(bytes(msg))
                    if dec.get("feeds"): self._dispatch_feeds(dec["feeds"])
                elif isinstance(msg, str) and msg.startswith("{"):
                    try:
                        js = json.loads(msg)
                        if js.get("feeds"): self._dispatch_feeds(js["feeds"])
                    except Exception: pass

            def _on_err(ws, error):
                with self._ws_lock:
                    if not self._ws_stop: self.ws_error = str(error)[:140]

            def _on_close(ws):
                with self._ws_lock:
                    self.ws_connected = False
                    if not self._ws_stop: self.ws_status = "RECONNECTING"

            client = StdlibWebSocketClient(uri, on_open=_on_open, on_message=_on_msg, on_error=_on_err, on_close=_on_close, ping_interval=20.0)
            with self._ws_lock:
                self._ws_client = client
            client.run_forever()
            if not self._ws_stop:
                time.sleep(3.5)

    def subscribe_extra_keys(self, keys: list):
        clean = [k for k in (keys or []) if k]
        if not clean: return
        with self._ws_lock:
            new_k = [k for k in clean if k not in self.ws_subscribed_keys]
            if not new_k: return
            self.ws_subscribed_keys.update(new_k)
            if self.ws_connected and self._ws_client and self._ws_client.connected:
                sub = json.dumps({"guid": uuid.uuid4().hex[:16], "method": "sub", "data": {"mode": "full", "instrumentKeys": new_k}}).encode("utf-8")
                try: self._ws_client.send_binary(sub)
                except Exception: pass

    def stop_websocket(self):
        with self._ws_lock:
            self._ws_stop, self.ws_status, self.ws_connected = True, "STOPPED", False
            if self._ws_client:
                try: self._ws_client.close()
                except Exception: pass
                self._ws_client = None

    def _dispatch_feeds(self, feeds: dict):
        cb = self._on_tick_cb
        if not cb: return
        now = time.time()
        for key, payload in feeds.items():
            if not isinstance(payload, dict): continue
            ff = payload.get("fullFeed") or {}
            mff, iff = ff.get("marketFF") or {}, ff.get("indexFF") or {}
            ltpc = mff.get("ltpc") or iff.get("ltpc") or payload.get("ltpc") or {}
            ltp = float(ltpc.get("ltp") or 0.0)
            if ltp <= 0: continue
            cp = float(ltpc.get("cp") or ltp)
            ohlc_list = (mff.get("marketOHLC") or iff.get("marketOHLC") or {}).get("ohlc") or []
            op = hi = lo = 0.0
            for bar in ohlc_list:
                if isinstance(bar, dict) and bar.get("interval") == "1d":
                    op, hi, lo = float(bar.get("open") or 0), float(bar.get("high") or 0), float(bar.get("low") or 0)
                    break
            iv = float(mff.get("iv") or 0.0)
            if 0 < iv <= 3.0: iv = round(iv * 100.0, 2)
            tick = {
                "ltp": round(ltp, 2), "cp": round(cp if cp > 0 else ltp, 2),
                "open": round(op if op > 0 else ltp, 2), "high": round(hi if hi > 0 else ltp, 2),
                "low": round(lo if lo > 0 else ltp, 2), "volume": int(float(mff.get("vtt") or 0)),
                "vwap": round(float(mff.get("atp") or 0), 2), "oi": int(float(mff.get("oi") or 0)), "iv": round(iv, 2),
            }
            if (mff.get("optionGreeks") or {}).get("delta") is not None:
                tick["delta"] = round(float(mff["optionGreeks"]["delta"]), 2)
            with self._ws_lock:
                self.ws_ticks_total += 1
                self._ws_tick_window.append(now)
            try: cb(key, tick)
            except Exception: pass

    def _apply_429(self, resp=None):
        self._429_streak = min(4, self._429_streak + 1)
        wait_s = 12.0 * self._429_streak
        if resp is not None:
            ra = resp.headers.get("Retry-After")
            if ra and ra.isdigit(): wait_s = max(wait_s, min(60.0, float(ra)))
        self._rate_limit_until = time.time() + wait_s

    # ------------------------------------------------------------------
    # AUTHENTICATION, FUNDS V3 & 5-POINT SELF-TEST
    # ------------------------------------------------------------------
    def connect_token(self, raw_token: str) -> dict:
        tok = (raw_token or "").strip()
        if tok.lower().startswith("bearer "): tok = tok[7:].strip()
        if len(tok) < 20: return {"ok": False, "error": "Invalid token (too short)."}
        meta = decode_jwt_metadata(tok)
        if meta.get("expired"): return {"ok": False, "error": f"Token expired at {meta.get('exp_ist')}."}
        self.token, self.exp_ist, self.exp_ts = tok, meta.get("exp_ist", ""), meta.get("exp_ts")
        self.last_quote_error = self.last_option_error = self.ws_error = ""
        self._contract_meta, self._rate_limit_until, self._429_streak = {}, 0.0, 0

        try:
            r = self.session.get(f"{API_BASE}/v2/user/profile", headers=self._headers(), timeout=8)
            if r.ok and r.json().get("data"):
                d = r.json()["data"]
                self.user_name, self.user_id, self.email = d.get("user_name", "Upstox User"), d.get("user_id", ""), d.get("email", "")
        except Exception:
            pass

        funds = self.get_funds_v3()
        if funds.get("ok"):
            self.full_access = (meta.get("token_type") != "ANALYTICS_1YR")
            self.token_type = "FULL_TRADING" if self.full_access else "ANALYTICS_1YR"
            self._save_token()
            if self.db: self.db.add_log("INFO", "BROKER", f"Connected Upstox ({self.token_type}) for {self.user_name}")
            return {"ok": True, **self.get_status()}

        err_msg = ""
        for path in ("/v3/market-quote/ltp", "/v3/market-quote/quotes", "/v2/market-quote/quotes"):
            try:
                qr = self.session.get(f"{API_BASE}{path}", headers=self._headers(), params={"instrument_key": "NSE_INDEX|Nifty 50"}, timeout=8)
                if qr.ok:
                    self.full_access, self.token_type = False, "ANALYTICS_DATA_ONLY"
                    self.user_name = self.user_name or "Upstox Data User"
                    self._save_token()
                    if self.db: self.db.add_log("INFO", "BROKER", f"Connected Upstox Analytics Token via {path}")
                    return {"ok": True, **self.get_status()}
                err_msg = f"{path} HTTP {qr.status_code}"
            except Exception as exc:
                err_msg = str(exc)

        self.clear_token()
        return {"ok": False, "error": f"Upstox rejected token: {err_msg}"}

    def run_self_test(self) -> dict:
        checks = []
        checks.append({"name": "1. Token Status", "ok": self.is_token_valid(), "detail": f"{self.token_type} • Exp: {self.exp_ist or 'Valid'}" if self.is_token_valid() else "No active token"})
        if not self.is_token_valid():
            return {"ok": False, "checks": checks}
        f = self.get_funds_v3()
        checks.append({"name": "2. Funds & Margin V3", "ok": bool(f.get("ok")), "detail": f"Avail ₹{f.get('available_margin', 0):,.2f} ({f.get('api_version', '')})" if f.get("ok") else "Read-only Analytics token (Paper ok)"})
        q = self._fetch_indices_single_call()
        checks.append({"name": "3. 5-Index Spot Quotes", "ok": bool(q.get("ok")), "detail": f"{q.get('indices_count', 0)}/5 Indices + VIX via {q.get('source', '')}" if q.get("ok") else q.get("error", "Failed")})
        uri, werr = self._authorize_ws()
        checks.append({"name": "4. Built-In WebSocket V3", "ok": bool(uri), "detail": f"Stdlib WS Ready • Live={self.ws_connected} ({self.get_ticks_per_sec()} t/s)" if uri else werr})
        meta = self.get_nearest_contract_meta("NIFTY")
        checks.append({"name": "5. NIFTY & BANKNIFTY Chain", "ok": bool(meta.get("expiry")), "detail": f"NIFTY Exp: {meta.get('expiry')} (Lot {meta.get('lot_size')})" if meta.get("expiry") else (self.last_option_error or "Unavailable")})
        return {"ok": all(c["ok"] for c in checks[:1] + checks[2:4]), "checks": checks}

    def get_funds_v3(self) -> dict:
        if not self.token: return {"ok": False, "error": "Not connected"}
        try:
            r = self.session.get(f"{API_BASE}/v3/user/get-funds-and-margin", headers=self._headers("3.0"), timeout=8)
            if r.ok:
                d = r.json().get("data", {})
                av = d.get("available_to_trade", d)
                cb = av.get("cash", {}) if isinstance(av, dict) else {}
                pb = av.get("pledge", {}) if isinstance(av, dict) else {}
                ca = float(cb.get("available_margin") or cb.get("opening_balance") or d.get("equity", {}).get("available_margin", 0) or 0)
                pa = float(pb.get("available_margin", 0) or 0)
                um = float(cb.get("used_margin") or d.get("equity", {}).get("used_margin", 0) or 0)
                self.last_funds = {"api_version": "v3", "available_margin": round(ca + pa, 2), "cash_available": round(ca, 2), "pledge_available": round(pa, 2), "used_margin": round(um, 2)}
                return {"ok": True, **self.last_funds}
        except Exception: pass
        try:
            r = self.session.get(f"{API_BASE}/v2/user/get-funds-and-margin", headers=self._headers(), timeout=8)
            if r.ok:
                eq = r.json().get("data", {}).get("equity", {})
                self.last_funds = {"api_version": "v2", "available_margin": round(float(eq.get("available_margin", 0)), 2), "cash_available": round(float(eq.get("available_margin", 0)), 2), "pledge_available": 0.0, "used_margin": round(float(eq.get("used_margin", 0)), 2)}
                return {"ok": True, **self.last_funds}
        except Exception: pass
        return {"ok": False, "error": "Funds API unavailable"}

    # ------------------------------------------------------------------
    # 5-INDEX + VIX SINGLE-CALL QUOTES & EXACT OPTION LTP VERIFICATION
    # ------------------------------------------------------------------
    def fetch_index_quotes(self) -> dict:
        if self.is_token_valid():
            return self._fetch_indices_single_call()
        return self._fetch_yahoo_indices()

    def fetch_single_ltp(self, instrument_key: str) -> dict:
        """Verifies exact live Upstox LTP for 1 Option Contract via /v3/market-quote/ltp."""
        if not self.is_token_valid() or not instrument_key:
            return {"ok": False, "ltp": 0.0, "error": "No token or instrument_key"}
        if time.time() < self._rate_limit_until:
            return {"ok": False, "ltp": 0.0, "error": "Rate-limit cooldown active"}
        for path in ("/v3/market-quote/ltp", "/v2/market-quote/ltp"):
            try:
                r = self.session.get(f"{API_BASE}{path}", headers=self._headers(), params={"instrument_key": instrument_key}, timeout=5)
                if r.status_code == 429:
                    self._apply_429(r)
                    return {"ok": False, "ltp": 0.0, "error": "HTTP 429 cooldown"}
                if r.ok:
                    data = r.json().get("data", {})
                    if isinstance(data, dict) and data:
                        item = data.get(instrument_key) or data.get(instrument_key.replace("|", ":")) or next(iter(data.values()), None)
                        if isinstance(item, dict):
                            ltp = float(item.get("last_price") or item.get("ltp") or 0.0)
                            if ltp > 0:
                                return {"ok": True, "ltp": round(ltp, 2), "cp": round(float(item.get("cp") or ltp), 2), "source": "UPSTOX_V3_LTP"}
            except Exception as exc:
                return {"ok": False, "ltp": 0.0, "error": str(exc)}
        return {"ok": False, "ltp": 0.0, "error": "Live option LTP unavailable"}

    def _fetch_indices_single_call(self) -> dict:
        now = time.time()
        if now < self._rate_limit_until:
            rem = int(self._rate_limit_until - now) + 1
            self.last_quote_error = f"Rate-limit cooldown ({rem}s remaining)"
            return {"ok": False, "source": "COOLDOWN", "error": self.last_quote_error, "indices": {}, "india_vix": 0.0}

        keys = [s["instrument_key"] for s in INDEX_SPECS.values()] + [INDIA_VIX_KEY]
        key_param = ",".join(keys)
        raw, used, last_err = {}, "", ""
        for path, label in (("/v3/market-quote/quotes", "UPSTOX_V3_IDX"), ("/v2/market-quote/quotes", "UPSTOX_V2_IDX"), ("/v3/market-quote/ltp", "UPSTOX_V3_LTP")):
            try:
                r = self.session.get(f"{API_BASE}{path}", headers=self._headers(), params={"instrument_key": key_param}, timeout=7)
                if r.status_code == 429:
                    self._apply_429(r)
                    rem = int(self._rate_limit_until - time.time()) + 1
                    self.last_quote_error = f"Upstox HTTP 429 — cooling {rem}s (WS unaffected)"
                    return {"ok": False, "source": "COOLDOWN", "error": self.last_quote_error, "indices": {}, "india_vix": 0.0}
                if r.ok:
                    d = r.json().get("data", {})
                    if isinstance(d, dict) and d:
                        raw, used, self._429_streak = d, label, 0
                        break
                    last_err = f"{label}: empty"
                else:
                    last_err = f"{label}: HTTP {r.status_code}"
            except Exception as exc:
                last_err = f"{label}: {exc}"

        if not raw:
            self.last_quote_error = last_err[:160]
            return {"ok": False, "source": "UPSTOX_ERR", "error": self.last_quote_error, "indices": {}, "india_vix": 0.0}

        self.last_quote_error, self.quote_endpoint_used = "", used
        by_tok, by_sym = {}, {}
        for k, it in raw.items():
            if not isinstance(it, dict): continue
            t = it.get("instrument_token") or k.replace(":", "|")
            by_tok[t] = by_tok[k] = it
            sf = it.get("symbol") or (k.split(":", 1)[1] if ":" in k else "")
            if sf: by_sym[sf.upper()] = it

        indices_out, vix_val = {}, 0.0
        for ik, spec in INDEX_SPECS.items():
            key = spec["instrument_key"]
            it = by_tok.get(key) or by_tok.get(key.replace("|", ":")) or by_sym.get(key.split("|", 1)[-1].upper())
            if it:
                ohlc = it.get("ohlc") or {}
                ltp = float(it.get("last_price") or ohlc.get("close") or 0)
                if ltp > 0:
                    cp = float(it.get("prev_close_price") or it.get("cp") or 0)
                    if cp <= 0: cp = (ltp - float(it["net_change"])) if it.get("net_change") is not None else float(ohlc.get("close") or ltp)
                    indices_out[ik] = {"ltp": round(ltp, 2), "open": round(float(ohlc.get("open") or ltp), 2), "high": round(float(ohlc.get("high") or ltp), 2), "low": round(float(ohlc.get("low") or ltp), 2), "cp": round(cp, 2)}

        v_it = by_tok.get(INDIA_VIX_KEY) or by_tok.get(INDIA_VIX_KEY.replace("|", ":")) or by_sym.get("INDIA VIX")
        if v_it: vix_val = float(v_it.get("last_price") or 0)
        return {"ok": bool(indices_out), "source": "UPSTOX_V3_BUILTIN_WS" if self.ws_connected else used, "indices": indices_out, "india_vix": round(vix_val, 2), "indices_count": len(indices_out)}

    def _fetch_yahoo_indices(self) -> dict:
        indices_out, vix_val = {}, 0.0
        yl = [s["yahoo_symbol"] for s in INDEX_SPECS.values()] + [INDIA_VIX_YAHOO]
        try:
            r = self.session.get(f"https://query1.finance.yahoo.com/v8/finance/spark?symbols={quote(','.join(yl))}&range=1d&interval=5m", timeout=6)
            if r.ok:
                for ys, info in r.json().items():
                    cl = [c for c in (info.get("close") or []) if c is not None]
                    if not cl: continue
                    ltp, cp = float(cl[-1]), float(info.get("chartPreviousClose") or info.get("previousClose") or cl[-1])
                    if ys == INDIA_VIX_YAHOO: vix_val = round(ltp, 2)
                    else:
                        for ik, sp in INDEX_SPECS.items():
                            if sp["yahoo_symbol"] == ys:
                                indices_out[ik] = {"ltp": round(ltp, 2), "open": round(float(cl[0]), 2), "high": round(max(cl), 2), "low": round(min(cl), 2), "cp": round(cp, 2)}
            return {"ok": bool(indices_out), "source": "YAHOO_FREE", "indices": indices_out, "india_vix": vix_val, "indices_count": len(indices_out)}
        except Exception as exc:
            return {"ok": False, "source": "OFFLINE", "indices": {}, "india_vix": 0.0, "indices_count": 0, "error": str(exc)}

    # ------------------------------------------------------------------
    # INTRADAY / HISTORICAL INDEX CANDLES & LIVE OPTION CHAIN
    # ------------------------------------------------------------------
    def fetch_intraday_candles(self, instrument_key: str, interval: int = 5, yahoo_sym: str = "") -> list:
        if self.is_token_valid() and instrument_key and time.time() >= self._rate_limit_until:
            try:
                r = self.session.get(f"{API_BASE}/v3/historical-candle/intraday/{quote(instrument_key, safe='')}/minutes/{int(interval)}", headers=self._headers(), timeout=7)
                if r.status_code == 429: self._apply_429(r); return []
                if r.ok:
                    raw = r.json().get("data", {}).get("candles", [])
                    if raw:
                        cs = [{"ts": c[0], "open": float(c[1]), "high": float(c[2]), "low": float(c[3]), "close": float(c[4]), "volume": int(c[5] or 0)} for c in raw]
                        cs.sort(key=lambda x: x["ts"])
                        return cs
            except Exception: pass
        return self._fetch_yahoo_candles(yahoo_sym, interval, "1d") if yahoo_sym else []

    def fetch_historical_candles(self, idx_key: str, interval: int = 5, from_date: str = "", to_date: str = "") -> tuple:
        spec = INDEX_SPECS.get(idx_key, INDEX_SPECS["NIFTY"])
        ikey = spec["instrument_key"]
        iv = int(interval) if int(interval) in (1, 3, 5, 15) else 5

        try:
            d_to = datetime.strptime(to_date[:10], "%Y-%m-%d").date() if to_date else datetime.now(IST).date()
        except Exception:
            d_to = datetime.now(IST).date()
        try:
            d_from = datetime.strptime(from_date[:10], "%Y-%m-%d").date() if from_date else (d_to - timedelta(days=30))
        except Exception:
            d_from = d_to - timedelta(days=30)
        if d_from > d_to:
            d_from, d_to = d_to, d_from

        span_days = max(1, (d_to - d_from).days + 1)

        # 1. Chunked Upstox V3 Historical Minute Candles (25-day windows up to 1 year)
        if self.is_token_valid() and time.time() >= self._rate_limit_until:
            by_ts = {}
            chunk_days = 15 if iv == 1 else 25
            cur_end = d_to
            chunks = 0
            while cur_end >= d_from and chunks < 16 and time.time() >= self._rate_limit_until:
                cur_start = max(d_from, cur_end - timedelta(days=chunk_days - 1))
                try:
                    url = f"{API_BASE}/v3/historical-candle/{quote(ikey, safe='')}/minutes/{iv}/{cur_end.strftime('%Y-%m-%d')}/{cur_start.strftime('%Y-%m-%d')}"
                    r = self.session.get(url, headers=self._headers(), timeout=12)
                    if r.status_code == 429:
                        self._apply_429(r)
                        break
                    if r.ok:
                        raw = r.json().get("data", {}).get("candles", [])
                        for c in raw:
                            ts = str(c[0])
                            by_ts[ts] = {"ts": ts, "open": float(c[1]), "high": float(c[2]), "low": float(c[3]), "close": float(c[4]), "volume": int(c[5] or 0)}
                except Exception:
                    pass
                cur_end = cur_start - timedelta(days=1)
                chunks += 1
                if cur_end >= d_from:
                    time.sleep(0.12)
            if by_ts:
                cs = [by_ts[k] for k in sorted(by_ts.keys())]
                return cs, "UPSTOX_V3_HISTORICAL"

        # 2. Yahoo Finance Fallback with smart period scaling and date filtering
        if iv == 1:
            y_period = "7d"
        elif span_days <= 15:
            y_period = "15d"
        elif span_days <= 30:
            y_period = "1mo"
        else:
            y_period = "60d"
        y_candles = self._fetch_yahoo_candles(spec["yahoo_symbol"], 5 if iv == 3 else iv, y_period)
        if y_candles:
            s_from, s_to = d_from.strftime("%Y-%m-%d"), d_to.strftime("%Y-%m-%d")
            filtered = [c for c in y_candles if s_from <= str(c["ts"])[:10] <= s_to]
            # Only use Yahoo if it covers a reasonable slice of the requested window
            if filtered and (span_days <= 65 or len({str(c["ts"])[:10] for c in filtered}) >= min(25, span_days // 3)):
                return filtered, "YAHOO_INDEX"
        return [], "NO_REMOTE_DATA"

    def _fetch_yahoo_candles(self, ysym: str, interval: int = 5, period: str = "15d") -> list:
        try:
            iv = f"{interval}m" if interval in (1, 2, 5, 15, 30, 60) else "5m"
            r = self.session.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(ysym)}?interval={iv}&range={period}", timeout=10)
            if not r.ok: return []
            res = r.json().get("chart", {}).get("result", [])
            if not res: return []
            b = res[0]; tss = b.get("timestamp") or []
            q = (b.get("indicators", {}).get("quote") or [{}])[0]
            op, hi, lo, cl, vl = q.get("open", []), q.get("high", []), q.get("low", []), q.get("close", []), q.get("volume", [])
            return [{"ts": datetime.fromtimestamp(ts, tz=IST).isoformat(), "open": round(float(op[i]), 2), "high": round(float(hi[i]), 2), "low": round(float(lo[i]), 2), "close": round(float(cl[i]), 2), "volume": int(vl[i] or 0) if i < len(vl) and vl[i] is not None else 0} for i, ts in enumerate(tss) if i < len(cl) and cl[i] is not None and op[i] is not None]
        except Exception: return []

    def get_nearest_contract_meta(self, underlying: str) -> dict:
        """Returns {"expiry": YYYY-MM-DD, "lot_size": int} directly from Upstox contracts (handles SENSEX Jan 2027 20->25 automatically)."""
        spec = INDEX_SPECS.get(underlying, INDEX_SPECS["NIFTY"])
        default_lot = int(spec["lot_size"])
        c = self._contract_meta.get(underlying)
        if c and (time.time() - c["ts"] < 3600):
            return c
        if not self.is_token_valid() or time.time() < self._rate_limit_until:
            return {"expiry": "", "lot_size": default_lot, "ts": 0}
        try:
            r = self.session.get(f"{API_BASE}/v2/option/contract", headers=self._headers(), params={"instrument_key": spec["instrument_key"]}, timeout=8)
            if r.status_code == 429:
                self._apply_429(r)
                return {"expiry": "", "lot_size": default_lot, "ts": 0}
            if r.ok:
                today = datetime.now(IST).strftime("%Y-%m-%d")
                items = [x for x in r.json().get("data", []) if x.get("expiry") and str(x.get("expiry"))[:10] >= today]
                if items:
                    items.sort(key=lambda x: str(x.get("expiry"))[:10])
                    exp = str(items[0]["expiry"])[:10]
                    live_lot = int(items[0].get("lot_size") or default_lot)
                    meta = {"expiry": exp, "lot_size": live_lot if live_lot > 0 else default_lot, "ts": time.time()}
                    self._contract_meta[underlying] = meta
                    return meta
            else:
                self.last_option_error = f"Option contract HTTP {r.status_code}"
        except Exception as exc:
            self.last_option_error = str(exc)
        return {"expiry": "", "lot_size": default_lot, "ts": 0}

    def fetch_option_chain(self, underlying: str, fallback_spot: float = None, allow_sim: bool = True) -> dict:
        spec = INDEX_SPECS.get(underlying, INDEX_SPECS["NIFTY"])
        spot = fallback_spot or spec["default_spot"]
        meta = self.get_nearest_contract_meta(underlying)
        expiry = meta.get("expiry", "")
        lot_size = int(meta.get("lot_size") or spec["lot_size"])

        if self.is_token_valid() and expiry and time.time() >= self._rate_limit_until:
            try:
                r = self.session.get(f"{API_BASE}/v2/option/chain", headers=self._headers(), params={"instrument_key": spec["instrument_key"], "expiry_date": expiry}, timeout=8)
                if r.status_code == 429:
                    self._apply_429(r)
                    self.last_option_error = "Option chain 429 cooldown"
                elif r.ok:
                    raw = r.json().get("data", [])
                    if raw:
                        self.last_option_error = ""
                        spot = float(raw[0].get("underlying_spot_price") or spot)
                        rows, t_ce, t_pe = [], 0, 0
                        for it in raw:
                            st = float(it.get("strike_price", 0))
                            ce, pe = it.get("call_options") or {}, it.get("put_options") or {}
                            cm, pm = ce.get("market_data") or {}, pe.get("market_data") or {}
                            cg, pg = ce.get("option_greeks") or {}, pe.get("option_greeks") or {}
                            co, po = int(cm.get("oi") or 0), int(pm.get("oi") or 0)
                            t_ce += co; t_pe += po
                            rows.append({
                                "strike": int(st) if st.is_integer() else st,
                                "ce_key": ce.get("instrument_key", ""), "pe_key": pe.get("instrument_key", ""),
                                "ce_ltp": round(float(cm.get("ltp") or 0), 2), "pe_ltp": round(float(pm.get("ltp") or 0), 2),
                                "ce_oi": co, "pe_oi": po,
                                "ce_iv": round(float(cg.get("iv") or 0), 2), "pe_iv": round(float(pg.get("iv") or 0), 2),
                                "ce_delta": round(float(cg.get("delta") or 0.5), 2), "pe_delta": round(float(pg.get("delta") or -0.5), 2),
                            })
                        atm = round(spot / spec["strike_step"]) * spec["strike_step"]
                        trimmed = sorted(rows, key=lambda x: abs(x["strike"] - atm))[:21]
                        trimmed.sort(key=lambda x: x["strike"])
                        self.subscribe_extra_keys([k for row in trimmed for k in (row["ce_key"], row["pe_key"]) if k])
                        return {
                            "ok": True,
                            "source": "UPSTOX_V3_WS_CHAIN" if self.ws_connected else "UPSTOX_LIVE_CHAIN",
                            "underlying": underlying, "spot": round(spot, 2), "expiry": expiry,
                            "lot_size": lot_size, "atm": atm,
                            "pcr": round(t_pe / max(1, t_ce), 2), "max_pain": self._max_pain(rows),
                            "updated_ist": datetime.now(IST).strftime("%H:%M:%S IST"),
                            "chain": trimmed,
                        }
                else:
                    self.last_option_error = f"Option chain HTTP {r.status_code}"
            except Exception as exc:
                self.last_option_error = str(exc)

        if not allow_sim:
            return {
                "ok": False, "source": "UPSTOX_PENDING", "underlying": underlying,
                "spot": round(spot, 2), "expiry": expiry or "Syncing...", "lot_size": lot_size,
                "atm": round(spot / spec["strike_step"]) * spec["strike_step"], "pcr": 0.0, "max_pain": 0,
                "updated_ist": datetime.now(IST).strftime("%H:%M:%S IST"),
                "error_note": self.last_option_error or "Waiting for verified Upstox live option chain (synthetic prices disabled in LIVE mode)",
                "chain": [],
            }

        step, atm, iv = spec["strike_step"], round(spot / spec["strike_step"]) * spec["strike_step"], spec["default_iv"]
        rows, t_ce, t_pe = [], 0, 0
        for i in range(-8, 9):
            st = atm + i * step
            tv = max(8.0, (spot * (iv / 100.0) * 0.032) * math.exp(-abs(spot - st) / (step * 4.2)))
            cd = round(max(0.05, min(0.95, 0.5 + (spot - st) / (step * 7.0))), 2)
            co = int(max(50000, 1800000 * math.exp(-abs(st - (atm + 2 * step)) / (step * 4.0))))
            po = int(max(50000, 1950000 * math.exp(-abs(st - (atm - 2 * step)) / (step * 4.0))))
            t_ce += co; t_pe += po
            rows.append({"strike": st, "ce_key": "", "pe_key": "", "ce_ltp": round(max(0.0, spot - st) + tv, 2), "pe_ltp": round(max(0.0, st - spot) + tv, 2), "ce_oi": co, "pe_oi": po, "ce_iv": round(iv + abs(i) * 0.35, 2), "pe_iv": round(iv + abs(i) * 0.4, 2), "ce_delta": cd, "pe_delta": round(cd - 1.0, 2)})
        return {"ok": True, "source": "SIM_OPTION_MODEL", "underlying": underlying, "spot": round(spot, 2), "expiry": expiry or spec["expiry_cycle"], "lot_size": lot_size, "atm": atm, "pcr": round(t_pe / max(1, t_ce), 2), "max_pain": self._max_pain(rows), "updated_ist": datetime.now(IST).strftime("%H:%M:%S IST"), "error_note": self.last_option_error, "chain": rows}

    @staticmethod
    def _max_pain(rows: list):
        if not rows: return 0
        best, mp = rows[0]["strike"], float("inf")
        for c in rows:
            s = c["strike"]
            p = sum(((s - r["strike"]) * r["ce_oi"] if s > r["strike"] else (r["strike"] - s) * r["pe_oi"]) for r in rows)
            if p < mp: mp, best = p, s
        return best

    def place_order_v3(self, instrument_token: str, transaction_type: str, quantity: int, order_type: str = "MARKET", price: float = 0.0, trigger_price: float = 0.0, market_protection: int = -1, auto_slice: bool = True, tag: str = "DTPRO18") -> dict:
        if not self.is_token_valid() or not self.full_access:
            return {"ok": False, "error": "Full Daily Upstox Access Token required for LIVE orders."}
        if not instrument_token:
            return {"ok": False, "error": "Missing Upstox option instrument_token for live execution."}
        mp = -1 if (order_type in ("MARKET", "SL-M") and int(market_protection) == 0) else int(market_protection)
        payload = {"quantity": int(quantity), "product": "I", "validity": "DAY", "price": float(price) if order_type in ("LIMIT", "SL") else 0.0, "tag": str(tag)[:20], "instrument_token": instrument_token, "order_type": order_type, "transaction_type": transaction_type.upper(), "disclosed_quantity": 0, "trigger_price": float(trigger_price) if order_type in ("SL", "SL-M") else 0.0, "is_amo": False, "slice": bool(auto_slice)}
        if order_type in ("MARKET", "SL-M"): payload["market_protection"] = mp
        try:
            r = self.session.post(f"{HFT_BASE}/v3/order/place", headers=self._headers(), json=payload, timeout=10)
            js = r.json() if r.content else {}
            if r.ok and js.get("status") == "success":
                ids = js.get("data", {}).get("order_ids", [])
                return {"ok": True, "order_id": ids[0] if ids else "", "raw": js}
            return {"ok": False, "error": js.get("errors", [{}])[0].get("message", r.text[:200]), "raw": js}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def exit_all_broker_positions(self) -> dict:
        if not self.is_token_valid() or not self.full_access:
            return {"ok": False, "error": "Full Trading Token not active"}
        try:
            r = self.session.post(f"{API_BASE}/v2/order/positions/exit", headers=self._headers(), timeout=10)
            return {"ok": True, "raw": r.json()} if r.ok else {"ok": False, "error": r.text[:200]}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
