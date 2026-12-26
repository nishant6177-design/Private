"""
Production WSGI entry point for Day Trader PRO v18.10 Web Studio.
IMPORTANT: Always run with 1 worker + multiple threads so the single trading engine
daemon, WebSocket feed, SQLite WAL database, and session vault stay synchronized:
    gunicorn --workers 1 --threads 8 --timeout 120 --bind 0.0.0.0:${PORT:-8080} wsgi:app
"""
from server import app, bootstrap_web_app

bootstrap_web_app()
