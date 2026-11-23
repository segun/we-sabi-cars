"""Exercise the Nginx installer against isolated, fake system commands."""

import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "scripts" / "setup_nextline_admin_nginx.sh"


class AdminNginxSetupTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.available = self.root / "etc/nginx/sites-available"
        self.enabled = self.root / "etc/nginx/sites-enabled"
        self.available.mkdir(parents=True)
        self.enabled.mkdir(parents=True)
        self.other_site = self.available / "002-haircreed"
        self.other_site.write_text("unchanged haircreed configuration")
        (self.enabled / "002-haircreed").symlink_to(self.other_site)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.log = self.root / "commands.log"
        self.cert_dir = self.root / "etc/letsencrypt/live/admin.nextline.chat"
        self.site = self.available / "008-admin.nextline.chat"
        self.link = self.enabled / "008-admin.nextline.chat"

        script = INSTALLER.read_text()
        root_check = "[[ $EUID -eq 0 ]] || die 'Run this script with sudo.'"
        self.assertIn(root_check, script)
        script = script.replace(root_check, ": # root check bypassed only in this isolated fixture")
        for directory in ("/etc/nginx/", "/etc/letsencrypt/", "/var/lib/letsencrypt"):
            script = script.replace(directory, str(self.root) + directory)
        self.script = self.root / "installer.sh"
        self.script.write_text(script)

        self.stub("systemctl", """\
echo "systemctl $*" >> "$FAKE_LOG"
if [ "$1" = is-active ] && [ "$3" = nextline-admin ] && [ "$FAKE_ADMIN_DOWN" = 1 ]; then exit 1; fi
exit 0
""")
        self.stub("nginx", """\
echo "nginx $*" >> "$FAKE_LOG"
if [ "$1" = -T ] && [ "$FAKE_EXISTING_VHOST" = 1 ]; then
  echo 'server_name admin.nextline.chat;'
fi
exit 0
""")
        self.stub("getent", "echo '127.0.0.1 admin.nextline.chat'\n")
        self.stub("openssl", """\
case " $* " in *" -checkhost "*) echo 'Hostname admin.nextline.chat does match certificate';; esac
exit 0
""")
        self.stub("certbot", """\
echo "certbot $*" >> "$FAKE_LOG"
mkdir -p "$FAKE_CERT_DIR"
echo certificate > "$FAKE_CERT_DIR/fullchain.pem"
echo key > "$FAKE_CERT_DIR/privkey.pem"
""")
        self.stub("sleep", "exit 0\n")
        self.stub("timeout", 'shift\nexec "$@"\n')
        self.stub("curl", """\
echo "curl $*" >> "$FAKE_LOG"
case "$*" in
  */.well-known/acme-challenge/*)
    count=0
    [ ! -f "$FAKE_STATE_DIR/bootstrap_count" ] || read -r count < "$FAKE_STATE_DIR/bootstrap_count"
    count=$((count + 1))
    echo "$count" > "$FAKE_STATE_DIR/bootstrap_count"
    if [ "$count" -le "$FAKE_BOOTSTRAP_FAILS" ]; then exit 22; fi
    echo 'admin.nextline.chat'
    exit 0
    ;;
esac
case " $* " in
  *" admin.nextline.chat:443:127.0.0.1 "*)
    count=0
    [ ! -f "$FAKE_STATE_DIR/tls_count" ] || read -r count < "$FAKE_STATE_DIR/tls_count"
    count=$((count + 1))
    echo "$count" > "$FAKE_STATE_DIR/tls_count"
    if [ "$FAKE_BAD_ORIGIN" = 1 ] || [ "$count" -le "$FAKE_TLS_FAILS" ]; then
      echo 'curl: (60) SSL certificate does not match the hostname' >&2
      exit 60
    fi
    ;;
esac
case "$*" in
  */api/session*) echo '{"authenticated":false,"csrf":null}' ;;
  *) echo '<title>Car Finder</title> ADMIN CONSOLE' ;;
esac
""")

    def stub(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)

    def run_installer(self, *args, **extra_env):
        env = os.environ.copy()
        env.update(PATH=str(self.bin) + os.pathsep + env["PATH"], FAKE_LOG=str(self.log),
                   FAKE_CERT_DIR=str(self.cert_dir), FAKE_STATE_DIR=str(self.root), FAKE_BAD_ORIGIN="0",
                   FAKE_TLS_FAILS="0", FAKE_BOOTSTRAP_FAILS="0", FAKE_EXISTING_VHOST="0", FAKE_ADMIN_DOWN="0")
        env.update(extra_env)
        return subprocess.run(["bash", str(self.script), *args], env=env, capture_output=True, text=True)

    def test_check_only_makes_no_configuration_changes(self):
        result = self.run_installer("--check")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("No changes were made", result.stdout)
        self.assertFalse(self.site.exists())
        self.assertNotIn("systemctl reload", self.log.read_text())
        self.assertEqual(self.other_site.read_text(), "unchanged haircreed configuration")

    def test_install_routes_only_the_admin_site_to_nextline(self):
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("local HTTPS check passed", result.stdout)
        self.assertTrue(self.link.is_symlink())
        self.assertIn("server_name admin.nextline.chat;", self.site.read_text())
        self.assertIn("proxy_pass http://127.0.0.1:8082;", self.site.read_text())
        self.assertEqual(self.other_site.read_text(), "unchanged haircreed configuration")

        again = self.run_installer()
        self.assertNotEqual(again.returncode, 0)
        self.assertIn("already exists", again.stderr)
        self.assertTrue(self.link.is_symlink())

    def test_existing_vhost_is_not_overwritten(self):
        result = self.run_installer(FAKE_EXISTING_VHOST="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("virtual host already exists", result.stderr)
        self.assertFalse(self.site.exists())
        self.assertEqual(self.other_site.read_text(), "unchanged haircreed configuration")

    def test_failure_rolls_back_the_new_site_only(self):
        result = self.run_installer(FAKE_BAD_ORIGIN="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("admin HTTPS origin check failed", result.stderr)
        self.assertFalse(self.site.exists())
        self.assertFalse(self.link.exists())
        self.assertEqual(self.other_site.read_text(), "unchanged haircreed configuration")
        self.assertGreaterEqual(self.log.read_text().count("systemctl reload nginx"), 2)
        self.assertIn("Certificate currently presented", result.stderr)

    def test_waits_for_bootstrap_and_retries_transient_certificate_mismatch(self):
        result = self.run_installer(FAKE_BOOTSTRAP_FAILS="2", FAKE_TLS_FAILS="3")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertGreaterEqual(int((self.root / "bootstrap_count").read_text()), 3)
        self.assertGreaterEqual(int((self.root / "tls_count").read_text()), 4)
        self.assertTrue(self.link.is_symlink())
        self.assertNotIn("--insecure", self.log.read_text())
        self.assertNotIn(" -k ", self.log.read_text())
        challenge = self.root / "var/lib/letsencrypt/.well-known/acme-challenge"
        self.assertEqual(list(challenge.iterdir()), [])

    def test_reuses_existing_admin_certificate(self):
        self.cert_dir.mkdir(parents=True)
        (self.cert_dir / "fullchain.pem").write_text("existing certificate")
        (self.cert_dir / "privkey.pem").write_text("existing key")
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("existing admin certificate will be reused", result.stdout)
        self.assertNotIn("certbot ", self.log.read_text())
        self.assertEqual((self.cert_dir / "fullchain.pem").read_text(), "existing certificate")

    def test_bootstrap_timeout_removes_probe_and_rolls_back(self):
        result = self.run_installer(FAKE_BOOTSTRAP_FAILS="30")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("did not activate the admin HTTP challenge", result.stderr)
        self.assertFalse(self.site.exists())
        self.assertFalse(self.link.exists())
        self.assertNotIn("certbot ", self.log.read_text())
        challenge = self.root / "var/lib/letsencrypt/.well-known/acme-challenge"
        self.assertEqual(list(challenge.iterdir()), [])
        self.assertEqual(self.other_site.read_text(), "unchanged haircreed configuration")

    def test_rejects_a_non_loopback_upstream(self):
        result = self.run_installer("--upstream", "example.com:8082")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("loopback IPv4", result.stderr)
        self.assertFalse(self.site.exists())

    def test_supports_an_alternative_loopback_upstream(self):
        result = self.run_installer("--upstream", "127.0.0.2:8080")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("proxy_pass http://127.0.0.2:8080;", self.site.read_text())

    def test_does_not_change_nginx_if_admin_is_down(self):
        result = self.run_installer(FAKE_ADMIN_DOWN="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("nextline-admin is not running", result.stderr)
        self.assertFalse(self.site.exists())
        self.assertNotIn("systemctl reload", self.log.read_text())


if __name__ == "__main__":
    unittest.main()
