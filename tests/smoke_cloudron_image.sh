#!/bin/sh
set -eu

image=${1:?Usage: sh tests/smoke_cloudron_image.sh IMAGE [REPLACEMENT_IMAGE]}
replacement=${2:-$image}
test_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
codex_version=$(sed -n 's/^CODEX_VERSION=//p' "$test_dir/../cloudron/install-codex.sh")
fixture_vault='{
    "auth_mode": "chatgpt",
    "tokens": {
        "access_token": "synthetic-access",
        "refresh_token": "synthetic-refresh",
        "id_token": "synthetic-id",
        "oauth_provenance": {"issuer": "https://auth.openai.com"}
    }
}'
volume=$(docker volume create)
container=
cleanup() {
    if [ -n "$container" ]; then
        docker rm -f "$container" >/dev/null
    fi
    docker volume rm "$volume" >/dev/null
}
trap cleanup EXIT

start() {
    container=$(docker run -d --pull=never --network=none --ipc=none --read-only \
        --cap-drop=ALL --cap-add=CHOWN --cap-add=SETUID --cap-add=SETGID \
        --cap-add=DAC_OVERRIDE --cap-add=FOWNER --cap-add=KILL \
        --security-opt=no-new-privileges --pids-limit=64 --memory=512m \
        --tmpfs /tmp:rw,nosuid,nodev,size=32m,mode=1777 \
        --tmpfs /run:rw,nosuid,nodev,size=8m,mode=755 \
        --env CLOUDRON_PROXY_AUTH=1 --env CLOUDRON_PROXY_IP=127.0.0.1 \
        --env CLOUDRON_APP_ORIGIN=https://reviewd.example.org \
        --env CLOUDRON_SCIM_ORIGIN=http://127.0.0.1:3007 --env CLOUDRON_SCIM_TOKEN=synthetic-scim \
        --mount "type=volume,src=$volume,dst=/app/data" "$1")
    for delay in 1 2 3 4 5; do
        if docker exec --user 65534:65534 "$container" /usr/local/bin/python -I -c \
            'from urllib.request import urlopen; assert urlopen("http://127.0.0.1:8080/health", timeout=1).read() == b"ok\n"' 2>/dev/null
        then
            docker exec --user 65534:65534 "$container" /usr/local/bin/python -I -c '
import json
from pathlib import Path
manifest = json.loads(Path("/app/code/CloudronManifest.json").read_text())
print("CLOUDRON_APP_VERSION=" + manifest["version"])
'
            return
        fi
        sleep 1
    done
    docker logs "$container"
    return 1
}

start "$image"
docker exec "$container" /bin/sh -ec '
    test "$(stat -c %a:%u:%g /app/data/config/config.yaml)" = 600:10001:10001
    test ! -e /app/data/worker
    test "$(stat -c %a:%u:%g /app/data/state/state.db)" = 600:10001:10001
    test "$(stat -c %a:%u:%g /app/data/codex)" = 700:10002:10002
    test ! -e /app/data/codex/auth.json
    test ! -S /run/reviewd-codex/review.sock
    test ! -e /app/code/run-poller.py
    test -r /app/code/probe_linux_codex_sandbox.sh
    grep "^operator_only: true$" /app/data/config/config.yaml
    PYTHONPATH=/app/code/reviewd/src /app/code/reviewd/.venv/bin/python -B -c "
