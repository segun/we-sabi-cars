"""Link channel identities while keeping one subscription and allowance."""

from car_finder.database import Database


def initialize_links(database: Database) -> None:
    with database.transaction(write=True) as q:
        q.execute("""CREATE TABLE IF NOT EXISTS customer_identity_links (
            website_user_id BIGINT PRIMARY KEY, telegram_user_id BIGINT NOT NULL UNIQUE,
            linked_at VARCHAR(40) NOT NULL
        )""")
        q.execute("""CREATE TABLE IF NOT EXISTS verified_customer_emails (
            user_id BIGINT PRIMARY KEY, email_key VARCHAR(254) NOT NULL, verified_at VARCHAR(40) NOT NULL
        )""")
        q.execute("""CREATE TABLE IF NOT EXISTS verified_telegram_emails (
            email_key VARCHAR(254) PRIMARY KEY, user_id BIGINT NOT NULL UNIQUE
        )""")


def subscription_owner(q, user_id: int, *, lock: bool = False) -> int:
    # In a write transaction, defer MySQL's consistent read snapshot until the
    # shared customer row is locked, so linked channels see each other's grants.
    suffix = " FOR UPDATE" if lock and q.mysql else ""
    row = q.execute("SELECT telegram_user_id FROM customer_identity_links WHERE website_user_id=?" + suffix,
                    (user_id,)).fetchone()
    return row["telegram_user_id"] if row else user_id


def linked_counterpart(q, user_id: int) -> int | None:
    row = q.execute("SELECT website_user_id, telegram_user_id FROM customer_identity_links "
                    "WHERE website_user_id=? OR telegram_user_id=?", (user_id, user_id)).fetchone()
    if not row:
        return None
    return row["telegram_user_id"] if row["website_user_id"] == user_id else row["website_user_id"]
