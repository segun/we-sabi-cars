#!/usr/bin/env bash
set -euo pipefail

project_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
archive_path="${1:-/tmp/nextline-deploy-$(date +%Y%m%d-%H%M%S).tar.gz}"
if [[ -e "$archive_path" ]]; then
  printf 'Archive already exists: %s\n' "$archive_path" >&2
  exit 1
fi
umask 077
# Allow only the public server template, matching copy-code.sh. A pattern like
# .env.* alone misses named files such as deploy/nextline.env.local.
(
  cd "$project_dir"
  printf '%s\0' pyproject.toml uv.lock README.md docs/bachs.md copy-code.sh deploy/nextline.env.example
  find src scripts deploy \( -name '__pycache__' -o -name '*.env' -o -name '*.env.*' \) -prune \
    -o ! -type d -print0
) | tar -C "$project_dir" --exclude='*.pyc' --exclude='*.sqlite3*' --exclude='*.pem' --exclude='*.key' \
  -czf "$archive_path" --null -T -
printf 'Deployment archive created: %s\n' "$archive_path"
printf 'Secrets, local databases, virtual environments and backups were not included.\n'
