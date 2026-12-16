#!/usr/bin/env bash
set -euo pipefail

# The systemd units run from /opt/nextline/app. Keep /opt/nextline/venv and
# /opt/nextline/migration outside the managed source tree.
project_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
deploy_host="${DEPLOY_HOST:-drawback-web01}"
deploy_path="${DEPLOY_PATH:-/opt/nextline/app}"
rsync_command="${RSYNC:-rsync}"
dry_run=false

usage() {
  cat <<'EOF'
Usage: ./copy-code.sh [--dry-run]

Synchronize application source to drawback-web01:/opt/nextline/app.
Only managed application files are copied. Obsolete managed source files are
removed; environment files, databases, virtual environments and backups are
excluded. This script does not install dependencies or restart services.

Override DEPLOY_HOST, DEPLOY_PATH or RSYNC through environment variables.
The destination directory must already exist and be writable by the SSH user.
EOF
}

while (($#)); do
  case "$1" in
    --dry-run|-n) dry_run=true ;;
    --help|-h) usage; exit 0 ;;
    *) printf 'Unknown argument: %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

if [[ ! "$deploy_host" =~ ^[A-Za-z0-9_][A-Za-z0-9_.@-]*$ ]]; then
  printf 'DEPLOY_HOST must be an SSH host or user@host without shell characters.\n' >&2
  exit 2
fi
while [[ "$deploy_path" != "/" && "$deploy_path" == */ ]]; do
  deploy_path="${deploy_path%/}"
done
if [[ ! "$deploy_path" =~ ^/[A-Za-z0-9_./-]+$ || "$deploy_path" == "/" ||
      "$deploy_path" == *"//"* || "$deploy_path" == *"/../"* || "$deploy_path" == */.. ||
      "$deploy_path" == *"/./"* || "$deploy_path" == */. ]]; then
  printf 'DEPLOY_PATH must be an absolute non-root path without spaces, . or .. components.\n' >&2
  exit 2
fi
if ! command -v "$rsync_command" >/dev/null 2>&1; then
  printf 'rsync was not found: %s\n' "$rsync_command" >&2
  exit 1
fi

rsync_args=(-az --progress --delete-delay --itemize-changes)
if [[ "$dry_run" == true ]]; then
  rsync_args+=(--dry-run)
fi

printf 'Synchronizing %s/ to %s:%s/\n' "$project_dir" "$deploy_host" "$deploy_path"
"$rsync_command" "${rsync_args[@]}" \
  --include='/deploy/nextline.env.example' \
  --exclude='.env' \
  --exclude='.env.*' \
  --exclude='*.env' \
  --exclude='*.env.*' \
  --exclude='.git/' \
  --exclude='.venv/' \
  --exclude='venv/' \
  --exclude='__pycache__/' \
  --exclude='*.py[cod]' \
  --exclude='*.sqlite*' \
  --exclude='*.db' \
  --exclude='*.db-*' \
  --exclude='*.pem' \
  --exclude='*.key' \
  --exclude='.DS_Store' \
  --include='/src/***' \
  --include='/scripts/***' \
  --include='/deploy/***' \
  --include='/pyproject.toml' \
  --include='/docs/' \
  --include='/docs/bachs.md' \
  --include='/README.md' \
  --include='/uv.lock' \
  --include='/copy-code.sh' \
  --exclude='*' \
  "$project_dir/" "$deploy_host:$deploy_path/"

if [[ "$dry_run" == true ]]; then
  printf 'Dry run complete; no files were changed.\n'
else
  printf 'Source synchronized. Reinstall the package and restart services to apply changes.\n'
fi
