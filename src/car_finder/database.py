"""Small DB-API boundary for MySQL in deployment and SQLite in local tests."""

from contextlib import contextmanager
from pathlib import Path
import sqlite3
from urllib.parse import unquote, urlsplit


class Query:
    def __init__(self, connection, mysql: bool):
        self.connection = connection
        self.mysql = mysql

    def execute(self, sql: str, params=()):
        if self.mysql:
            cursor = self.connection.cursor()
            cursor.execute(sql.replace("?", "%s"), params)
            return cursor
        return self.connection.execute(sql, params)


class Database:
    def __init__(self, target: str | Path, *, mysql_ssl_ca: str | None = None):
        self.target = str(target)
        self.mysql_ssl_ca = mysql_ssl_ca
        self.mysql = self.target.startswith(("mysql://", "mysql+pymysql://"))
        if self.mysql:
            parts = urlsplit(self.target)
            if not parts.hostname or not parts.path.strip("/") or not parts.username:
                raise ValueError("DATABASE_URL must contain a MySQL host, database and user")
            self.options = {
                "host": parts.hostname, "port": parts.port or 3306,
                "user": unquote(parts.username), "password": unquote(parts.password or ""),
                "database": unquote(parts.path.strip("/")),
            }
        else:
            path = Path(self.target).expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
            self.target = str(path)

    def connect(self):
        if self.mysql:
            try:
                import pymysql
            except ImportError as exc:
                raise RuntimeError("Install the MySQL dependency with uv sync") from exc
            tls = ({"ssl_ca": self.mysql_ssl_ca, "ssl_verify_cert": True, "ssl_verify_identity": True}
                   if self.mysql_ssl_ca else {})
            return pymysql.connect(
                **self.options, charset="utf8mb4", autocommit=False,
                cursorclass=pymysql.cursors.DictCursor, connect_timeout=10,
                read_timeout=30, write_timeout=30,
                **tls,
            )
        connection = sqlite3.connect(self.target, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=10000")
        return connection

    @contextmanager
    def transaction(self, *, write: bool = False):
        connection = self.connect()
        try:
            if self.mysql:
                connection.begin()
            elif write:
                connection.execute("BEGIN IMMEDIATE")
            yield Query(connection, self.mysql)
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    @property
    def ignore_insert(self) -> str:
        return "INSERT IGNORE" if self.mysql else "INSERT OR IGNORE"

    @property
    def for_update(self) -> str:
        return " FOR UPDATE" if self.mysql else ""
