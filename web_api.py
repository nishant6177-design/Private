"""
Day Trader PRO v18.10 Web Studio — Security Vault, Cloud Diagnostics, DB Download & Static Asset Routes
"""
import os
from flask import jsonify, request, Response, send_from_directory, send_file, make_response

SESSION_COOKIE = "dtpro_session"


def register_web_routes(app, db, broker, engine, vault, sys_mgr, base_dir: str):
    """Attach web security gate, system health/backup APIs, DB download, and static assets."""

    def _set_session_cookie(resp, tok: str):
        resp.set_cookie(
            SESSION_COOKIE,
            tok,
            httponly=True,
            samesite="Lax",
            secure=bool(request.is_secure),
        )

    @app.before_request
    def web_security_gate():
        if not vault.is_enabled():
            return None
        path = request.path or "/"
        if (
            path == "/"
            or path == "/favicon.ico"
            or path.startswith("/static/")
            or path.startswith("/assets/")
            or path.startswith("/vendor/")
            or path == "/api/health"
            or path.startswith("/api/security/")
        ):
            return None
        tok = request.cookies.get(SESSION_COOKIE, "")
        if not vault.is_authenticated(tok):
            return jsonify({"ok": False, "locked": True, "error": "Terminal is locked. Please sign in to continue."}), 401
        return None

    # ---- Brand Assets, PWA Manifest, Offline Vendor JS & Audio Alerts ----
    @app.route("/favicon.ico")
    def web_favicon():
        assets_dir = os.path.join(base_dir, "assets")
        if os.path.isfile(os.path.join(assets_dir, "app_icon.ico")):
            return send_from_directory(assets_dir, "app_icon.ico", mimetype="image/x-icon")
        return ("", 204)

    @app.route("/assets/<path:filename>")
    def web_assets(filename):
        folder = os.path.join(base_dir, "assets")
        if os.path.isfile(os.path.join(folder, filename)):
            return send_from_directory(folder, filename)
        return ("", 404)

    @app.route("/vendor/<path:filename>")
    def web_vendor(filename):
        folder = os.path.join(base_dir, "static", "vendor")
        if os.path.isfile(os.path.join(folder, filename)):
            return send_from_directory(folder, filename)
        return ("", 404)

    # ---- Terminal Security Vault Endpoints ----
    @app.route("/api/security/status", methods=["GET"])
    def api_sec_status():
        tok = request.cookies.get(SESSION_COOKIE, "")
        return jsonify(vault.get_status(tok))

    @app.route("/api/security/setup", methods=["POST"])
    def api_sec_setup():
        b = request.get_json(silent=True) or {}
        res, tok = vault.configure(
            username=b.get("username", ""),
            password=b.get("password", ""),
            pin=b.get("pin", ""),
            auto_lock_min=int(b.get("auto_lock_min", 15) or 0),
            current_password=b.get("current_password", ""),
        )
        resp = make_response(jsonify(res), 200 if res.get("ok") else 400)
        if tok:
            _set_session_cookie(resp, tok)
        return resp

    @app.route("/api/security/login", methods=["POST"])
    def api_sec_login():
        b = request.get_json(silent=True) or {}
        res, tok = vault.login(
            username=b.get("username", ""),
            password=b.get("password", ""),
            pin=b.get("pin", ""),
        )
        resp = make_response(jsonify(res), 200 if res.get("ok") else 401)
        if tok:
            _set_session_cookie(resp, tok)
        return resp

    @app.route("/api/security/lock", methods=["POST"])
    def api_sec_lock():
        tok = request.cookies.get(SESSION_COOKIE, "")
        res = vault.lock(tok)
        resp = make_response(jsonify(res), 200)
        resp.delete_cookie(SESSION_COOKIE)
        return resp

    @app.route("/api/security/disable", methods=["POST"])
    def api_sec_disable():
        b = request.get_json(silent=True) or {}
        res = vault.disable(b.get("current_password", ""))
        resp = make_response(jsonify(res), 200 if res.get("ok") else 400)
        if res.get("ok"):
            resp.delete_cookie(SESSION_COOKIE)
        return resp

    # ---- System Health, Automated Backups, Downloadable DB & Diagnostics ----
    @app.route("/api/system/status", methods=["GET"])
    def api_sys_status():
        return jsonify(sys_mgr.get_status(engine=engine, broker=broker))

    @app.route("/api/system/backup", methods=["POST"])
    def api_sys_backup():
        res = sys_mgr.create_backup(tag="manual")
        if res.get("ok"):
            db.add_log("INFO", "BACKUP", f"Created manual SQLite backup: {res['file']} ({res['size_kb']} KB)")
        return jsonify(res), (200 if res.get("ok") else 500)

    @app.route("/api/system/download-db", methods=["GET"])
    def api_sys_download_db():
        res = sys_mgr.create_backup(tag="web_export")
        if not res.get("ok"):
            return jsonify(res), 500
        return send_file(
            res["path"],
            as_attachment=True,
            download_name=res["file"],
            mimetype="application/x-sqlite3",
        )

    @app.route("/api/system/diagnostics", methods=["GET"])
    def api_sys_diagnostics():
        txt = sys_mgr.build_diagnostics_json(engine=engine, broker=broker, db=db)
        return Response(
            txt,
            mimetype="application/json",
            headers={"Content-Disposition": "attachment; filename=day_trader_pro_v18.10_web_diagnostics.json"},
        )

    @app.route("/api/system/open-data-dir", methods=["POST"])
    def api_sys_open_dir():
        return jsonify({
            "ok": True,
            "web_mode": True,
            "download_url": "/api/system/download-db",
            "message": "Running in Web Edition — use /api/system/download-db to download a live SQLite backup.",
        })
