"""Short-lived email codes shared by Telegram and website sign-in."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import os
import re
import secrets

import httpx2

from car_finder.accounts import is_greeting, valid_email
from car_finder.database import Database


class EmailUnavailable(ValueError):
    pass


def verification_email_html(code: str) -> str:
    """Email clients need inline styles; the code is always six ASCII digits."""
    if not re.fullmatch(r"[0-9]{6}", code):
        raise ValueError("Invalid verification code.")
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Your WeSabiCars code</title></head>
<body style="margin:0;padding:0;background:#f3f7f1;color:#163126;font-family:Arial,Helvetica,sans-serif">
<table role="presentation" style="width:100%;border:0;border-spacing:0;background:#f3f7f1"><tr><td align="center" style="padding:36px 16px">
<table role="presentation" style="width:100%;max-width:560px;border:0;border-spacing:0;background:#ffffff;border-radius:20px;overflow:hidden">
<tr><td style="padding:27px 32px;background:#102d24;color:#ffffff;font-weight:bold;font-size:22px;letter-spacing:-1px">we<span style="color:#cfe98c">sabi</span>cars<span style="color:#d4f66f">.</span></td></tr>
<tr><td style="padding:38px 32px 30px"><p style="margin:0 0 15px;color:#77917c;font-size:11px;font-weight:bold;letter-spacing:2px">YOUR SECURE SIGN-IN</p>
<h1 style="margin:0 0 16px;font-size:30px;line-height:1.15;letter-spacing:-1px;color:#163126">Let’s get you moving.</h1>
<p style="margin:0 0 25px;color:#61766a;line-height:1.7;font-size:16px">Use this code to verify your email and continue to WeSabiCars.</p>
<div style="padding:21px 12px;background:#edf6e7;border:1px solid #dcebd4;border-radius:14px;text-align:center;color:#183b29;font-size:34px;font-weight:bold;letter-spacing:8px">{code}</div>
<p style="margin:22px 0 0;color:#61766a;line-height:1.7;font-size:14px">This code expires in <strong>10 minutes</strong>. Keep it private and never share it with anyone.</p>
<p style="margin:12px 0 0;color:#829289;line-height:1.6;font-size:13px">Didn’t request this? You can ignore this email.</p></td></tr>
<tr><td style="padding:20px 32px;border-top:1px solid #e7efe5;color:#829289;font-size:12px;line-height:1.5">WeSabiCars &middot; Your car-finding companion</td></tr>
</table></td></tr></table></body></html>'''


def cloudflare_sender(email: str, code: str) -> None:
    token = os.environ.get("CLOUDFLARE_EMAIL_API_TOKEN", "").strip()
    account_id = (os.environ.get("CLOUDFLARE_EMAIL_ACCOUNT_ID", "").strip() or
                  os.environ.get("CLOUDFLARE_R2_ACCOUNT_ID", "").strip())
    sender, support = os.environ.get("MAIL_FROM", "").strip(), os.environ.get("MAIL_SUPPORT", "").strip()
    if not token or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", account_id) or not valid_email(sender):
        raise EmailUnavailable("Email verification is not configured. Please contact the administrator.")
    if support and not valid_email(support):
        raise EmailUnavailable("Email verification is not configured. Please contact the administrator.") from None
    data = {"from": sender, "to": email, "subject": "Your WeSabiCars verification code",
            "text": f"Your WeSabiCars verification code is {code}.\n\nIt expires in 10 minutes. "
                    "Do not share it with anyone. If you did not request this code, ignore this email.\n",
            "html": verification_email_html(code)}
    if support:
        data["reply_to"] = support
    try:
        with httpx2.Client(timeout=15, follow_redirects=False) as client:
            response = client.post(f"https://api.cloudflare.com/client/v4/accounts/{account_id}/email/sending/send",
                                   headers={"Authorization": f"Bearer {token}"}, json=data)
            body = response.json()
        result = body.get("result") or {}
        accepted = [str(address).casefold() for address in (result.get("delivered") or []) + (result.get("queued") or [])]
        if response.status_code >= 300 or body.get("success") is not True or email.casefold() not in accepted:
            raise EmailUnavailable("We could not send the verification email. Please try again later.")
    except (httpx2.HTTPError, OSError, ValueError, TypeError, AttributeError):
        raise EmailUnavailable("We could not send the verification email. Please try again later.") from None


class EmailOTP:
    def __init__(self, database: Database, secret: str, *, sender=cloudflare_sender):
        self.db, self.secret, self.sender = database, secret, sender
        with database.transaction(write=True) as q:
            index = ", INDEX otp_email_time (email_key, created_at)" if database.mysql else ""
            q.execute(f"""CREATE TABLE IF NOT EXISTS email_otp_challenges (
                challenge_id VARCHAR(32) PRIMARY KEY, purpose VARCHAR(16) NOT NULL,
                user_id BIGINT, email_key VARCHAR(254) NOT NULL, display_name VARCHAR(200),
                code_hash VARCHAR(64) NOT NULL, created_at VARCHAR(40) NOT NULL,
                expires_at VARCHAR(40) NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                consumed_at VARCHAR(40){index}
            )""")
            q.execute("CREATE TABLE IF NOT EXISTS email_otp_guard (email_key VARCHAR(254) PRIMARY KEY)")
            if not database.mysql:
                q.execute("CREATE INDEX IF NOT EXISTS otp_email_time ON email_otp_challenges(email_key, created_at)")

    @classmethod
    def from_env(cls, database: Database) -> "EmailOTP":
        return cls(database, os.environ.get("OTP_SECRET", "") or os.environ.get("CLOUDFLARE_EMAIL_API_TOKEN", ""))

    def _hash(self, challenge_id: str, code: str) -> str:
        return hmac.new(self.secret.encode(), f"{challenge_id}:{code}".encode(), hashlib.sha256).hexdigest()

    def issue(self, purpose: str, email: str, *, user_id: int | None = None, name: str = "") -> str:
        if len(self.secret) < 32:
            raise EmailUnavailable("Email verification is not configured. Please contact the administrator.")
        email, name = email.strip(), name.strip()
        if purpose not in {"website", "telegram", "website_profile"} or (purpose != "website" and user_id is None):
            raise ValueError("Invalid verification request.")
        if not valid_email(email):
            raise ValueError("Please enter a valid email address.")
        if name and (not 2 <= len(name) <= 200 or is_greeting(name)):
            raise ValueError("Please enter your name, or leave it blank.")
        challenge_id, code = secrets.token_urlsafe(16), f"{secrets.randbelow(1_000_000):06d}"
        now = datetime.now(timezone.utc)
        email_key = email.casefold()
        with self.db.transaction(write=True) as q:
            if user_id is not None:
                q.execute("SELECT user_id FROM customers WHERE user_id=?" + self.db.for_update, (user_id,)).fetchone()
            q.execute(self.db.ignore_insert + " INTO email_otp_guard(email_key) VALUES (?)", (email_key,))
            q.execute("SELECT email_key FROM email_otp_guard WHERE email_key=?" + self.db.for_update, (email_key,)).fetchone()
            recent = q.execute("SELECT challenge_id FROM email_otp_challenges WHERE email_key=? AND created_at>=? "
                               "AND consumed_at IS NULL", (email_key, (now - timedelta(seconds=60)).isoformat())).fetchone()
            if recent:
                raise ValueError("A code was recently sent to this email. Please wait a minute before requesting another.")
            if user_id is not None:
                recent_user = q.execute("SELECT challenge_id FROM email_otp_challenges WHERE purpose=? AND user_id=? "
                    "AND created_at>=? AND consumed_at IS NULL", (purpose, user_id, (now - timedelta(seconds=60)).isoformat())).fetchone()
                if recent_user:
                    raise ValueError("A code was recently sent. Please wait a minute before requesting another.")
                q.execute("UPDATE email_otp_challenges SET consumed_at=? WHERE purpose=? AND user_id=? AND consumed_at IS NULL",
                          (now.isoformat(), purpose, user_id))
            q.execute("INSERT INTO email_otp_challenges(challenge_id,purpose,user_id,email_key,display_name,code_hash,"
                      "created_at,expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                      (challenge_id, purpose, user_id, email_key, name or None, self._hash(challenge_id, code),
                       now.isoformat(), (now + timedelta(minutes=10)).isoformat()))
        try:
            self.sender(email, code)
        except Exception as exc:
            with self.db.transaction(write=True) as q:
                q.execute("DELETE FROM email_otp_challenges WHERE challenge_id=?", (challenge_id,))
            if isinstance(exc, EmailUnavailable):
                raise
            raise EmailUnavailable("We could not send the verification email. Please try again later.") from None
        return challenge_id

    def latest_for_user(self, purpose: str, user_id: int) -> dict | None:
        with self.db.transaction() as q:
            row = q.execute("SELECT challenge_id, email_key FROM email_otp_challenges WHERE purpose=? AND user_id=? "
                            "AND consumed_at IS NULL ORDER BY created_at DESC LIMIT 1", (purpose, user_id)).fetchone()
        return dict(row) if row else None

    def verify(self, challenge_id: str, code: str, *, purpose: str, user_id: int | None = None) -> dict:
        if len(self.secret) < 32:
            raise EmailUnavailable("Email verification is not configured. Please contact the administrator.")
        if not isinstance(challenge_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{22}", challenge_id):
            raise ValueError("Invalid or expired code. Please request a new one.")
        result, error = None, None
        now = datetime.now(timezone.utc)
        with self.db.transaction(write=True) as q:
            row = q.execute("SELECT * FROM email_otp_challenges WHERE challenge_id=?" + self.db.for_update,
                            (challenge_id,)).fetchone()
            if (not row or row["purpose"] != purpose or (purpose != "website" and row["user_id"] != user_id) or
                row["consumed_at"] or datetime.fromisoformat(row["expires_at"]) <= now or row["attempts"] >= 5):
                error = "Invalid or expired code. Please request a new one."
            elif not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code) or not hmac.compare_digest(
                    row["code_hash"], self._hash(challenge_id, code)):
                q.execute("UPDATE email_otp_challenges SET attempts=attempts+1 WHERE challenge_id=?", (challenge_id,))
                error = "Incorrect code. Check the email and try again."
            else:
                q.execute("UPDATE email_otp_challenges SET consumed_at=? WHERE challenge_id=?", (now.isoformat(), challenge_id))
                result = dict(row)
        if error:
            raise ValueError(error)
        return result
