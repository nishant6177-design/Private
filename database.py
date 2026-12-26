"""
Day Trader PRO v18.9 — Index Options SQLite Database
Stores Option Settings, Open Option Positions, Closed Option Trades, Saved Backtest Runs,
CSV Exports (Trades & Day-Wise Summary), and Option Audit Logs.
"""
import csv
import io
import json
import sqlite3
import threading
from datetime import datetime, timezone, timedelta
from config import DB_PATH, DEFAULT_SETTINGS

IST = timezone(timedelta(hours=5, minutes=30))


def now_ist_str() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")


def today_ist_str() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


class Database:
    def __init__(self, path: str = DB_PATH):
        self.path = path
        self._lock = threading.RLock()
        self._init_schema()

    def _conn(self):
        conn = sqlite3.connect(self.path, timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
        except Exception:
            pass
        return conn

    def _init_schema(self):
        with self._lock, self._conn() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS open_positions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT NOT NULL,
                    instrument_token TEXT DEFAULT '',
                    underlying TEXT NOT NULL,
                    exchange TEXT DEFAULT 'NSE',
                    strike REAL NOT NULL,
                    opt_type TEXT NOT NULL,
                    side TEXT NOT NULL,
                    qty INTEGER NOT NULL,
                    initial_qty INTEGER NOT NULL,
                    lot_size INTEGER NOT NULL,
                    entry REAL NOT NULL,
                    ltp REAL NOT NULL,
                    sl REAL NOT NULL,
                    initial_sl REAL NOT NULL,
                    tp1 REAL NOT NULL,
                    tp REAL NOT NULL,
                    partial_booked INTEGER DEFAULT 0,
                    tsl_active INTEGER DEFAULT 0,
                    exec_mode TEXT DEFAULT 'PAPER',
                    strategy TEXT DEFAULT '',
                    broker_order_id TEXT DEFAULT '',
                    opened_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS trade_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    trade_date TEXT NOT NULL,
                    closed_at TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    underlying TEXT NOT NULL,
                    side TEXT NOT NULL,
                    qty INTEGER NOT NULL,
                    entry REAL NOT NULL,
                    exit_price REAL NOT NULL,
                    gross_pnl REAL NOT NULL,
                    fees REAL NOT NULL,
                    net_pnl REAL NOT NULL,
                    r_multiple REAL DEFAULT 0,
                    reason TEXT NOT NULL,
                    exec_mode TEXT DEFAULT 'PAPER',
                    strategy TEXT DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS backtest_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    label TEXT NOT NULL,
                    preset TEXT NOT NULL,
                    single_index TEXT DEFAULT 'NIFTY',
                    strategy TEXT NOT NULL,
                    interval_min INTEGER NOT NULL,
                    from_date TEXT NOT NULL,
                    to_date TEXT NOT NULL,
                    capital REAL NOT NULL,
                    lots INTEGER DEFAULT 1,
                    target_rr REAL DEFAULT 2.0,
                    max_trades_per_day INTEGER DEFAULT 2,
                    daily_sl REAL DEFAULT 0,
                    daily_tp REAL DEFAULT 0,
                    daily_limit_mode TEXT DEFAULT 'INR',
                    source_label TEXT DEFAULT '',
                    candle_count INTEGER DEFAULT 0,
                    summary_json TEXT NOT NULL,
                    daily_json TEXT NOT NULL,
                    index_summary_json TEXT NOT NULL,
                    equity_json TEXT NOT NULL,
                    trades_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    level TEXT NOT NULL,
                    category TEXT NOT NULL,
                    symbol TEXT DEFAULT '',
                    message TEXT NOT NULL
                );
            """)
            bt_cols = {r["name"] for r in conn.execute("PRAGMA table_info(backtest_runs)")}
            if "daily_sl" not in bt_cols:
                conn.execute("ALTER TABLE backtest_runs ADD COLUMN daily_sl REAL DEFAULT 0")
            if "daily_tp" not in bt_cols:
                conn.execute("ALTER TABLE backtest_runs ADD COLUMN daily_tp REAL DEFAULT 0")
            if "daily_limit_mode" not in bt_cols:
                conn.execute("ALTER TABLE backtest_runs ADD COLUMN daily_limit_mode TEXT DEFAULT 'INR'")
            for k, v in DEFAULT_SETTINGS.items():
                conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, json.dumps(v)))

    # ---------------- SETTINGS ----------------
    def get_settings(self) -> dict:
        out = dict(DEFAULT_SETTINGS)
        with self._lock, self._conn() as conn:
            for row in conn.execute("SELECT key, value FROM settings"):
                try:
                    out[row["key"]] = json.loads(row["value"])
                except Exception:
                    out[row["key"]] = row["value"]
        return out

    def update_settings(self, updates: dict) -> dict:
        with self._lock, self._conn() as conn:
            for k, v in (updates or {}).items():
                if k in DEFAULT_SETTINGS:
                    conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (k, json.dumps(v)))
        return self.get_settings()

    # ---------------- OPEN POSITIONS ----------------
    def load_open_positions(self) -> list:
        with self._lock, self._conn() as conn:
            rows = conn.execute("SELECT * FROM open_positions ORDER BY id ASC").fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["partial_booked"] = bool(d["partial_booked"])
                d["tsl_active"] = bool(d["tsl_active"])
                out.append(d)
            return out

    def insert_position(self, pos: dict) -> int:
        with self._lock, self._conn() as conn:
            cur = conn.execute("""
                INSERT INTO open_positions (
                    symbol, instrument_token, underlying, exchange, strike, opt_type,
                    side, qty, initial_qty, lot_size, entry, ltp, sl, initial_sl,
                    tp1, tp, partial_booked, tsl_active, exec_mode, strategy, broker_order_id, opened_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                pos["symbol"], pos.get("instrument_token", ""), pos["underlying"], pos.get("exchange", "NSE"),
                float(pos["strike"]), pos["opt_type"], pos["side"],
                int(pos["qty"]), int(pos.get("initial_qty", pos["qty"])), int(pos["lot_size"]),
                float(pos["entry"]), float(pos["ltp"]), float(pos["sl"]), float(pos.get("initial_sl", pos["sl"])),
                float(pos["tp1"]), float(pos["tp"]),
                1 if pos.get("partial_booked") else 0, 1 if pos.get("tsl_active") else 0,
                pos.get("exec_mode", "PAPER"), pos.get("strategy", ""),
                pos.get("broker_order_id", ""), pos.get("opened_at", now_ist_str()),
            ))
            return cur.lastrowid

    def update_position(self, pos_id: int, fields: dict):
        allowed = {"qty", "ltp", "sl", "tp", "partial_booked", "tsl_active"}
        sets, vals = [], []
        for k, v in (fields or {}).items():
            if k in allowed:
                sets.append(f"{k} = ?")
                vals.append(int(v) if isinstance(v, bool) else v)
        if not sets:
            return
        vals.append(pos_id)
        with self._lock, self._conn() as conn:
            conn.execute(f"UPDATE open_positions SET {', '.join(sets)} WHERE id = ?", vals)

    def delete_position(self, pos_id: int):
        with self._lock, self._conn() as conn:
            conn.execute("DELETE FROM open_positions WHERE id = ?", (pos_id,))

    # ---------------- TRADE HISTORY ----------------
    def insert_history(self, rec: dict):
        with self._lock, self._conn() as conn:
            conn.execute("""
                INSERT INTO trade_history (
                    trade_date, closed_at, symbol, underlying, side, qty,
                    entry, exit_price, gross_pnl, fees, net_pnl, r_multiple, reason, exec_mode, strategy
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                rec.get("trade_date", today_ist_str()), rec.get("closed_at", now_ist_str()),
                rec["symbol"], rec["underlying"], rec["side"], int(rec["qty"]),
                float(rec["entry"]), float(rec["exit_price"]), float(rec["gross_pnl"]),
                float(rec["fees"]), float(rec["net_pnl"]), float(rec.get("r_multiple", 0.0)),
                rec["reason"], rec.get("exec_mode", "PAPER"), rec.get("strategy", ""),
            ))

    def get_history(self, limit: int = 200) -> list:
        with self._lock, self._conn() as conn:
            rows = conn.execute("SELECT * FROM trade_history ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]

    def get_history_range(self, from_date: str = "", to_date: str = "", underlying: str = "ALL", exec_mode: str = "ALL", limit: int = 5000) -> list:
        clauses, params = [], []
        if from_date:
            clauses.append("trade_date >= ?")
            params.append(from_date[:10])
        if to_date:
            clauses.append("trade_date <= ?")
            params.append(to_date[:10])
        if underlying and underlying.upper() != "ALL":
            clauses.append("UPPER(underlying) = ?")
            params.append(underlying.upper())
        if exec_mode and exec_mode.upper() != "ALL":
            clauses.append("UPPER(exec_mode) = ?")
            params.append(exec_mode.upper())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM trade_history {where} ORDER BY trade_date ASC, id ASC LIMIT ?",
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def get_today_summary(self) -> dict:
        with self._lock, self._conn() as conn:
            row = conn.execute("""
                SELECT COUNT(*) as total_trades,
                       SUM(CASE WHEN net_pnl > 0 THEN 1 ELSE 0 END) as wins,
                       COALESCE(SUM(gross_pnl), 0) as gross_pnl,
                       COALESCE(SUM(fees), 0) as fees,
                       COALESCE(SUM(net_pnl), 0) as net_pnl
                FROM trade_history WHERE trade_date = ?
            """, (today_ist_str(),)).fetchone()
            return dict(row) if row else {"total_trades": 0, "wins": 0, "gross_pnl": 0.0, "fees": 0.0, "net_pnl": 0.0}

    def clear_today_history(self):
        with self._lock, self._conn() as conn:
            conn.execute("DELETE FROM trade_history WHERE trade_date = ?", (today_ist_str(),))

    def clear_history(self):
        with self._lock, self._conn() as conn:
            conn.execute("DELETE FROM trade_history")

    def export_history_csv(self) -> str:
        rows = self.get_history(limit=5000)
        buf = io.StringIO()
        cols = ["id", "trade_date", "closed_at", "symbol", "underlying", "side", "qty", "entry", "exit_price", "gross_pnl", "fees", "net_pnl", "r_multiple", "reason", "exec_mode", "strategy"]
        writer = csv.DictWriter(buf, fieldnames=cols)
        writer.writeheader()
        for r in rows:
            writer.writerow({c: r.get(c, "") for c in cols})
        return buf.getvalue()

    # ---------------- SAVED BACKTEST RUNS ----------------
    def save_backtest_run(self, payload: dict) -> int:
        with self._lock, self._conn() as conn:
            cur = conn.execute("""
                INSERT INTO backtest_runs (
                    created_at, label, preset, single_index, strategy, interval_min,
                    from_date, to_date, capital, lots, target_rr, max_trades_per_day,
                    daily_sl, daily_tp, daily_limit_mode,
                    source_label, candle_count, summary_json, daily_json,
                    index_summary_json, equity_json, trades_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                now_ist_str(),
                payload.get("label", "Backtest Run"),
                payload.get("preset", "ALL"),
                payload.get("single_index", "NIFTY"),
                payload.get("strategy", "EMA_MOMENTUM"),
                int(payload.get("interval", 5)),
                payload.get("from_date", ""),
                payload.get("to_date", ""),
                float(payload.get("capital", 100000.0)),
                int(payload.get("lots", 1)),
                float(payload.get("target_rr", 2.0)),
                int(payload.get("max_trades_per_day", 2)),
                float(payload.get("daily_sl", 0.0)),
                float(payload.get("daily_tp", 0.0)),
                str(payload.get("daily_limit_mode", "INR")),
                payload.get("source_label", ""),
                int(payload.get("candle_count", 0)),
                json.dumps(payload.get("analytics", {})),
                json.dumps(payload.get("daily_breakdown", [])),
                json.dumps(payload.get("index_summary", {})),
                json.dumps({
                    "equity_curve": payload.get("equity_curve", []),
                    "daily_sparkline": payload.get("daily_sparkline", []),
                }),
                json.dumps(payload.get("trades", [])),
            ))
            run_id = cur.lastrowid
            # Keep the most recent 40 saved runs
            conn.execute("DELETE FROM backtest_runs WHERE id NOT IN (SELECT id FROM backtest_runs ORDER BY id DESC LIMIT 40)")
            return run_id

    def list_backtest_runs(self, limit: int = 30) -> list:
        with self._lock, self._conn() as conn:
            rows = conn.execute("""
                SELECT id, created_at, label, preset, single_index, strategy, interval_min,
                       from_date, to_date, capital, lots, target_rr, max_trades_per_day,
                       daily_sl, daily_tp, daily_limit_mode,
                       source_label, candle_count, summary_json
                FROM backtest_runs ORDER BY id DESC LIMIT ?
            """, (int(limit),)).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                try:
                    sm = json.loads(d.pop("summary_json") or "{}")
                except Exception:
                    sm = {}
                d["net_pnl"] = sm.get("net_pnl", 0.0)
                d["win_rate"] = sm.get("win_rate", 0.0)
                d["total_trades"] = sm.get("total_trades", 0)
                d["total_days"] = sm.get("total_days", 0)
                d["profit_factor"] = sm.get("profit_factor", 0.0)
                d["max_drawdown_pct"] = sm.get("max_drawdown_pct", 0.0)
                out.append(d)
            return out

    def get_backtest_run(self, run_id: int) -> dict:
        with self._lock, self._conn() as conn:
            row = conn.execute("SELECT * FROM backtest_runs WHERE id = ?", (int(run_id),)).fetchone()
            if not row:
                return None
            d = dict(row)
            analytics = json.loads(d.pop("summary_json") or "{}")
            daily_breakdown = json.loads(d.pop("daily_json") or "[]")
            index_summary = json.loads(d.pop("index_summary_json") or "{}")
            eq_obj = json.loads(d.pop("equity_json") or "{}")
            trades = json.loads(d.pop("trades_json") or "[]")
            return {
                "ok": True,
                "run_id": d["id"],
                "created_at": d["created_at"],
                "label": d["label"],
                "preset": d["preset"],
                "single_index": d["single_index"],
                "strategy": d["strategy"],
                "interval": d["interval_min"],
                "from_date": d["from_date"],
                "to_date": d["to_date"],
                "capital": d["capital"],
                "lots": d["lots"],
                "target_rr": d["target_rr"],
                "max_trades_per_day": d["max_trades_per_day"],
                "daily_sl": float(d.get("daily_sl") or 0.0),
                "daily_tp": float(d.get("daily_tp") or 0.0),
                "daily_limit_mode": d.get("daily_limit_mode") or "INR",
                "source_label": d["source_label"],
                "candle_count": d["candle_count"],
                "total_trades": analytics.get("total_trades", len(trades)),
                "wins": analytics.get("wins", 0),
                "win_rate": analytics.get("win_rate", 0.0),
                "net_pnl": analytics.get("net_pnl", 0.0),
                "total_fees": analytics.get("total_fees", 0.0),
                "profit_factor": analytics.get("profit_factor", 0.0),
                "max_drawdown_pct": analytics.get("max_drawdown_pct", 0.0),
                "sharpe": analytics.get("sharpe", 0.0),
                "analytics": analytics,
                "daily_breakdown": daily_breakdown,
                "index_summary": index_summary,
                "equity_curve": eq_obj.get("equity_curve", []),
                "daily_sparkline": eq_obj.get("daily_sparkline", []),
                "trades": trades,
            }

    def delete_backtest_run(self, run_id: int) -> bool:
        with self._lock, self._conn() as conn:
            cur = conn.execute("DELETE FROM backtest_runs WHERE id = ?", (int(run_id),))
            return cur.rowcount > 0

    def export_backtest_csv(self, run_id: int, export_type: str = "trades") -> str:
        run = self.get_backtest_run(run_id)
        if not run:
            return ""
        buf = io.StringIO()
        if (export_type or "trades").lower() == "daily":
            cols = ["date", "weekday", "trades", "wins", "losses", "gross_pnl", "fees", "net_pnl", "halt_reason", "symbols"]
            writer = csv.DictWriter(buf, fieldnames=cols)
            writer.writeheader()
            for d in run.get("daily_breakdown", []):
                if d.get("trades", 0) <= 0:
                    continue
                row = dict(d)
                row["symbols"] = "; ".join(d.get("symbols") or [])
                writer.writerow({c: row.get(c, "") for c in cols})
        else:
            cols = ["date", "type", "symbol", "underlying", "qty", "entry", "buy_value", "exit", "sell_value", "gross_pnl", "fees", "net_pnl", "pnl_pct", "r_multiple", "reason", "strategy"]
            writer = csv.DictWriter(buf, fieldnames=cols)
            writer.writeheader()
            for t in run.get("trades", []):
                writer.writerow({c: t.get(c, "") for c in cols})
        return buf.getvalue()

    # ---------------- AUDIT LOGS ----------------
    def add_log(self, level: str, category: str, message: str, symbol: str = ""):
        with self._lock, self._conn() as conn:
            conn.execute(
                "INSERT INTO audit_logs (ts, level, category, symbol, message) VALUES (?, ?, ?, ?, ?)",
                (now_ist_str(), level.upper(), category.upper(), symbol, message),
            )
            conn.execute("DELETE FROM audit_logs WHERE id NOT IN (SELECT id FROM audit_logs ORDER BY id DESC LIMIT 1000)")

    def get_logs(self, limit: int = 100) -> list:
        with self._lock, self._conn() as conn:
            rows = conn.execute("SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]

    def clear_logs(self):
        with self._lock, self._conn() as conn:
            conn.execute("DELETE FROM audit_logs")
