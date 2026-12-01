#!/bin/sh
# TheKastleDaily NAS backup — consistent snapshot of pipeline state.
#
# Copies the live SQLite database using sqlite's online backup API (safe
# against concurrent writer activity — never a raw file copy of a live
# database) plus a tar stream of the rendered editions, into
# /volume1/NetBackup/kastle/ with 7-day rolling retention.
#
# Runs unprivileged: every privileged operation goes through the
# NOPASSWD-scoped docker/docker-compose sudoers entries, and the
# destination share is world-writable.
set -eu

DEST=/volume1/NetBackup/kastle
KEEP_DAYS=7
STAMP=$(date '+%Y%m%d-%H%M%S')
WORKER=kastle-daily-worker-1

SUDO=""
if [ "$(id -u)" -ne 0 ]; then
    SUDO="sudo"
fi
DOCKER="$SUDO /usr/local/bin/docker"

log() {
    echo "$(date '+%Y-%m-%d %H:%M:%S') $1"
}

mkdir -p "$DEST"

# --- database -------------------------------------------------------------
# Online backup into the worker's tmpfs (the db is ~3 MB against a 64 MB
# tmpfs), streamed out through the daemon, then removed.
$DOCKER exec "$WORKER" python -c "
import sqlite3
src = sqlite3.connect('/data/kastle.db')
dst = sqlite3.connect('/tmp/kastle-backup.db')
src.backup(dst)
dst.close()
src.close()
"
# Streamed through stdout rather than docker cp: cp resolves container
# paths through a filesystem view that does not honor tmpfs mounts on
# Synology's docker build, and reports the file missing while it exists.
$DOCKER exec "$WORKER" cat /tmp/kastle-backup.db > "$DEST/kastle-$STAMP.db"
$DOCKER exec "$WORKER" rm -f /tmp/kastle-backup.db
log "database snapshot: kastle-$STAMP.db"

# --- editions ---------------------------------------------------------------
# Streamed tar — nothing staged inside the container.
$DOCKER exec "$WORKER" tar -czf- -C /data editions > "$DEST/editions-$STAMP.tar.gz"
log "editions archive: editions-$STAMP.tar.gz"

# --- retention ----------------------------------------------------------------
find "$DEST" -name 'kastle-*.db' -mtime +$KEEP_DAYS -delete
find "$DEST" -name 'editions-*.tar.gz' -mtime +$KEEP_DAYS -delete
log "retention applied ($KEEP_DAYS days); backup complete"
