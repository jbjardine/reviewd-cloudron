#!/bin/sh
set -eu
umask 077

poller=10001
codex=10002

private_dir() {
    test ! -L "$1"
    install -d -m 0700 -o "$2" -g "$2" "$1"
}

private_file() {
    test ! -L "$1"
    if [ -e "$1" ]; then
        test -f "$1"
        test "$(stat -c %h "$1")" -eq 1
        chown "$2:$2" "$1"
        chmod 0600 "$1"
    fi
}

test -d /app/data
test ! -L /app/data
chown 0:0 /app/data
chmod 0755 /app/data
private_dir /app/data/config "$poller"
private_dir /app/data/state "$poller"
private_dir /app/data/codex "$codex"
private_file /app/data/codex/auth.json "$codex"
# Cloudron can restore nested files under its backup UID. Only visit this vault's
# filesystem and leave symbolic links and multiply linked files alone.
find /app/data/codex -xdev -mindepth 1 -type d \
    -exec chown --no-dereference "$codex:$codex" {} + -exec chmod u+rwx,go-rwx {} +
find /app/data/codex -xdev -mindepth 1 -type f -links 1 \
    -exec chown --no-dereference "$codex:$codex" {} + -exec chmod u+rw,go-rwx {} +

config=/app/data/config/config.yaml
private_file "$config" "$poller"
if [ ! -e "$config" ]; then
    install -m 0600 -o "$poller" -g "$poller" /app/code/config.example.yaml "$config"
fi
if [ -e /app/data/worker ] || [ -L /app/data/worker ]; then
    # Preserve private data from the earlier qualification image.
    private_dir /app/data/worker "$poller"
    private_file /app/data/worker/id_ed25519 "$poller"
    private_file /app/data/worker/known_hosts "$poller"
fi
for file in state.db state.db-shm state.db-wal state.db-journal; do
    private_file "/app/data/state/$file" "$poller"
done

# Cloudron's SQLite backup requires the database file to exist.
/usr/bin/setpriv --reuid="$poller" --regid="$poller" --clear-groups --no-new-privs \
    /usr/bin/env -i PATH=/usr/bin:/bin PYTHONPATH=/app/code/reviewd/src \
    /app/code/reviewd/.venv/bin/python -B -c \
    'from reviewd.state import StateDB; StateDB("/app/data/state/state.db").conn.close()'
/usr/bin/setpriv --reuid="$poller" --regid="$poller" --clear-groups --no-new-privs \
    /usr/bin/env -i PATH=/usr/bin:/bin PYTHONPATH=/app/code/reviewd/src \
    /app/code/reviewd/.venv/bin/python -P -B /app/code/settings.py boot

exec /usr/bin/setpriv --no-new-privs /usr/local/bin/python -I -B /app/code/service.py
