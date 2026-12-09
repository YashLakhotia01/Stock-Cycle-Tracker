"""The bridge between the React bundle and the existing services.

Strictly enforces per-user ownership, supports full add/edit/delete of stocks &
multiple cycles inside Watchlist 1 (and Watchlist 2+), exposes Last Touched LD High
& Days Since Touch, and surfaces Excel import errors clearly.
"""

from __future__ import annotations

import base64
import io
import logging
from datetime import date
from typing import Any, Callable, Optional

import rio

from stock_cycle_tracker.domain.models import CycleAnalysis, PriceType
from stock_cycle_tracker.ui.google_oauth import google_oauth_enabled
from stock_cycle_tracker.ui.session_auth import current_user
from stock_cycle_tracker.ui.state import ServiceContainer

logger = logging.getLogger(__name__)


def _money(value: float) -> str:
    return f"{value:,.2f}"


def _require_user(session: rio.Session):
    user = current_user(session)
    if user is None or user.id is None:
        raise ValueError("Please sign in first.")
    return user


def _optional_int(val: Any) -> Optional[int]:
    if val is None or val == "" or val == "ALL":
        return None
    return int(val)


def _format_last_touch(analysis: CycleAnalysis) -> str:
    if analysis.last_touched_ref_high_date is None:
        return "NA"
    dt_str = analysis.last_touched_ref_high_date.strftime("%d %b %Y")
    return dt_str if analysis.ref_high_retested else f"{dt_str} (LD)"


def _analysis_to_dict(analysis: CycleAnalysis) -> dict[str, Any]:
    return {
        "cycleId": analysis.cycle_id,
        "symbol": analysis.stock_symbol,
        "company": analysis.company_name,
        "cycleNumber": analysis.cycle_number,
        "watchlistId": analysis.watchlist_id,
        "watchlistName": analysis.watchlist_name or "Watchlist 1",
        "researchDate": analysis.original_reference_date.strftime("%d %b %Y"),
        "researchDateIso": analysis.original_reference_date.isoformat(),
        "resolvedDate": analysis.actual_reference_trading_date.strftime("%d %b %Y"),
        "resolvedDateIso": analysis.actual_reference_trading_date.isoformat(),
        "recurringDate": analysis.recurring_reference_date.strftime("%d %b"),
        "calculationDate": analysis.calculation_date.strftime("%d %b %Y"),
        "referenceHigh": _money(analysis.reference_high),
        "referenceHighNum": round(analysis.reference_high, 2),
        "referenceLow": _money(analysis.reference_low),
        "referenceLowNum": round(analysis.reference_low, 2),
        "currentPrice": _money(analysis.current_price),
        "currentPriceNum": round(analysis.current_price, 2),
        "priceType": analysis.price_type.value,
        "change": round(analysis.percentage_change, 2),
        "bucket": analysis.bucket,
        "exchange": analysis.exchange,
        "cycleStart": analysis.cycle_start_date.strftime("%d %b %Y"),
        "cycleEnd": analysis.cycle_end_date.strftime("%d %b %Y"),
        "status": analysis.cycle_status.value,
        "lastTouchedDate": _format_last_touch(analysis),
        "lastTouchedDateIso": (
            analysis.last_touched_ref_high_date.isoformat()
            if analysis.last_touched_ref_high_date is not None
            else None
        ),
        "daysSinceTouch": analysis.days_since_ref_high_touch,
        "refHighRetested": analysis.ref_high_retested,
    }


def _user_to_dict(user) -> dict[str, Any]:
    avatar = user.avatar
    return {
        "id": user.id,
        "username": user.username,
        "displayName": user.display_name,
        "email": user.email,
        "avatarId": avatar.id,
        "avatarName": avatar.name,
        "avatarRole": avatar.role,
        "avatarColor": avatar.color_hex,
    }


def _watchlist_to_dict(wl) -> dict[str, Any]:
    return {"id": wl.id, "name": wl.name, "isPrimary": bool(getattr(wl, "is_primary", False))}


def _parse_date(raw: str) -> Optional[date]:
    container = ServiceContainer.get()
    return container.excel_service._parse_date(raw)


