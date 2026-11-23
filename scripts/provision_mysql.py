#!/usr/bin/env python3
"""Create a MySQL schema and least-privilege application account interactively."""

from __future__ import annotations

import argparse
import getpass
import re
import sys

import pymysql


PRIVILEGES = "SELECT, INSERT, UPDATE, DELETE, CREATE, ALTER, INDEX, REFERENCES"


def valid_schema(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_]{1,64}", value):
        raise argparse.ArgumentTypeError("Use 1–64 letters, digits or underscores for the database name")
    return value


def valid_user(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", value):
        raise argparse.ArgumentTypeError("Use 1–32 letters, digits, dots, underscores or hyphens for the user")
    return value


def valid_host(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9:._%/-]{1,255}", value):
        raise argparse.ArgumentTypeError("Enter a valid MySQL client host or IP address")
    return value


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--admin-host", default="46.225.57.242", help="MySQL server host (default: 46.225.57.242)")
    result.add_argument("--admin-port", type=int, default=23306, help="MySQL server port (default: 23306)")
    result.add_argument("--admin-user", required=True, help="Existing MySQL administrator")
    result.add_argument("--admin-socket", help="Connect locally through this Unix socket instead of TCP")
    result.add_argument("--ssl-ca", help="CA certificate for a verified TLS connection to the MySQL server")
    result.add_argument("--database", type=valid_schema, default="nextline")
    result.add_argument("--app-user", type=valid_user, required=True)
    result.add_argument("--client-host", type=valid_host, required=True,
                        help="Application server IP as seen by MySQL; for example 178.105.142.165")
    result.add_argument("--require-ssl", action="store_true", help="Require TLS for this new MySQL account")
    result.add_argument("--reuse-existing-account", action="store_true",
                        help="Grant this database to an existing exact user@host without changing its password")
    result.add_argument("--dry-run", action="store_true", help="Show the proposed changes without connecting")
    return result


def provision(connection, args, app_password: str | None) -> None:
    with connection.cursor() as cursor:
        # A more-specific MySQL account can silently shadow an existing user@%.
        # Never create another host entry for the same username without review.
        cursor.execute("SELECT Host FROM mysql.user WHERE User=%s", (args.app_user,))
        hosts = [row[0] for row in cursor.fetchall()]
        exact_exists = args.client_host in hosts
        if args.reuse_existing_account:
            if not exact_exists:
                raise ValueError("The requested exact MySQL user@host does not exist; no changes were made.")
            if args.require_ssl:
                raise ValueError("--require-ssl only applies when creating a new account; no changes were made.")
        elif hosts:
            raise ValueError("This MySQL username already exists. Choose a dedicated new username, or use "
                             "--reuse-existing-account with the exact existing host; no changes were made.")
        if not args.reuse_existing_account and not app_password:
            raise ValueError("The application password must not be empty; no changes were made.")
        # Database names cannot be bound as values; restrict them above and quote as identifiers.
        cursor.execute(f"CREATE DATABASE IF NOT EXISTS `{args.database}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        if not args.reuse_existing_account:
            statement = "CREATE USER %s@%s IDENTIFIED BY %s" + (" REQUIRE SSL" if args.require_ssl else "")
            cursor.execute(statement, (args.app_user, args.client_host, app_password))
        cursor.execute(f"GRANT {PRIVILEGES} ON `{args.database}`.* TO %s@%s", (args.app_user, args.client_host))


def main() -> int:
    args = parser().parse_args()
    if not 1 <= args.admin_port <= 65535:
        parser().error("--admin-port must be between 1 and 65535")
    print(f"Database: {args.database}; application account: {args.app_user}@{args.client_host}")
    if args.dry_run:
        print("Dry run: create the database if absent, " +
              ("grant the existing exact account" if args.reuse_existing_account else "create the application account and grant it") +
              " database-scoped privileges. No changes made.")
        return 0
    if args.client_host == "%":
        print("The selected MySQL account is allowed to connect from any host; restrict network access accordingly.")
    try:
        admin_password = getpass.getpass("MySQL administrator password: ")
        app_password = None
        if not args.reuse_existing_account:
            app_password = getpass.getpass("New application database password: ")
            if app_password != getpass.getpass("Repeat application database password: "):
                raise ValueError("Application passwords do not match; no changes were made.")
        options = {"user": args.admin_user, "password": admin_password, "autocommit": True, "connect_timeout": 10}
        if args.admin_socket:
            options["unix_socket"] = args.admin_socket
        else:
            options.update(host=args.admin_host, port=args.admin_port)
        if args.ssl_ca:
            options.update(ssl_ca=args.ssl_ca, ssl_verify_cert=True, ssl_verify_identity=True)
        with pymysql.connect(**options) as connection:
            provision(connection, args, app_password)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (pymysql.MySQLError, OSError) as exc:
        code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else type(exc).__name__
        print(f"MySQL provisioning failed ({code}). Check the admin credentials, host, permissions and TLS settings. "
              "MySQL DDL commits individually, so the database or user may have been created; inspect before retrying.", file=sys.stderr)
        return 1
    print("MySQL database and privileges are ready. No existing account password was changed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
