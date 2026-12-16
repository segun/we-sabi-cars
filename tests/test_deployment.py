from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import importlib.util
import os
import shutil
import socket
import subprocess
import sys
import tarfile
import unittest

from dotenv import dotenv_values

from car_finder.config import Settings
from car_finder.database import Database
from car_finder.mysql_storage import initialize_inbox_tables


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("provision_mysql", ROOT / "scripts" / "provision_mysql.py")
provision_mysql = importlib.util.module_from_spec(spec)
spec.loader.exec_module(provision_mysql)


class Cursor:
    def __init__(self, hosts=()):
        self.hosts, self.calls = hosts, []

    def __enter__(self): return self
    def __exit__(self, *args): pass
    def execute(self, sql, params=()): self.calls.append((sql, params))
    def fetchall(self): return [(host,) for host in self.hosts]


class Connection:
    def __init__(self, hosts=()): self.current = Cursor(hosts)
    def cursor(self): return self.current


class DeploymentTests(unittest.TestCase):
    def args(self, *extra):
        return provision_mysql.parser().parse_args(["--admin-user", "root", "--app-user", "nextline_app",
                                                    "--client-host", "192.0.2.10", *extra])

    def test_provision_creates_only_scoped_account_and_does_not_embed_password_in_sql(self):
        connection, args = Connection(), self.args()
        provision_mysql.provision(connection, args, "a' secret password")
        calls = connection.current.calls
        self.assertEqual(len(calls), 4)
        self.assertIn("CREATE DATABASE IF NOT EXISTS `nextline`", calls[1][0])
        self.assertEqual(calls[2][0], "CREATE USER %s@%s IDENTIFIED BY %s")
        self.assertEqual(calls[2][1], ("nextline_app", "192.0.2.10", "a' secret password"))
        self.assertIn("ON `nextline`.* TO %s@%s", calls[3][0])
        self.assertNotIn("secret password", " ".join(sql for sql, _ in calls))

    def test_existing_mysql_username_is_not_shadowed_or_reset(self):
        connection = Connection(hosts=("%",))
        with self.assertRaisesRegex(ValueError, "already exists"):
            provision_mysql.provision(connection, self.args(), "new password")
        self.assertEqual(len(connection.current.calls), 1)
        connection = Connection(hosts=("192.0.2.10",))
        provision_mysql.provision(connection, self.args("--reuse-existing-account"), None)
        self.assertTrue(all("CREATE USER" not in sql and "ALTER USER" not in sql
                            for sql, _ in connection.current.calls))

    def test_production_requires_mysql_and_verified_tls_is_used_when_configured(self):
        env = {"TELEGRAM_BOT_TOKEN": "test", "OPENAI_API_KEY": "test", "CAR_FINDER_REQUIRE_MYSQL": "true"}
        with self.assertRaisesRegex(ValueError, "MySQL is required"):
            Settings.from_env(env)
        env.update(MYSQL_HOST="db.example.com", MYSQL_PASSWORD="test", MYSQL_DATABASE="nextline",
                   MYSQL_USER="nextline_app", MYSQL_SSL_CA="/etc/nextline/mysql-ca.pem")
        settings = Settings.from_env(env)
        database = Database(settings.database_url, mysql_ssl_ca=settings.mysql_ssl_ca)
        with patch("pymysql.connect") as connect:
            database.connect()
        self.assertEqual(connect.call_args.kwargs["ssl_ca"], "/etc/nextline/mysql-ca.pem")
        self.assertIs(connect.call_args.kwargs["ssl_verify_cert"], True)
        self.assertIs(connect.call_args.kwargs["ssl_verify_identity"], True)

    def test_schema_creation_does_not_reset_inflight_inbox(self):
        class FakeDatabase:
            mysql = True
            def __init__(self): self.statements = []
            @contextmanager
            def transaction(self, **kwargs):
                yield SimpleNamespace(execute=lambda sql: self.statements.append(sql))
        database = FakeDatabase()
        initialize_inbox_tables(database)
        self.assertEqual(len(database.statements), 2)
        self.assertTrue(all("CREATE TABLE" in statement for statement in database.statements))
        self.assertTrue(all("UPDATE telegram_inbox" not in statement for statement in database.statements))

    def test_server_template_keeps_production_defaults(self):
        template = dotenv_values(ROOT / "deploy/nextline.env.example", interpolate=False)
        self.assertEqual(template["CAR_FINDER_REQUIRE_MYSQL"], "true")
        self.assertEqual(template["MYSQL_PORT"], "23306")
        self.assertEqual(template["ADMIN_PORT"], "8082")
        self.assertEqual(template["WEBSITE_PORT"], "8000")
        self.assertEqual(template["ADMIN_COOKIE_SECURE"], "true")
        self.assertEqual(template["WEBSITE_COOKIE_SECURE"], "true")
        self.assertEqual(template["BACHS_ENVIRONMENT"], "disabled")
        self.assertNotIn("BACHS_LOCAL_TEST_EVENTS", template)
        self.assertEqual(template["TELEGRAM_POLLING_ENABLED"], "true")
        self.assertEqual(template["VIN_REPORT_REUSE_DAYS"], "30")
        self.assertIn("CLOUDFLARE_EMAIL_ACCOUNT_ID", template)
        self.assertIn("VINAUDIT_API_KEY", template)

    def test_deploy_check_is_offline_and_reports_only_key_names(self):
        with TemporaryDirectory() as tmp:
            project = Path(tmp)
            (project / "deploy").mkdir()
            for name in ("deploy.sh", ".env.example", "deploy/nextline.env.example"):
                shutil.copy2(ROOT / name, project / name)
            for name in ("ssh", "copy-code.sh"):
                stub = project / name
                stub.write_text('#!/bin/sh\ntouch contacted-server\nexit 1\n')
                stub.chmod(0o755)
            env = dict(os.environ, PATH=f"{project}:{os.environ['PATH']}")
            template = project / "deploy/nextline.env.example"
            original = template.read_text()
            for content, error in (
                (original, None),
                (original.replace("VIN_REPORT_REUSE_DAYS=30\n", ""), "VIN_REPORT_REUSE_DAYS"),
                (original + "ADMIN_PORT=8082\n", "ADMIN_PORT"),
                (original + "MYSQL_ROOT_PASSWORD=\n", "MYSQL_ROOT_PASSWORD"),
                (original.replace("OPENAI_API_KEY=", "OPENAI_API_KEY=private-value"), "OPENAI_API_KEY"),
            ):
                with self.subTest(error=error):
                    template.write_text(content)
                    result = subprocess.run([str(project / "deploy.sh"), "--check"], cwd=project,
                                            env=env, capture_output=True, text=True)
                    self.assertFalse((project / "contacted-server").exists())
                    self.assertNotIn("private-value", result.stdout + result.stderr)
                    if error:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn(error, result.stderr)
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)

    def test_release_archive_only_includes_the_public_server_template(self):
        with TemporaryDirectory() as tmp:
            project = Path(tmp) / "project"
            for name in ("pyproject.toml", "uv.lock", "README.md", "docs/bachs.md", "copy-code.sh",
                         "deploy/nextline.env.example", ".env", ".env.sample", "deploy/nextline.env",
                         "deploy/nextline.env.local", "src/module/.env", "scripts/other.env.example"):
                path = project / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("fixture")
            script = project / "scripts/package_deploy.sh"
            shutil.copy2(ROOT / "scripts/package_deploy.sh", script)
            output = Path(tmp) / "release.tar.gz"
            subprocess.run(["bash", str(script), str(output)], check=True, capture_output=True)
            with tarfile.open(output) as archive:
                self.assertEqual([name for name in archive.getnames() if ".env" in name],
                                 ["deploy/nextline.env.example"])

    def test_release_archive_excludes_secrets_and_local_data(self):
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "nextline.tar.gz"
            subprocess.run(["bash", str(ROOT / "scripts" / "package_deploy.sh"), str(output)], check=True,
                           cwd=ROOT, capture_output=True, text=True)
            with tarfile.open(output) as archive:
                names = archive.getnames()
            self.assertIn("src/car_finder/init_db.py", names)
            self.assertIn("copy-code.sh", names)
            self.assertIn("uv.lock", names)
            self.assertIn("docs/bachs.md", names)
            self.assertIn("src/car_finder/payments.py", names)
            self.assertNotIn("src/car_finder/stars.py", names)
            self.assertNotIn("src/car_finder/payment_options.py", names)
            self.assertIn("deploy/systemd/nextline-admin.service", names)
            self.assertIn("deploy/systemd/nextline-sqlite-import.service", names)
            self.assertIn("deploy/nextline.env.example", names)
            self.assertFalse(any("__pycache__" in name or name.endswith(".pyc") or name.startswith("var/")
                                 or name.startswith("backup/") or name == ".env" for name in names))

    def test_service_units_keep_admin_off_naijachase_port(self):
        admin = (ROOT / "deploy/systemd/nextline-admin.service").read_text()
        website = (ROOT / "deploy/systemd/nextline-website.service").read_text()
        self.assertIn("ADMIN_HOST=127.0.0.1 ADMIN_PORT=8082", admin)
        self.assertNotIn("ADMIN_PORT=8080", admin)
        self.assertIn("WEBSITE_HOST=127.0.0.1 WEBSITE_PORT=8000", website)
        self.assertIn("CAR_FINDER_REQUIRE_MYSQL=true", admin)

    def test_port_check_refuses_an_occupied_port(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            busy = listener.getsockname()[1]
            with socket.socket() as spare:
                spare.bind(("127.0.0.1", 0))
                available = spare.getsockname()[1]
            result = subprocess.run([sys.executable, str(ROOT / "scripts" / "check_nextline_ports.py"),
                                     "--website-port", str(busy), "--admin-port", str(available)],
                                    capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unavailable", result.stderr)


if __name__ == "__main__":
    unittest.main()
