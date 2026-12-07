"""Session-backed authentication.

The signed-in user is identified by an **httponly** cookie, which the page's own
JavaScript cannot read. The cookie holds an opaque session token; the server
keeps only a SHA-256 hash of that token, so a leaked database row cannot be
replayed as a login.

The cookie is stored through Rio's `UserSettings` mechanism with the
`rio.HttpOnly` annotation. That is the supported way to write an httponly cookie
and it works across Rio versions — the older `url_for_cookies` helper was
removed in 0.12.5, which silently broke the login on any deployment that
resolved a newer Rio than the one used locally.
"""

from __future__ import annotations

import hashlib
import secrets
from typing import Optional

import rio

from stock_cycle_tracker.domain.user import User
from stock_cycle_tracker.ui.state import ServiceContainer

# How long a session stays valid.
SESSION_TTL_DAYS = 365


class SessionCookie(rio.UserSettings):
    """The httponly cookie that carries the opaque session token.

    Rio serialises this to a cookie the page's JavaScript cannot read, and
    restores it on the next connection, which is what makes the login survive a
    reload and a new tab.
    """

    session_token: rio.HttpOnly[str | None] = None


def _hash_token(token: str) -> str:
    """Returns the SHA-256 hex digest of a session token.

    Only this hash is stored, so the raw token exists solely in the user's
    cookie.
    """
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(user: User) -> str:
    """Creates a session row for `user` and returns the raw token."""
    container = ServiceContainer.get()
    token = secrets.token_urlsafe(32)
    container.repository.create_session(
        user_id=user.id,
        token_hash=_hash_token(token),
        ttl_days=SESSION_TTL_DAYS,
    )
    return token


def user_for_token(token: Optional[str]) -> Optional[User]:
    """Resolves a raw session token to its user, or None if invalid/expired."""
    if not token:
        return None

    container = ServiceContainer.get()
    user_id = container.repository.get_session_user_id(_hash_token(token))
    if user_id is None:
        return None

    return container.auth_service.get_user_by_id(user_id)


def destroy_session(token: Optional[str]) -> None:
    """Deletes the session row for a token, so the cookie stops working."""
    if not token:
        return
    container = ServiceContainer.get()
    container.repository.delete_session(_hash_token(token))


def session_token(session: rio.Session) -> Optional[str]:
    """Reads the session token out of the httponly cookie."""
    try:
        return session[SessionCookie].session_token
    except KeyError:
        return None


def current_user(session: rio.Session) -> Optional[User]:
    """Returns the signed-in user for this Rio session, or None.

    The token is resolved against the database on every call, so a deleted
    account loses access immediately.
    """
    return user_for_token(session_token(session))


def store_session_token(session: rio.Session, token: str) -> None:
    """Writes the token into the httponly cookie.

    `session.attach` is what tells Rio the settings changed; without it the
    value stays in memory and never reaches the browser.
    """
    settings = session[SessionCookie]
    settings.session_token = token
    session.attach(settings)


def clear_session_token(session: rio.Session) -> None:
    """Removes the token from the cookie."""
    settings = session[SessionCookie]
    settings.session_token = None
    session.attach(settings)
