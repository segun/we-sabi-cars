"""Deliver website feedback to the support mailbox."""

from __future__ import annotations

from email.utils import parseaddr
from html import escape
import os
import re

import httpx2

from car_finder.accounts import valid_email


DEFAULT_SUPPORT_EMAIL = "support@nextline.chat"


class ContactUnavailable(Exception):
    """A safe message when feedback cannot be delivered."""


def validate_contact(email: object, message: object, source: object = "website") -> tuple[str, str, str]:
    if not isinstance(email, str) or not valid_email(email.strip()):
        raise ValueError("Please enter a valid email address.")
    email = email.strip()
    if parseaddr(email)[1] != email or any(char in email for char in '<>"\\'):
        raise ValueError("Please enter a valid email address.")
    if not isinstance(message, str) or not 3 <= len(message.strip()) <= 3000:
        raise ValueError("Please enter a message between 3 and 3,000 characters.")
    message = message.replace("\r\n", "\n").replace("\r", "\n").strip()
    if any(ord(char) < 32 and char not in "\n\t" for char in message):
        raise ValueError("Your message contains unsupported characters.")
    return email, message, source if source in ("home", "chat") else "website"


def feedback_email_html(email: str, message: str, source: str) -> str:
    safe_email, safe_message, safe_source = escape(email), escape(message).replace("\n", "<br>"), escape(source)
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>WeSabiCars customer feedback</title></head>
<body style="margin:0;padding:0;background:#f3f7f1;color:#163126;font-family:Arial,Helvetica,sans-serif">
<table role="presentation" style="width:100%;border:0;border-spacing:0;background:#f3f7f1"><tr><td align="center" style="padding:36px 16px">
<table role="presentation" style="width:100%;max-width:560px;border:0;border-spacing:0;background:#ffffff;border-radius:20px;overflow:hidden">
<tr><td style="padding:27px 32px;background:#102d24;color:#ffffff;font-weight:bold;font-size:22px;letter-spacing:-1px">we<span style="color:#cfe98c">sabi</span>cars<span style="color:#d4f66f">.</span></td></tr>
<tr><td style="padding:38px 32px 30px"><p style="margin:0 0 15px;color:#77917c;font-size:11px;font-weight:bold;letter-spacing:2px">CUSTOMER FEEDBACK</p>
<h1 style="margin:0 0 18px;font-size:28px;color:#163126">A customer got in touch.</h1>
<p style="color:#61766a;font-size:14px;line-height:1.7">From: <strong>{safe_email}</strong><br>Page: {safe_source}</p>
<div style="padding:20px;background:#edf6e7;border:1px solid #dcebd4;border-radius:14px;color:#183b29;font-size:15px;line-height:1.7;overflow-wrap:anywhere">{safe_message}</div>
<p style="margin:20px 0 0;color:#61766a;font-size:13px;line-height:1.6">Reply to this email to respond to the customer.</p></td></tr>
<tr><td style="padding:20px 32px;border-top:1px solid #e7efe5;color:#829289;font-size:12px">WeSabiCars &middot; Customer feedback</td></tr>
</table></td></tr></table></body></html>'''


def send_contact_feedback(email: str, message: str, source: str) -> None:
    email, message, source = validate_contact(email, message, source)
    token = os.environ.get("CLOUDFLARE_EMAIL_API_TOKEN", "").strip()
    account_id = (os.environ.get("CLOUDFLARE_EMAIL_ACCOUNT_ID", "").strip() or
                  os.environ.get("CLOUDFLARE_R2_ACCOUNT_ID", "").strip())
    sender = os.environ.get("MAIL_FROM", "").strip()
    support = os.environ.get("MAIL_SUPPORT", "").strip() or DEFAULT_SUPPORT_EMAIL
    if (not token or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", account_id) or
            not valid_email(sender) or not valid_email(support)):
        raise ContactUnavailable("We couldn't send your message. Please try again or email support@nextline.chat.")
    payload = {"from": sender, "to": support, "reply_to": email,
               "subject": "WeSabiCars customer feedback",
               "text": f"Customer email: {email}\nPage: {source}\n\n{message}\n",
               "html": feedback_email_html(email, message, source)}
    try:
        with httpx2.Client(timeout=15, follow_redirects=False) as client:
            response = client.post(f"https://api.cloudflare.com/client/v4/accounts/{account_id}/email/sending/send",
                                   headers={"Authorization": f"Bearer {token}"}, json=payload)
            body = response.json()
        result = body.get("result") or {}
        accepted = [str(address).casefold() for address in (result.get("delivered") or []) + (result.get("queued") or [])]
        if response.status_code >= 300 or body.get("success") is not True or support.casefold() not in accepted:
            raise ContactUnavailable("We couldn't send your message. Please try again or email support@nextline.chat.")
    except (httpx2.HTTPError, OSError, ValueError, TypeError, AttributeError):
        raise ContactUnavailable("We couldn't send your message. Please try again or email support@nextline.chat.") from None
