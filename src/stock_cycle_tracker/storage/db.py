"""Database schema and pooled connection management supporting PostgreSQL (Neon/Cloud) and SQLite.

When `DATABASE_URL` is set (e.g., Neon PostgreSQL in Render), uses a thread-safe
connection pool so queries reuse TLS connections instead of re-handshaking on every call.
Also stores pre-computed `latest_cycle_analyses` snapshots so dashboards with 2,000+ stocks
load in under a second without waiting on live Yahoo Finance requests.
"""

from __future__ import annotations

import os
from pathlib import Path
import queue
import re
import sqlite3
import threading
from typing import Any, Optional, Sequence


def _translate_sql_to_postgres(sql: str, append_returning_id: bool = False) -> str:
    """Translates `?` placeholders to `%s` and optionally appends `RETURNING id`."""
    parts = re.split(r"('(?:''|[^'])*')", sql)
    for i in range(0, len(parts), 2):
        parts[i] = parts[i].replace("?", "%s")
    translated = "".join(parts).strip()

    if append_returning_id:
        upper = translated.upper()
        if (
            upper.startswith("INSERT INTO")
            and "ON CONFLICT" not in upper
            and "RETURNING" not in upper
        ):
            translated = translated.rstrip(";") + " RETURNING id"

    return translated


class _PostgresCursorAdapter:
    """Makes a psycopg cursor behave identically to sqlite3.Cursor (supports `?` and `lastrowid`)."""

    def __init__(self, pg_cursor: Any) -> None:
        self._cur = pg_cursor
        self.lastrowid: Optional[int] = None

    @property
    def rowcount(self) -> int:
        return self._cur.rowcount

    def execute(self, sql: str, params: Sequence[Any] = ()) -> "_PostgresCursorAdapter":
        self.lastrowid = None
        pg_sql = _translate_sql_to_postgres(sql, append_returning_id=True)
        has_returning = pg_sql.upper().endswith("RETURNING ID")
        self._cur.execute(pg_sql, params or None)
        if has_returning:
            row = self._cur.fetchone()
            if row is not None:
                self.lastrowid = row["id"] if isinstance(row, dict) else row[0]
        return self

    def executemany(self, sql: str, seq_of_params: Sequence[Sequence[Any]]) -> "_PostgresCursorAdapter":
        self.lastrowid = None
        pg_sql = _translate_sql_to_postgres(sql, append_returning_id=False)
        self._cur.executemany(pg_sql, seq_of_params)
        return self

    def fetchone(self) -> Any:
        return self._cur.fetchone()

    def fetchall(self) -> list[Any]:
        return list(self._cur.fetchall())

    def close(self) -> None:
        self._cur.close()


class _PostgresConnectionAdapter:
    """Context-managed pooled psycopg connection exposing the same interface as sqlite3.Connection."""

    def __init__(self, pg_conn: Any, release_fn: Any = None) -> None:
        self._conn = pg_conn
        self._release_fn = release_fn
        self._broken = False

    def cursor(self) -> _PostgresCursorAdapter:
        return _PostgresCursorAdapter(self._conn.cursor())

    def execute(self, sql: str, params: Sequence[Any] = ()) -> _PostgresCursorAdapter:
        cur = self.cursor()
        return cur.execute(sql, params)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        if self._release_fn is not None:
            fn = self._release_fn
            self._release_fn = None
            fn(self._conn, broken=self._broken)
        else:
            try:
                self._conn.close()
            except Exception:
                pass

    def __enter__(self) -> "_PostgresConnectionAdapter":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if exc_type is not None:
            self._broken = True
            try:
                self._conn.rollback()
            except Exception:
                pass
        self.close()


