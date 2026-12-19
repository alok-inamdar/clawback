#!/usr/bin/env bash
# Deploy ClawBack from this checkout to the server's /srv/clawback/current.
# Touches only ClawBack's own directory and service; never modifies other apps.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

SSH_TARGET="${CLAWBACK_DEPLOY_TARGET:-oracle-cloud}"
REMOTE_DIR="${CLAWBACK_REMOTE_DIR:-/srv/clawback/current}"
REMOTE_PYTHON="${CLAWBACK_REMOTE_PYTHON:-/var/lib/clawback/.local/share/uv/python/cpython-3.12-linux-aarch64-gnu/bin/python3.12}"
REMOTE_ENV_FILE="${CLAWBACK_REMOTE_ENV_FILE:-/etc/clawback/clawback.env}"
REMOTE_USER="${CLAWBACK_REMOTE_USER:-clawback}"

echo "Checking for secret-like files in the working tree..."
secret_hits="$(
  find . \
    \( -path './.git' -o -path './.venv' -o -path './.tools' -o -path './.openclaw' -o -path './web/node_modules' \
       -o -path './node_modules' -o -path './.mypy_cache' -o -path './.ruff_cache' -o -path './.pytest_cache' \
       -o -path './var' -o -path './state' -o -path './artifacts' \) -prune -o \
    -type f \( -name '.env' -o \( -name '.env.*' ! -name '*.example' \) -o -name '*.pem' -o -name '*.key' \
      -o -name '*-token' -o -name 'id_rsa*' -o -name 'id_ed25519*' \) -print
)"
if [ -n "$secret_hits" ]; then
  echo "Refusing to deploy: secret-like files were found in the working tree." >&2
  exit 1
fi

echo "Building the dashboard locally..."
npm --prefix web run build

echo "Syncing the repository to $SSH_TARGET:$REMOTE_DIR ..."
# The server directory is owned by the clawback system user; the SSH user has passwordless sudo.
# web/dist/ is built above and is intentionally included (none of the excludes below match it).
rsync -az --delete \
  --rsync-path="sudo rsync" \
  --exclude '.venv/' \
  --exclude '.git/' \
  --exclude '.tools/' \
  --exclude '.openclaw/' \
  --exclude 'web/node_modules/' \
  --exclude 'node_modules/' \
  --exclude '.env' \
  --exclude '.env.*' \
  --exclude '__pycache__/' \
  --exclude 'tests/' \
  --exclude '*.egg-info/' \
  --exclude '.mypy_cache/' \
  --exclude '.ruff_cache/' \
  --exclude '.pytest_cache/' \
  --exclude 'PLAN-*.md' \
  --exclude '*.log' \
  --exclude 'secrets/' \
  --exclude 'var/' \
  --exclude 'artifacts/' \
  --exclude 'state/' \
  ./ "$SSH_TARGET:$REMOTE_DIR/"
# macOS openrsync has no --chown; fix ownership on the server instead.
ssh "$SSH_TARGET" "sudo chown -R '$REMOTE_USER':'$REMOTE_USER' '$REMOTE_DIR'"

echo "Installing, migrating, building the app image and restarting ClawBack on the server..."
# REMOTE_PYTHON should point at the uv-installed Python 3.12 interpreter on the server.
# Remote steps run as the clawback user with the server env loaded; env values are never echoed.
remote_inner="set -a; . '$REMOTE_ENV_FILE'; set +a; cd '$REMOTE_DIR' && make setup-server PYTHON='$REMOTE_PYTHON' && make control-db-up && make migrate && make app-image"
printf -v remote_setup 'sudo -u %q bash -lc %q' "$REMOTE_USER" "$remote_inner"
ssh "$SSH_TARGET" "$remote_setup"
ssh "$SSH_TARGET" "sudo systemctl restart clawback"

echo "Waiting for the ClawBack health endpoint..."
if ! ssh "$SSH_TARGET" 'for attempt in $(seq 1 60); do curl -fsS http://127.0.0.1:8765/api/health >/dev/null 2>&1 && exit 0; sleep 1; done; exit 1'; then
  echo "Deploy failed: ClawBack did not become healthy within 60 seconds." >&2
  exit 1
fi

echo "Deployed. Other apps on the server were not touched."
