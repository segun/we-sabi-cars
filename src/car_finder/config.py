"""Application configuration; secrets are read from the environment."""

from dataclasses import dataclass, field
import os
from pathlib import Path
from typing import Mapping
from urllib.parse import quote, urlsplit


def website_public_origin(value: str) -> str:
    value = value.strip().rstrip("/")
    try:
        url = urlsplit(value)
        local = url.hostname in {"localhost", "127.0.0.1", "::1"}
        valid_port = url.port is None or 1 <= url.port <= 65535
    except ValueError:
        raise ValueError("WEBSITE_PUBLIC_URL must be a valid HTTPS origin") from None
    if (not url.hostname or url.username is not None or url.password is not None or url.path or url.query or url.fragment or
            not valid_port or not (url.scheme == "https" or (url.scheme == "http" and local))):
        raise ValueError("WEBSITE_PUBLIC_URL must be an HTTPS origin (HTTP is allowed for localhost)")
    return value


@dataclass(frozen=True)
class AgentModels:
    """Models for the six roles; each can be configured independently."""

    criteria: str = "gpt-6-luna"
    conversation: str = "gpt-6-luna"
    search: str = "gpt-6.1-terra"
    photo_search: str = "gpt-6.1-terra"
    location: str = "gpt-6.1-terra"
    schedule: str = "gpt-6-luna"

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "AgentModels":
        defaults = cls()
        legacy = env.get("OPENAI_MODEL")
        if legacy is not None and not legacy.strip():
            raise ValueError("OPENAI_MODEL cannot be empty")
        # Previous example files set Astra globally for every installation.
        # Upgrade that old default to the role-specific cost-saving defaults;
        # an explicit role setting or a saved admin choice can still select Astra.
        if legacy is not None and legacy.strip() == "gpt-6.2-astra":
            legacy = None
        values = {}
        for role in ("criteria", "conversation", "search", "photo_search", "location", "schedule"):
            key = f"OPENAI_{role.upper()}_MODEL"
            value = env.get(key, legacy if legacy is not None else getattr(defaults, role)).strip()
            if not value:
                raise ValueError(f"{key} cannot be empty")
            values[role] = value
        return cls(**values)


