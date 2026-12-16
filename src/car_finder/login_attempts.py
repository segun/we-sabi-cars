"""Account-level limits for password and email-code authentication."""

from http import HTTPStatus
import math
from time import time

from car_finder.database import Database, Query


COOLDOWN_AFTER = 3
COOLDOWN_SECONDS = 5 * 60
LOCK_AFTER = 5


class LoginDenied(ValueError):
    def __init__(self, message: str, status: HTTPStatus, retry_after: int | None = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def remaining_warning(failures: int) -> str:
    remaining = LOCK_AFTER - failures
    if remaining == 1:
        return "One more failed attempt will permanently lock your account."
    return f"{remaining} more failed attempts will permanently lock your account."


def cooldown_error(failures: int, seconds: int) -> LoginDenied:
    count, unit = (math.ceil(seconds / 60), "minute") if seconds >= 60 else (seconds, "second")
    wait = f"{count} {unit}{'s' if count != 1 else ''}"
    return LoginDenied(f"Too many failed attempts. Try again in {wait}. {remaining_warning(failures)}",
                       HTTPStatus.TOO_MANY_REQUESTS, seconds)


def locked_error() -> LoginDenied:
    return LoginDenied("Your account is permanently locked after too many failed sign-in attempts. Contact support for help.",
                       HTTPStatus.LOCKED)


class LoginAttempts:
    def __init__(self, database: Database, kind: str):
        self.db, self.kind = database, kind
        with database.transaction(write=True) as q:
            q.execute("""CREATE TABLE IF NOT EXISTS login_attempts (
                kind VARCHAR(16) NOT NULL, identifier VARCHAR(254) NOT NULL,
                failures INTEGER NOT NULL DEFAULT 0, cooldown_until DOUBLE PRECISION NOT NULL DEFAULT 0,
                locked INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(kind, identifier)
            )""")

    def check(self, q: Query, identifier: str) -> int:
        """Serialize checks and updates for this identity in the caller's write transaction."""
        key = (self.kind, identifier)
        if self.db.mysql:
            q.execute("INSERT INTO login_attempts(kind, identifier) VALUES (?, ?) "
                      "ON DUPLICATE KEY UPDATE failures=failures", key)
        else:
            q.execute("INSERT OR IGNORE INTO login_attempts(kind, identifier) VALUES (?, ?)", key)
        row = q.execute("SELECT failures, cooldown_until, locked FROM login_attempts WHERE kind=? AND identifier=?"
                        + self.db.for_update, key).fetchone()
        if row["locked"]:
            raise locked_error()
        seconds = math.ceil(row["cooldown_until"] - time())
        if seconds > 0:
            raise cooldown_error(row["failures"], seconds)
        return row["failures"]

    def failure(self, q: Query, identifier: str, previous: int, message: str, status: HTTPStatus) -> LoginDenied:
        """Return the error so the caller can raise it after committing the failure."""
        failures = previous + 1
        locked = failures >= LOCK_AFTER
        until = 0
        if locked:
            error = locked_error()
        elif failures == COOLDOWN_AFTER:
            until = time() + COOLDOWN_SECONDS
            error = cooldown_error(failures, COOLDOWN_SECONDS)
        else:
            error = LoginDenied(f"{message} {remaining_warning(failures)}", status)
        q.execute("UPDATE login_attempts SET failures=?, cooldown_until=?, locked=? WHERE kind=? AND identifier=?",
                  (failures, until, int(locked), self.kind, identifier))
        return error

    def reset(self, q: Query, identifier: str, failures: int) -> None:
        if failures:
            q.execute("UPDATE login_attempts SET failures=0, cooldown_until=0 WHERE kind=? AND identifier=?",
                      (self.kind, identifier))

    def change_identifier(self, q: Query, previous: str, current: str) -> None:
        if previous == current:
            return
        # Lock both addresses in the same order for concurrent profile changes.
        counts = {key: self.check(q, key) for key in sorted((previous, current))}
        if counts[previous] > counts[current]:
            q.execute("UPDATE login_attempts SET failures=? WHERE kind=? AND identifier=?",
                      (counts[previous], self.kind, current))
        self.reset(q, previous, counts[previous])
