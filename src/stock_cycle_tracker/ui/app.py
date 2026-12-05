"""Root Rio application: routing, Google OAuth ticket redemption, and session restore."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

import rio

from stock_cycle_tracker.domain.user import User
from stock_cycle_tracker.ui.demo_flag import demo_login_enabled as _demo_login_enabled
from stock_cycle_tracker.ui.google_oauth import redeem_oauth_ticket
from stock_cycle_tracker.ui.session_auth import (
    SessionCookie,
    clear_session_token,
    create_session,
    current_user,
    destroy_session,
    session_token,
    store_session_token,
)
from stock_cycle_tracker.ui.state import ServiceContainer
from stock_cycle_tracker.ui.theme import (
    create_dark_theme,
    create_light_theme,
)

ASSETS_DIR = Path(__file__).parent / "assets"
FAVICON_PATH = ASSETS_DIR / "favicon.png"


def demo_login_enabled() -> bool:
    return _demo_login_enabled()


_PAGE_URLS = {
    "home": "/",
    "dashboard": "/dashboard",
    "manage_cycles": "/cycles",
    "excel": "/excel",
    "alerts": "/alerts",
}


def _url_for(page_name: str, stock_symbol: Optional[str] = None) -> str:
    if page_name == "stock_detail":
        return f"/chart/{stock_symbol}" if stock_symbol else "/dashboard"
    return _PAGE_URLS.get(page_name, "/dashboard")


def _page_for_url(path: str) -> tuple[str, Optional[str]]:
    parts = [p for p in path.split("/") if p]
    if not parts:
        return "home", None
    head = parts[0]
    if head == "chart" and len(parts) > 1:
        return "stock_detail", parts[1].upper()
    if head in ("dashboard", "cycles", "excel", "alerts"):
        return {"cycles": "manage_cycles"}.get(head, head), None
    return "home", None


class RootComponent(rio.Component):
    active_page: str = "home"
    selected_stock: Optional[str] = None
    is_mobile_menu_open: bool = False
    is_dark_mode: bool = False
    is_sidebar_collapsed: bool = False
    current_user: Optional[User] = None
    is_auth_modal_open: bool = False
    auth_modal_initial_tab: str = "signin"

    def navigate(self, page_name: str, stock_symbol: Optional[str] = None) -> None:
        if self.current_user is None and page_name not in ("home",):
            self._open_signin()
            return
        self.active_page = page_name
        self.selected_stock = stock_symbol
        self.is_mobile_menu_open = False
        self.session.navigate_to(_url_for(page_name, stock_symbol))

    def _toggle_mobile_menu(self) -> None:
        self.is_mobile_menu_open = not self.is_mobile_menu_open

    def _toggle_sidebar(self) -> None:
        self.is_sidebar_collapsed = not self.is_sidebar_collapsed
        self.session.sidebar_collapsed = self.is_sidebar_collapsed

    def _toggle_theme(self) -> None:
        self.is_dark_mode = not self.is_dark_mode
        self.session.theme = create_dark_theme() if self.is_dark_mode else create_light_theme()

    def _open_auth_modal(self, initial_tab: str = "signin") -> None:
        self.auth_modal_initial_tab = initial_tab
        self.is_auth_modal_open = True
        self.is_mobile_menu_open = False

    def _open_signin(self) -> None:
        self._open_auth_modal("signin")

    def _open_signup(self) -> None:
        self._open_auth_modal("signup")

    def _close_auth_modal(self) -> None:
        self.is_auth_modal_open = False

    def _on_auth_success(self, user: User) -> None:
        self.current_user = user
        self.is_auth_modal_open = False
        self.active_page = "dashboard"
        try:
            token = create_session(user)
            store_session_token(self.session, token)
        except Exception:
            logging.exception("Could not create a session cookie for %s", user.username)
        self.session.navigate_to("/dashboard")

    def _handle_quick_demo(self) -> None:
        if not demo_login_enabled():
            return
        container = ServiceContainer.get()
        user = container.auth_service.get_or_create_demo_user()
        if user:
            self._on_auth_success(user)

    def _sign_out(self) -> None:
        destroy_session(session_token(self.session))
        clear_session_token(self.session)
        self.current_user = None
        self.active_page = "home"
        self.selected_stock = None
        self.session.navigate_to("/")

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)

        def current(field: str, default=None):
            try:
                return getattr(self, field)
            except AttributeError:
                return default

        restored = current("current_user")
        try:
            ticket = self.session.active_page_url.query.get("oauth_ticket")
            if ticket:
                oauth_user = redeem_oauth_ticket(ticket)
                if oauth_user is not None:
                    token = create_session(oauth_user)
                    store_session_token(self.session, token)
                    restored = oauth_user
                    self.session.navigate_to("/dashboard")
        except Exception:
            logging.exception("Failed to redeem Google OAuth ticket")

        if restored is None:
            restored = current_user(self.session)

        self.current_user = restored
        self.selected_stock = current("selected_stock")
        self.is_mobile_menu_open = bool(current("is_mobile_menu_open", False))
        self.is_dark_mode = bool(current("is_dark_mode", False))
        self.is_sidebar_collapsed = bool(current("is_sidebar_collapsed", False))
        self.session.sidebar_collapsed = self.is_sidebar_collapsed
        self.is_auth_modal_open = bool(current("is_auth_modal_open", False))
        self.auth_modal_initial_tab = current("auth_modal_initial_tab", "signin") or "signin"

        url_page, url_stock = _page_for_url(self.session.active_page_url.path)
        self.active_page = url_page
        if url_stock:
            self.selected_stock = url_stock

        if restored is not None and self.active_page == "home":
            self.active_page = "dashboard"

    def build(self) -> rio.Component:
        from stock_cycle_tracker.ui.react_app import ReactApp

        return ReactApp()


def build_app(db_path: Optional[str] = None) -> rio.App:
    ServiceContainer.get(db_path=db_path)
    pages_dir = Path(__file__).parent.parent / "pages"

    return rio.App(
        build=RootComponent,
        name="Stock Cycle Tracker",
        theme=(create_light_theme(), create_dark_theme()),
        assets_dir=ASSETS_DIR,
        icon=FAVICON_PATH if FAVICON_PATH.exists() else None,
        pages=pages_dir,
        default_attachments=[SessionCookie()],
    )
