"""Server-side Google OAuth (Sign in with Gmail) routes for Rio FastAPI app."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import urllib.parse
import urllib.request
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse

from stock_cycle_tracker.domain.user import User
from stock_cycle_tracker.ui.state import ServiceContainer

logger = logging.getLogger(__name__)

_GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
_GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
_GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v3/userinfo"
_STATE_COOKIE = "sct_oauth_state"


def google_oauth_enabled() -> bool:
    return bool(
        os.environ.get("GOOGLE_CLIENT_ID", "").strip()
        and os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()
    )


def _hash_ticket(ticket: str) -> str:
    return hashlib.sha256(ticket.encode("utf-8")).hexdigest()


def _base_url(request: Request) -> str:
    configured = os.environ.get("APP_BASE_URL", "").strip().rstrip("/")
    if configured:
        return configured
    scheme = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{scheme}://{host}"


def _email_allowed(email: str) -> bool:
    raw = os.environ.get("ALLOWED_EMAILS", "").strip()
    if not raw:
        return True
    allowed = {e.strip().lower() for e in raw.split(",") if e.strip()}
    return email.strip().lower() in allowed


def _get_or_create_google_user(email: str, full_name: str) -> User:
    container = ServiceContainer.get()
    clean_email = email.strip().lower()
    existing = container.repository.get_user_by_email(clean_email)
    if existing:
        return existing

    prefix = re.sub(r"[^a-zA-Z0-9_-]", "", clean_email.split("@")[0])[:20] or "investor"
    if len(prefix) < 3:
        prefix = f"{prefix}_user"

    candidate = prefix
    suffix = 1
    while container.repository.get_user_by_username(candidate) is not None or candidate == "demo":
        candidate = f"{prefix}{suffix}"
        suffix += 1

    user, err = container.auth_service.signup(
        username=candidate,
        email=clean_email,
        password=secrets.token_urlsafe(32),
        full_name=full_name.strip() or candidate,
        avatar_id="bull_trader",
    )
    if user is None:
        raise RuntimeError(err or "Could not provision Google account.")
    return user


def redeem_oauth_ticket(raw_ticket: str) -> Optional[User]:
    if not raw_ticket:
        return None
    container = ServiceContainer.get()
    user_id = container.repository.consume_oauth_ticket(_hash_ticket(raw_ticket))
    if user_id is None:
        return None
    return container.auth_service.get_user_by_id(user_id)


def attach_google_oauth_routes(fastapi_app: FastAPI) -> None:
    @fastapi_app.get("/auth/google")
    @fastapi_app.get("/auth/google/login")
    async def google_login(request: Request):
        if not google_oauth_enabled():
            return RedirectResponse("/?auth_error=google_not_configured")

        state = secrets.token_urlsafe(24)
        redirect_uri = f"{_base_url(request)}/auth/google/callback"
        params = urllib.parse.urlencode(
            {
                "client_id": os.environ["GOOGLE_CLIENT_ID"].strip(),
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": "openid email profile",
                "state": state,
                "prompt": "select_account",
            }
        )
        response = RedirectResponse(f"{_GOOGLE_AUTH_URL}?{params}")
        response.set_cookie(
            key=_STATE_COOKIE,
            value=state,
            httponly=True,
            samesite="lax",
            max_age=600,
        )
        return response

    @fastapi_app.get("/auth/google/callback")
    async def google_callback(
        request: Request,
        code: Optional[str] = None,
        state: Optional[str] = None,
        error: Optional[str] = None,
    ):
        if error or not code:
            return RedirectResponse("/?auth_error=google_cancelled")

        expected_state = request.cookies.get(_STATE_COOKIE)
        if not expected_state or not state or not secrets.compare_digest(expected_state, state):
            return RedirectResponse("/?auth_error=invalid_state")

        redirect_uri = f"{_base_url(request)}/auth/google/callback"
        try:
            token_data = urllib.parse.urlencode(
                {
                    "code": code,
                    "client_id": os.environ["GOOGLE_CLIENT_ID"].strip(),
                    "client_secret": os.environ["GOOGLE_CLIENT_SECRET"].strip(),
                    "redirect_uri": redirect_uri,
                    "grant_type": "authorization_code",
                }
            ).encode("utf-8")
            token_req = urllib.request.Request(
                _GOOGLE_TOKEN_URL,
                data=token_data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            with urllib.request.urlopen(token_req, timeout=10) as resp:
                tokens = json.loads(resp.read().decode("utf-8"))

            access_token = tokens.get("access_token")
            if not access_token:
                return RedirectResponse("/?auth_error=token_missing")

            userinfo_req = urllib.request.Request(
                _GOOGLE_USERINFO_URL,
                headers={"Authorization": f"Bearer {access_token}"},
            )
            with urllib.request.urlopen(userinfo_req, timeout=10) as resp:
                profile = json.loads(resp.read().decode("utf-8"))

            email = str(profile.get("email", "")).strip().lower()
            email_verified = bool(profile.get("email_verified", False))
            name = str(profile.get("name", "")).strip()

            if not email or not email_verified:
                return RedirectResponse("/?auth_error=email_unverified")

            if not _email_allowed(email):
                return RedirectResponse("/?auth_error=email_not_allowed")

            user = _get_or_create_google_user(email=email, full_name=name)
            raw_ticket = secrets.token_urlsafe(32)
            container = ServiceContainer.get()
            container.repository.create_oauth_ticket(
                user_id=user.id,
                ticket_hash=_hash_ticket(raw_ticket),
                ttl_seconds=120,
            )

            response = RedirectResponse(f"/?oauth_ticket={urllib.parse.quote(raw_ticket)}")
            response.delete_cookie(_STATE_COOKIE)
            return response
        except Exception:
            logger.exception("Google OAuth callback failed")
            return RedirectResponse("/?auth_error=oauth_failed")
