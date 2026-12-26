"""
Day Trader PRO v18.10 — Index Options-Only Algo Server
Zero stock routes, zero stock polling — 100% focused on NSE & BSE Index Options.
Includes Day-Wise P&L Block Calendar Analytics for both Live Trading History and Backtest History.
"""
import os
import threading
from flask import Flask, jsonify, request, Response, send_from_directory
from flask_cors import CORS
from werkzeug.middleware.proxy_fix import ProxyFix

from config import APP_NAME, APP_VERSION, BASE_DIR, DATA_DIR, DB_PATH, HOST, PORT, INDEX_SPECS
from charges import calculate_option_charges
from database import Database
from alerts import AlertDispatcher
from broker_upstox import UpstoxClient
from options_engine import IndexOptionsEngine
from security_manager import SecurityVault
from system_manager import SystemManager
from web_api import register_web_routes

STATIC_DIR = os.path.join(BASE_DIR, "static")

app = Flask(__name__, static_folder=STATIC_DIR)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
CORS(app, supports_credentials=True)

db = Database()
alerts = AlertDispatcher(db)
broker = UpstoxClient(db=db)
engine = IndexOptionsEngine(db=db, broker=broker, alerts=alerts)
vault = SecurityVault(DATA_DIR)
sys_mgr = SystemManager(DATA_DIR, DB_PATH, app_version=APP_VERSION)
register_web_routes(app, db, broker, engine, vault, sys_mgr, base_dir=BASE_DIR)

_boot_lock = threading.Lock()
_booted = False


def bootstrap_web_app():
    """Idempotent startup hook invoked by both Gunicorn (wsgi.py) and direct python server.py."""
    global _booted
    with _boot_lock:
        if _booted:
            return
        _booted = True
        env_tok = (os.getenv("UPSTOX_ACCESS_TOKEN") or "").strip()
        if env_tok and not broker.is_token_valid():
            broker.connect_token(env_tok)
        engine.start_daemon()
        if broker.is_token_valid():
            engine.switch_to_live_feed()
        sys_mgr.ensure_daily_backup()
        db.add_log("INFO", "SERVER", f"{APP_NAME} initialized (Web Mode | Auth={'LOCKED' if vault.is_enabled() else 'OPEN'})")


@app.after_request
def add_no_cache_headers(resp):
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


@app.route("/")
def serve_ui():
    with open(os.path.join(STATIC_DIR, "index.html"), "r", encoding="utf-8") as f:
        return Response(f.read(), mimetype="text/html; charset=utf-8")


@app.route("/api/health")
def api_health():
    return jsonify({"ok": True, "app": APP_NAME, "version": APP_VERSION, "status": engine.status, "feed_mode": engine.feed_mode, "ws_connected": broker.ws_connected})


@app.route("/api/ticks")
def api_ticks():
    return jsonify(engine.get_fast_ticks(request.args.get("underlying", "NIFTY").upper()))


@app.route("/api/snapshot")
def api_snapshot():
    return jsonify({"ok": True, **engine.get_snapshot(request.args.get("underlying", "NIFTY").upper())})


@app.route("/api/chain")
def api_chain():
    u = request.args.get("underlying", "NIFTY").upper()
    if u not in INDEX_SPECS: u = "NIFTY"
    engine.active_underlying = u
    force = request.args.get("force", "0") == "1"
    cached = engine.option_chains.get(u)
    if not force and cached and str(cached.get("source", "")).startswith("UPSTOX") and cached.get("chain"):
        return jsonify(cached)
    return jsonify(engine.fetch_and_store_chain(u))


@app.route("/api/quick_order", methods=["POST"])
def api_quick_order():
    b = request.get_json(silent=True) or {}
    u = str(b.get("underlying", "NIFTY")).upper()
    ot = str(b.get("opt_type", "CE")).upper()
    st = db.get_settings()
    order, err = engine.build_option_order(u, ot, st, force_lots=int(b["lots"]) if b.get("lots") else None, force_strike=float(b["strike"]) if b.get("strike") else None)
    if not order:
        return jsonify({"ok": False, "error": err or f"No verified live Upstox price for {u} {ot}"}), 400
    res = engine.open_position(order, bypass_risk=bool(b.get("override_risk", True)))
    return jsonify(res), (200 if res.get("ok") else 400)


