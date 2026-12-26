"""
Day Trader PRO v18.10 Studio — Local Terminal Security Vault
Provides optional enterprise-grade local Login ID + Password + 4-Digit Quick PIN protection
using salted PBKDF2-HMAC-SHA256 (200,000 rounds) and secure HttpOnly session tokens.
"""
import hashlib
import hmac
import json
import os
import secrets
import threading
import time


class SecurityVault:
    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        os.makedirs(self.data_dir, exist_ok=True)
        self.vault_path = os.path.join(self.data_dir, "terminal_security_vault.json")
        self._lock = threading.RLock()
        self._sessions = {}  # token -> {"username": str, "last_seen": float}
        self._cfg = self._load()
        self.bootstrap_from_env()

    def _load(self) -> dict:
        default = {
            "enabled": False,
            "username": "",
            "salt": "",
            "pw_hash": "",
            "pin_hash": "",
            "auto_lock_min": 15,
            "updated_at": 0,
        }
        if not os.path.isfile(self.vault_path):
            return default
        try:
            with open(self.vault_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                default.update(data)
        except Exception:
            pass
        return default

    def _save(self):
        tmp = self.vault_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._cfg, f, indent=2)
        os.replace(tmp, self.vault_path)

    @staticmethod
    def _derive(secret_text: str, salt_hex: str) -> str:
        dk = hashlib.pbkdf2_hmac(
            "sha256",
            str(secret_text).encode("utf-8"),
            bytes.fromhex(salt_hex),
            200_000,
        )
        return dk.hex()

    def is_enabled(self) -> bool:
        with self._lock:
            return bool(self._cfg.get("enabled") and self._cfg.get("pw_hash"))

    def is_authenticated(self, session_token: str) -> bool:
        with self._lock:
            if not self.is_enabled():
                return True
            if not session_token:
                return False
            sess = self._sessions.get(session_token)
            if not sess:
                return False
            auto_min = int(self._cfg.get("auto_lock_min") or 0)
            now = time.time()
            if auto_min > 0 and (now - sess["last_seen"]) > (auto_min * 60):
                self._sessions.pop(session_token, None)
                return False
            sess["last_seen"] = now
            return True

    def get_status(self, session_token: str = "") -> dict:
        with self._lock:
            enabled = self.is_enabled()
            authed = self.is_authenticated(session_token)
            return {
                "ok": True,
                "enabled": enabled,
                "locked": enabled and (not authed),
                "username": self._cfg.get("username", "") if enabled else "",
                "has_pin": bool(self._cfg.get("pin_hash")),
                "auto_lock_min": int(self._cfg.get("auto_lock_min") or 0),
            }

    def configure(self, username: str, password: str, pin: str = "", auto_lock_min: int = 15, current_password: str = "") -> tuple:
        uname = (username or "").strip()
        pw = str(password or "")
        pin_clean = (pin or "").strip()

        if len(uname) < 3:
            return {"ok": False, "error": "Username must be at least 3 characters."}, None
        if len(pw) < 6:
            return {"ok": False, "error": "Password must be at least 6 characters."}, None
        if pin_clean and (not pin_clean.isdigit() or len(pin_clean) != 4):
            return {"ok": False, "error": "Quick PIN must be exactly 4 digits (or leave blank)."}, None

        with self._lock:
            if self.is_enabled():
                if not current_password or not self._verify_secret(current_password, self._cfg.get("pw_hash", "")):
                    return {"ok": False, "error": "Current password is required to update security credentials."}, None

            salt = secrets.token_hex(16)
            self._cfg = {
                "enabled": True,
                "username": uname,
                "salt": salt,
                "pw_hash": self._derive(pw, salt),
                "pin_hash": self._derive(pin_clean, salt) if pin_clean else "",
                "auto_lock_min": max(0, min(240, int(auto_lock_min or 0))),
                "updated_at": int(time.time()),
            }
            self._save()
            tok = self._create_session(uname)
            return {"ok": True, **self.get_status(tok)}, tok

    def _verify_secret(self, raw_val: str, expected_hex: str) -> bool:
        salt = self._cfg.get("salt", "")
        if not salt or not expected_hex:
            return False
        cand = self._derive(raw_val, salt)
        return hmac.compare_digest(cand, expected_hex)

    def _create_session(self, username: str) -> str:
        tok = secrets.token_urlsafe(32)
        self._sessions[tok] = {"username": username, "last_seen": time.time()}
        return tok

    def login(self, username: str = "", password: str = "", pin: str = "") -> tuple:
        with self._lock:
            if not self.is_enabled():
                return {"ok": True, "locked": False}, ""

            pin_clean = (pin or "").strip()
            if pin_clean and self._cfg.get("pin_hash"):
                if self._verify_secret(pin_clean, self._cfg["pin_hash"]):
                    tok = self._create_session(self._cfg.get("username", "trader"))
                    return {"ok": True, **self.get_status(tok)}, tok
                return {"ok": False, "error": "Incorrect 4-digit PIN."}, None

            uname = (username or "").strip()
            if uname.lower() != str(self._cfg.get("username", "")).lower():
                return {"ok": False, "error": "Invalid Login ID or Password."}, None
            if not self._verify_secret(password or "", self._cfg.get("pw_hash", "")):
                return {"ok": False, "error": "Invalid Login ID or Password."}, None

            tok = self._create_session(self._cfg["username"])
            return {"ok": True, **self.get_status(tok)}, tok

    def lock(self, session_token: str = ""):
        with self._lock:
            if session_token:
                self._sessions.pop(session_token, None)
            else:
                self._sessions.clear()
            return self.get_status("")

    def disable(self, current_password: str) -> dict:
        with self._lock:
            if not self.is_enabled():
                return {"ok": True, **self.get_status("")}
            if not current_password or not self._verify_secret(current_password, self._cfg.get("pw_hash", "")):
                return {"ok": False, "error": "Current password is incorrect."}
            self._cfg["enabled"] = False
            self._cfg["pw_hash"] = ""
            self._cfg["pin_hash"] = ""
            self._cfg["salt"] = ""
            self._sessions.clear()
            self._save()
            return {"ok": True, **self.get_status("")}

    def bootstrap_from_env(self):
        """Auto-lock the public web terminal from environment variables on cloud boot."""
        env_user = (os.getenv("DT_ADMIN_USER") or "").strip()
        env_pass = os.getenv("DT_ADMIN_PASS") or ""
        env_pin = (os.getenv("DT_ADMIN_PIN") or "").strip()
        env_lock = int(os.getenv("DT_AUTO_LOCK_MIN", "30") or 30)
        if not env_user or not env_pass:
            return False
        if len(env_user) < 3 or len(env_pass) < 6:
            return False
        with self._lock:
            # Always ensure credentials match env vars when vault is not yet initialized
            if not self.is_enabled():
                salt = secrets.token_hex(16)
                self._cfg = {
                    "enabled": True,
                    "username": env_user,
                    "salt": salt,
                    "pw_hash": self._derive(env_pass, salt),
                    "pin_hash": self._derive(env_pin, salt) if (env_pin.isdigit() and len(env_pin) == 4) else "",
                    "auto_lock_min": max(0, min(240, env_lock)),
                    "updated_at": int(time.time()),
                }
                self._save()
                return True
        return False
