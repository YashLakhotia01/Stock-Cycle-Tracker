"""Turnkey launcher and web server for Stock Cycle Tracker."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

SRC_DIR = Path(__file__).resolve().parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from stock_cycle_tracker.ui.app import build_app
from stock_cycle_tracker.ui.google_oauth import attach_google_oauth_routes, google_oauth_enabled


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Launch Stock Cycle Tracker web server.",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Host interface (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="Port to listen on (default: 8000)")
    parser.add_argument(
        "--db",
        default=os.environ.get("DB_PATH", "stock_cycle_tracker.db"),
        help="SQLite database path when DATABASE_URL is not set",
    )

    args = parser.parse_args()
    args.port = int(os.environ.get("PORT", args.port))
    args.host = os.environ.get("HOST", args.host)

    has_pg = os.environ.get("DATABASE_URL", "").strip().startswith(("postgres://", "postgresql://"))
    db_display = "PostgreSQL (DATABASE_URL — persistent cloud storage)" if has_pg else f"SQLite ({Path(args.db).resolve()})"

    print("============================================================")
    print("  Stock Cycle Tracker — Web UI")
    print(f"  Server URL:   http://{args.host}:{args.port}")
    print(f"  Database:     {db_display}")
    print(f"  Google OAuth: {'ENABLED' if google_oauth_enabled() else 'Not configured (set GOOGLE_CLIENT_ID & GOOGLE_CLIENT_SECRET)'}")
    print("============================================================")

    app = build_app(db_path=args.db)

    try:
        import uvicorn

        fastapi_app = app.as_fastapi()
        attach_google_oauth_routes(fastapi_app)
        uvicorn.run(fastapi_app, host=args.host, port=args.port)
    except Exception as exc:
        print(f"Notice: falling back to default Rio server ({exc})")
        app.run_as_web_server(host=args.host, port=args.port)

    return 0


if __name__ == "__main__":
    sys.exit(main())
