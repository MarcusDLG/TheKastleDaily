#!/bin/sh
# TheKastleDaily NAS updater — single code path for cron and manual deploys.
#
# What it does, in order:
#   1. Refreshes compose.yaml from the repository main branch (validated
#      before activation; the LAN bind rewrite is applied here).
#   2. Pulls the latest published image and recreates changed containers.
#   3. Verifies the admin health endpoint and worker container state.
#
# Migrations run inside the worker container at boot, so schema changes
# apply unattended. Exits nonzero if verification fails.
set -eu

DIR=/volume1/docker/kastle
REPO_RAW=https://raw.githubusercontent.com/MarcusDLG/TheKastleDaily/main
ADMIN_PORT="${ADMIN_PORT:-8080}"

SUDO=""
if [ "$(id -u)" -ne 0 ]; then
    SUDO="sudo"
fi
COMPOSE="$SUDO /usr/local/bin/docker-compose"
DOCKER="$SUDO /usr/local/bin/docker"

log() {
    echo "$(date '+%Y-%m-%d %H:%M:%S') $1"
}

cd "$DIR"

# --- 1. compose refresh -----------------------------------------------------
tmpcompose=$(mktemp)
if curl -sf --max-time 20 "$REPO_RAW/compose.yaml" -o "$tmpcompose"; then
    # The repository publishes the admin port on loopback; the NAS serves
    # it LAN-wide per the deployment decision in DEPLOY.md.
    sed -i 's|127.0.0.1:${ADMIN_PORT:-8080}:8080|0.0.0.0:${ADMIN_PORT:-8080}:8080|' "$tmpcompose"
    if ! cmp -s "$tmpcompose" compose.yaml; then
        if $COMPOSE -f "$tmpcompose" config --quiet 2>/dev/null; then
            cp "$tmpcompose" compose.yaml
            log "compose.yaml updated from repository main"
        else
            log "ERROR: fetched compose.yaml failed validation; keeping existing file"
        fi
    fi
else
    log "WARN: compose.yaml fetch failed (offline?); continuing with existing file"
fi
rm -f "$tmpcompose"

# --- 2. pull and recreate ----------------------------------------------------
log "pulling latest image"
$COMPOSE pull
$COMPOSE --profile admin up -d
log "containers recreated"

# --- 3. verification ----------------------------------------------------------
admin_ok=0
i=0
while [ "$i" -lt 12 ]; do
    if curl -sf --max-time 3 "http://localhost:${ADMIN_PORT}/healthz" >/dev/null 2>&1; then
        admin_ok=1
        break
    fi
    i=$((i + 1))
    sleep 5
done

worker_state=$($DOCKER inspect -f '{{.State.Status}}' kastle-daily-worker-1 2>/dev/null || echo missing)

if [ "$admin_ok" -eq 1 ] && [ "$worker_state" = "running" ]; then
    log "OK: admin healthz 200, worker running"
    exit 0
fi
log "FAIL: admin_ok=$admin_ok worker=$worker_state"
exit 1
