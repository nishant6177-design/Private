"""
Day Trader PRO v18 — Non-Blocking Telegram Alert Dispatcher (Index Options)
"""
import threading
import requests


class AlertDispatcher:
    def __init__(self, db):
        self.db = db

    def send(self, title: str, body: str, force: bool = False) -> dict:
        st = self.db.get_settings()
        if not force and not st.get("telegram_enabled"):
            return {"ok": False, "skipped": True}
        token = (st.get("telegram_bot_token") or "").strip()
        chat_id = (st.get("telegram_chat_id") or "").strip()
        if not token or not chat_id:
            return {"ok": False, "error": "Telegram bot token or chat ID not configured"}
        text = f"*{title}*\n{body}"
        if force:
            return self._post(token, chat_id, text)
        threading.Thread(target=self._post, args=(token, chat_id, text), daemon=True).start()
        return {"ok": True, "queued": True}

    def _post(self, token: str, chat_id: str, text: str) -> dict:
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": text, "parse_mode": "Markdown"},
                timeout=6,
            )
            js = r.json()
            return {"ok": True} if (r.ok and js.get("ok")) else {"ok": False, "error": js.get("description", f"HTTP {r.status_code}")}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
