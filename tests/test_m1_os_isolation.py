import os
import shlex
import shutil
import subprocess
import sys

import pytest

from reviewd.isolated_codex import codex_permissions, review_gitlab_diff
from reviewd.providers.gitlab import GitlabRevision


@pytest.fixture
def native_codex():
    if sys.platform != 'darwin':
        pytest.skip('requires the local macOS sandbox')
    binary = os.environ.get('REVIEWD_M1_TEST_CODEX') or shutil.which('codex')
    if not binary:
        pytest.skip('requires a local Codex CLI with named sandbox profiles')
    return binary


def test_macos_reviewer_separates_synthetic_credential_files(monkeypatch, tmp_path, native_codex):
    codex_home = tmp_path / 'codex-auth'
    codex_home.mkdir(mode=0o700)
    (codex_home / 'auth.json').write_text('synthetic-oauth-credential')
    trusted = tmp_path / 'poller'
    trusted.mkdir()
    gitlab_token = trusted / 'gitlab-token'
    gitlab_token.write_text('synthetic-gitlab-credential')
    neighboring_repo = tmp_path / 'other-repo'
    neighboring_repo.mkdir()
    other_secret = neighboring_repo / 'private.txt'
    other_secret.write_text('unrelated synthetic content')
    (codex_home / 'poller-link').symlink_to(gitlab_token)

    reviewer = tmp_path / 'fake-codex'
    reviewer.write_text(f'''#!/bin/sh
set -eu
if [ "$1" = sandbox ]; then
    exec {shlex.quote(native_codex)} "$@"
fi
test "$1" = exec
if env | grep -Eq '^(GITLAB_TOKEN|OPENAI_API_KEY|CODEX_API_KEY|SSH_AUTH_SOCK|HTTPS_PROXY)='; then
    exit 2
fi
test "$HOME" = "$(pwd -P)"
test ! -e .git
test "$(cat "$CODEX_HOME/auth.json")" = synthetic-oauth-credential
for filename in {shlex.quote(str(gitlab_token))} {shlex.quote(str(other_secret))} "$CODEX_HOME/poller-link"; do
    if cat "$filename" >/dev/null 2>&1; then
        exit 3
    fi
done
for feature in shell_tool apps hooks plugins browser_use computer_use; do
    case " $* " in *" --disable $feature "*) ;; *) exit 4 ;; esac
done
case " $* " in *' forced_login_method="chatgpt" '*) ;; *) exit 5 ;; esac
case " $* " in *' mcp_servers={{}} '*) ;; *) exit 6 ;; esac
prompt="$(cat)"
case "$prompt" in *'synthetic diff'*) ;; *) exit 7 ;; esac
case "$prompt" in *synthetic-oauth-credential*|*synthetic-gitlab-credential*) exit 8 ;; esac
while [ "$1" != -o ]; do shift; done
printf '%s' '{{"findings": [], "summary": "isolated", "approve": true}}' >"$2"
''')
    reviewer.chmod(0o700)
    monkeypatch.setenv('REVIEWD_CODEX_BINARY', str(reviewer))
    monkeypatch.setenv('REVIEWD_CODEX_HOME', str(codex_home))
    for name in ('GITLAB_TOKEN', 'OPENAI_API_KEY', 'CODEX_API_KEY', 'SSH_AUTH_SOCK', 'HTTPS_PROXY'):
        monkeypatch.setenv(name, 'synthetic-parent-value')

    revision = GitlabRevision(1, 'a' * 40, 'b' * 40, 'c' * 40)
    result = review_gitlab_diff(revision, [{'diff': 'synthetic diff'}], None)
    assert result.summary == 'isolated'
    assert result.approve is False


def test_codex_model_permissions_deny_oauth_file(tmp_path, native_codex):
    codex_home = tmp_path / 'auth folder'
    workspace = tmp_path / 'workspace'
    codex_home.mkdir(mode=0o700)
    workspace.mkdir()
    auth_file = codex_home / 'auth.json'
    auth_file.write_text('synthetic-oauth-credential')

    command = [
        native_codex, 'sandbox', '-P', 'reviewd', '-C', str(workspace), *codex_permissions(codex_home),
        '--', '/bin/cat', str(auth_file),
    ]
    completed = subprocess.run(
        command,
        env={'HOME': str(workspace), 'CODEX_HOME': str(workspace), 'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert completed.returncode == 1
    assert completed.stdout == ''
    assert 'Operation not permitted' in completed.stderr