@dataclass(frozen=True)
class Settings:
    telegram_token: str = field(repr=False)
    openai_api_key: str = field(repr=False)
    database_path: Path = Path("var/car-finder.sqlite3")
    database_url: str | None = field(default=None, repr=False)
    mysql_ssl_ca: str | None = None
    timezone: str = "Africa/Lagos"
    model: str = "gpt-6.1-terra"
    agent_models: AgentModels = field(default_factory=AgentModels)
    allowed_user_ids: frozenset[int] = frozenset()
    workers: int = 3
    max_agent_turns: int = 8
    payment_ngn_bank: str = field(default="", repr=False)
    payment_usd_bank: str = field(default="", repr=False)
    website_public_url: str = "https://nextline.chat"
    goodcar_api_key: str = field(default="", repr=False)
    vinaudit_api_key: str = field(default="", repr=False)
    vinaudit_username: str = field(default="", repr=False)
    vinaudit_password: str = field(default="", repr=False)
    vinaudit_test_mode: bool = False
    vin_report_reuse_days: int = 30

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "Settings":
        missing = [name for name in ("TELEGRAM_BOT_TOKEN", "OPENAI_API_KEY") if not env.get(name, "").strip()]
        if missing:
            raise ValueError("Missing required settings: " + ", ".join(missing))
        try:
            allowed = frozenset(int(value.strip()) for value in env.get("TELEGRAM_ALLOWED_USER_IDS", "").split(",") if value.strip())
            workers = int(env.get("CAR_FINDER_WORKERS", "3"))
            turns = int(env.get("CAR_FINDER_MAX_AGENT_TURNS", "8"))
        except ValueError as exc:
            raise ValueError("Worker count, turn limit and allowed user IDs must be integers") from exc
        if not 1 <= workers <= 20 or not 1 <= turns <= 30:
            raise ValueError("Workers must be 1–20 and agent turns must be 1–30")
        agent_models = AgentModels.from_env(env)
        database_path = env.get("CAR_FINDER_DB", "var/car-finder.sqlite3").strip()
        database_url = env.get("DATABASE_URL", "").strip() or None
        if not database_url and env.get("MYSQL_HOST"):
            user = env.get("MYSQL_USER", "carfinder")
            password = env.get("MYSQL_PASSWORD", "")
            database = env.get("MYSQL_DATABASE", "carfinder")
            if not password:
                raise ValueError("MYSQL_PASSWORD is required when MYSQL_HOST is set")
            database_url = (f"mysql://{quote(user, safe='')}:{quote(password, safe='')}@"
                            f"{env['MYSQL_HOST']}:{env.get('MYSQL_PORT', '3306')}/{quote(database, safe='')}")
        require_mysql = env.get("CAR_FINDER_REQUIRE_MYSQL", "false").strip().lower()
        if require_mysql not in {"true", "false"}:
            raise ValueError("CAR_FINDER_REQUIRE_MYSQL must be true or false")
        if require_mysql == "true" and (not database_url or not database_url.startswith(("mysql://", "mysql+pymysql://"))):
            raise ValueError("MySQL is required for this deployment; configure MYSQL_HOST or DATABASE_URL")
        if not database_path:
            raise ValueError("CAR_FINDER_DB cannot be empty")
        vinaudit_key = env.get("VINAUDIT_API_KEY", "").strip()
        vinaudit_user = env.get("VINAUDIT_USERNAME", "").strip()
        vinaudit_password = env.get("VINAUDIT_PASSWORD", "").strip()
        if any((vinaudit_key, vinaudit_user, vinaudit_password)) and not all((vinaudit_key, vinaudit_user, vinaudit_password)):
            raise ValueError("VINAUDIT_API_KEY, VINAUDIT_USERNAME and VINAUDIT_PASSWORD must all be set")
        test_mode = env.get("VINAUDIT_TEST_MODE", "false").strip().lower()
        if test_mode not in {"true", "false"}:
            raise ValueError("VINAUDIT_TEST_MODE must be true or false")
        try:
            reuse_days = int(env.get("VIN_REPORT_REUSE_DAYS", "30"))
        except ValueError as exc:
            raise ValueError("VIN_REPORT_REUSE_DAYS must be between 1 and 89") from exc
        if not 1 <= reuse_days <= 89:
            raise ValueError("VIN_REPORT_REUSE_DAYS must be between 1 and 89")
        return cls(
            telegram_token=env["TELEGRAM_BOT_TOKEN"].strip(),
            openai_api_key=env["OPENAI_API_KEY"].strip(),
            database_path=Path(database_path).expanduser(),
            database_url=database_url,
            mysql_ssl_ca=env.get("MYSQL_SSL_CA", "").strip() or None,
            timezone=env.get("CAR_FINDER_TIMEZONE", "Africa/Lagos"),
            model=agent_models.search,
            agent_models=agent_models,
            allowed_user_ids=allowed,
            workers=workers,
            max_agent_turns=turns,
            payment_ngn_bank=env.get("PAYMENT_NGN_BANK", "").strip(),
            payment_usd_bank=env.get("PAYMENT_USD_BANK", "").strip(),
            website_public_url=website_public_origin(env.get("WEBSITE_PUBLIC_URL", "https://nextline.chat")),
            goodcar_api_key=env.get("GOODCAR_API_KEY", "").strip(),
            vinaudit_api_key=vinaudit_key,
            vinaudit_username=vinaudit_user,
            vinaudit_password=vinaudit_password,
            vinaudit_test_mode=test_mode == "true",
            vin_report_reuse_days=reuse_days,
        )
