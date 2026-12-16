#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

if (( $# > 1 )) || [[ $# == 1 && "$1" != --check && "$1" != --dry-run ]]; then
  printf 'Usage: ./deploy.sh [--check | --dry-run]\n' >&2
  exit 2
fi

# Compare public templates only. Never source .env or copy it to the server.
awk -F= '
  /^[[:space:]]*(#|$)/ { next }
  !/^[A-Z][A-Z0-9_]*=/ { print FILENAME ":" FNR " invalid assignment"; failed=1; next }
  seen[FILENAME, $1]++ { print FILENAME " duplicates " $1; failed=1; next }
  $1 ~ /(_KEY|_PASSWORD|_SECRET|_TOKEN|^DATABASE_URL)$/ && $0 != $1 "=" {
    print FILENAME " must leave " $1 " empty"; failed=1
  }
  FILENAME == ARGV[1] {
    # Omit local SQLite, Docker Compose and sandbox webhook simulation settings.
    if ($1 !~ /^(CAR_FINDER_DB|MYSQL_ROOT_PASSWORD|ADMIN_PUBLISHED_HOST|ADMIN_PUBLISHED_PORT|WEBSITE_PUBLISHED_PORT|BACHS_LOCAL_TEST_EVENTS)$/)
      expected[$1]=1
    next
  }
  !($1 in expected) { print FILENAME " has unexpected key " $1; failed=1 }
  { delete expected[$1] }
  END {
    for (key in expected) { print "Server template is missing " key; failed=1 }
    exit failed
  }
' .env.example deploy/nextline.env.example >&2
printf 'Deployment templates checked.\n'
case "${1:-}" in
  --check) exit 0 ;;
  --dry-run) exec ./copy-code.sh --dry-run ;;
esac

host="${DEPLOY_HOST:-drawback-web01}"
if [[ ! "$host" =~ ^[A-Za-z0-9_][A-Za-z0-9_.@-]*$ || "${DEPLOY_PATH:-/opt/nextline/app}" != /opt/nextline/app ]]; then
  printf 'Check DEPLOY_HOST. The systemd services require DEPLOY_PATH=/opt/nextline/app.\n' >&2
  exit 2
fi

ssh -t "$host" 'sudo test -s /etc/nextline/nextline.env || {
  echo "Missing or empty /etc/nextline/nextline.env. Check the server configuration." >&2
  exit 1
}
sudo systemctl stop nextline-bot nextline-website nextline-admin'
./copy-code.sh
ssh -t "$host" '/opt/nextline/venv/bin/python -m pip install /opt/nextline/app &&
  sudo systemctl restart nextline-bot nextline-website nextline-admin'