class DatabaseManager:
    """Manages PostgreSQL (cloud, pooled) or SQLite (local) connections and schema migrations."""

    SQLITE_SCHEMA_SQL = """
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT UNIQUE NOT NULL,
        email TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        salt TEXT NOT NULL,
        full_name TEXT DEFAULT '',
        avatar_id TEXT DEFAULT 'bull_trader',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );

    CREATE TABLE IF NOT EXISTS watchlists (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        is_primary BOOLEAN DEFAULT FALSE,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(user_id, name)
    );

    CREATE TABLE IF NOT EXISTS stocks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
        symbol TEXT NOT NULL,
        company_name TEXT DEFAULT '',
        user_display_name TEXT DEFAULT '',
        nse_symbol TEXT,
        bse_code TEXT,
        preferred_exchange TEXT DEFAULT 'NSE',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );

    CREATE TABLE IF NOT EXISTS cycles (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
        watchlist_id INTEGER REFERENCES watchlists(id) ON DELETE CASCADE,
        stock_id INTEGER NOT NULL REFERENCES stocks(id) ON DELETE CASCADE,
        cycle_number INTEGER NOT NULL,
        reference_date DATE NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );

    CREATE TABLE IF NOT EXISTS market_data_cache (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        stock_symbol TEXT NOT NULL,
        trading_date DATE NOT NULL,
        open REAL,
        high REAL,
        low REAL,
        close REAL,
        volume INTEGER DEFAULT 0,
        source TEXT DEFAULT 'NSE',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(stock_symbol, trading_date)
    );

    CREATE TABLE IF NOT EXISTS alerts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
        stock_symbol TEXT NOT NULL,
        cycle_number INTEGER DEFAULT 1,
        condition_type TEXT NOT NULL,
        threshold_value REAL DEFAULT 0.0,
        target_bucket TEXT,
        is_enabled BOOLEAN DEFAULT TRUE,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        last_triggered_at TIMESTAMP
    );

    CREATE TABLE IF NOT EXISTS calculation_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        cycle_id INTEGER REFERENCES cycles(id) ON DELETE CASCADE,
        stock_symbol TEXT NOT NULL,
        cycle_number INTEGER NOT NULL,
        calculation_date DATE NOT NULL,
        actual_reference_date DATE,
        reference_high REAL,
        current_price REAL,
        price_type TEXT,
        percentage_change REAL,
        bucket TEXT,
        data_source TEXT,
        calculated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );

    CREATE TABLE IF NOT EXISTS latest_cycle_analyses (
        cycle_id INTEGER PRIMARY KEY REFERENCES cycles(id) ON DELETE CASCADE,
        recurring_reference_date DATE,
        actual_reference_trading_date DATE,
        reference_high REAL DEFAULT 0.0,
        reference_low REAL DEFAULT 0.0,
        current_price REAL DEFAULT 0.0,
        price_type TEXT DEFAULT 'CLOSE',
        calculation_date DATE,
        percentage_change REAL DEFAULT 0.0,
        bucket TEXT DEFAULT 'Syncing...',
        cycle_start_date DATE,
        cycle_end_date DATE,
        data_source TEXT DEFAULT 'PENDING',
        last_touched_ref_high_date DATE,
        days_since_ref_high_touch INTEGER,
        ref_high_retested BOOLEAN DEFAULT FALSE,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );

    CREATE TABLE IF NOT EXISTS sessions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        token_hash TEXT UNIQUE NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        expires_at TIMESTAMP NOT NULL
    );

    CREATE TABLE IF NOT EXISTS oauth_tickets (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        ticket_hash TEXT UNIQUE NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        expires_at TIMESTAMP NOT NULL
    );

    CREATE INDEX IF NOT EXISTS idx_cycles_stock_id ON cycles(stock_id);
    CREATE INDEX IF NOT EXISTS idx_cycles_user_watchlist ON cycles(user_id, watchlist_id);
    CREATE INDEX IF NOT EXISTS idx_stocks_user_symbol ON stocks(user_id, symbol);
    CREATE INDEX IF NOT EXISTS idx_watchlists_user ON watchlists(user_id);
    CREATE INDEX IF NOT EXISTS idx_alerts_user ON alerts(user_id);
    CREATE INDEX IF NOT EXISTS idx_market_data ON market_data_cache(stock_symbol, trading_date);
    CREATE INDEX IF NOT EXISTS idx_users_username ON users(username);
    CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);
    CREATE INDEX IF NOT EXISTS idx_sessions_token ON sessions(token_hash);
    CREATE TABLE IF NOT EXISTS password_reset_otps (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        otp_hash TEXT NOT NULL,
        attempts INTEGER DEFAULT 0,
        used BOOLEAN DEFAULT FALSE,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        expires_at TIMESTAMP NOT NULL
    );

    CREATE INDEX IF NOT EXISTS idx_oauth_tickets_hash ON oauth_tickets(ticket_hash);
    CREATE INDEX IF NOT EXISTS idx_password_reset_otps_user ON password_reset_otps(user_id);
    """

    POSTGRES_SCHEMA_STATEMENTS = [
        """
        CREATE TABLE IF NOT EXISTS users (
            id SERIAL PRIMARY KEY,
            username TEXT UNIQUE NOT NULL,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            salt TEXT NOT NULL,
            full_name TEXT DEFAULT '',
            avatar_id TEXT DEFAULT 'bull_trader',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS watchlists (
            id SERIAL PRIMARY KEY,
            user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            is_primary BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(user_id, name)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS stocks (
            id SERIAL PRIMARY KEY,
            user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
            symbol TEXT NOT NULL,
            company_name TEXT DEFAULT '',
            user_display_name TEXT DEFAULT '',
            nse_symbol TEXT,
            bse_code TEXT,
            preferred_exchange TEXT DEFAULT 'NSE',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS cycles (
            id SERIAL PRIMARY KEY,
            user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
            watchlist_id INTEGER REFERENCES watchlists(id) ON DELETE CASCADE,
            stock_id INTEGER NOT NULL REFERENCES stocks(id) ON DELETE CASCADE,
            cycle_number INTEGER NOT NULL,
            reference_date DATE NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS market_data_cache (
            id SERIAL PRIMARY KEY,
            stock_symbol TEXT NOT NULL,
            trading_date DATE NOT NULL,
            open DOUBLE PRECISION,
            high DOUBLE PRECISION,
            low DOUBLE PRECISION,
            close DOUBLE PRECISION,
            volume BIGINT DEFAULT 0,
            source TEXT DEFAULT 'NSE',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(stock_symbol, trading_date)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS alerts (
            id SERIAL PRIMARY KEY,
            user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
            stock_symbol TEXT NOT NULL,
            cycle_number INTEGER DEFAULT 1,
            condition_type TEXT NOT NULL,
            threshold_value DOUBLE PRECISION DEFAULT 0.0,
            target_bucket TEXT,
            is_enabled BOOLEAN DEFAULT TRUE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            last_triggered_at TIMESTAMP
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS calculation_snapshots (
            id SERIAL PRIMARY KEY,
            cycle_id INTEGER REFERENCES cycles(id) ON DELETE CASCADE,
            stock_symbol TEXT NOT NULL,
            cycle_number INTEGER NOT NULL,
            calculation_date DATE NOT NULL,
            actual_reference_date DATE,
            reference_high DOUBLE PRECISION,
            current_price DOUBLE PRECISION,
            price_type TEXT,
            percentage_change DOUBLE PRECISION,
            bucket TEXT,
            data_source TEXT,
            calculated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS latest_cycle_analyses (
            cycle_id INTEGER PRIMARY KEY REFERENCES cycles(id) ON DELETE CASCADE,
            recurring_reference_date DATE,
            actual_reference_trading_date DATE,
            reference_high DOUBLE PRECISION DEFAULT 0.0,
            reference_low DOUBLE PRECISION DEFAULT 0.0,
            current_price DOUBLE PRECISION DEFAULT 0.0,
            price_type TEXT DEFAULT 'CLOSE',
            calculation_date DATE,
            percentage_change DOUBLE PRECISION DEFAULT 0.0,
            bucket TEXT DEFAULT 'Syncing...',
            cycle_start_date DATE,
            cycle_end_date DATE,
            data_source TEXT DEFAULT 'PENDING',
            last_touched_ref_high_date DATE,
            days_since_ref_high_touch INTEGER,
            ref_high_retested BOOLEAN DEFAULT FALSE,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS sessions (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            token_hash TEXT UNIQUE NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            expires_at TIMESTAMP NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS oauth_tickets (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            ticket_hash TEXT UNIQUE NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            expires_at TIMESTAMP NOT NULL
        )
        """,
        "ALTER TABLE watchlists ADD COLUMN IF NOT EXISTS is_primary BOOLEAN DEFAULT FALSE",
        "ALTER TABLE stocks ADD COLUMN IF NOT EXISTS user_id INTEGER REFERENCES users(id) ON DELETE CASCADE",
        "ALTER TABLE cycles ADD COLUMN IF NOT EXISTS user_id INTEGER REFERENCES users(id) ON DELETE CASCADE",
        "ALTER TABLE cycles ADD COLUMN IF NOT EXISTS watchlist_id INTEGER REFERENCES watchlists(id) ON DELETE CASCADE",
        "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS user_id INTEGER REFERENCES users(id) ON DELETE CASCADE",
        "CREATE INDEX IF NOT EXISTS idx_cycles_stock_id ON cycles(stock_id)",
        "CREATE INDEX IF NOT EXISTS idx_cycles_user_watchlist ON cycles(user_id, watchlist_id)",
        "CREATE INDEX IF NOT EXISTS idx_stocks_user_symbol ON stocks(user_id, symbol)",
        "CREATE INDEX IF NOT EXISTS idx_watchlists_user ON watchlists(user_id)",
        "CREATE INDEX IF NOT EXISTS idx_alerts_user ON alerts(user_id)",
        "CREATE INDEX IF NOT EXISTS idx_market_data ON market_data_cache(stock_symbol, trading_date)",
        "CREATE INDEX IF NOT EXISTS idx_users_username ON users(username)",
        "CREATE INDEX IF NOT EXISTS idx_users_email ON users(email)",
        "CREATE INDEX IF NOT EXISTS idx_sessions_token ON sessions(token_hash)",
        """
        CREATE TABLE IF NOT EXISTS password_reset_otps (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            otp_hash TEXT NOT NULL,
            attempts INTEGER DEFAULT 0,
            used BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            expires_at TIMESTAMP NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_oauth_tickets_hash ON oauth_tickets(ticket_hash)",
        "CREATE INDEX IF NOT EXISTS idx_password_reset_otps_user ON password_reset_otps(user_id)",
    ]

    def __init__(self, db_path: Optional[str | Path] = None) -> None:
        self._memory_conn: Optional[sqlite3.Connection] = None
        self.database_url: Optional[str] = None
        self.is_postgres: bool = False
        self._pg_pool: queue.LifoQueue = queue.LifoQueue(maxsize=6)
        self._pool_lock = threading.Lock()

        env_url = os.environ.get("DATABASE_URL", "").strip()
        raw_arg = str(db_path) if db_path is not None else ""

        if raw_arg.startswith(("postgres://", "postgresql://")):
            self.database_url = raw_arg
        elif raw_arg != ":memory:" and env_url.startswith(("postgres://", "postgresql://")):
            self.database_url = env_url

        if self.database_url:
            if self.database_url.startswith("postgres://"):
                self.database_url = "postgresql://" + self.database_url[len("postgres://"):]
            self.is_postgres = True
            self.db_path = self.database_url
        else:
            if db_path is None:
                self.db_path = Path("stock_cycle_tracker.db")
            elif isinstance(db_path, str) and db_path == ":memory:":
                self.db_path = ":memory:"
            elif isinstance(db_path, str):
                self.db_path = Path(db_path)
            else:
                self.db_path = db_path

            if str(self.db_path) != ":memory:":
                if isinstance(self.db_path, Path):
                    self.db_path.parent.mkdir(parents=True, exist_ok=True)
            else:
                self._memory_conn = sqlite3.connect(":memory:", check_same_thread=False)
                self._memory_conn.row_factory = sqlite3.Row
                self._memory_conn.execute("PRAGMA foreign_keys = ON")

        self._init_schema()

    def _open_pg_conn(self) -> Any:
        import psycopg
        from psycopg.rows import dict_row

        return psycopg.connect(self.database_url, row_factory=dict_row, connect_timeout=10)

    def _release_pg_conn(self, pg_conn: Any, broken: bool = False) -> None:
        if broken or getattr(pg_conn, "closed", False):
            try:
                pg_conn.close()
            except Exception:
                pass
            return
        try:
            self._pg_pool.put_nowait(pg_conn)
        except queue.Full:
            try:
                pg_conn.close()
            except Exception:
                pass

    def get_connection(self) -> Any:
        if self.is_postgres:
            while True:
                try:
                    pg_conn = self._pg_pool.get_nowait()
                except queue.Empty:
                    pg_conn = self._open_pg_conn()
                    break
                if getattr(pg_conn, "closed", False):
                    continue
                try:
                    # Lightweight check so idle Neon connections auto-recover cleanly
                    pg_conn.execute("SELECT 1")
                    pg_conn.commit()
                    break
                except Exception:
                    try:
                        pg_conn.close()
                    except Exception:
                        pass
            return _PostgresConnectionAdapter(pg_conn, release_fn=self._release_pg_conn)

        if self._memory_conn is not None:
            return self._memory_conn
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    def _init_schema(self) -> None:
        if self.is_postgres:
            with self.get_connection() as conn:
                cur = conn.cursor()
                for stmt in self.POSTGRES_SCHEMA_STATEMENTS:
                    cur.execute(stmt)
                conn.commit()
            return

        with self.get_connection() as conn:
            if str(self.db_path) != ":memory:":
                try:
                    conn.execute("PRAGMA journal_mode = WAL")
                except sqlite3.OperationalError:
                    pass
            conn.executescript(self.SQLITE_SCHEMA_SQL)
            for stmt in (
                "ALTER TABLE watchlists ADD COLUMN is_primary BOOLEAN DEFAULT FALSE",
                "ALTER TABLE stocks ADD COLUMN user_id INTEGER REFERENCES users(id) ON DELETE CASCADE",
                "ALTER TABLE cycles ADD COLUMN user_id INTEGER REFERENCES users(id) ON DELETE CASCADE",
                "ALTER TABLE cycles ADD COLUMN watchlist_id INTEGER REFERENCES watchlists(id) ON DELETE CASCADE",
                "ALTER TABLE alerts ADD COLUMN user_id INTEGER REFERENCES users(id) ON DELETE CASCADE",
            ):
                try:
                    conn.execute(stmt)
                except sqlite3.OperationalError:
                    pass
            conn.commit()
