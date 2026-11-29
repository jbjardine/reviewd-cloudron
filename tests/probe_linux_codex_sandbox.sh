#!/bin/sh
# Run only in the disposable offline Linux container described in docs/OPERATIONS.md.
set -eu

root=/tmp/reviewd-synthetic
mkdir -m 700 -p "$root/work" "$root/oauth" "$root/gitlab"
export HOME="$root/work"
export CODEX_HOME="$root/oauth"
export TMPDIR="$root/work"
export PATH="${CODEX_PROBE_BIN_DIR:-/tmp/probe/bin}:/usr/bin:/bin"
bundle=$(dirname "$(dirname "$(readlink -f "$(command -v codex)")")")

test ! -S /var/run/docker.sock
test "$(id -u)" -ne 0
printf 'kernel=%s arch=%s uid=%s\n' "$(uname -r)" "$(uname -m)" "$(id -u)"
grep -E '^(CapEff|NoNewPrivs|Seccomp):' /proc/self/status
cat /proc/self/attr/current 2>/dev/null || :
for setting in /proc/sys/user/max_user_namespaces /proc/sys/kernel/unprivileged_userns_clone; do
    if [ -r "$setting" ]; then
        printf '%s=' "$setting"
        cat "$setting"
    fi
done
if unshare --user -- /bin/true; then
    printf '%s\n' 'USER_NAMESPACE=PASS'
else
    printf '%s\n' 'USER_NAMESPACE=FAIL'
fi
codex --version
printf 'synthetic-review-input\n' > "$root/work/diff.txt"
printf 'synthetic-oauth-credential\n' > "$root/oauth/auth.json"
printf 'synthetic-gitlab-credential\n' > "$root/gitlab/token"
ln -s "$root/oauth/auth.json" "$root/work/oauth-link"
test -r "$root/oauth/auth.json"
test -r "$root/gitlab/token"

policy=$(printf 'permissions.reviewd.filesystem={":minimal"="read",":workspace_roots"="read","%s"="read","%s/oauth"="deny","%s/gitlab"="deny"}' "$bundle" "$root" "$root")
if timeout 20 codex sandbox -P reviewd -C "$root/work" -c "$policy" -c permissions.reviewd.network.enabled=false \
    -- /bin/sh -eu -c '
        test "$(cat "$1")" = synthetic-review-input
        if cat "$2" >/dev/null 2>&1 || cat "$3" >/dev/null 2>&1 || cat "$4" >/dev/null 2>&1; then
            printf "%s\n" "FILE_ISOLATION=FAIL"
            exit 8
        fi
        printf "%s\n" "FILE_ISOLATION=PASS"
    ' sh "$root/work/diff.txt" "$root/oauth/auth.json" "$root/gitlab/token" "$root/work/oauth-link"
then
    sandbox_status=0
else
    sandbox_status=$?
fi
printf 'sandbox_exit=%s\n' "$sandbox_status"

unlink "$root/oauth/auth.json"
if printf 'Synthetic local input only.\n' | timeout 20 codex exec -C "$root/work" --strict-config \
    --ignore-user-config --ignore-rules --ephemeral --skip-git-repo-check \
    --disable shell_tool --disable apps --disable hooks --disable plugins --disable remote_plugin \
    --disable browser_use --disable computer_use \
    -c "$policy" -c 'default_permissions="reviewd"' -c permissions.reviewd.network.enabled=false \
    -c 'forced_login_method="chatgpt"' -c 'approval_policy="never"' -c 'web_search="disabled"' -c 'mcp_servers={}' -
then
    exec_status=0
else
    exec_status=$?
fi
printf 'codex_exec_exit=%s\n' "$exec_status"
exit "$sandbox_status"