@app.route("/api/control", methods=["POST"])
def api_control():
    b = request.get_json(silent=True) or {}
    act = (b.get("action") or "").upper()
    with engine._lock:
        if act == "START":
            if engine.risk_locked: return jsonify({"ok": False, "error": f"Risk Locked: {engine.lock_reason}"}), 400
            engine.set_status("RUNNING"); db.add_log("INFO", "ALGO", f"Options Auto Engine STARTED ({engine.exec_mode} | {engine.feed_mode})")
        elif act == "PAUSE":
            engine.set_status("PAUSED"); db.add_log("INFO", "ALGO", "Options Engine PAUSED")
        elif act == "STOP":
            engine.set_status("STOPPED"); db.add_log("INFO", "ALGO", "Options Engine STOPPED")
        elif act == "KILL": return jsonify(engine.kill_all())
        elif act == "RESET_DAY": return jsonify(engine.reset_day())
        elif act == "UNLOCK":
            engine.risk_locked, engine.lock_reason, engine.entries_today = False, "", 0
            engine.stopouts, engine.cooldown, engine.last_traded_bar = {}, {}, {}
            if engine.status == "KILLED": engine.set_status("IDLE")
            db.add_log("INFO", "RISK", "Risk Lock & Counters Reset")
        elif act == "CLEAR_HISTORY": db.clear_history()
        elif act == "CLEAR_LOGS": db.clear_logs()
        elif act == "SET_FEED":
            m = (b.get("feed_mode") or "SIM").upper()
            if m == "LIVE": engine.switch_to_live_feed()
            else:
                broker.stop_websocket()
                engine.feed_mode, engine.feed_source = "SIM", "PAPER_SIM"
        elif act == "SET_MODE":
            m = (b.get("exec_mode") or "PAPER").upper()
            if m == "LIVE" and not broker.get_status()["full_access"]:
                return jsonify({"ok": False, "error": "Connect a Full Daily Upstox Access Token before enabling LIVE orders!"}), 400
            engine.exec_mode = "LIVE" if m == "LIVE" else "PAPER"
        elif act == "SET_SPEED":
            engine.sim_speed = max(1, min(10, int(b.get("speed", 1))))
        else:
            return jsonify({"ok": False, "error": f"Unknown action: {act}"}), 400
    return jsonify({"ok": True, "status": engine.status, "status_elapsed_sec": engine.status_elapsed_sec(), "risk_locked": engine.risk_locked, "lock_reason": engine.lock_reason, "feed_mode": engine.feed_mode, "exec_mode": engine.exec_mode})


@app.route("/api/positions/modify", methods=["POST"])
def api_mod():
    b = request.get_json(silent=True) or {}
    res = engine.modify_position(int(b.get("id", 0)), b.get("sl"), b.get("tp"))
    return jsonify(res), (200 if res.get("ok") else 400)


@app.route("/api/positions/exit", methods=["POST"])
def api_exit():
    b = request.get_json(silent=True) or {}
    res = engine.close_position(int(b.get("id", 0)), b.get("reason", "Manual"))
    return jsonify(res), (200 if res.get("ok") else 400)


@app.route("/api/settings", methods=["GET", "POST"])
def api_settings():
    if request.method == "POST":
        b = request.get_json(silent=True) or {}
        old_tf = db.get_settings().get("opt_timeframe", "5m")
        upd = db.update_settings(b)
        if b.get("opt_timeframe") and b["opt_timeframe"] != old_tf:
            engine.rehydrate_candles()
        return jsonify({"ok": True, "settings": upd})
    return jsonify({"ok": True, "settings": db.get_settings()})


