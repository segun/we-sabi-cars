#!/usr/bin/env bash
set -Eeuo pipefail

domain=admin.nextline.chat
site=/etc/nginx/sites-available/008-admin.nextline.chat
enabled=/etc/nginx/sites-enabled/008-admin.nextline.chat
webroot=/var/lib/letsencrypt
certificate="/etc/letsencrypt/live/$domain/fullchain.pem"
certificate_key="/etc/letsencrypt/live/$domain/privkey.pem"
upstream=127.0.0.1:8082
check_only=false

usage() {
  cat <<'HELP'
Usage: sudo bash setup_nextline_admin_nginx.sh [--check] [--upstream 127.0.0.1:8082]

Configure the admin.nextline.chat Nginx virtual host and HTTPS certificate.
--check validates prerequisites without making changes.
--upstream selects the loopback address of the running Nextline admin service.

The script refuses to replace existing admin.nextline.chat configurations and
does not change any other Nginx site, PM2 process, or application service.
HELP
}

die() { printf 'Error: %s\n' "$*" >&2; exit 1; }

while (($#)); do
  case "$1" in
    --check) check_only=true ;;
    --upstream)
      (($# >= 2)) || die '--upstream needs an IP:port value.'
      upstream=$2
      shift
      ;;
    --help|-h) usage; exit 0 ;;
    *) die "Unknown argument: $1" ;;
  esac
  shift
done

[[ $EUID -eq 0 ]] || die 'Run this script with sudo.'
for executable in nginx systemctl certbot openssl grep getent curl python3 timeout; do
  command -v "$executable" >/dev/null || die "Required command not found: $executable"
done

# Only loopback IPv4 addresses are permitted in generated Nginx configuration.
python3 - "$upstream" <<'PY' || die 'The upstream must be a loopback IPv4 address and port, such as 127.0.0.1:8082.'
import ipaddress
import sys
try:
    host, port = sys.argv[1].split(":")
    ip = ipaddress.ip_address(host)
    assert ip.version == 4 and ip.is_loopback and port.isascii() and port.isdecimal()
    assert 1 <= int(port) <= 65535
except (ValueError, AssertionError):
    raise SystemExit(1)
PY

[[ -d /etc/nginx/sites-available && -d /etc/nginx/sites-enabled ]] || die 'Nginx site directories were not found.'
systemctl is-active --quiet nginx || die 'Nginx is not running.'
systemctl is-active --quiet nextline-admin || die 'nextline-admin is not running. Check: sudo systemctl status nextline-admin --no-pager -l'
nginx -t
getent hosts "$domain" >/dev/null 2>&1 || die "DNS for $domain does not resolve yet."

# Check both the API and HTML so an unrelated service is not selected as admin.
session=$(curl --noproxy '*' -fsS --max-time 5 "http://$upstream/api/session") ||
  die "Cannot reach the Nextline admin at $upstream. Check its ADMIN_HOST and ADMIN_PORT."
printf '%s' "$session" | python3 -c 'import json, sys; d=json.load(sys.stdin); assert d.get("authenticated") is False and "csrf" in d' ||
  die "The service at $upstream does not have the expected Nextline admin session endpoint."
page=$(curl --noproxy '*' -fsS --max-time 5 "http://$upstream/") ||
  die "Cannot read the Nextline admin page at $upstream."
[[ "$page" == *'Car Finder'* && "$page" == *'ADMIN CONSOLE'* ]] ||
  die "The service at $upstream does not look like the Nextline admin page."

[[ ! -e "$site" && ! -L "$site" && ! -e "$enabled" && ! -L "$enabled" ]] ||
  die "The intended admin site file already exists. Inspect it before changing anything: $site"
if nginx -T 2>/dev/null | grep -E '^[[:space:]]*server_name[[:space:]]+([^;]*[[:space:]])?admin[.]nextline[.]chat([[:space:];]|$)' >/dev/null; then
  die 'An admin.nextline.chat Nginx virtual host already exists. Inspect it before changing anything.'
fi

reuse_certificate=false
if [[ -e "/etc/letsencrypt/live/$domain" || -L "/etc/letsencrypt/live/$domain" ||
      -e "/etc/letsencrypt/renewal/$domain.conf" ]]; then
  [[ -s "$certificate" && -s "$certificate_key" ]] || die 'An existing admin certificate is incomplete.'
  openssl x509 -in "$certificate" -noout -checkend 86400 >/dev/null || die 'The existing admin certificate is expired or near expiry.'
  openssl x509 -in "$certificate" -noout -checkhost "$domain" | grep -F 'does match certificate' >/dev/null ||
    die 'The existing certificate does not cover the admin hostname.'
  reuse_certificate=true
fi

printf 'Admin hostname: %s\nNextline admin upstream: %s\n' "$domain" "$upstream"
if "$reuse_certificate"; then
  printf 'The existing admin certificate will be reused.\n'
fi
if "$check_only"; then
  printf 'Checks passed. No changes were made.\n'
  exit 0
fi

