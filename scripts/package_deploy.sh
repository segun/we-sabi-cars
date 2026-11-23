#!/usr/bin/env bash
set -euo pipefail

project_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
archive_path="${1:-/tmp/nextline-deploy-$(date +%Y%m%d-%H%M%S).tar.gz}"
if [[ -e "$archive_path" ]]; then
  printf 'Archive already exists: %s\n' "$archive_path" >&2
  exit 1
fi
umask 077
tar -C "$project_dir" --exclude='__pycache__' --exclude='*.pyc' --exclude='.env' --exclude='.env.*' \
  --exclude='*.sqlite3*' --exclude='*.pem' --exclude='*.key' \
  -czf "$archive_path" pyproject.toml README.md copy-code.sh src scripts deploy
printf 'Deployment archive created: %s\n' "$archive_path"
printf 'Secrets, local databases, virtual environments and backups were not included.\n'
