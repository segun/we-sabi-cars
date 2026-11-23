"""Payment method shared by the bot and admin dashboard."""

DEFAULT_PAYMENT_METHOD = "bank"
PAYMENT_METHODS = {"bank", "stars"}


def selected_payment_method(query, *, for_update: str = "") -> str:
    row = query.execute("SELECT setting_value FROM payment_settings WHERE setting_key=?" + for_update,
                        ("payment_method",)).fetchone()
    return row["setting_value"] if row else DEFAULT_PAYMENT_METHOD