from pathlib import Path
from reviewd.config import load_global_config
config = load_global_config(Path(\"/app/data/config/config.yaml\"))
assert config.operator_only and config.cli.value == \"codex\" and config.repos == []
assert not config.auto_approve.enabled and config.max_concurrent_reviews == 1
"
    printf "# synthetic operator edit\n" >> /app/data/config/config.yaml
    printf "pilot:\n  enabled: true\n  host: 127.0.0.1\n" >> /app/data/config/config.yaml
    mkdir -m 0700 /app/data/worker
    printf "%s\n" "synthetic-client-key" > /app/data/worker/id_ed25519
    printf "%s\n" "synthetic-known-hosts" > /app/data/worker/known_hosts
    printf "%s\n" "$1" > /app/data/codex/auth.json
    mkdir -p /app/data/codex/skills/.system
    printf "%s\n" "synthetic bundled skill" > /app/data/codex/skills/.system/sample.md
    chown -R 808:808 /app/data/codex/skills
    /usr/local/bin/python -c "import sqlite3; db = sqlite3.connect(\"/app/data/state/state.db\"); db.execute(\"CREATE TABLE test_persistence (marker INTEGER)\"); db.execute(\"INSERT INTO test_persistence VALUES (432)\"); db.commit()"
    # Simulate ownership and permissions that a restore might assign.
    chown 0:0 /app/data/config /app/data/state /app/data/worker /app/data/state/state.db /app/data/codex
    chmod 0644 /app/data/config/config.yaml /app/data/worker/id_ed25519 /app/data/state/state.db /app/data/codex/auth.json
' sh "$fixture_vault"
docker stop --timeout 5 "$container" >/dev/null
test "$(docker inspect --format '{{.State.ExitCode}}' "$container")" -eq 0
docker rm "$container" >/dev/null
container=
start "$replacement"

docker exec "$container" /bin/sh -ec '
    status_pid=
    for pid in $(cat /proc/1/task/1/children); do
        if grep -Fq /app/code/status.py "/proc/$pid/cmdline" 2>/dev/null; then
            test -z "$status_pid"
            status_pid=$pid
        fi
    done
    test -n "$status_pid"
    awk "/^Uid:/{if (\$2 != 65534) exit 1}
         /^CapEff:/{if (\$2 != \"0000000000000000\") exit 1}
         /^NoNewPrivs:/{if (\$2 != 1) exit 1}
         /^Seccomp:/{if (\$2 != 2) exit 1}" "/proc/$status_pid/status"
    test "$(stat -c %a:%u:%g /app/data/config/config.yaml)" = 600:10001:10001
    test "$(stat -c %a:%u:%g /app/data/worker/id_ed25519)" = 600:10001:10001
    test "$(stat -c %a:%u:%g /app/data/worker/known_hosts)" = 600:10001:10001
    test "$(stat -c %a:%u:%g /app/data/state/state.db)" = 600:10001:10001
    test "$(stat -c %a:%u:%g /app/data/codex/auth.json)" = 600:10002:10002
    test "$(stat -c %a:%u:%g /app/data/codex/skills/.system)" = 700:10002:10002
    test "$(stat -c %a:%u:%g /app/data/codex/skills/.system/sample.md)" = 600:10002:10002
    test ! -S /run/reviewd-codex/review.sock
'
docker exec --user 10001:10001 "$container" /bin/sh -ec '
    grep -q "^# synthetic operator edit$" /app/data/config/config.yaml
    grep -q "^synthetic-client-key$" /app/data/worker/id_ed25519
    grep -q "^synthetic-known-hosts$" /app/data/worker/known_hosts
    test ! -r /app/data/codex/auth.json
    /usr/local/bin/python -c "import sqlite3; db = sqlite3.connect(\"/app/data/state/state.db\"); assert db.execute(\"SELECT marker FROM test_persistence\").fetchone() == (432,)"
    snapshot=$(mktemp -d)
    sqlite3 -cmd ".timeout 120000" /app/data/state/state.db "VACUUM INTO \"$snapshot/state.db\""
    test "$(sqlite3 "$snapshot/state.db" "SELECT marker FROM test_persistence")" = 432
'
docker exec --user 10002:10002 "$container" /bin/sh -ec '
    test "$(cat /app/data/codex/auth.json)" = "$1"
    /usr/bin/env -i PATH=/usr/bin:/bin PYTHONPATH=/app/code/reviewd/src \
        /app/code/reviewd/.venv/bin/python -P -B -c "from reviewd.cloudron_codex import require_chatgpt_auth; require_chatgpt_auth()"
    test ! -r /app/data/config/config.yaml
    test ! -r /app/data/state/state.db
' sh "$fixture_vault"
docker exec --user 65534:65534 "$container" /bin/sh -ec '
    probe_home=$(mktemp -d)
    test "$(env -i PATH=/usr/bin:/bin HOME="$probe_home" CODEX_HOME="$probe_home" /app/code/codex/bin/codex --version)" = "codex-cli $1"
    test ! -r /app/data/config/config.yaml
    test ! -r /app/data/worker/id_ed25519
    test ! -r /app/data/state/state.db
' sh "$codex_version"
docker exec -i "$container" /usr/local/bin/python -I - < "$test_dir/smoke_operator_web.py"
docker exec -i --user 10001:10001 --env PYTHONPATH=/app/code/reviewd/src "$container" \
    /app/code/reviewd/.venv/bin/python -P -B - < "$test_dir/smoke_shared_gitlab.py"

# A locally enrolled fixture runs across restarts. The restore hook must
# disarm the saved selection without removing the vault or database.
docker exec -i "$container" /bin/sh -ec '
    cat > /app/data/config/config.yaml
    printf "fixture\n" > /app/data/poll-repository
    chmod 0600 /app/data/poll-repository
' <<'YAML'
operator_only: true
cli: codex
gitlab:
  url: https://127.0.0.1:9
  token: synthetic-gitlab-token
repos:
  - name: fixture
    path: /app/data/fixture
    provider: gitlab
    repo_slug: team/synthetic
    gitlab_project_id: 1
  - name: second
    path: /app/data/second
    provider: gitlab
    repo_slug: team/second
    gitlab_project_id: 2
  - name: third
    path: /app/data/third
    provider: gitlab
    repo_slug: team/third
    gitlab_project_id: 3
YAML
for scope in fixture subset '*'; do
    docker exec "$container" /bin/sh -ec '
        if [ "$1" = subset ]; then
            printf "%s\n" fixture third > /app/data/poll-repository
        else
            printf "%s\n" "$1" > /app/data/poll-repository
        fi
    ' sh "$scope"
    docker restart --timeout 10 "$container" >/dev/null
    for attempt in 1 2 3 4 5; do
        if docker exec "$container" test -f /app/data/state/reviewd.pid; then break; fi
        sleep 1
    done
    docker exec "$container" /bin/sh -ec '
        test -S /run/reviewd-codex/review.sock
        test -f /app/data/state/reviewd.pid
        worker=$(cat /app/data/state/reviewd.pid)
        awk "/^Uid:/{if (\$2 != 10001) exit 1}" "/proc/$worker/status"
        if [ "$1" = "*" ]; then
            tr "\000" "\n" < "/proc/$worker/cmdline" | grep -Fxq -- --all-enrolled
        elif [ "$1" = subset ]; then
            args=$(tr "\000" "\n" < "/proc/$worker/cmdline")
            printf "%s\n" "$args" | grep -Fxq -- fixture
            printf "%s\n" "$args" | grep -Fxq -- third
            if printf "%s\n" "$args" | grep -Fxq -- second; then exit 1; fi
        else
            tr "\000" "\n" < "/proc/$worker/cmdline" | grep -Fxq -- "$1"
        fi
    ' sh "$scope"
done
docker stop --timeout 10 "$container" >/dev/null
test "$(docker inspect --format '{{.State.ExitCode}}' "$container")" -eq 0
docker rm "$container" >/dev/null
container=
docker run --rm --pull=never --network=none --read-only \
    --mount "type=volume,src=$volume,dst=/app/data" --entrypoint /usr/local/bin/python "$replacement" -I -c '
import json, subprocess
from pathlib import Path
manifest = json.loads(Path("/app/code/CloudronManifest.json").read_text())
subprocess.run(["/bin/sh", "-ec", manifest["restoreCommand"]], check=True)
'
start "$replacement"
docker exec "$container" /bin/sh -ec '
    test ! -e /app/data/poll-repository
    test -f /app/data/restore-needs-check
    test ! -S /run/reviewd-codex/review.sock
    test -f /app/data/codex/auth.json
    test "$(sqlite3 /app/data/state/state.db "SELECT marker FROM test_persistence")" = 432
'
printf '%s\n' 'CLOUDRON_CONTAINER_SMOKE=PASS'