created_site=false
created_link=false
complete=false
probe_file=
cleanup() {
  result=$?
  trap - EXIT
  if [[ -n "$probe_file" ]]; then rm -f -- "$probe_file"; fi
  if ! "$complete"; then
    printf 'Setup did not finish; removing only the new admin site and restoring Nginx.\n' >&2
    if "$created_link"; then rm -f -- "$enabled"; fi
    if "$created_site"; then rm -f -- "$site"; fi
    if nginx -t; then
      systemctl reload nginx || printf 'Could not reload Nginx during rollback; check its status.\n' >&2
    else
      printf 'Nginx needs attention before it can be reloaded.\n' >&2
    fi
  fi
  exit "$result"
}
trap cleanup EXIT

mkdir -p "$webroot/.well-known/acme-challenge"
(set -o noclobber; : > "$site") || die "Cannot create $site."
created_site=true
cat > "$site" <<'NGINX_BOOTSTRAP'
server {
    listen 80;
    listen [::]:80;
    server_name admin.nextline.chat;

    location ^~ /.well-known/acme-challenge/ {
        root /var/lib/letsencrypt;
    }

    location / {
        return 503;
    }
}
NGINX_BOOTSTRAP
chmod 644 "$site"
ln -s "$site" "$enabled"
created_link=true
nginx -t
systemctl reload nginx

# A reload can return before Nginx has activated the new configuration.
# Wait for this exact hostname's challenge path before issuing a certificate or
# triggering another reload. Remove the probe even if setup is interrupted.
probe_file=$(mktemp "$webroot/.well-known/acme-challenge/nextline-admin-probe.XXXXXXXX")
printf '%s' "$domain" > "$probe_file"
chmod 644 "$probe_file"
probe_url="http://$domain/.well-known/acme-challenge/$(basename "$probe_file")"
bootstrap_ready=false
printf 'Waiting for the admin HTTP configuration to become active...\n'
for attempt in {1..20}; do
  if probe=$(curl --noproxy '*' --resolve "$domain:80:127.0.0.1" -fsS --max-time 2 "$probe_url" 2>/dev/null) &&
     [[ "$probe" == "$domain" ]]; then
    bootstrap_ready=true
    break
  fi
  if ((attempt < 20)); then sleep 1; fi
done
rm -f -- "$probe_file"
probe_file=
"$bootstrap_ready" || die 'Nginx did not activate the admin HTTP challenge configuration.'

if ! "$reuse_certificate"; then
  certbot certonly --webroot --webroot-path "$webroot" --cert-name "$domain" \
    --domain "$domain" --keep-until-expiring
fi
[[ -s "$certificate" && -s "$certificate_key" ]] || die 'The admin HTTPS certificate was not created.'
openssl x509 -in "$certificate" -noout -checkend 86400 >/dev/null || die 'The admin HTTPS certificate is expired or near expiry.'
openssl x509 -in "$certificate" -noout -checkhost "$domain" | grep -F 'does match certificate' >/dev/null ||
  die 'The admin HTTPS certificate does not match the admin hostname.'

cat > "$site" <<NGINX_FINAL
server {
    listen 80;
    listen [::]:80;
    server_name admin.nextline.chat;

    location ^~ /.well-known/acme-challenge/ {
        root /var/lib/letsencrypt;
    }

    location / {
        return 308 https://admin.nextline.chat\$request_uri;
    }
}

server {
    listen 443 ssl;
    listen [::]:443 ssl;
    server_name admin.nextline.chat;

    ssl_certificate /etc/letsencrypt/live/admin.nextline.chat/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/admin.nextline.chat/privkey.pem;
    include /etc/letsencrypt/options-ssl-nginx.conf;

    location / {
        proxy_pass http://$upstream;
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
    }
}
NGINX_FINAL
nginx -t
systemctl reload nginx

# Confirm the reloaded virtual host presents the right trusted certificate and
# reaches the expected admin. Older workers may briefly serve the previous site.
https_ready=false
printf 'Waiting for the admin HTTPS configuration to become active...\n'
for attempt in {1..20}; do
  if origin_session=$(curl --noproxy '*' --resolve "$domain:443:127.0.0.1" -fsS --max-time 2 \
      "https://$domain/api/session" 2>/dev/null) &&
     printf '%s' "$origin_session" | python3 -c 'import json, sys; d=json.load(sys.stdin); assert d.get("authenticated") is False and "csrf" in d' 2>/dev/null &&
     origin_page=$(curl --noproxy '*' --resolve "$domain:443:127.0.0.1" -fsS --max-time 2 \
      "https://$domain/" 2>/dev/null) &&
     [[ "$origin_page" == *'Car Finder'* && "$origin_page" == *'ADMIN CONSOLE'* ]]; then
    https_ready=true
    break
  fi
  if ((attempt < 20)); then sleep 1; fi
done
if ! "$https_ready"; then
  printf 'The local HTTPS check still failed. Certificate currently presented for %s:\n' "$domain" >&2
  if ! timeout 5 openssl s_client -connect 127.0.0.1:443 -servername "$domain" </dev/null 2>/dev/null |
       openssl x509 -noout -subject -issuer -ext subjectAltName >&2 2>/dev/null; then
    printf 'Could not read the certificate presented by the local HTTPS listener.\n' >&2
  fi
  curl --noproxy '*' --resolve "$domain:443:127.0.0.1" -fsS --max-time 2 \
    -o /dev/null "https://$domain/api/session" || true
  die 'The admin HTTPS origin check failed.'
fi
complete=true
printf 'The admin virtual host is configured and the local HTTPS check passed.\n'
printf 'Try https://%s/ in your browser.\n' "$domain"
