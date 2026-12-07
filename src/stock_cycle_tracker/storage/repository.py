"""Repository implementation (PostgreSQL & SQLite) for users, watchlists, stocks, cycles, and cache.

Watchlist 1 is always preserved as the user's primary watchlist container (it cannot be
accidentally deleted as a whole tab), while stocks and individual cycles inside Watchlist 1
remain 100% editable: you can add stocks, delete stocks, add multiple listing/reference date
cycles per stock, edit any cycle's reference date, or delete individual cycles freely.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, List, Optional, Sequence, Tuple

from stock_cycle_tracker.domain.models import (
    Cycle,
    CycleAnalysis,
    ExchangePreference,
    CycleStatus,
    NormalizedOHLC,
    PriceType,
    Stock,
    Watchlist,
)
from stock_cycle_tracker.domain.user import User
from stock_cycle_tracker.storage.db import DatabaseManager


def _utc_str(dt: Optional[datetime] = None) -> str:
    val = dt or datetime.now(timezone.utc)
    if val.tzinfo is not None:
        val = val.astimezone(timezone.utc)
    return val.strftime("%Y-%m-%d %H:%M:%S")


def _to_date(val: Any) -> date:
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    return date.fromisoformat(str(val)[:10])


def _to_datetime(val: Any) -> datetime:
    if isinstance(val, datetime):
        return val
    if isinstance(val, str):
        return datetime.fromisoformat(val)
    return datetime.now(timezone.utc)


class StockCycleRepository:
    """Provides relational CRUD with strict per-user isolation and flexible multi-watchlist cycles."""

    def __init__(self, db_manager: DatabaseManager) -> None:
        self.db = db_manager

    # ------------------ User Account CRUD ------------------

    def create_user(self, user: User) -> User:
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO users (username, email, password_hash, salt, full_name, avatar_id)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    user.username.strip().lower(),
                    user.email.strip().lower(),
                    user.password_hash,
                    user.salt,
                    user.full_name.strip(),
                    user.avatar_id,
                ),
            )
            conn.commit()
            user.id = cur.lastrowid
            if user.id is not None:
                cur.execute(
                    """
                    INSERT INTO watchlists (user_id, name, is_primary)
                    VALUES (?, ?, ?)
                    ON CONFLICT (user_id, name) DO NOTHING
                    """,
                    (user.id, "Watchlist 1", True),
                )
                conn.commit()
            return user

    def get_user_by_id(self, user_id: int) -> Optional[User]:
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT * FROM users WHERE id = ?", (user_id,))
            row = cur.fetchone()
            return self._row_to_user(row) if row else None

    def get_user_by_username(self, username: str) -> Optional[User]:
        uname = username.strip().lower()
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT * FROM users WHERE username = ?", (uname,))
            row = cur.fetchone()
            return self._row_to_user(row) if row else None

    def get_user_by_email(self, email: str) -> Optional[User]:
        em = email.strip().lower()
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT * FROM users WHERE email = ?", (em,))
            row = cur.fetchone()
            return self._row_to_user(row) if row else None

    @staticmethod
    def _row_to_user(row) -> User:
        return User(
            id=row["id"],
            username=row["username"],
            email=row["email"],
            password_hash=row["password_hash"],
            salt=row["salt"],
            full_name=row["full_name"],
            avatar_id=row["avatar_id"],
            created_at=_to_datetime(row["created_at"]),
        )

    def update_user_profile(self, user_id: int, full_name: str, avatar_id: str) -> bool:
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                UPDATE users SET full_name = ?, avatar_id = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (full_name.strip(), avatar_id, user_id),
            )
            conn.commit()
            return cur.rowcount > 0

    # ------------------ Session & OAuth Ticket CRUD ------------------

    def create_session(self, user_id: int, token_hash: str, ttl_days: int = 30) -> None:
        expires_at = _utc_str(datetime.now(timezone.utc) + timedelta(days=int(ttl_days)))
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO sessions (user_id, token_hash, expires_at) VALUES (?, ?, ?)",
                (user_id, token_hash, expires_at),
            )
            conn.commit()

    def get_session_user_id(self, token_hash: str) -> Optional[int]:
        now_str = _utc_str()
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT user_id FROM sessions WHERE token_hash = ? AND expires_at > ?",
                (token_hash, now_str),
            )
            row = cur.fetchone()
            return int(row["user_id"]) if row else None

    def delete_session(self, token_hash: str) -> None:
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
            conn.commit()

    def purge_expired_sessions(self) -> int:
        now_str = _utc_str()
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM sessions WHERE expires_at <= ?", (now_str,))
            conn.commit()
            return cur.rowcount

    def create_oauth_ticket(self, user_id: int, ticket_hash: str, ttl_seconds: int = 120) -> None:
        expires_at = _utc_str(datetime.now(timezone.utc) + timedelta(seconds=int(ttl_seconds)))
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO oauth_tickets (user_id, ticket_hash, expires_at) VALUES (?, ?, ?)",
                (user_id, ticket_hash, expires_at),
            )
            conn.commit()

    def consume_oauth_ticket(self, ticket_hash: str) -> Optional[int]:
        now_str = _utc_str()
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT id, user_id FROM oauth_tickets WHERE ticket_hash = ? AND expires_at > ?",
                (ticket_hash, now_str),
            )
            row = cur.fetchone()
            if not row:
                return None
            cur.execute("DELETE FROM oauth_tickets WHERE id = ?", (row["id"],))
            cur.execute("DELETE FROM oauth_tickets WHERE expires_at <= ?", (now_str,))
            conn.commit()
            return int(row["user_id"])

    # ------------------ Watchlist CRUD ------------------

    def get_or_create_default_watchlist(self, user_id: Optional[int] = None) -> Watchlist:
        """Returns the user's primary Watchlist 1, creating it if missing."""
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            if user_id is not None:
                cur.execute(
                    "SELECT * FROM watchlists WHERE user_id = ? ORDER BY is_primary DESC, id ASC LIMIT 1",
                    (user_id,),
                )
            else:
                cur.execute(
                    "SELECT * FROM watchlists WHERE user_id IS NULL ORDER BY is_primary DESC, id ASC LIMIT 1"
                )
            row = cur.fetchone()
            if row:
                if not bool(row["is_primary"]):
                    cur.execute("UPDATE watchlists SET is_primary = ? WHERE id = ?", (True, row["id"]))
                    conn.commit()
                wl = Watchlist(id=row["id"], user_id=row["user_id"], name=row["name"], is_primary=True)
            else:
                cur.execute(
                    "INSERT INTO watchlists (user_id, name, is_primary) VALUES (?, ?, ?)",
                    (user_id, "Watchlist 1", True),
                )
                conn.commit()
                wl = Watchlist(id=cur.lastrowid, user_id=user_id, name="Watchlist 1", is_primary=True)

            if user_id is not None:
                cur.execute(
                    "UPDATE cycles SET watchlist_id = ? WHERE user_id = ? AND watchlist_id IS NULL",
                    (wl.id, user_id),
                )
            else:
                cur.execute(
                    "UPDATE cycles SET watchlist_id = ? WHERE user_id IS NULL AND watchlist_id IS NULL",
                    (wl.id,),
                )
            conn.commit()
            return wl

    def list_watchlists(self, user_id: Optional[int] = None) -> List[Watchlist]:
        self.get_or_create_default_watchlist(user_id=user_id)
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            if user_id is not None:
                cur.execute(
                    "SELECT * FROM watchlists WHERE user_id = ? ORDER BY is_primary DESC, id ASC",
                    (user_id,),
                )
            else:
                cur.execute(
                    "SELECT * FROM watchlists WHERE user_id IS NULL ORDER BY is_primary DESC, id ASC"
                )
            return [
                Watchlist(
                    id=row["id"],
                    user_id=row["user_id"],
                    name=row["name"],
                    is_primary=bool(row["is_primary"]),
                )
                for row in cur.fetchall()
            ]

    def get_watchlist(self, watchlist_id: int, user_id: Optional[int] = None) -> Optional[Watchlist]:
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            if user_id is not None:
                cur.execute(
                    "SELECT * FROM watchlists WHERE id = ? AND user_id = ?",
                    (watchlist_id, user_id),
                )
            else:
                cur.execute("SELECT * FROM watchlists WHERE id = ?", (watchlist_id,))
            row = cur.fetchone()
            if not row:
                return None
            return Watchlist(
                id=row["id"],
                user_id=row["user_id"],
                name=row["name"],
                is_primary=bool(row["is_primary"]),
            )

    def get_or_create_watchlist_by_name(self, name: str, user_id: Optional[int] = None) -> Watchlist:
        clean_name = name.strip()
        if not clean_name:
            return self.get_or_create_default_watchlist(user_id=user_id)
        self.get_or_create_default_watchlist(user_id=user_id)
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            if user_id is not None:
                cur.execute(
                    "SELECT * FROM watchlists WHERE user_id = ? AND LOWER(name) = LOWER(?)",
                    (user_id, clean_name),
                )
            else:
                cur.execute(
                    "SELECT * FROM watchlists WHERE user_id IS NULL AND LOWER(name) = LOWER(?)",
                    (clean_name,),
                )
            row = cur.fetchone()
            if row:
                return Watchlist(
                    id=row["id"],
                    user_id=row["user_id"],
                    name=row["name"],
                    is_primary=bool(row["is_primary"]),
                )
            cur.execute(
                "INSERT INTO watchlists (user_id, name, is_primary) VALUES (?, ?, ?)",
                (user_id, clean_name, False),
            )
            conn.commit()
            return Watchlist(id=cur.lastrowid, user_id=user_id, name=clean_name, is_primary=False)

    def create_watchlist(self, name: str, user_id: Optional[int] = None) -> Watchlist:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Watchlist name cannot be empty.")
        self.get_or_create_default_watchlist(user_id=user_id)
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            if user_id is not None:
                cur.execute(
                    "SELECT id FROM watchlists WHERE user_id = ? AND LOWER(name) = LOWER(?)",
                    (user_id, clean_name),
                )
            else:
                cur.execute(
                    "SELECT id FROM watchlists WHERE user_id IS NULL AND LOWER(name) = LOWER(?)",
                    (clean_name,),
                )
            if cur.fetchone():
                raise ValueError(f"Watchlist '{clean_name}' already exists.")
            cur.execute(
                "INSERT INTO watchlists (user_id, name, is_primary) VALUES (?, ?, ?)",
                (user_id, clean_name, False),
            )
            conn.commit()
            return Watchlist(id=cur.lastrowid, user_id=user_id, name=clean_name, is_primary=False)

    def rename_watchlist(self, watchlist_id: int, new_name: str, user_id: Optional[int] = None) -> bool:
        """Renames any watchlist (including Watchlist 1)."""
        clean_name = new_name.strip()
        if not clean_name:
            raise ValueError("Watchlist name cannot be empty.")
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            if user_id is not None:
                cur.execute(
                    "UPDATE watchlists SET name = ? WHERE id = ? AND user_id = ?",
                    (clean_name, watchlist_id, user_id),
                )
            else:
                cur.execute(
                    "UPDATE watchlists SET name = ? WHERE id = ?",
                    (clean_name, watchlist_id),
                )
            conn.commit()
            return cur.rowcount > 0

    def delete_watchlist(self, watchlist_id: int, user_id: Optional[int] = None) -> bool:
        """
        Deletes a secondary watchlist tab (e.g. Watchlist 2).
        The primary Watchlist 1 container itself cannot be deleted in one click,
        while individual stocks and cycles inside Watchlist 1 remain fully editable/deletable.
        """
        existing = self.list_watchlists(user_id=user_id)
        if len(existing) <= 1:
            raise ValueError("You must keep at least one watchlist.")

        target = self.get_watchlist(watchlist_id, user_id=user_id)
        if target is None:
            return False
        if target.is_primary or target.id == existing[0].id:
            raise ValueError(
                f"'{target.name}' is your primary watchlist tab and cannot be removed. "
                "You can still freely add, edit, or delete individual stocks and cycles inside it."
            )

        with self.db.get_connection() as conn:
            cur = conn.cursor()
            if user_id is not None:
                cur.execute(
                    "DELETE FROM watchlists WHERE id = ? AND user_id = ? AND is_primary = ?",
                    (watchlist_id, user_id, False),
                )
            else:
                cur.execute(
                    "DELETE FROM watchlists WHERE id = ? AND is_primary = ?",
                    (watchlist_id, False),
                )
            conn.commit()
            return cur.rowcount > 0

    # ------------------ Stock CRUD (Strictly Scoped Per User) ------------------

    def create_or_get_stock(self, stock: Stock, user_id: Optional[int] = None) -> Stock:
        sym = stock.symbol.strip().upper()
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            if user_id is not None:
                cur.execute(
                    """
                    SELECT id, symbol, company_name, user_display_name, nse_symbol, bse_code, preferred_exchange
                    FROM stocks WHERE symbol = ? AND user_id = ?
                    """,
                    (sym, user_id),
                )
            else:
                cur.execute(
                    """
                    SELECT id, symbol, company_name, user_display_name, nse_symbol, bse_code, preferred_exchange
                    FROM stocks WHERE symbol = ? AND user_id IS NULL
                    """,
                    (sym,),
                )
            row = cur.fetchone()
            if row:
                return Stock(
                    id=row["id"],
                    symbol=row["symbol"],
                    company_name=row["company_name"] or stock.company_name,
                    user_display_name=row["user_display_name"],
                    nse_symbol=row["nse_symbol"],
                    bse_code=row["bse_code"],
                    preferred_exchange=ExchangePreference(row["preferred_exchange"] or "NSE"),
                )

            cur.execute(
                """
                INSERT INTO stocks (user_id, symbol, company_name, user_display_name, nse_symbol, bse_code, preferred_exchange)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    sym,
                    stock.company_name or sym,
                    stock.user_display_name,
                    stock.nse_symbol or sym,
                    stock.bse_code,
                    stock.preferred_exchange.value,
                ),
            )
            conn.commit()
            stock.id = cur.lastrowid
            stock.symbol = sym
            return stock

    def get_stock(self, symbol: str, user_id: Optional[int] = None) -> Optional[Stock]:
        sym = symbol.strip().upper()
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            if user_id is not None:
                cur.execute("SELECT * FROM stocks WHERE symbol = ? AND user_id = ?", (sym, user_id))
            else:
                cur.execute("SELECT * FROM stocks WHERE symbol = ? AND user_id IS NULL", (sym,))
            row = cur.fetchone()
            if not row:
                return None
            return Stock(
                id=row["id"],
                symbol=row["symbol"],
                company_name=row["company_name"],
                user_display_name=row["user_display_name"],
                nse_symbol=row["nse_symbol"],
                bse_code=row["bse_code"],
                preferred_exchange=ExchangePreference(row["preferred_exchange"] or "NSE"),
            )

    def list_stocks(self, user_id: Optional[int] = None) -> List[Stock]:
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            if user_id is not None:
                cur.execute("SELECT * FROM stocks WHERE user_id = ? ORDER BY symbol ASC", (user_id,))
            else:
                cur.execute("SELECT * FROM stocks ORDER BY symbol ASC")
            return [
                Stock(
                    id=row["id"],
                    symbol=row["symbol"],
                    company_name=row["company_name"],
                    user_display_name=row["user_display_name"],
                    nse_symbol=row["nse_symbol"],
                    bse_code=row["bse_code"],
                    preferred_exchange=ExchangePreference(row["preferred_exchange"] or "NSE"),
                )
                for row in cur.fetchall()
            ]

    def delete_stock(
        self,
        stock_id: int,
        user_id: Optional[int] = None,
        watchlist_id: Optional[int] = None,
    ) -> bool:
        """
        Deletes a stock from `watchlist_id` (works for Watchlist 1, Watchlist 2, etc.)
        without affecting the same stock in any other watchlist.
        Only removes the parent stock row if zero cycles remain across all watchlists.
        """
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            if watchlist_id is not None:
                if user_id is not None:
                    cur.execute(
                        """
                        DELETE FROM cycles
                        WHERE stock_id = ? AND watchlist_id = ?
                          AND stock_id IN (SELECT id FROM stocks WHERE user_id = ?)
                        """,
                        (stock_id, watchlist_id, user_id),
                    )
                else:
                    cur.execute(
                        "DELETE FROM cycles WHERE stock_id = ? AND watchlist_id = ?",
                        (stock_id, watchlist_id),
                    )
                deleted = cur.rowcount > 0
                cur.execute("SELECT COUNT(*) AS cnt FROM cycles WHERE stock_id = ?", (stock_id,))
                remaining = cur.fetchone()["cnt"]
                if remaining == 0:
                    if user_id is not None:
                        cur.execute("DELETE FROM stocks WHERE id = ? AND user_id = ?", (stock_id, user_id))
                    else:
                        cur.execute("DELETE FROM stocks WHERE id = ?", (stock_id,))
                conn.commit()
                return deleted

            if user_id is not None:
                cur.execute("DELETE FROM stocks WHERE id = ? AND user_id = ?", (stock_id, user_id))
            else:
                cur.execute("DELETE FROM stocks WHERE id = ?", (stock_id,))
            conn.commit()
            return cur.rowcount > 0

    # ------------------ Cycle CRUD (Add / Edit / Delete Individual Cycles Freely) ------------------

    def add_cycle(
        self,
        stock_id: int,
        reference_date: date,
        user_id: Optional[int] = None,
        watchlist_id: Optional[int] = None,
    ) -> Cycle:
        """Adds a cycle (e.g. Cycle 1, Cycle 2, ...) for a stock inside a specific watchlist."""
        if watchlist_id is None:
            wl = self.get_or_create_default_watchlist(user_id=user_id)
            watchlist_id = wl.id
        elif user_id is not None:
            wl = self.get_watchlist(watchlist_id, user_id=user_id)
            if wl is None:
                raise ValueError("Selected watchlist not found.")

        with self.db.get_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT * FROM cycles
                WHERE stock_id = ? AND reference_date = ? AND watchlist_id = ?
                """,
                (stock_id, reference_date.isoformat(), watchlist_id),
            )
            existing = cur.fetchone()
            if existing:
                return Cycle(
                    id=existing["id"],
                    stock_id=existing["stock_id"],
                    watchlist_id=existing["watchlist_id"],
                    cycle_number=existing["cycle_number"],
                    reference_date=_to_date(existing["reference_date"]),
                )

            cur.execute(
                """
                SELECT COALESCE(MAX(cycle_number), 0) + 1 AS next_num
                FROM cycles
                WHERE stock_id = ? AND watchlist_id = ?
                """,
                (stock_id, watchlist_id),
            )
            next_num = cur.fetchone()["next_num"]

            cur.execute(
                """
                INSERT INTO cycles (user_id, watchlist_id, stock_id, cycle_number, reference_date)
                VALUES (?, ?, ?, ?, ?)
                """,
                (user_id, watchlist_id, stock_id, next_num, reference_date.isoformat()),
            )
            conn.commit()
            return Cycle(
                id=cur.lastrowid,
                stock_id=stock_id,
                watchlist_id=watchlist_id,
                cycle_number=next_num,
                reference_date=reference_date,
            )

    def update_cycle_date(
        self,
        cycle_id: int,
        new_reference_date: date,
        user_id: Optional[int] = None,
    ) -> Optional[Cycle]:
        """Updates the reference/listing date of an existing cycle in any watchlist."""
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            if user_id is not None:
                cur.execute(
                    """
                    SELECT c.* FROM cycles c
                    JOIN stocks s ON c.stock_id = s.id
                    WHERE c.id = ? AND s.user_id = ?
                    """,
                    (cycle_id, user_id),
                )
            else:
                cur.execute("SELECT * FROM cycles WHERE id = ?", (cycle_id,))
            row = cur.fetchone()
            if not row:
                return None

            # Ensure another cycle in the same stock+watchlist doesn't already use that exact date
            cur.execute(
                """
                SELECT id FROM cycles
                WHERE stock_id = ? AND watchlist_id = ? AND reference_date = ? AND id != ?
                """,
                (row["stock_id"], row["watchlist_id"], new_reference_date.isoformat(), cycle_id),
            )
            if cur.fetchone():
                raise ValueError("This stock already has a cycle with that reference date in this watchlist.")

            cur.execute(
                "UPDATE cycles SET reference_date = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (new_reference_date.isoformat(), cycle_id),
            )
            conn.commit()
            return Cycle(
                id=row["id"],
                stock_id=row["stock_id"],
                watchlist_id=row["watchlist_id"],
                cycle_number=row["cycle_number"],
                reference_date=new_reference_date,
            )

    def list_cycles_for_stock(
        self,
        stock_id: int,
        watchlist_id: Optional[int] = None,
    ) -> List[Cycle]:
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            if watchlist_id is not None:
                cur.execute(
                    "SELECT * FROM cycles WHERE stock_id = ? AND watchlist_id = ? ORDER BY cycle_number ASC",
                    (stock_id, watchlist_id),
                )
            else:
                cur.execute(
                    "SELECT * FROM cycles WHERE stock_id = ? ORDER BY watchlist_id ASC, cycle_number ASC",
                    (stock_id,),
                )
            return [
                Cycle(
                    id=row["id"],
                    stock_id=row["stock_id"],
                    watchlist_id=row["watchlist_id"],
                    cycle_number=row["cycle_number"],
                    reference_date=_to_date(row["reference_date"]),
                )
                for row in cur.fetchall()
            ]

    def list_all_cycles(
        self,
        user_id: Optional[int] = None,
        watchlist_id: Optional[int] = None,
    ) -> List[Tuple[Stock, Cycle]]:
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            conditions = []
            params: list = []

            if user_id is not None:
                conditions.append("s.user_id = ?")
                params.append(user_id)
            if watchlist_id is not None:
                conditions.append("c.watchlist_id = ?")
                params.append(watchlist_id)

            where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
            cur.execute(
                f"""
                SELECT s.id as s_id, s.symbol, s.company_name, s.user_display_name,
                       s.nse_symbol, s.bse_code, s.preferred_exchange,
                       c.id as c_id, c.stock_id, c.watchlist_id, c.cycle_number, c.reference_date
                FROM cycles c
                JOIN stocks s ON c.stock_id = s.id
                {where_clause}
                ORDER BY s.symbol ASC, c.cycle_number ASC
                """,
                tuple(params),
            )
            results = []
            for row in cur.fetchall():
                stock = Stock(
                    id=row["s_id"],
                    symbol=row["symbol"],
                    company_name=row["company_name"],
                    user_display_name=row["user_display_name"],
                    nse_symbol=row["nse_symbol"],
                    bse_code=row["bse_code"],
                    preferred_exchange=ExchangePreference(row["preferred_exchange"] or "NSE"),
                )
                cycle = Cycle(
                    id=row["c_id"],
                    stock_id=row["stock_id"],
                    watchlist_id=row["watchlist_id"],
                    cycle_number=row["cycle_number"],
                    reference_date=_to_date(row["reference_date"]),
                )
                results.append((stock, cycle))
            return results

    def delete_cycle(self, cycle_id: int, user_id: Optional[int] = None) -> bool:
        """
        Deletes a single cycle (e.g. Cycle 1 of HDFCBANK) inside any watchlist
        while leaving all other cycles of that stock untouched.
        """
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            if user_id is not None:
                cur.execute(
                    """
                    SELECT c.stock_id FROM cycles c
                    JOIN stocks s ON c.stock_id = s.id
                    WHERE c.id = ? AND s.user_id = ?
                    """,
                    (cycle_id, user_id),
                )
            else:
                cur.execute("SELECT stock_id FROM cycles WHERE id = ?", (cycle_id,))
            row = cur.fetchone()
            if not row:
                return False
            stock_id = row["stock_id"]

            if user_id is not None:
                cur.execute(
                    """
                    DELETE FROM cycles
                    WHERE id = ? AND stock_id IN (
                        SELECT id FROM stocks WHERE user_id = ?
                    )
                    """,
                    (cycle_id, user_id),
                )
            else:
                cur.execute("DELETE FROM cycles WHERE id = ?", (cycle_id,))
            deleted = cur.rowcount > 0

            # Clean up parent stock row only if zero cycles remain across ALL watchlists
            if deleted:
                cur.execute("SELECT COUNT(*) AS cnt FROM cycles WHERE stock_id = ?", (stock_id,))
                if cur.fetchone()["cnt"] == 0:
                    if user_id is not None:
                        cur.execute("DELETE FROM stocks WHERE id = ? AND user_id = ?", (stock_id, user_id))
                    else:
                        cur.execute("DELETE FROM stocks WHERE id = ?", (stock_id,))
            conn.commit()
            return deleted

    # ------------------ OHLC Cache ------------------

    def save_cached_ohlc(self, symbol: str, bars: Sequence[NormalizedOHLC]) -> None:
        sym = symbol.strip().upper()
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            cur.executemany(
                """
                INSERT INTO market_data_cache (stock_symbol, trading_date, open, high, low, close, volume, source)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(stock_symbol, trading_date) DO UPDATE SET
                  open=excluded.open,
                  high=excluded.high,
                  low=excluded.low,
                  close=excluded.close,
                  volume=excluded.volume,
                  source=excluded.source,
                  created_at=CURRENT_TIMESTAMP
                """,
                [
                    (sym, b.date.isoformat(), b.open, b.high, b.low, b.close, b.volume, b.source)
                    for b in bars
                ],
            )
            conn.commit()

    def get_cached_ohlc(self, symbol: str, start_date: date, end_date: date) -> List[NormalizedOHLC]:
        sym = symbol.strip().upper()
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT * FROM market_data_cache
                WHERE stock_symbol = ? AND trading_date >= ? AND trading_date <= ?
                ORDER BY trading_date ASC
                """,
                (sym, start_date.isoformat(), end_date.isoformat()),
            )
            return [
                NormalizedOHLC(
                    date=_to_date(row["trading_date"]),
                    open=row["open"],
                    high=row["high"],
                    low=row["low"],
                    close=row["close"],
                    volume=row["volume"],
                    source=row["source"],
                )
                for row in cur.fetchall()
            ]

    # ------------------ Snapshot Storage ------------------

    def save_snapshot(self, snapshot: CycleAnalysis, cycle_id: Optional[int] = None) -> None:
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO calculation_snapshots (
                    cycle_id, stock_symbol, cycle_number, calculation_date,
                    actual_reference_date, reference_high, current_price,
                    price_type, percentage_change, bucket, data_source
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cycle_id,
                    snapshot.stock_symbol,
                    snapshot.cycle_number,
                    snapshot.calculation_date.isoformat(),
                    snapshot.actual_reference_trading_date.isoformat(),
                    snapshot.reference_high,
                    snapshot.current_price,
                    snapshot.price_type.value,
                    snapshot.percentage_change,
                    snapshot.bucket,
                    snapshot.data_source,
                ),
            )
            conn.commit()

    # ------------------ Bulk Import & Instant Dashboard Cache ------------------

    def bulk_upsert_stocks_and_cycles(
        self,
        items: Sequence[Tuple[str, str, ExchangePreference, date, Optional[int]]],
        user_id: Optional[int] = None,
    ) -> int:
        """
        Append-only bulk import in ONE database connection/transaction.
        `items` is a list of (symbol, company_name, exchange, reference_date, watchlist_id).
        Never deletes or overwrites existing Watchlist 1 stocks or cycles.
        """
        if not items:
            return 0

        default_wl = self.get_or_create_default_watchlist(user_id=user_id)
        inserted_cycles = 0

        with self.db.get_connection() as conn:
            cur = conn.cursor()

            # 1. Load existing stocks for this user once
            if user_id is not None:
                cur.execute("SELECT id, symbol FROM stocks WHERE user_id = ?", (user_id,))
            else:
                cur.execute("SELECT id, symbol FROM stocks WHERE user_id IS NULL")
            stock_map = {row["symbol"].upper(): int(row["id"]) for row in cur.fetchall()}

            # 2. Insert missing stocks in one connection
            for sym_raw, company, exch, _, _ in items:
                sym = sym_raw.strip().upper()
                if not sym or sym in stock_map:
                    continue
                cur.execute(
                    """
                    INSERT INTO stocks (user_id, symbol, company_name, user_display_name, nse_symbol, bse_code, preferred_exchange)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        user_id,
                        sym,
                        company.strip() or sym,
                        "",
                        sym if exch == ExchangePreference.NSE else None,
                        sym if exch == ExchangePreference.BSE else None,
                        exch.value,
                    ),
                )
                stock_map[sym] = int(cur.lastrowid)

            # 3. Load existing cycles for this user once so duplicates are skipped cleanly
            if user_id is not None:
                cur.execute(
                    """
                    SELECT c.stock_id, c.watchlist_id, c.reference_date, c.cycle_number
                    FROM cycles c
                    JOIN stocks s ON c.stock_id = s.id
                    WHERE s.user_id = ?
                    """,
                    (user_id,),
                )
            else:
                cur.execute("SELECT stock_id, watchlist_id, reference_date, cycle_number FROM cycles")

            existing_triples = set()
            max_cycle_num: dict[Tuple[int, int], int] = {}
            for row in cur.fetchall():
                sid = int(row["stock_id"])
                wlid = int(row["watchlist_id"] or default_wl.id)
                ref_iso = _to_date(row["reference_date"]).isoformat()
                existing_triples.add((sid, wlid, ref_iso))
                key = (sid, wlid)
                cnum = int(row["cycle_number"] or 0)
                if cnum > max_cycle_num.get(key, 0):
                    max_cycle_num[key] = cnum

            # 4. Bulk-insert new cycles
            to_insert = []
            for sym_raw, _, _, ref_dt, wl_id in items:
                sym = sym_raw.strip().upper()
                sid = stock_map.get(sym)
                if sid is None:
                    continue
                target_wl = int(wl_id if wl_id is not None else default_wl.id)
                ref_iso = ref_dt.isoformat()
                triple = (sid, target_wl, ref_iso)
                if triple in existing_triples:
                    continue
                existing_triples.add(triple)
                next_num = max_cycle_num.get((sid, target_wl), 0) + 1
                max_cycle_num[(sid, target_wl)] = next_num
                to_insert.append((user_id, target_wl, sid, next_num, ref_iso))

            if to_insert:
                cur.executemany(
                    """
                    INSERT INTO cycles (user_id, watchlist_id, stock_id, cycle_number, reference_date)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    to_insert,
                )
                inserted_cycles = len(to_insert)

            conn.commit()
        return inserted_cycles

    def upsert_latest_analyses(
        self,
        items: Sequence[Tuple[int, CycleAnalysis]],
    ) -> None:
        """Bulk-upserts pre-computed CycleAnalysis rows for instant dashboard rendering."""
        if not items:
            return
        now_str = _utc_str()
        rows = [
            (
                int(cycle_id),
                a.recurring_reference_date.isoformat(),
                a.actual_reference_trading_date.isoformat(),
                float(a.reference_high),
                float(a.reference_low),
                float(a.current_price),
                a.price_type.value,
                a.calculation_date.isoformat(),
                float(a.percentage_change),
                a.bucket,
                a.cycle_start_date.isoformat(),
                a.cycle_end_date.isoformat(),
                a.data_source,
                a.last_touched_ref_high_date.isoformat() if a.last_touched_ref_high_date else None,
                a.days_since_ref_high_touch,
                bool(a.ref_high_retested),
                now_str,
            )
            for cycle_id, a in items
        ]
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            cur.executemany(
                """
                INSERT INTO latest_cycle_analyses (
                    cycle_id, recurring_reference_date, actual_reference_trading_date,
                    reference_high, reference_low, current_price, price_type,
                    calculation_date, percentage_change, bucket, cycle_start_date,
                    cycle_end_date, data_source, last_touched_ref_high_date,
                    days_since_ref_high_touch, ref_high_retested, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cycle_id) DO UPDATE SET
                    recurring_reference_date=excluded.recurring_reference_date,
                    actual_reference_trading_date=excluded.actual_reference_trading_date,
                    reference_high=excluded.reference_high,
                    reference_low=excluded.reference_low,
                    current_price=excluded.current_price,
                    price_type=excluded.price_type,
                    calculation_date=excluded.calculation_date,
                    percentage_change=excluded.percentage_change,
                    bucket=excluded.bucket,
                    cycle_start_date=excluded.cycle_start_date,
                    cycle_end_date=excluded.cycle_end_date,
                    data_source=excluded.data_source,
                    last_touched_ref_high_date=excluded.last_touched_ref_high_date,
                    days_since_ref_high_touch=excluded.days_since_ref_high_touch,
                    ref_high_retested=excluded.ref_high_retested,
                    updated_at=excluded.updated_at
                """,
                rows,
            )
            conn.commit()

    def list_cycles_with_latest_analyses(
        self,
        user_id: Optional[int] = None,
        watchlist_id: Optional[int] = None,
    ) -> List[Tuple[Stock, Cycle, Optional[CycleAnalysis], Optional[datetime]]]:
        """
        Single-query fetch of every tracked cycle plus its cached CycleAnalysis snapshot.
        Loads 2,000+ stocks from PostgreSQL in well under 1 second.
        """
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            conditions = []
            params: list = []

            if user_id is not None:
                conditions.append("s.user_id = ?")
                params.append(user_id)
            if watchlist_id is not None:
                conditions.append("c.watchlist_id = ?")
                params.append(watchlist_id)

            where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
            cur.execute(
                f"""
                SELECT s.id AS s_id, s.symbol, s.company_name, s.user_display_name,
                       s.nse_symbol, s.bse_code, s.preferred_exchange,
                       c.id AS c_id, c.stock_id, c.watchlist_id, c.cycle_number, c.reference_date,
                       COALESCE(w.name, 'Watchlist 1') AS watchlist_name,
                       la.recurring_reference_date, la.actual_reference_trading_date,
                       la.reference_high, la.reference_low, la.current_price, la.price_type,
                       la.calculation_date, la.percentage_change, la.bucket,
                       la.cycle_start_date, la.cycle_end_date, la.data_source,
                       la.last_touched_ref_high_date, la.days_since_ref_high_touch,
                       la.ref_high_retested, la.updated_at AS la_updated_at
                FROM cycles c
                JOIN stocks s ON c.stock_id = s.id
                LEFT JOIN watchlists w ON c.watchlist_id = w.id
                LEFT JOIN latest_cycle_analyses la ON la.cycle_id = c.id
                {where_clause}
                ORDER BY s.symbol ASC, c.cycle_number ASC
                """,
                tuple(params),
            )
            results = []
            for row in cur.fetchall():
                stock = Stock(
                    id=row["s_id"],
                    symbol=row["symbol"],
                    company_name=row["company_name"],
                    user_display_name=row["user_display_name"],
                    nse_symbol=row["nse_symbol"],
                    bse_code=row["bse_code"],
                    preferred_exchange=ExchangePreference(row["preferred_exchange"] or "NSE"),
                )
                cycle = Cycle(
                    id=row["c_id"],
                    stock_id=row["stock_id"],
                    watchlist_id=row["watchlist_id"],
                    cycle_number=row["cycle_number"],
                    reference_date=_to_date(row["reference_date"]),
                )
                analysis = None
                updated_at = None
                if row["calculation_date"] is not None:
                    updated_at = _to_datetime(row["la_updated_at"]) if row["la_updated_at"] else None
                    last_touch = (
                        _to_date(row["last_touched_ref_high_date"])
                        if row["last_touched_ref_high_date"] is not None
                        else None
                    )
                    analysis = CycleAnalysis(
                        stock_symbol=stock.symbol,
                        company_name=stock.company_name or stock.symbol,
                        cycle_number=cycle.cycle_number,
                        original_reference_date=cycle.reference_date,
                        recurring_reference_date=_to_date(row["recurring_reference_date"]),
                        actual_reference_trading_date=_to_date(row["actual_reference_trading_date"]),
                        exchange=stock.preferred_exchange.value,
                        reference_high=float(row["reference_high"] or 0.0),
                        reference_low=float(row["reference_low"] or 0.0),
                        current_price=float(row["current_price"] or 0.0),
                        price_type=PriceType(row["price_type"] or "CLOSE"),
                        calculation_date=_to_date(row["calculation_date"]),
                        percentage_change=float(row["percentage_change"] or 0.0),
                        bucket=str(row["bucket"] or "Syncing..."),
                        cycle_start_date=_to_date(row["cycle_start_date"]),
                        cycle_end_date=_to_date(row["cycle_end_date"]),
                        data_source=str(row["data_source"] or "CACHE"),
                        last_data_refresh=updated_at or datetime.now(timezone.utc),
                        cycle_status=CycleStatus.ACTIVE,
                        cycle_id=cycle.id,
                        watchlist_id=cycle.watchlist_id,
                        watchlist_name=str(row["watchlist_name"] or "Watchlist 1"),
                        last_touched_ref_high_date=last_touch,
                        days_since_ref_high_touch=(
                            int(row["days_since_ref_high_touch"])
                            if row["days_since_ref_high_touch"] is not None
                            else None
                        ),
                        ref_high_retested=bool(row["ref_high_retested"]),
                    )
                results.append((stock, cycle, analysis, updated_at))
            return results

    def update_stock_resolved_tickers(
        self,
        updates: Sequence[Tuple[int, Optional[str], Optional[str], str]],
    ) -> None:
        """
        Persists resolved Yahoo tickers on stocks rows so numeric BSE codes (5xxxxx)
        and plain-name IPOs resolve once and fetch directly on every future sync.
        Each item is (stock_id, nse_symbol, bse_code, preferred_exchange_value).
        """
        if not updates:
            return
        now_str = _utc_str()
        rows = [
            (nse_sym, bse_code, exch_val, now_str, int(stock_id))
            for stock_id, nse_sym, bse_code, exch_val in updates
        ]
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            cur.executemany(
                """
                UPDATE stocks
                SET nse_symbol = COALESCE(?, nse_symbol),
                    bse_code = COALESCE(?, bse_code),
                    preferred_exchange = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                rows,
            )
            conn.commit()

    def get_cycle_with_stock(
        self,
        cycle_id: int,
        user_id: Optional[int] = None,
    ) -> Optional[Tuple[Stock, Cycle, str]]:
        """Fetches a single cycle together with its parent stock and watchlist name."""
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            if user_id is not None:
                cur.execute(
                    """
                    SELECT s.id AS s_id, s.symbol, s.company_name, s.user_display_name,
                           s.nse_symbol, s.bse_code, s.preferred_exchange,
                           c.id AS c_id, c.stock_id, c.watchlist_id, c.cycle_number, c.reference_date,
                           COALESCE(w.name, 'Watchlist 1') AS watchlist_name
                    FROM cycles c
                    JOIN stocks s ON c.stock_id = s.id
                    LEFT JOIN watchlists w ON c.watchlist_id = w.id
                    WHERE c.id = ? AND s.user_id = ?
                    """,
                    (cycle_id, user_id),
                )
            else:
                cur.execute(
                    """
                    SELECT s.id AS s_id, s.symbol, s.company_name, s.user_display_name,
                           s.nse_symbol, s.bse_code, s.preferred_exchange,
                           c.id AS c_id, c.stock_id, c.watchlist_id, c.cycle_number, c.reference_date,
                           COALESCE(w.name, 'Watchlist 1') AS watchlist_name
                    FROM cycles c
                    JOIN stocks s ON c.stock_id = s.id
                    LEFT JOIN watchlists w ON c.watchlist_id = w.id
                    WHERE c.id = ?
                    """,
                    (cycle_id,),
                )
            row = cur.fetchone()
            if not row:
                return None
            stock = Stock(
                id=row["s_id"],
                symbol=row["symbol"],
                company_name=row["company_name"],
                user_display_name=row["user_display_name"],
                nse_symbol=row["nse_symbol"],
                bse_code=row["bse_code"],
                preferred_exchange=ExchangePreference(row["preferred_exchange"] or "NSE"),
            )
            cycle = Cycle(
                id=row["c_id"],
                stock_id=row["stock_id"],
                watchlist_id=row["watchlist_id"],
                cycle_number=row["cycle_number"],
                reference_date=_to_date(row["reference_date"]),
            )
            return stock, cycle, str(row["watchlist_name"] or "Watchlist 1")

    def bulk_delete_cycles(
        self,
        cycle_ids: Sequence[int],
        user_id: Optional[int] = None,
    ) -> int:
        """
        Deletes multiple cycles in one database transaction (chunked for SQLite/Postgres
        parameter limits) and removes any orphaned stocks with zero remaining cycles.
        Strictly enforces `user_id` ownership.
        """
        clean_ids = sorted({int(cid) for cid in cycle_ids if cid is not None})
        if not clean_ids:
            return 0

        deleted = 0
        chunk_size = 400
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            for i in range(0, len(clean_ids), chunk_size):
                chunk = clean_ids[i : i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                if user_id is not None:
                    cur.execute(
                        f"""
                        DELETE FROM cycles
                        WHERE id IN ({placeholders})
                          AND stock_id IN (SELECT id FROM stocks WHERE user_id = ?)
                        """,
                        (*chunk, user_id),
                    )
                else:
                    cur.execute(
                        f"DELETE FROM cycles WHERE id IN ({placeholders})",
                        tuple(chunk),
                    )
                deleted += max(0, cur.rowcount or 0)

            # Remove orphaned stocks that no longer have any cycles in any watchlist
            if user_id is not None:
                cur.execute(
                    """
                    DELETE FROM stocks
                    WHERE user_id = ?
                      AND id NOT IN (SELECT DISTINCT stock_id FROM cycles)
                    """,
                    (user_id,),
                )
            else:
                cur.execute(
                    "DELETE FROM stocks WHERE id NOT IN (SELECT DISTINCT stock_id FROM cycles)"
                )
            conn.commit()
        return deleted

    def clear_watchlist_cycles(
        self,
        watchlist_id: Optional[int],
        user_id: Optional[int] = None,
    ) -> int:
        """
        Removes all cycles inside a single watchlist (e.g. Watchlist 1) in one fast SQL
        query without deleting the watchlist tab itself, and cleans up orphaned stocks.
        """
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            if watchlist_id is not None:
                if user_id is not None:
                    cur.execute(
                        """
                        DELETE FROM cycles
                        WHERE watchlist_id = ?
                          AND stock_id IN (SELECT id FROM stocks WHERE user_id = ?)
                        """,
                        (int(watchlist_id), user_id),
                    )
                else:
                    cur.execute("DELETE FROM cycles WHERE watchlist_id = ?", (int(watchlist_id),))
            else:
                if user_id is not None:
                    cur.execute(
                        """
                        DELETE FROM cycles
                        WHERE stock_id IN (SELECT id FROM stocks WHERE user_id = ?)
                        """,
                        (user_id,),
                    )
                else:
                    cur.execute("DELETE FROM cycles")

            deleted = max(0, cur.rowcount or 0)

            if user_id is not None:
                cur.execute(
                    """
                    DELETE FROM stocks
                    WHERE user_id = ?
                      AND id NOT IN (SELECT DISTINCT stock_id FROM cycles)
                    """,
                    (user_id,),
                )
            else:
                cur.execute(
                    "DELETE FROM stocks WHERE id NOT IN (SELECT DISTINCT stock_id FROM cycles)"
                )
            conn.commit()
        return deleted

    # ------------------ Password Reset OTPs ------------------

    def update_user_password(self, user_id: int, password_hash: str, salt: str) -> bool:
        """Updates a user's PBKDF2 password hash and salt."""
        now_str = _utc_str()
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                UPDATE users
                SET password_hash = ?, salt = ?, updated_at = ?
                WHERE id = ?
                """,
                (password_hash, salt, now_str, int(user_id)),
            )
            updated = (cur.rowcount or 0) > 0
            conn.commit()
            return updated

    def create_password_reset_otp(
        self,
        user_id: int,
        otp_hash: str,
        expires_at: datetime,
    ) -> None:
        """Stores a hashed 6-digit password reset OTP and invalidates older unused ones."""
        now_str = _utc_str()
        exp_str = expires_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE password_reset_otps SET used = TRUE WHERE user_id = ? AND used = FALSE",
                (int(user_id),),
            )
            cur.execute(
                """
                INSERT INTO password_reset_otps (user_id, otp_hash, attempts, used, created_at, expires_at)
                VALUES (?, ?, 0, FALSE, ?, ?)
                """,
                (int(user_id), otp_hash, now_str, exp_str),
            )
            conn.commit()

    def verify_and_consume_password_reset_otp(
        self,
        user_id: int,
        otp_hash: str,
        max_attempts: int = 5,
    ) -> Tuple[bool, Optional[str]]:
        """Verifies the latest unused OTP for `user_id`, enforcing expiry and attempt limits."""
        now = datetime.now(timezone.utc)
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT id, otp_hash, attempts, expires_at
                FROM password_reset_otps
                WHERE user_id = ? AND used = FALSE
                ORDER BY id DESC
                LIMIT 1
                """,
                (int(user_id),),
            )
            row = cur.fetchone()
            if not row:
                return False, "No active OTP found. Please request a new OTP."

            otp_id = int(row["id"])
            attempts = int(row["attempts"] or 0)
            exp_dt = _to_datetime(row["expires_at"])
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)

            if now > exp_dt:
                cur.execute("UPDATE password_reset_otps SET used = TRUE WHERE id = ?", (otp_id,))
                conn.commit()
                return False, "This OTP has expired. Please request a new OTP."

            if attempts >= max_attempts:
                cur.execute("UPDATE password_reset_otps SET used = TRUE WHERE id = ?", (otp_id,))
                conn.commit()
                return False, "Too many incorrect attempts. Please request a new OTP."

            if str(row["otp_hash"]) != otp_hash:
                cur.execute(
                    "UPDATE password_reset_otps SET attempts = attempts + 1 WHERE id = ?",
                    (otp_id,),
                )
                conn.commit()
                remaining = max(0, max_attempts - (attempts + 1))
                return False, f"Incorrect OTP. {remaining} attempt{'s' if remaining != 1 else ''} remaining."

            cur.execute("UPDATE password_reset_otps SET used = TRUE WHERE id = ?", (otp_id,))
            conn.commit()
            return True, None
