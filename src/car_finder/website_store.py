"""Website identities and chat messages, backed by the product's existing inbox."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hashlib import scrypt, sha256
import hmac
from http import HTTPStatus
import json
import re
import secrets
import uuid

from car_finder.accounts import is_greeting, valid_email
from car_finder.account_links import linked_counterpart, subscription_owner
from car_finder.database import Database
from car_finder.delivery import Delivery, clean_listing_citations, legacy_listing_urls
from car_finder.listing_history import ListingHistory
from car_finder.login_attempts import LoginAttempts
from car_finder.marketing import Marketing
from car_finder.storage import queued_update


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def token_hash(token: str) -> str:
    return sha256(token.encode("utf-8")).hexdigest()


def csrf_for(token: str) -> str:
    return hmac.new(token.encode("utf-8"), b"car-finder-website-csrf", sha256).hexdigest()


def password_hash(password: str, salt: bytes | None = None) -> str:
    if not 8 <= len(password) <= 200:
        raise ValueError("Use a password between 8 and 200 characters.")
    salt = salt or secrets.token_bytes(16)
    digest = scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        algorithm, salt, _ = stored.split("$")
        return algorithm == "scrypt" and hmac.compare_digest(password_hash(password, bytes.fromhex(salt)), stored)
    except (ValueError, TypeError):
        return False


class HandoffConflict(ValueError):
    """A browser is already signed in to a different customer account."""


class WebsiteStore:
    """Website identities, browser sessions, and messages."""

    def __init__(self, database: Database):
        self.db = database
        self.login_attempts = LoginAttempts(database, "email")
        self.listing_history = ListingHistory(database)
        self.marketing = Marketing(database)
        with database.transaction(write=True) as q:
            sequence = "BIGINT PRIMARY KEY AUTO_INCREMENT" if database.mysql else "INTEGER PRIMARY KEY AUTOINCREMENT"
            q.execute(f"CREATE TABLE IF NOT EXISTS website_sequence (id {sequence})")
            q.execute("""CREATE TABLE IF NOT EXISTS customer_channels (
                user_id BIGINT PRIMARY KEY, channel VARCHAR(20) NOT NULL
            )""")
            q.execute("""CREATE TABLE IF NOT EXISTS website_accounts (
                email_key VARCHAR(254) PRIMARY KEY, user_id BIGINT NOT NULL UNIQUE,
                password_hash VARCHAR(255) NOT NULL
            )""")
            q.execute("""CREATE TABLE IF NOT EXISTS website_sessions (
                token_hash VARCHAR(64) PRIMARY KEY, user_id BIGINT NOT NULL,
                created_at VARCHAR(40) NOT NULL, expires_at VARCHAR(40) NOT NULL
            )""")
            handoff_index = ", INDEX website_handoff_expiry (expires_at)" if database.mysql else ""
            q.execute(f"""CREATE TABLE IF NOT EXISTS website_payment_handoffs (
                token_hash VARCHAR(64) PRIMARY KEY, telegram_user_id BIGINT NOT NULL,
                email_key VARCHAR(254) NOT NULL, created_at VARCHAR(40) NOT NULL,
                expires_at VARCHAR(40) NOT NULL{handoff_index}
            )""")
            if not database.mysql:
                q.execute("CREATE INDEX IF NOT EXISTS website_handoff_expiry ON website_payment_handoffs(expires_at)")
            index = ", INDEX website_messages_user_time (user_id, created_at)" if database.mysql else ""
            q.execute(f"""CREATE TABLE IF NOT EXISTS website_messages (
                message_id VARCHAR(100) PRIMARY KEY, user_id BIGINT NOT NULL,
                role VARCHAR(16) NOT NULL, content TEXT NOT NULL, created_at VARCHAR(40) NOT NULL{index}
            )""")
            if not database.mysql:
                q.execute("CREATE INDEX IF NOT EXISTS website_messages_user_time ON website_messages(user_id, created_at)")
                q.execute("""CREATE TABLE IF NOT EXISTS telegram_inbox (
                    update_id INTEGER PRIMARY KEY, conversation TEXT NOT NULL, payload TEXT,
                    state TEXT NOT NULL CHECK(state IN ('pending', 'processing', 'ready', 'sending', 'done')),
                    answer TEXT, next_part INTEGER NOT NULL DEFAULT 0
                )""")
                q.execute("CREATE INDEX IF NOT EXISTS telegram_inbox_work ON telegram_inbox(state, update_id)")
            else:
                q.execute("""CREATE TABLE IF NOT EXISTS telegram_inbox (
                    update_id BIGINT PRIMARY KEY, conversation VARCHAR(100) NOT NULL,
                    payload LONGTEXT, state VARCHAR(16) NOT NULL, answer LONGTEXT,
                    next_part INT NOT NULL DEFAULT 0,
                    INDEX telegram_inbox_work (state, update_id),
                    INDEX telegram_inbox_conversation (conversation, update_id, state)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")

    @staticmethod
    def _sequence(q) -> int:
        return q.execute("INSERT INTO website_sequence VALUES (NULL)").lastrowid

    def register(self, name: str, email: str, password: str) -> str:
        name, email = name.strip(), email.strip()
        if not valid_email(email):
            raise ValueError("Please enter a valid email address.")
        if name and (not 2 <= len(name) <= 200 or is_greeting(name)):
            raise ValueError("Please enter your name, or leave it blank.")
        hashed_password = password_hash(password)
        token = secrets.token_urlsafe(32)
        current = datetime.now(timezone.utc)
        with self.db.transaction(write=True) as q:
            email_key = email.casefold()
            failures = self.login_attempts.check(q, email_key)
            if q.execute("SELECT user_id FROM website_accounts WHERE email_key=?", (email_key,)).fetchone():
                raise ValueError("This email already has a website account. Please sign in.")
            # Website IDs are reserved in a negative, JavaScript-safe range;
            # Telegram private-user IDs are positive. Existing IDs never change.
            user_id = -1_000_000_000_000 - self._sequence(q)
            q.execute("INSERT INTO customers(user_id, chat_id, full_name, email, registration_state, created_at) "
                      "VALUES (?, ?, ?, ?, 'complete', ?)",
                      (user_id, user_id, name or None, email, current.isoformat()))
            self.marketing.candidate(q, user_id)
            q.execute("INSERT INTO customer_channels(user_id, channel) VALUES (?, 'website')", (user_id,))
            q.execute("INSERT INTO website_accounts(email_key, user_id, password_hash) VALUES (?, ?, ?)",
                      (email_key, user_id, hashed_password))
            q.execute("INSERT INTO website_sessions(token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                      (token_hash(token), user_id, current.isoformat(), (current + timedelta(days=90)).isoformat()))
            self.login_attempts.reset(q, email_key, failures)
        return token

    def sign_in_verified(self, email: str, name: str = "") -> tuple[str, int]:
        """Create or retrieve a website identity after email ownership was proved."""
        email, name = email.strip(), name.strip()
        if not valid_email(email) or (name and (not 2 <= len(name) <= 200 or is_greeting(name))):
            raise ValueError("Invalid account details.")
        current, token = datetime.now(timezone.utc), secrets.token_urlsafe(32)
        with self.db.transaction(write=True) as q:
            email_key = email.casefold()
            failures = self.login_attempts.check(q, email_key)
            row = q.execute("SELECT user_id FROM website_accounts WHERE email_key=?" + self.db.for_update,
                            (email_key,)).fetchone()
            if row:
                user_id = row["user_id"]
            else:
                user_id = -1_000_000_000_000 - self._sequence(q)
                q.execute("INSERT INTO customers(user_id,chat_id,full_name,email,registration_state,created_at) "
                          "VALUES (?, ?, ?, ?, 'complete', ?)",
                          (user_id, user_id, name or None, email, current.isoformat()))
                self.marketing.candidate(q, user_id)
                q.execute("INSERT INTO customer_channels(user_id,channel) VALUES (?, 'website')", (user_id,))
                q.execute("INSERT INTO website_accounts(email_key,user_id,password_hash) VALUES (?, ?, 'otp-only')",
                          (email_key, user_id))
            q.execute("INSERT INTO website_sessions(token_hash,user_id,created_at,expires_at) VALUES (?, ?, ?, ?)",
                      (token_hash(token), user_id, current.isoformat(), (current + timedelta(days=90)).isoformat()))
            self.login_attempts.reset(q, email_key, failures)
        return token, user_id

    def login(self, email: str, password: str) -> str:
        email_key = email.strip().casefold()
        invalid = "Incorrect email or password."
        error = None
        with self.db.transaction(write=True) as q:
            row = q.execute("SELECT user_id, password_hash FROM website_accounts WHERE email_key=?",
                            (email_key,)).fetchone()
            if not row:
                check_password(password, "scrypt$" + "00" * 16 + "$" + "00" * 32)
                raise ValueError(invalid)
            failures = self.login_attempts.check(q, email_key)
            if check_password(password, row["password_hash"]):
                token, current = secrets.token_urlsafe(32), datetime.now(timezone.utc)
                q.execute("INSERT INTO website_sessions(token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                          (token_hash(token), row["user_id"], current.isoformat(), (current + timedelta(days=90)).isoformat()))
                self.login_attempts.reset(q, email_key, failures)
            else:
                error = self.login_attempts.failure(q, email_key, failures, invalid, HTTPStatus.UNAUTHORIZED)
        if error:
            raise error
        return token

    def session(self, token: str) -> dict | None:
        if not token or len(token) > 200:
            return None
        with self.db.transaction() as q:
            row = q.execute("""SELECT c.user_id,
                    COALESCE(NULLIF(TRIM(c.full_name), ''), NULLIF(TRIM(t.full_name), '')) AS full_name,
                    c.email, c.registration_state, s.expires_at
                FROM website_sessions s JOIN customers c ON c.user_id=s.user_id
                JOIN website_accounts w ON w.user_id=s.user_id
                LEFT JOIN login_attempts a ON a.kind='email' AND a.identifier=w.email_key
                LEFT JOIN customer_identity_links l ON l.website_user_id=c.user_id
                LEFT JOIN customers t ON t.user_id=l.telegram_user_id WHERE s.token_hash=? AND COALESCE(a.locked,0)=0""",
                            (token_hash(token),)).fetchone()
        if not row or datetime.fromisoformat(row["expires_at"]) <= datetime.now(timezone.utc):
            return None
        return dict(row)

    def complete_name(self, user_id: int, name: str) -> str:
        """Save a missing website name without replacing an existing linked name."""
        if not isinstance(name, str):
            raise ValueError("Please enter your full name.")
        name = name.strip()
        if not 2 <= len(name) <= 200 or name.startswith("/") or is_greeting(name):
            raise ValueError("Please enter your full name.")
        with self.db.transaction(write=True) as q:
            other = linked_counterpart(q, user_id)
            rows = q.execute("SELECT user_id,full_name FROM customers WHERE user_id IN (?, ?) ORDER BY user_id"
                             + self.db.for_update, (user_id, other if other is not None else user_id)).fetchall()
            names = {row["user_id"]: (row["full_name"] or "").strip() for row in rows}
            if user_id not in names:
                raise ValueError("Account not found.")
            saved = names[user_id] or names.get(other) or name
            if not names[user_id]:
                q.execute("UPDATE customers SET full_name=? WHERE user_id=?", (saved, user_id))
            if other is not None and other in names and not names[other]:
                q.execute("UPDATE customers SET full_name=? WHERE user_id=?", (saved, other))
        return saved

    def logout(self, token: str) -> None:
        with self.db.transaction(write=True) as q:
            q.execute("DELETE FROM website_sessions WHERE token_hash=?", (token_hash(token),))

    def _verified_telegram(self, q, user_id: int):
        row = q.execute("""SELECT c.user_id,c.email,c.full_name,c.registration_state,v.email_key,
                    COALESCE(ch.channel, 'telegram') AS channel
                FROM customers c
                JOIN verified_customer_emails v ON v.user_id=c.user_id
                JOIN verified_telegram_emails t ON t.user_id=c.user_id AND t.email_key=v.email_key
                LEFT JOIN customer_channels ch ON ch.user_id=c.user_id
                WHERE c.user_id=?""" + self.db.for_update, (user_id,)).fetchone()
        if (not row or row["channel"] != "telegram" or row["registration_state"] != "complete" or
                (row["email"] or "").strip().casefold() != row["email_key"]):
            raise ValueError("Please verify your Telegram account email before opening the website.")
        other = linked_counterpart(q, user_id)
        if q.execute("SELECT user_id FROM customer_blocks WHERE user_id IN (?, ?)",
                     (user_id, other if other is not None else user_id)).fetchone():
            raise ValueError("Your account is blocked. Please contact support.")
        self.login_attempts.check(q, row["email_key"])
        return row

    def issue_payment_handoff(self, user_id: int) -> str:
        """Create a ten-minute, single-use link for a verified Telegram user."""
        raw_token, current = secrets.token_urlsafe(32), datetime.now(timezone.utc)
        with self.db.transaction(write=True) as q:
            q.execute("DELETE FROM website_payment_handoffs WHERE expires_at<=?", (current.isoformat(),))
            customer = self._verified_telegram(q, user_id)
            q.execute("""INSERT INTO website_payment_handoffs
                (token_hash,telegram_user_id,email_key,created_at,expires_at) VALUES (?, ?, ?, ?, ?)""",
                      (token_hash(raw_token), user_id, customer["email_key"], current.isoformat(),
                       (current + timedelta(minutes=10)).isoformat()))
        return raw_token

    def consume_payment_handoff(self, raw_token: str, *, current_user_id: int | None = None) -> dict:
        """Consume a link atomically, rechecking the Telegram identity at use time."""
        invalid = "This payment link is invalid or expired. Send /pay in Telegram for a new link."
        if not isinstance(raw_token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", raw_token):
            raise ValueError(invalid)
        with self.db.transaction(write=True) as q:
            link = q.execute("SELECT * FROM website_payment_handoffs WHERE token_hash=?" + self.db.for_update,
                             (token_hash(raw_token),)).fetchone()
            if not link or datetime.fromisoformat(link["expires_at"]) <= datetime.now(timezone.utc):
                raise ValueError(invalid)
            customer = self._verified_telegram(q, link["telegram_user_id"])
            if customer["email_key"] != link["email_key"]:
                raise ValueError(invalid)
            if current_user_id is not None:
                current = q.execute("""SELECT c.email,v.email_key FROM customers c
                    LEFT JOIN verified_customer_emails v ON v.user_id=c.user_id WHERE c.user_id=?""",
                    (current_user_id,)).fetchone()
                if (not current or current["email_key"] != link["email_key"] or
                        (current["email"] or "").strip().casefold() != link["email_key"]):
                    raise HandoffConflict("This browser is signed in to another account. Sign out or open the link in a private window.")
            q.execute("DELETE FROM website_payment_handoffs WHERE token_hash=?", (token_hash(raw_token),))
            return {"telegram_user_id": customer["user_id"], "email": customer["email_key"],
                    "name": customer["full_name"] or ""}

    def enqueue(self, user_id: int, text: str, client_id: str) -> bool:
        text = text.strip()
        try:
            client_id = str(uuid.UUID(client_id))
        except (ValueError, AttributeError, TypeError):
            raise ValueError("Invalid message identifier.") from None
        if not text or len(text) > 3000:
            raise ValueError("Enter a message of up to 3,000 characters.")
        with self.db.transaction(write=True) as q:
            customer = q.execute("SELECT user_id FROM customers WHERE user_id=?" + self.db.for_update,
                                 (user_id,)).fetchone()
            if not customer:
                raise ValueError("Account not found.")
            key = f"user:{client_id}"
            existing = q.execute("SELECT user_id FROM website_messages WHERE message_id=?", (key,)).fetchone()
            if existing:
                if existing["user_id"] != user_id:
                    raise ValueError("Invalid message identifier.")
                return False
            waiting = q.execute("SELECT COUNT(*) AS total FROM telegram_inbox WHERE conversation=? AND state!='done'",
                                (f"website:{user_id}",)).fetchone()["total"]
            if waiting >= 3:
                raise ValueError("Please wait for your previous messages to finish.")
            # This range is separate from Telegram updates and scheduled IDs,
            # and increases with time so each chat is processed in order.
            update_id = -(1 << 62) + self._sequence(q)
            update = {"update_id": update_id, "_channel": "website", "message": {
                "chat": {"id": user_id, "type": "private"}, "from": {"id": user_id}, "text": text,
            }}
            q.execute("INSERT INTO website_messages(message_id,user_id,role,content,created_at) VALUES (?, ?, 'user', ?, ?)",
                      (key, user_id, Delivery(text).serialize(), now()))
            q.execute("INSERT INTO telegram_inbox(update_id,conversation,payload,state) VALUES (?, ?, ?, 'pending')",
                      (update_id, f"website:{user_id}", json.dumps(queued_update(update), ensure_ascii=False)))
        return True

    def messages(self, user_id: int) -> tuple[list[dict], bool]:
        with self.db.transaction() as q:
            rows = q.execute("SELECT message_id, role, content, created_at FROM website_messages "
                             "WHERE user_id=? ORDER BY created_at DESC, message_id DESC LIMIT 150", (user_id,)).fetchall()
            pending = q.execute("SELECT COUNT(*) AS total FROM telegram_inbox WHERE conversation=? AND state!='done'",
                                (f"website:{user_id}",)).fetchone()["total"]
        messages = []
        for row in reversed(rows):
            content = Delivery.deserialize(
                row["content"], retired_reply=(lambda: "Open the current options with /pay")
                if row["role"] == "assistant" else None)
            message = {"id": row["message_id"], "role": row["role"], "text": content.text,
                       "created_at": row["created_at"]}
            if row["role"] == "assistant":
                listings = content.listings or [{"url": url} for url in legacy_listing_urls(content.text)]
                if listings:
                    message["text"] = clean_listing_citations(content.text, listings)
                    message["listing_urls"] = [item["url"] for item in listings
                                               if isinstance(item, dict) and isinstance(item.get("url"), str)]
            messages.append(message)
        return messages, bool(pending)

    def deliver(self, user_id: int, update_id: int, delivery: Delivery) -> None:
        """Persist the reply, complete the allowance and acknowledge work atomically."""
        with self.db.transaction(write=True) as q:
            q.execute("SELECT user_id FROM customers WHERE user_id=?" + self.db.for_update, (user_id,)).fetchone()
            owner = subscription_owner(q, user_id)
            q.execute(self.db.ignore_insert + " INTO website_messages(message_id,user_id,role,content,created_at) "
                      "VALUES (?, ?, 'assistant', ?, ?)",
                      (f"reply:{update_id}", user_id, delivery.serialize(), now()))
            self.listing_history.record(user_id, delivery.listings, scheduled=delivery.scheduled, query=q)
            if delivery.reservation_id and delivery.listings:
                reservation = q.execute("SELECT status FROM result_reservations WHERE request_id=? AND user_id=?" + self.db.for_update,
                                        (delivery.reservation_id, owner)).fetchone()
                if reservation and reservation["status"] == "reserved":
                    self.marketing.delivered(q, user_id, delivery.reservation_id, "website")
            for table, reservation in (("result_reservations", delivery.reservation_id),
                                       ("vin_reservations", delivery.vin_reservation_id)):
                if reservation:
                    q.execute(f"UPDATE {table} SET status='completed' WHERE request_id=? AND user_id=?",
                              (reservation, owner))
            q.execute("UPDATE telegram_inbox SET state='done', payload=NULL, answer=NULL WHERE update_id=?", (update_id,))

    def send_admin(self, user_id: int, message_id: str, text: str) -> None:
        with self.db.transaction(write=True) as q:
            q.execute(self.db.ignore_insert + " INTO website_messages(message_id,user_id,role,content,created_at) "
                      "VALUES (?, ?, 'admin', ?, ?)",
                      (f"admin:{message_id}", user_id, Delivery(text).serialize(), now()))
            q.execute("UPDATE support_messages SET status='sent', error_code=NULL WHERE message_id=? AND direction='out'",
                      (message_id,))
