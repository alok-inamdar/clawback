#!/usr/bin/env bash
# Copy recorded demo data from this Mac to the server: the local control database plus the
# fixtures, manifests and captured proof artifacts that the recorded runs reference.
# Run after deploy.sh and `make migrate` on the server. Never prints secrets and touches only
# ClawBack's own control database and private state subdirectories.
set -euo pipefail

SSH_TARGET="${CLAWBACK_DEPLOY_TARGET:-oracle-cloud}"
REMOTE_CURRENT="${CLAWBACK_REMOTE_CURRENT:-/srv/clawback/current}"
REMOTE_STATE_DIR="${CLAWBACK_REMOTE_STATE_DIR:-/var/lib/clawback/state}"
REMOTE_OWNER="${CLAWBACK_REMOTE_OWNER:-clawback}"
REMOTE_ENV_FILE="${CLAWBACK_REMOTE_ENV_FILE:-/etc/clawback/clawback.env}"
LOCAL_STATE_DIR="${CLAWBACK_STATE_DIR:-$HOME/.local/state/clawback}"
LOCAL_DATABASE_URL="${CLAWBACK_LOCAL_DATABASE_URL:-postgresql://clawback:clawback_local_dev@127.0.0.1:55432/clawback}"

FORCE=0
for arg in "$@"; do
  case "$arg" in
    --force) FORCE=1 ;;
    *)
      echo "Unknown argument: $arg (only --force is supported)" >&2
      exit 2
      ;;
  esac
done

for dir in fixtures manifests artifacts; do
  if [ ! -d "$LOCAL_STATE_DIR/$dir" ]; then
    echo "Missing local demo data directory: $LOCAL_STATE_DIR/$dir" >&2
    exit 1
  fi
done

check_inner="set -a; . '$REMOTE_ENV_FILE'; set +a; cd '$REMOTE_CURRENT' && docker compose -f compose.yaml exec -T control-db psql -U clawback -d clawback -Atc 'SELECT count(*) FROM runs'"
printf -v remote_check 'sudo -u %q bash -lc %q' "$REMOTE_OWNER" "$check_inner"
if ! existing_runs="$(ssh "$SSH_TARGET" "$remote_check")"; then
  echo "Could not query the server control database for existing runs." >&2
  exit 1
fi
existing_runs="$(printf '%s' "$existing_runs" | tr -d '[:space:]')"
if [[ ! "$existing_runs" =~ ^[0-9]+$ ]]; then
  echo "Could not read the server run count; refusing to restore." >&2
  exit 1
fi
if [ "$existing_runs" -gt 0 ] && [ "$FORCE" -ne 1 ]; then
  echo "Server control database already has $existing_runs run(s); refusing to overwrite. Pass --force to replace." >&2
  exit 1
fi

workdir="$(mktemp -d "${TMPDIR:-/tmp}/clawback-demo.XXXXXX")"
chmod 700 "$workdir"
dump_file="$workdir/control.dump"
cleanup() {
  rm -f "$dump_file"
  rmdir "$workdir" 2>/dev/null || true
}
trap cleanup EXIT

echo "Dumping the local control database..."
pg_dump --no-owner --no-privileges --clean --if-exists --file "$dump_file" "$LOCAL_DATABASE_URL"

echo "Restoring the control database on the server..."
restore_inner="set -a; . '$REMOTE_ENV_FILE'; set +a; cd '$REMOTE_CURRENT' && docker compose -f compose.yaml exec -T control-db psql -U clawback -d clawback --set ON_ERROR_STOP=1 --single-transaction"
printf -v remote_restore 'sudo -u %q bash -lc %q' "$REMOTE_OWNER" "$restore_inner"
ssh "$SSH_TARGET" "$remote_restore" < "$dump_file"

echo "Preparing private state directories on the server..."
ssh "$SSH_TARGET" "sudo install -d -m 700 -o '$REMOTE_OWNER' -g '$REMOTE_OWNER' '$REMOTE_STATE_DIR/fixtures' '$REMOTE_STATE_DIR/manifests' '$REMOTE_STATE_DIR/artifacts'"

for dir in fixtures manifests artifacts; do
  echo "Copying $dir..."
  rsync -az --rsync-path="sudo rsync" \
    "$LOCAL_STATE_DIR/$dir/" "$SSH_TARGET:$REMOTE_STATE_DIR/$dir/"
done

ssh "$SSH_TARGET" "sudo chown -R '$REMOTE_OWNER':'$REMOTE_OWNER' '$REMOTE_STATE_DIR/fixtures' '$REMOTE_STATE_DIR/manifests' '$REMOTE_STATE_DIR/artifacts'"
echo "Demo data migrated. Restart the controller if it was already running: sudo systemctl restart clawback"