@app.route("/api/export.csv")
def api_export_csv():
    return Response(db.export_history_csv(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=day_trader_v18.10_index_options_journal.csv"})


@app.route("/api/history/analytics")
def api_history_analytics():
    und = request.args.get("underlying", "ALL").upper()
    mode = request.args.get("mode", "ALL").upper()
    f_d = request.args.get("from", "")
    t_d = request.args.get("to", "")
    return jsonify(engine.get_live_history_analytics(underlying=und, exec_mode=mode, from_date=f_d, to_date=t_d))


@app.route("/api/history/integrated")
def api_history_integrated():
    rid = request.args.get("run_id")
    src = request.args.get("source", "ALL").upper()
    return jsonify(engine.get_integrated_trades(run_id=int(rid) if (rid and rid.isdigit()) else None, source=src))


@app.route("/api/charges/calc", methods=["POST"])
def api_charges():
    b = request.get_json(silent=True) or {}
    return jsonify({"ok": True, **calculate_option_charges(float(b.get("buy_price", 150)), float(b.get("sell_price", 175)), int(b.get("qty", 65)), str(b.get("exchange", "NSE")))})


@app.route("/api/alerts/test", methods=["POST"])
def api_alerts_test():
    b = request.get_json(silent=True) or {}
    if b.get("telegram_bot_token") or b.get("telegram_chat_id"):
        db.update_settings({"telegram_bot_token": b.get("telegram_bot_token", ""), "telegram_chat_id": b.get("telegram_chat_id", ""), "telegram_enabled": True})
    res = alerts.send("Day Trader PRO v18.10 Index Options", "Telegram Alerts are LIVE for Index Options.", force=True)
    return jsonify(res), (200 if res.get("ok") else 400)


@app.route("/api/upstox/token", methods=["GET", "POST", "DELETE"])
def api_upstox_token():
    if request.method == "POST":
        res = broker.connect_token((request.get_json(silent=True) or {}).get("token", ""))
        if res.get("ok"): engine.switch_to_live_feed()
        return jsonify(res), (200 if res.get("ok") else 400)
    if request.method == "DELETE":
        broker.clear_token()
        with engine._lock:
            if engine.exec_mode == "LIVE": engine.exec_mode = "PAPER"
            engine.feed_mode, engine.feed_source = "SIM", "PAPER_SIM"
        return jsonify({"ok": True, **broker.get_status()})
    return jsonify({"ok": True, **broker.get_status()})


@app.route("/api/upstox/test")
def api_upstox_test():
    return jsonify(broker.run_self_test())


@app.route("/api/backtest/run", methods=["POST"])
def api_bt():
    b = request.get_json(silent=True) or {}
    st = db.get_settings()
    res = engine.run_backtest(
        preset=str(b.get("preset", "SINGLE")).upper(),
        single_index=str(b.get("single_index", "NIFTY")).upper(),
        strategy=str(b.get("strategy", "PRO_TREND_RIDER")).upper(),
        interval=int(b.get("interval", 15)),
        from_date=str(b.get("from_date", "")),
        to_date=str(b.get("to_date", "")),
        capital=float(b.get("capital", st.get("opt_capital", 100000))),
        target_rr=float(b.get("target_rr", 2.5)),
        lots=int(b.get("lots", 1)),
        max_trades_per_day=int(b.get("max_trades_per_day", 1)),
        daily_sl=float(b.get("daily_sl", 0.0) or 0.0),
        daily_tp=float(b.get("daily_tp", 0.0) or 0.0),
        daily_limit_mode=str(b.get("daily_limit_mode", "INR")).upper(),
        use_trailing_sl=bool(b.get("use_trailing_sl", True)),
        adx_filter=bool(b.get("adx_filter", True)),
        min_adx=float(b.get("min_adx", 20.0) or 20.0),
        skip_midday=bool(b.get("skip_midday", True)),
        theta_pct_hr=float(b.get("theta_pct_hr", 0.75) or 0.0),
        slippage_pct=float(b.get("slippage_pct", 0.35) or 0.0),
        strict_real_data=bool(b.get("strict_real_data", False)),
        save_run=bool(b.get("save_run", True)),
    )
    return jsonify(res), (200 if res.get("ok") else 400)


@app.route("/api/backtest/optimize", methods=["POST"])
def api_bt_optimize():
    b = request.get_json(silent=True) or {}
    st = db.get_settings()
    res = engine.run_walk_forward_optimizer(
        from_date=str(b.get("from_date", "")),
        to_date=str(b.get("to_date", "")),
        capital=float(b.get("capital", st.get("opt_capital", 100000))),
        lots=int(b.get("lots", 1)),
        daily_sl=float(b.get("daily_sl", 2000.0) or 0.0),
        daily_tp=float(b.get("daily_tp", 5000.0) or 0.0),
        daily_limit_mode=str(b.get("daily_limit_mode", "INR")).upper(),
        theta_pct_hr=float(b.get("theta_pct_hr", 0.75) or 0.0),
        slippage_pct=float(b.get("slippage_pct", 0.35) or 0.0),
        strict_real_data=bool(b.get("strict_real_data", False)),
        focus_index=str(b.get("focus_index", "TOP3")).upper(),
    )
    return jsonify(res), (200 if res.get("ok") else 400)


@app.route("/api/backtest/runs", methods=["GET"])
def api_bt_runs():
    return jsonify({"ok": True, "runs": db.list_backtest_runs(limit=30)})


@app.route("/api/backtest/runs/<int:run_id>", methods=["GET", "DELETE"])
def api_bt_run_one(run_id: int):
    if request.method == "DELETE":
        ok = db.delete_backtest_run(run_id)
        return jsonify({"ok": ok}), (200 if ok else 404)
    run = db.get_backtest_run(run_id)
    if not run:
        return jsonify({"ok": False, "error": "Backtest run not found"}), 404
    return jsonify(run)


@app.route("/api/backtest/export.csv")
def api_bt_export_csv():
    rid = request.args.get("run_id", "")
    etype = request.args.get("type", "trades").lower()
    if not rid.isdigit():
        runs = db.list_backtest_runs(limit=1)
        if not runs:
            return Response("No backtest runs saved yet\n", mimetype="text/csv")
        rid = str(runs[0]["id"])
    csv_text = db.export_backtest_csv(int(rid), export_type=etype)
    if not csv_text:
        return jsonify({"ok": False, "error": "Backtest run not found"}), 404
    fname = f"day_trader_v18.10_backtest_{rid}_{etype}.csv"
    return Response(csv_text, mimetype="text/csv", headers={"Content-Disposition": f"attachment; filename={fname}"})


@app.route("/api/timemachine/run", methods=["POST"])
def api_mc():
    b = request.get_json(silent=True) or {}
    return jsonify(engine.run_monte_carlo(
        str(b.get("underlying", "NIFTY")).upper(),
        float(b.get("entry", 150)), float(b.get("sl", 132)), float(b.get("tp", 186)),
        int(b.get("qty", 65)), int(b.get("bars", 40)), int(b.get("iterations", 10000)),
    ))


if __name__ == "__main__":
    bootstrap_web_app()
    print("\n============================================================")
    print(f"  {APP_NAME}")
    print(f"  Open in Browser: http://{HOST}:{PORT}")
    print("============================================================\n")
    app.run(host=HOST, port=PORT, debug=False, threaded=True)
