from pathlib import Path
from tempfile import TemporaryDirectory
import os
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]


class CopyCodeTests(unittest.TestCase):
    def setUp(self):
        if not shutil.which("rsync"):
            self.skipTest("rsync is not installed")
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.source = base / "project"
        self.destination = base / "server" / "opt" / "nextline"
        self.app = self.destination / "app"
        self.source.mkdir(parents=True)
        self.app.mkdir(parents=True)
        shutil.copy2(ROOT / "copy-code.sh", self.source / "copy-code.sh")
        for name, content in {
            "pyproject.toml": "project", "README.md": "readme", "uv.lock": "lock",
            "src/car_finder/service.py": "new code", "src/car_finder/site/favicon.svg": "logo",
            "src/car_finder/.env": "local secret", "src/car_finder/local.sqlite3": "local db",
            "src/car_finder/__pycache__/file.pyc": "cache", "deploy/README.md": "guide",
            "deploy/nextline.env.example": "template", "deploy/nextline.env": "local deploy secret",
            "scripts/provision_mysql.py": "provision", ".env": "root secret",
            "tests/test_something.py": "tests", "backup/data.txt": "old backup",
        }.items():
            self.write(self.source / name, content)
        for name, content in {
            "app/.env": "server secret", "app/src/car_finder/obsolete.py": "old code",
            "app/src/car_finder/.env.local": "nested server secret", "app/custom.txt": "unmanaged",
            "app/deploy/nextline.env": "production secret", "app/deploy/nextline.env.local": "production override",
            "venv/bin/python": "server runtime", "migration/backup.sql": "customer data",
        }.items():
            self.write(self.destination / name, content)

        # Execute rsync's remote-side process locally, against a temporary tree.
        remote_shell = base / "local-rsync-shell"
        remote_shell.write_text('#!/bin/sh\nshift\nexec "$@"\n')
        remote_shell.chmod(0o755)
        self.env = dict(os.environ, DEPLOY_HOST="localtest", DEPLOY_PATH=str(self.app), RSYNC_RSH=str(remote_shell))

    @staticmethod
    def write(path, content):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    def run_script(self, *args, env=None):
        return subprocess.run([str(self.source / "copy-code.sh"), *args], env=env or self.env,
                              capture_output=True, text=True)

    def test_dry_run_and_sync_preserve_data_and_remove_only_managed_stale_files(self):
        dry = self.run_script("--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("obsolete.py", dry.stdout)
        self.assertIn("service.py", dry.stdout)
        self.assertTrue((self.app / "src/car_finder/obsolete.py").exists())
        self.assertFalse((self.app / "src/car_finder/service.py").exists())

        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.app / "src/car_finder/service.py").read_text(), "new code")
        self.assertTrue((self.app / "src/car_finder/site/favicon.svg").exists())
        self.assertTrue((self.app / "deploy/README.md").exists())
        self.assertEqual((self.app / "deploy/nextline.env.example").read_text(), "template")
        self.assertEqual((self.app / "deploy/nextline.env").read_text(), "production secret")
        self.assertEqual((self.app / "deploy/nextline.env.local").read_text(), "production override")
        self.assertTrue((self.app / "scripts/provision_mysql.py").exists())
        self.assertFalse((self.app / "src/car_finder/obsolete.py").exists())
        self.assertFalse((self.app / "src/car_finder/local.sqlite3").exists())
        self.assertFalse((self.app / "src/car_finder/__pycache__").exists())
        self.assertFalse((self.app / "tests").exists())
        self.assertFalse((self.app / "backup").exists())
        self.assertEqual((self.app / ".env").read_text(), "server secret")
        self.assertEqual((self.app / "src/car_finder/.env.local").read_text(), "nested server secret")
        self.assertEqual((self.app / "custom.txt").read_text(), "unmanaged")
        self.assertEqual((self.destination / "venv/bin/python").read_text(), "server runtime")
        self.assertEqual((self.destination / "migration/backup.sql").read_text(), "customer data")

    def test_refuses_root_or_traversal_destinations(self):
        for destination in ("/", "//", "/opt/nextline/..", "/opt/./nextline"):
            result = self.run_script(env=dict(self.env, DEPLOY_PATH=destination))
            self.assertEqual(result.returncode, 2, destination)


if __name__ == "__main__":
    unittest.main()