def _handle_bootstrap(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    from stock_cycle_tracker.ui.demo_flag import demo_login_enabled
    from stock_cycle_tracker.ui.session_auth import (
        session_token,
        store_session_token,
        user_for_token,
    )

    container = ServiceContainer.get()
    active_token = session_token(session)
    user = user_for_token(active_token) if active_token else None

    # Restore persistent login from browser localStorage token if Rio cookie was cleared/cold-started
    if user is None:
        saved_token = str(payload.get("sessionToken") or "").strip()
        if saved_token:
            restored = user_for_token(saved_token)
            if restored is not None:
                store_session_token(session, saved_token)
                active_token = saved_token
                user = restored

    result: dict[str, Any] = {
        "user": _user_to_dict(user) if user else None,
        "sessionToken": active_token if user is not None else None,
        "demoEnabled": demo_login_enabled(),
        "googleEnabled": google_oauth_enabled(),
        "avatars": [
            {
                "id": a.id,
                "name": a.name,
                "role": a.role,
                "color": a.color_hex,
            }
            for a in __import__(
                "stock_cycle_tracker.domain.user", fromlist=["AVAILABLE_AVATARS"]
            ).AVAILABLE_AVATARS
        ],
    }

    if user is not None:
        watchlists = container.repository.list_watchlists(user_id=user.id)
        watchlist_id = _optional_int(payload.get("watchlistId"))
        if watchlist_id is None and watchlists:
            watchlist_id = watchlists[0].id

        analyses = container.cycle_service.get_dashboard_analyses(
            user_id=user.id,
            watchlist_id=watchlist_id,
        )
        result["watchlists"] = [_watchlist_to_dict(w) for w in watchlists]
        result["activeWatchlistId"] = watchlist_id
        result["analyses"] = [_analysis_to_dict(a) for a in analyses]

    return result


def _handle_signin(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    from stock_cycle_tracker.ui.session_auth import create_session, store_session_token

    container = ServiceContainer.get()
    user, error = container.auth_service.signin(
        identifier=str(payload.get("identifier", "")),
        password=str(payload.get("password", "")),
    )
    if error:
        raise ValueError(error)
    if user is None:
        raise ValueError("Those details did not match an account.")

    # If SMTP is configured and this browser hasn't verified this email yet, require 6-digit email OTP
    trusted_emails = payload.get("trustedEmails") or []
    is_trusted = isinstance(trusted_emails, list) and user.email.lower() in {
        str(e).strip().lower() for e in trusted_emails
    }
    if container.auth_service.smtp_configured() and not is_trusted:
        ok, otp_err = container.auth_service.send_login_verification_otp(user)
        if not ok:
            raise ValueError(otp_err or "Could not send verification code.")
        return {"requiresOtp": True, "email": user.email}

    token = create_session(user)
    store_session_token(session, token)
    return {"user": _user_to_dict(user), "sessionToken": token}


def _handle_verify_login_otp(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    from stock_cycle_tracker.ui.session_auth import create_session, store_session_token

    email = str(payload.get("email", "")).strip()
    otp = str(payload.get("otp", "")).strip()
    container = ServiceContainer.get()
    user, error = container.auth_service.verify_login_otp(email, otp)
    if error or user is None:
        raise ValueError(error or "Invalid verification code.")

    token = create_session(user)
    store_session_token(session, token)
    return {"user": _user_to_dict(user), "sessionToken": token}


def _handle_signup(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    from stock_cycle_tracker.ui.session_auth import create_session, store_session_token

    container = ServiceContainer.get()
    user, error = container.auth_service.signup(
        username=str(payload.get("username", "")),
        email=str(payload.get("email", "")),
        password=str(payload.get("password", "")),
        full_name=str(payload.get("fullName", "")),
        avatar_id=str(payload.get("avatarId", "bull_trader")),
    )
    if error:
        raise ValueError(error)
    if user is None:
        raise ValueError("The account could not be created.")

    token = create_session(user)
    store_session_token(session, token)
    return {"user": _user_to_dict(user), "sessionToken": token}


def _handle_demo_login(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    from stock_cycle_tracker.ui.demo_flag import demo_login_enabled
    from stock_cycle_tracker.ui.session_auth import create_session, store_session_token

    if not demo_login_enabled():
        raise ValueError("Demo login is disabled on this deployment.")

    container = ServiceContainer.get()
    user = container.auth_service.get_or_create_demo_user()
    if user is None:
        raise ValueError("The demo account could not be created.")

    token = create_session(user)
    store_session_token(session, token)
    return {"user": _user_to_dict(user), "sessionToken": token}


def _handle_signout(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    from stock_cycle_tracker.ui.session_auth import (
        clear_session_token,
        destroy_session,
        session_token,
    )

    destroy_session(session_token(session))
    clear_session_token(session)
    return {"ok": True}


def _handle_request_password_reset(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    email = str(payload.get("email", "")).strip()
    container = ServiceContainer.get()
    ok, error = container.auth_service.request_password_reset_otp(email)
    if not ok:
        raise ValueError(error or "Could not send OTP.")
    return {"ok": True, "email": email.lower()}


def _handle_reset_password(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    from stock_cycle_tracker.ui.session_auth import create_session, store_session_token

    email = str(payload.get("email", "")).strip()
    otp = str(payload.get("otp", "")).strip()
    new_password = str(payload.get("newPassword", ""))

    container = ServiceContainer.get()
    user, error = container.auth_service.reset_password_with_otp(email, otp, new_password)
    if error or user is None:
        raise ValueError(error or "Could not reset password.")

    token = create_session(user)
    store_session_token(session, token)
    return {"user": _user_to_dict(user), "sessionToken": token}


def _handle_watchlists(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    user = _require_user(session)
    container = ServiceContainer.get()
    watchlists = container.repository.list_watchlists(user_id=user.id)
    return {"watchlists": [_watchlist_to_dict(w) for w in watchlists]}


def _handle_create_watchlist(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    user = _require_user(session)
    name = str(payload.get("name", "")).strip()
    container = ServiceContainer.get()
    wl = container.repository.create_watchlist(name=name, user_id=user.id)
    watchlists = container.repository.list_watchlists(user_id=user.id)
    return {
        "watchlist": _watchlist_to_dict(wl),
        "watchlists": [_watchlist_to_dict(w) for w in watchlists],
    }


def _handle_rename_watchlist(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    user = _require_user(session)
    wl_id = int(payload["id"])
    name = str(payload.get("name", "")).strip()
    container = ServiceContainer.get()
    container.repository.rename_watchlist(wl_id, name, user_id=user.id)
    watchlists = container.repository.list_watchlists(user_id=user.id)
    return {"watchlists": [_watchlist_to_dict(w) for w in watchlists]}


def _handle_delete_watchlist(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    user = _require_user(session)
    wl_id = int(payload["id"])
    container = ServiceContainer.get()
    container.repository.delete_watchlist(wl_id, user_id=user.id)
    watchlists = container.repository.list_watchlists(user_id=user.id)
    return {"watchlists": [_watchlist_to_dict(w) for w in watchlists]}


def _handle_dashboard(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    user = _require_user(session)
    container = ServiceContainer.get()
    force = bool(payload.get("refresh", False))
    watchlist_id = _optional_int(payload.get("watchlistId"))
    analyses = container.cycle_service.get_dashboard_analyses(
        force_refresh=force,
        user_id=user.id,
        watchlist_id=watchlist_id,
    )
    watchlists = container.repository.list_watchlists(user_id=user.id)
    return {
        "analyses": [_analysis_to_dict(a) for a in analyses],
        "watchlists": [_watchlist_to_dict(w) for w in watchlists],
    }


def _handle_cycles(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    user = _require_user(session)
    container = ServiceContainer.get()
    watchlist_id = _optional_int(payload.get("watchlistId"))
    rows = container.repository.list_all_cycles(user_id=user.id, watchlist_id=watchlist_id)
    wl_names = {w.id: w.name for w in container.repository.list_watchlists(user_id=user.id)}

    stocks: dict[int, dict[str, Any]] = {}
    for stock, cycle in rows:
        entry = stocks.setdefault(
            stock.id,
            {
                "id": stock.id,
                "symbol": stock.symbol,
                "company": stock.company_name,
                "exchange": stock.preferred_exchange.value,
                "cycles": [],
            },
        )
        entry["cycles"].append(
            {
                "id": cycle.id,
                "number": cycle.cycle_number,
                "watchlistId": cycle.watchlist_id,
                "watchlistName": wl_names.get(cycle.watchlist_id, "Watchlist 1"),
                "referenceDate": cycle.reference_date.strftime("%d %b %Y"),
                "recurring": cycle.recurring_formatted,
            }
        )

    return {
        "stocks": list(stocks.values()),
        "watchlists": [_watchlist_to_dict(w) for w in container.repository.list_watchlists(user_id=user.id)],
    }


def _handle_add_cycle(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    user = _require_user(session)
    symbol = str(payload.get("symbol", "")).strip()
    raw_date = str(payload.get("referenceDate", "")).strip()
    watchlist_id = _optional_int(payload.get("watchlistId"))

    if not symbol:
        raise ValueError("Enter a stock symbol or company name.")
    if not raw_date:
        raise ValueError("Enter a reference date.")

    parsed = _parse_date(raw_date)
    if parsed is None:
        raise ValueError(f"Could not read '{raw_date}'. Use 04-Jun-2024 or 04/06/2024.")
    if parsed > date.today():
        raise ValueError(f"{parsed.strftime('%d %b %Y')} is in the future.")

    container = ServiceContainer.get()
    stock, cycle, _ = container.cycle_service.add_stock_cycle(
        query=symbol,
        reference_date=parsed,
        user_id=user.id,
        watchlist_id=watchlist_id,
    )
    return {
        "symbol": stock.symbol,
        "cycleNumber": cycle.cycle_number,
        "watchlistId": cycle.watchlist_id,
        "referenceDate": cycle.reference_date.strftime("%d %b %Y"),
    }


def _handle_update_cycle(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    user = _require_user(session)
    cycle_id = int(payload["id"])
    raw_date = str(payload.get("referenceDate", "")).strip()
    if not raw_date:
        raise ValueError("Enter a reference date.")

    parsed = _parse_date(raw_date)
    if parsed is None:
        raise ValueError(f"Could not read '{raw_date}'. Use 04-Jun-2024 or 04/06/2024.")

    container = ServiceContainer.get()
    updated, analysis = container.cycle_service.update_cycle_and_analyze(
        cycle_id, parsed, user_id=user.id
    )
    if updated is None:
        raise ValueError("Cycle not found.")

    return {
        "id": updated.id,
        "cycleNumber": updated.cycle_number,
        "watchlistId": updated.watchlist_id,
        "referenceDate": updated.reference_date.strftime("%d %b %Y"),
        "referenceDateIso": updated.reference_date.isoformat(),
        "analysis": _analysis_to_dict(analysis) if analysis is not None else None,
    }


def _handle_resolve_date(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    from stock_cycle_tracker.domain.calendar import TradingCalendar

    raw = str(payload.get("referenceDate", "")).strip()
    if not raw:
        return {"valid": False}

    parsed = _parse_date(raw)
    if parsed is None:
        return {"valid": False, "error": f"Could not read '{raw}'."}

    calendar = TradingCalendar()
    recurring = calendar.resolve_annual_occurrence(parsed, date.today().year)
    resolved = calendar.resolve_next_trading_day(recurring)

    return {
        "valid": True,
        "selected": parsed.strftime("%d %b %Y"),
        "anchor": recurring.strftime("%d %B"),
        "resolved": resolved.strftime("%d %b %Y"),
        "rolled": resolved != recurring,
    }


def _handle_delete_cycle(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    user = _require_user(session)
    container = ServiceContainer.get()
    container.cycle_service.delete_cycle(int(payload["id"]), user_id=user.id)
    return {"ok": True}


def _handle_delete_stock(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    user = _require_user(session)
    watchlist_id = _optional_int(payload.get("watchlistId"))
    container = ServiceContainer.get()
    container.cycle_service.delete_stock(
        int(payload["id"]),
        user_id=user.id,
        watchlist_id=watchlist_id,
    )
    return {"ok": True}


def _handle_bulk_delete_cycles(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    user = _require_user(session)
    raw_ids = payload.get("ids") or []
    if not isinstance(raw_ids, list) or not raw_ids:
        raise ValueError("No rows selected.")
    cycle_ids = [int(x) for x in raw_ids if x is not None]
    container = ServiceContainer.get()
    deleted = container.cycle_service.bulk_delete_cycles(cycle_ids, user_id=user.id)
    return {"deleted": deleted}


def _handle_clear_watchlist(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    user = _require_user(session)
    watchlist_id = _optional_int(payload.get("watchlistId"))
    container = ServiceContainer.get()
    deleted = container.cycle_service.clear_watchlist(watchlist_id, user_id=user.id)
    return {"deleted": deleted}


def _handle_chart(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    user = _require_user(session)
    symbol = str(payload.get("symbol", "")).strip().upper()
    timeframe = str(payload.get("timeframe", "1Yr"))
    watchlist_id = _optional_int(payload.get("watchlistId"))

    lookback = {
        "1M": 30,
        "6M": 180,
        "1Yr": 365,
        "3Yr": 1095,
        "5Yr": 1825,
        "10Yr": 3650,
        "Max": 7300,
    }.get(timeframe, 365)

    container = ServiceContainer.get()
    detail = container.cycle_service.get_stock_detail(
        symbol,
        lookback_days=lookback,
        user_id=user.id,
        watchlist_id=watchlist_id,
    )
    if not detail:
        raise ValueError(f"{symbol} is not in your tracked list.")

    stock = detail["stock"]
    analyses = detail.get("analyses", [])
    series_with_dma = detail.get("series_with_dma")
    if series_with_dma is None:
        ohlc = detail.get("ohlc", [])
        series_with_dma = [
            {
                "date": bar.date.isoformat(),
                "open": bar.open,
                "high": bar.high,
                "low": bar.low,
                "close": bar.close,
                "volume": bar.volume,
                "dma20": None,
                "dma50": None,
                "dma200": None,
            }
            for bar in ohlc
        ]

    return {
        "symbol": stock.symbol,
        "company": stock.company_name,
        "exchange": stock.preferred_exchange.value,
        "currentPrice": _money(detail.get("current_price", 0.0)),
        "priceType": detail.get("price_type", PriceType.CLOSE).value,
        "analyses": [_analysis_to_dict(a) for a in analyses],
        "series": series_with_dma,
        "valuation": detail.get("valuation"),
    }


def _handle_alerts(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    user = _require_user(session)
    container = ServiceContainer.get()
    alerts = container.alert_service.list_alerts(user_id=user.id)
    analyses = container.cycle_service.get_dashboard_analyses(user_id=user.id)
    triggered = container.alert_service.evaluate_analyses(analyses, user_id=user.id)

    return {
        "rules": [
            {
                "id": a.id,
                "symbol": a.stock_symbol,
                "cycleNumber": a.cycle_number,
                "condition": a.condition_type.value,
                "threshold": a.threshold_value,
                "targetBucket": a.target_bucket,
                "enabled": a.is_enabled,
            }
            for a in alerts
        ],
        "triggered": [
            {
                "alertId": e.alert_id,
                "symbol": e.stock_symbol,
                "cycleNumber": e.cycle_number,
                "summary": e.condition_summary,
                "value": e.current_value,
            }
            for e in triggered
        ],
    }


def _handle_add_alert(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    from stock_cycle_tracker.services.alert_service import AlertConditionType

    user = _require_user(session)
    container = ServiceContainer.get()
    container.alert_service.add_alert(
        stock_symbol=str(payload.get("symbol", "")).strip().upper(),
        cycle_number=int(payload.get("cycleNumber", 1)),
        condition_type=AlertConditionType(str(payload.get("condition", "PERCENTAGE_BELOW"))),
        threshold_value=float(payload.get("threshold", 0.0)),
        target_bucket=payload.get("targetBucket") or None,
        user_id=user.id,
    )
    return {"ok": True}


def _handle_toggle_alert(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    user = _require_user(session)
    container = ServiceContainer.get()
    container.alert_service.toggle_alert(
        int(payload["id"]),
        bool(payload.get("enabled", True)),
        user_id=user.id,
    )
    return {"ok": True}


def _handle_delete_alert(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    user = _require_user(session)
    container = ServiceContainer.get()
    container.alert_service.delete_alert(int(payload["id"]), user_id=user.id)
    return {"ok": True}


def _handle_export_excel(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    user = _require_user(session)
    watchlist_id = _optional_int(payload.get("watchlistId"))
    container = ServiceContainer.get()
    analyses = container.cycle_service.get_dashboard_analyses(
        user_id=user.id,
        watchlist_id=watchlist_id,
    )
    if not analyses:
        raise ValueError("There are no cycles to export yet.")

    content = container.excel_service.export_analyses_to_excel(analyses)
    return {
        "filename": "Stock_Cycle_Analysis_Export.xlsx",
        "base64": base64.b64encode(content).decode("ascii"),
        "count": len(analyses),
    }


def _handle_import_excel(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    _require_user(session)
    raw = payload.get("base64")
    if not raw:
        raise ValueError("No file was received.")

    content = base64.b64decode(raw)
    container = ServiceContainer.get()
    result = container.excel_service.validate_and_parse_upload(io.BytesIO(content))

    all_errors = list(result.warnings) + [err.error_message for err in result.invalid_rows[:8]]

    return {
        "total": result.total_rows,
        "valid": [
            {
                "stock": row.stock_name,
                "company": row.company_name,
                "referenceDate": row.reference_date.strftime("%d %b %Y"),
                "watchlist": row.watchlist_name or "",
            }
            for row in result.valid_rows[:5]
        ],
        "validCount": len(result.valid_rows),
        "invalidCount": len(result.invalid_rows),
        "errors": all_errors[:8],
    }


def _handle_confirm_import(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    user = _require_user(session)
    watchlist_id = _optional_int(payload.get("watchlistId"))
    raw = payload.get("base64")
    if not raw:
        raise ValueError("No file was received.")

    content = base64.b64decode(raw)
    container = ServiceContainer.get()
    result = container.excel_service.validate_and_parse_upload(io.BytesIO(content))
    if not result.valid_rows:
        msg = (result.warnings[0] if result.warnings else None) or (
            result.invalid_rows[0].error_message if result.invalid_rows else "No valid rows found in file."
        )
        raise ValueError(msg)

    imported, _ = container.excel_service.import_validated_rows(
        container.cycle_service,
        result.valid_rows,
        user_id=user.id,
        watchlist_id=watchlist_id,
    )
    return {"imported": imported}


def _handle_search_stocks(session: rio.Session, payload: dict[str, Any]) -> dict[str, Any]:
    query = str(payload.get("query", "")).strip()
    if not query:
        return {"results": []}

    container = ServiceContainer.get()
    matches = container.stock_search_service.search(query, limit=6)
    return {
        "results": [
            {"symbol": m.symbol, "company": m.company_name, "exchange": m.exchange}
            for m in matches
        ]
    }


_HANDLERS: dict[str, Callable[[rio.Session, dict[str, Any]], dict[str, Any]]] = {
    "bootstrap": _handle_bootstrap,
    "signin": _handle_signin,
    "verifyLoginOtp": _handle_verify_login_otp,
    "signup": _handle_signup,
    "demoLogin": _handle_demo_login,
    "signout": _handle_signout,
    "requestPasswordReset": _handle_request_password_reset,
    "resetPassword": _handle_reset_password,
    "watchlists": _handle_watchlists,
    "createWatchlist": _handle_create_watchlist,
    "renameWatchlist": _handle_rename_watchlist,
    "deleteWatchlist": _handle_delete_watchlist,
    "dashboard": _handle_dashboard,
    "cycles": _handle_cycles,
    "addCycle": _handle_add_cycle,
    "updateCycle": _handle_update_cycle,
    "resolveDate": _handle_resolve_date,
    "deleteCycle": _handle_delete_cycle,
    "deleteStock": _handle_delete_stock,
    "bulkDeleteCycles": _handle_bulk_delete_cycles,
    "clearWatchlist": _handle_clear_watchlist,
    "chart": _handle_chart,
    "alerts": _handle_alerts,
    "addAlert": _handle_add_alert,
    "toggleAlert": _handle_toggle_alert,
    "deleteAlert": _handle_delete_alert,
    "exportExcel": _handle_export_excel,
    "importExcel": _handle_import_excel,
    "confirmImport": _handle_confirm_import,
    "searchStocks": _handle_search_stocks,
}


def dispatch(session: rio.Session, message: object) -> dict[str, Any]:
    if not isinstance(message, dict):
        return {"ok": False, "error": "Malformed request."}

    request_id = message.get("id")
    action = message.get("action")
    payload = message.get("payload") or {}

    if not isinstance(action, str) or action not in _HANDLERS:
        return {"id": request_id, "ok": False, "error": f"Unknown action {action!r}."}

    try:
        data = _HANDLERS[action](session, payload if isinstance(payload, dict) else {})
        return {"id": request_id, "ok": True, "data": data}
    except ValueError as error:
        return {"id": request_id, "ok": False, "error": str(error)}
    except Exception:
        logger.exception("Bridge action %s failed", action)
        return {
            "id": request_id,
            "ok": False,
            "error": "Something went wrong on the server. Please try again.",
        }
