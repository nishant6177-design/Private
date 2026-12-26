"""
Day Trader PRO v18.10 Studio — Automated Backup, Health Telemetry & Diagnostics Manager
Uses SQLite's online backup API (zero corruption risk while algo is live) with 10-backup retention.
"""
import json
import os
import platform
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone, timedelta

IST = timezone(timedelta(hours=5, minutes=30))


class SystemManager:
    def __init__(self, data_dir: str, db_path: str, app_version: str = "18.10.0"):
        self.data_dir = data_dir
        self.db_path = db_path
        self.app_version = app_version
        self.started_at = time.time()
        self.backup_dir = os.path.join(self.data_dir, "backups")
        os.makedirs(self.backup_dir, exist_ok=True)
        self._lock = threading.RLock()

    def ensure_daily_backup(self) -> dict:
        today = datetime.now(IST).strftime("%Y-%m-%d")
        existing = self.list_backups()
        if any(today in b["name"] for b in existing):
            return {"ok": True, "skipped": True, "reason": "Today's backup already exists"}
        return self.create_backup(tag="auto")

    def create_backup(self, tag: str = "manual") -> dict:
        with self._lock:
            if not os.path.isfile(self.db_path):
                return {"ok": False, "error": "Database file not found yet."}
            ts = datetime.now(IST).strftime("%Y-%m-%d_%H-%M-%S")
            fname = f"day_trader_backup_{ts}_{tag}.db"
            dst_path = os.path.join(self.backup_dir, fname)
            try:
                src_conn = sqlite3.connect(self.db_path, timeout=20.0)
                dst_conn = sqlite3.connect(dst_path)
                with dst_conn:
                    src_conn.backup(dst_conn)
                dst_conn.close()
                src_conn.close()
                self._prune_old_backups(keep=10)
                size_kb = round(os.path.getsize(dst_path) / 1024.0, 1)
                return {"ok": True, "file": fname, "path": dst_path, "size_kb": size_kb}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

    def _prune_old_backups(self, keep: int = 10):
        files = sorted(
            [f for f in os.listdir(self.backup_dir) if f.endswith(".db")],
            reverse=True,
        )
        for old in files[keep:]:
            try:
                os.remove(os.path.join(self.backup_dir, old))
            except Exception:
                pass

    def list_backups(self) -> list:
        if not os.path.isdir(self.backup_dir):
            return []
        out = []
        for fn in sorted(os.listdir(self.backup_dir), reverse=True):
            if not fn.endswith(".db"):
                continue
            fp = os.path.join(self.backup_dir, fn)
            st = os.stat(fp)
            out.append({
                "name": fn,
                "size_kb": round(st.st_size / 1024.0, 1),
                "modified_ist": datetime.fromtimestamp(st.st_mtime, tz=IST).strftime("%Y-%m-%d %H:%M IST"),
            })
        return out[:15]

    def get_db_journal_mode(self) -> str:
        try:
            conn = sqlite3.connect(self.db_path, timeout=5.0)
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            conn.close()
            return str(mode).upper()
        except Exception:
            return "UNKNOWN"

    def get_status(self, engine=None, broker=None) -> dict:
        uptime_sec = int(max(0, time.time() - self.started_at))
        db_size_mb = round(os.path.getsize(self.db_path) / (1024 * 1024), 2) if os.path.isfile(self.db_path) else 0.0
        backups = self.list_backups()
        return {
            "ok": True,
            "app_version": self.app_version,
            "edition": "PRO WEB STUDIO",
            "python_version": sys.version.split()[0],
            "platform": f"{platform.system()} {platform.release()}",
            "frozen_exe": bool(getattr(sys, "frozen", False)),
            "uptime_sec": uptime_sec,
            "data_dir": self.data_dir,
            "backup_dir": self.backup_dir,
            "db_size_mb": db_size_mb,
            "db_journal_mode": self.get_db_journal_mode(),
            "backup_count": len(backups),
            "latest_backup": backups[0] if backups else None,
            "backups": backups,
            "engine_status": getattr(engine, "status", "UNKNOWN") if engine else "UNKNOWN",
            "ws_connected": bool(getattr(broker, "ws_connected", False)) if broker else False,
            "ws_ticks_per_sec": broker.get_ticks_per_sec() if (broker and hasattr(broker, "get_ticks_per_sec")) else 0,
        }

    def build_diagnostics_json(self, engine=None, broker=None, db=None) -> str:
        payload = {
            "generated_ist": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
            "system": self.get_status(engine=engine, broker=broker),
            "broker_status": {
                k: v for k, v in (broker.get_status() if broker else {}).items()
                if k not in ("token",)
            },
            "recent_audit_logs": db.get_logs(limit=60) if db else [],
        }
        return json.dumps(payload, indent=2)
