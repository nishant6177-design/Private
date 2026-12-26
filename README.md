# Day Trader PRO v18.10 — Index Options Web Studio

Converted from the desktop build into a cloud-ready, single-process multi-threaded Flask + Gunicorn web application.

## Key Web Upgrades
- **Cloud Port & Host Binding:** Automatically listens on `0.0.0.0:$PORT` (compatible with Render, Railway, Back4app, Fly.io, Cloud Run, and Linux VPS).
- **WSGI Safe Daemon Startup (`wsgi.py`):** Starts the live options engine, WebSocket feed, and daily backups cleanly under Gunicorn (`--workers 1 --threads 8`).
- **Auto-Lock Security Vault via Env Vars:** Set `DT_ADMIN_USER`, `DT_ADMIN_PASS`, and optional 4-digit `DT_ADMIN_PIN` in your cloud provider's Environment Variables so your public URL is always password-protected.
- **Browser SQLite Backup Download:** Replaced the desktop "Open Data Folder" action with `/api/system/download-db` so you can download a consistent SQLite backup directly from your browser.
- **PWA Support:** Includes `manifest.json` so you can install the web terminal to your phone or desktop home screen.
- **Clean Repo Security:** Excludes `upstox_token.json` and local `.db` files via `.gitignore`.

## Run Locally
```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python server.py
# Open http://localhost:8080
```

## Production Start Command (Render / Railway / VPS)
```bash
gunicorn --workers 1 --threads 8 --timeout 120 --bind 0.0.0.0:$PORT wsgi:app
```
> **Important:** Always keep `--workers 1` so only one background trading engine & WebSocket loop runs (prevents duplicate orders and SQLite write locks).
