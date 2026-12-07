"""Authentication and user profile service with secure PBKDF2 password hashing."""

from __future__ import annotations

import hashlib
import re
import secrets
from typing import List, Optional, Tuple

from stock_cycle_tracker.domain.user import AVAILABLE_AVATARS, AvatarInfo, User, get_avatar
from stock_cycle_tracker.storage.repository import StockCycleRepository


class AuthService:
    """Handles user registration, authentication, session security, and profile updates."""

    def __init__(self, repository: StockCycleRepository) -> None:
        self.repo = repository

    @staticmethod
    def _hash_password(password: str, salt: str) -> str:
        """Derives a secure password hash using PBKDF2-HMAC-SHA256 with 100,000 iterations."""
        key = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt.encode("utf-8"),
            100000,
        )
        return key.hex()

    def get_available_avatars(self) -> List[AvatarInfo]:
        """Returns the list of curated trader avatars."""
        return AVAILABLE_AVATARS

    def signup(
        self,
        username: str,
        email: str,
        password: str,
        full_name: str = "",
        avatar_id: str = "bull_trader",
    ) -> Tuple[Optional[User], Optional[str]]:
        """
        Registers a new user account.
        Returns (User, None) on success or (None, error_message) on failure.
        """
        u = username.strip()
        e = email.strip().lower()
        p = password.strip()
        name = full_name.strip() or u

        # Validations
        if not u or len(u) < 3:
            return None, "Username must be at least 3 characters long."
        if not re.match(r"^[a-zA-Z0-9_-]+$", u):
            return None, "Username can only contain letters, numbers, hyphens, and underscores."
        if not e or not re.match(r"^[^@]+@[^@]+\.[^@]+$", e):
            return None, "Please provide a valid email address."
        if not p or len(p) < 6:
            return None, "Password must be at least 6 characters long."

        # Check existing username
        if self.repo.get_user_by_username(u):
            return None, f"Username '{u}' is already taken. Please choose another."

        # Check existing email
        if self.repo.get_user_by_email(e):
            return None, f"An account with email '{e}' already exists."

        # Generate salt & hash password
        salt = secrets.token_hex(16)
        pwd_hash = self._hash_password(p, salt)

        user = User(
            username=u,
            email=e,
            password_hash=pwd_hash,
            salt=salt,
            full_name=name,
            avatar_id=avatar_id if avatar_id in [a.id for a in AVAILABLE_AVATARS] else "bull_trader",
        )

        created_user = self.repo.create_user(user)
        return created_user, None

    def signin(
        self,
        identifier: str,
        password: str,
    ) -> Tuple[Optional[User], Optional[str]]:
        """
        Authenticates a user via username or email.
        Returns (User, None) on success or (None, error_message) on failure.
        """
        ident = identifier.strip()
        p = password.strip()

        if not ident:
            return None, "Please enter your username or email."
        if not p:
            return None, "Please enter your password."

        # Find user by email or username
        user: Optional[User] = None
        if "@" in ident:
            user = self.repo.get_user_by_email(ident)
        else:
            user = self.repo.get_user_by_username(ident)

        if not user:
            return None, "Account not found. Please check your credentials or Sign Up."

        # Verify hash
        expected_hash = self._hash_password(p, user.salt)
        if not secrets.compare_digest(user.password_hash, expected_hash):
            return None, "Invalid password. Please try again."

        return user, None

    def update_profile(
        self,
        user_id: int,
        full_name: str,
        avatar_id: str,
    ) -> bool:
        """Updates user display name and avatar selection."""
        return self.repo.update_user_profile(user_id, full_name, avatar_id)

    def get_user_by_id(self, user_id: int) -> Optional[User]:
        """Retrieves user profile by ID."""
        return self.repo.get_user_by_id(user_id)

    # Username reserved for the demo account, so a real user cannot claim it and
    # then be signed in by the demo button.
    DEMO_USERNAME = "demo"
    DEMO_EMAIL = "demo@stock-cycle-tracker.local"

    def get_or_create_demo_user(self) -> Optional[User]:
        """Returns the shared demo account, creating it on first use.

        The account is created with a random password that is never returned or
        stored anywhere, so it cannot be signed into from the sign-in form — the
        only way in is the demo button, which is itself gated behind
        ENABLE_DEMO_LOGIN=1.
        """
        existing = self.repo.get_user_by_username(self.DEMO_USERNAME)
        if existing:
            return existing

        # A random password nobody knows. `signup` hashes it; the plaintext is
        # discarded immediately.
        user, _ = self.signup(
            username=self.DEMO_USERNAME,
            email=self.DEMO_EMAIL,
            password=secrets.token_urlsafe(32),
            full_name="Demo Analyst",
            avatar_id="cycle_master",
        )
        return user


    @staticmethod
    def _hash_otp(otp: str) -> str:
        return hashlib.sha256(otp.strip().encode("utf-8")).hexdigest()

    @staticmethod
    def _send_otp_email(to_email: str, full_name: str, otp: str) -> None:
        import os
        import smtplib
        from email.message import EmailMessage

        smtp_email = os.environ.get("SMTP_EMAIL", "").strip()
        smtp_password = os.environ.get("SMTP_APP_PASSWORD", "").strip()
        smtp_host = os.environ.get("SMTP_HOST", "smtp.gmail.com").strip() or "smtp.gmail.com"
        smtp_port = int(os.environ.get("SMTP_PORT", "587").strip() or "587")

        if not smtp_email or not smtp_password:
            raise ValueError(
                "Email OTP is not configured on the server yet. "
                "Add SMTP_EMAIL and SMTP_APP_PASSWORD in Render Environment Variables."
            )

        msg = EmailMessage()
        msg["Subject"] = f"{otp} is your Stock Cycle Tracker password reset code"
        msg["From"] = f"Stock Cycle Tracker <{smtp_email}>"
        msg["To"] = to_email
        greeting = full_name.strip() or "there"
        msg.set_content(
            f"Hi {greeting},\n\n"
            f"Your 6-digit OTP to reset your Stock Cycle Tracker password is: {otp}\n\n"
            "This code is valid for 10 minutes. If you did not request a password reset, you can safely ignore this email.\n"
        )

        with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(smtp_email, smtp_password)
            server.send_message(msg)

    def request_password_reset_otp(self, email: str) -> Tuple[bool, Optional[str]]:
        """Generates a 6-digit OTP valid for 10 minutes and emails it to the registered address."""
        from datetime import datetime, timedelta, timezone

        clean_email = (email or "").strip().lower()
        if not clean_email or not re.match(r"^[^@]+@[^@]+\.[^@]+$", clean_email):
            return False, "Please enter a valid registered email address."

        user = self.repo.get_user_by_email(clean_email)
        if user is None or user.id is None:
            return False, "No account is registered with that email address."

        otp = f"{secrets.randbelow(900000) + 100000:06d}"
        expires_at = datetime.now(timezone.utc) + timedelta(minutes=10)

        try:
            self._send_otp_email(user.email, user.full_name or user.username, otp)
        except ValueError as e:
            return False, str(e)
        except Exception as e:
            return False, f"Could not send OTP email ({e}). Check your SMTP_EMAIL and SMTP_APP_PASSWORD settings."

        self.repo.create_password_reset_otp(user.id, self._hash_otp(otp), expires_at)
        return True, None

    def reset_password_with_otp(
        self,
        email: str,
        otp: str,
        new_password: str,
    ) -> Tuple[Optional[User], Optional[str]]:
        """Verifies the 6-digit OTP and updates the user's password."""
        clean_email = (email or "").strip().lower()
        clean_otp = re.sub(r"\s+", "", otp or "")
        clean_pwd = (new_password or "").strip()

        if not clean_email:
            return None, "Please enter your registered email address."
        if not re.match(r"^\d{6}$", clean_otp):
            return None, "Please enter the 6-digit OTP sent to your email."
        if len(clean_pwd) < 6:
            return None, "Your new password must be at least 6 characters long."

        user = self.repo.get_user_by_email(clean_email)
        if user is None or user.id is None:
            return None, "No account is registered with that email address."

        ok, err = self.repo.verify_and_consume_password_reset_otp(user.id, self._hash_otp(clean_otp))
        if not ok:
            return None, err or "Invalid or expired OTP."

        salt = secrets.token_hex(16)
        pwd_hash = self._hash_password(clean_pwd, salt)
        self.repo.update_user_password(user.id, pwd_hash, salt)
        refreshed = self.repo.get_user_by_id(user.id) or user
        return refreshed, None


    @staticmethod
    def smtp_configured() -> bool:
        import os

        return bool(
            os.environ.get("SMTP_EMAIL", "").strip()
            and os.environ.get("SMTP_APP_PASSWORD", "").strip()
        )

    def send_login_verification_otp(self, user: User) -> Tuple[bool, Optional[str]]:
        """Generates a 6-digit login verification OTP valid for 10 minutes and emails it."""
        from datetime import datetime, timedelta, timezone

        if user is None or user.id is None:
            return False, "Account not found."

        otp = f"{secrets.randbelow(900000) + 100000:06d}"
        expires_at = datetime.now(timezone.utc) + timedelta(minutes=10)

        try:
            import os
            import smtplib
            from email.message import EmailMessage

            smtp_email = os.environ.get("SMTP_EMAIL", "").strip()
            smtp_password = os.environ.get("SMTP_APP_PASSWORD", "").strip()
            smtp_host = os.environ.get("SMTP_HOST", "smtp.gmail.com").strip() or "smtp.gmail.com"
            smtp_port = int(os.environ.get("SMTP_PORT", "587").strip() or "587")

            if not smtp_email or not smtp_password:
                return False, "SMTP email is not configured on the server."

            msg = EmailMessage()
            msg["Subject"] = f"{otp} is your Stock Cycle Tracker sign-in verification code"
            msg["From"] = f"Stock Cycle Tracker <{smtp_email}>"
            msg["To"] = user.email
            greeting = (user.full_name or user.username or "there").strip()
            msg.set_content(
                f"Hi {greeting},\n\n"
                f"Your 6-digit verification code to sign in to Stock Cycle Tracker on this device is: {otp}\n\n"
                "This code is valid for 10 minutes. Once verified, this browser will remember your login.\n"
            )

            with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as server:
                server.ehlo()
                server.starttls()
                server.ehlo()
                server.login(smtp_email, smtp_password)
                server.send_message(msg)
        except Exception as e:
            return False, f"Could not send verification code ({e})."

        self.repo.create_password_reset_otp(user.id, self._hash_otp(otp), expires_at)
        return True, None

    def verify_login_otp(self, email: str, otp: str) -> Tuple[Optional[User], Optional[str]]:
        """Verifies a 6-digit login OTP for `email` and returns the authenticated user."""
        clean_email = (email or "").strip().lower()
        clean_otp = re.sub(r"\s+", "", otp or "")

        if not clean_email:
            return None, "Email is required."
        if not re.match(r"^\d{6}$", clean_otp):
            return None, "Please enter the 6-digit verification code sent to your email."

        user = self.repo.get_user_by_email(clean_email)
        if user is None or user.id is None:
            return None, "Account not found."

        ok, err = self.repo.verify_and_consume_password_reset_otp(user.id, self._hash_otp(clean_otp))
        if not ok:
            return None, err or "Invalid or expired verification code."
        return user, None
