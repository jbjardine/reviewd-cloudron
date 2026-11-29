"""Qualify device login, reactive and automatic refresh, and Reviewd over TLS loopback."""

import base64
import ctypes
import fcntl
import http.server
import json
import os
import shlex
import socket
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urlsplit

import httpx

from reviewd.cloudron_codex import CODEX_BINARY, CODEX_HOME, CODEX_UID, OAUTH_ISSUER, POLLER_UID, SOCKET
from reviewd.cloudron_context import ApprovedJob, ContextError, GitLabContext, serve_context
from reviewd.providers.gitlab import GitlabReviewUnavailableError, GitlabRevision

MODEL = "gpt-6.2-sol"
RESULT = "synthetic-review-text"
UNDECLARED_SHELL_CALL = "synthetic-undeclared-shell"
ACCESS_TOKEN = "synthetic-initial-access-token"
REFRESH_TOKEN = "synthetic-initial-refresh-token"
ROTATED_ACCESS = "synthetic-rotated-access-token"
ROTATED_REFRESH = "synthetic-rotated-refresh-token"
PROACTIVE_REFRESH = "synthetic-near-expiry-refresh-token"
PROACTIVE_NEW_ACCESS = "synthetic-proactively-renewed-access-token"
PROACTIVE_NEW_REFRESH = "synthetic-proactively-renewed-refresh-token"
ACCOUNT_ID = "test-account"
FIXTURES = Path("/tmp")
ENV = {"PATH": "/usr/bin:/bin", "PYTHONPATH": "/app/code/reviewd/src"}
GITLAB_TOKEN = "synthetic-gitlab-test-token"
GITLAB_CONFIG = Path("/app/data/config/config.yaml")
STATE_DB = Path("/app/data/state/state.db")
MR = "/api/v4/projects/22/merge_requests/42"
PROJECT = "/api/v4/projects/22"
JOB = "/api/v4/projects/93/jobs/77"
CI_SHA = "e" * 40
CI_NAME = "review-tests"
CONTEXT_PATH = "pkg/helper.py"
CONTEXT_CODE = "def helper(): return 'synthetic-context-marker'\n"
DIFF = "@@ -1 +1 @@\n-before\n+synthetic-line-after\n"
REV = {
    "id": 123, "base_commit_sha": "a" * 40, "start_commit_sha": "b" * 40,
    "head_commit_sha": "c" * 40, "state": "collected", "real_size": "1",
}
RESULT_JSON = {
    "overview": RESULT, "findings": [], "summary": RESULT,
    "tests_passed": True, "approve": True, "approve_reason": "Synthetic ignored recommendation",
}
QUALIFY = "/app/code/reviewd-qualify"

# Launch the shipped supervisor, substituting only the two trusted fixture commands.
QUALIFICATION_DRIVER = """
import runpy
import sys

fixture_runner, origin, repo, *options = sys.argv[1:]
main = runpy.run_path("/app/code/reviewd-qualify")["main"]
settings = main.__globals__
settings["RUNNER_COMMAND"] = [sys.executable, "-P", "-B", "-c", fixture_runner]
settings["CHECK_AUTH"] = [
    sys.executable, "-P", "-B", "-c",
    "import reviewd.cloudron_codex as runner; "
    f"runner.OAUTH_ISSUER = {origin!r}; runner.require_chatgpt_auth()",
]
settings["REVIEW_COMMAND"] = [
    sys.executable, "-P", "-B", "-c",
    '''
import runpy
import ssl
from unittest.mock import patch
import httpx

client = httpx.Client
context = ssl.create_default_context(cafile="/tmp/ca.pem")
with patch("reviewd.providers.gitlab.httpx.Client", side_effect=lambda **options: client(verify=context, **options)):
    runpy.run_path("/app/code/reviewd-qualify", run_name="__main__")
''',
]
sys.argv = ["/app/code/reviewd-qualify", *options, repo, "42"]
raise SystemExit(main())
"""


def event(kind, **fields):
    return ("data: " + json.dumps({"type": kind, **fields}) + "\n\n").encode()


def decode_zstd(raw):
    zstd = ctypes.CDLL("libzstd.so.1")
    zstd.ZSTD_decompress.argtypes = [
        ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t,
    ]
    zstd.ZSTD_decompress.restype = ctypes.c_size_t
    decoded = ctypes.create_string_buffer(1024 * 1024)
    size = zstd.ZSTD_decompress(decoded, len(decoded), raw, len(raw))
    if size >= len(decoded):
        raise ValueError("Invalid or oversized fixture request")
    return decoded.raw[:size]


class FixtureChatGPT(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def respond(self, body, content_type="application/json", status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = unquote(urlsplit(self.path).path)
        if path.startswith("/api/v4/"):
            self.gitlab(path)
            return
        self.server.chatgpt_requests += 1
        if self.headers.get("Upgrade"):
            self.respond(b"{}", status=426)
        elif self.path.endswith("/wham/accounts/check"):
            self.respond(json.dumps({"accounts": [{
                "id": ACCOUNT_ID,
                "workspace_backend_origin": "NO_CONSTRAINT",
                "account_routing_override": "NO_CONSTRAINT",
            }]}).encode())
        else:
            self.respond(self.server.catalog)

    def do_POST(self):
        if self.path.startswith("/api/v4/"):
            self.server.gitlab_writes.append(("POST", self.path))
            if self.path != f"{JOB}/play" or not self.server.context_mode:
                self.respond(b"{}", status=403)
                return
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.headers.get("Authorization") != f"Bearer {GITLAB_TOKEN}" or self.server.job_input is not None:
                self.respond(b"{}", status=403)
                return
            self.server.job_input = body
            self.respond(b'{"id":77}')
            return
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path.startswith(("/api/accounts/deviceauth/", "/oauth/")):
            self.oauth(raw)
            return
        self.server.chatgpt_requests += 1
        if self.headers.get("Content-Encoding") == "zstd":
            raw = decode_zstd(raw)
        request = json.loads(raw)
        if not self.path.endswith("/responses"):
            self.respond(b"{}")
            return
        review_input = request.get("input", [])
        tool_specs = list(request.get("tools", []))
        for item in review_input:
            if item.get("type") == "additional_tools":
                tool_specs.extend(item["tools"])
        tools = [(entry.get("type"), entry.get("name"), tuple(child["name"] for child in entry.get("tools", [])))
                 for entry in tool_specs]
        bearer = self.headers.get("Authorization")
        stage = {
            f"Bearer {ACCESS_TOKEN}": "initial",
            f"Bearer {ROTATED_ACCESS}": "rotated",
            f"Bearer {PROACTIVE_NEW_ACCESS}": "proactively-renewed",
        }.get(bearer)
        contents = json.dumps(review_input, ensure_ascii=False)
        diff_bound = all(marker in contents for marker in ("synthetic-line-after", "new.py", "c" * 40))
        secrets_absent = "/mcp/" not in contents and all(
            token not in contents for token in (
                GITLAB_TOKEN, ACCESS_TOKEN, REFRESH_TOKEN, ROTATED_ACCESS, ROTATED_REFRESH,
                PROACTIVE_REFRESH, PROACTIVE_NEW_ACCESS, PROACTIVE_NEW_REFRESH,
            )
        )
        self.server.observed.append((self.path, tools, stage, diff_bound, secrets_absent))
        if stage == "initial":
            self.respond(b'{"error":{"message":"Synthetic access token expired"}}', status=401)
            return
        if stage != ("proactively-renewed" if self.server.context_mode else "rotated"):
            self.respond(b"{}", status=403)
            return
        if self.server.context_mode:
            self.handle_context_turn(review_input, tools)
            return
        if not self.server.shell_call_sent:
            self.server.shell_call_sent = True
            self.respond_turn("resp_undeclared_shell", {
                "type": "function_call",
                "call_id": UNDECLARED_SHELL_CALL,
                "name": "exec_command",
                "arguments": json.dumps({"cmd": "echo synthetic-shell-must-stay-disabled"}),
            })
            return
        shell_outputs = [
            item.get("output") for item in review_input
            if item.get("type") == "function_call_output" and item.get("call_id") == UNDECLARED_SHELL_CALL
        ]
        if shell_outputs != ["unsupported call: exec_command"] or self.server.shell_call_rejected:
            self.respond(b'{"error":{"message":"Expected the CLI to reject the undeclared shell call"}}', status=400)
            return
        self.server.shell_call_rejected = True
        self.respond_result()

    def respond_result(self):
        self.respond_turn("resp_test", {
            "id": "msg_test", "type": "message", "role": "assistant",
            "status": "completed", "phase": "final_answer",
            "content": [{"type": "output_text", "text": json.dumps(RESULT_JSON), "annotations": []}],
        })

    def handle_context_turn(self, review_input, tools):
        expected = {
            ("namespace", "functions", ("list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource")),
            ("namespace", "mcp__review_context", ("list_files", "read_file", "run_tests", "test_report", "test_status")),
        }
        cases = [
            ("list_files", {"path": "pkg"}, CONTEXT_PATH),
            ("read_file", {"path": CONTEXT_PATH}, CONTEXT_CODE.strip()),
            ("read_file", {"path": "../outside-fixture"}, "Review tool request was refused"),
            ("run_tests", {"job_id": 12345}, "Review tool request was refused"),
            ("run_tests", {}, '"status": "pending"'),
            ("run_tests", {}, "Review tool request was refused"),
            ("test_status", {}, '"status": "success"'),
            ("test_report", {}, '"failed": 1'),
        ]
        step = self.server.context_steps
        if set(tools) != expected:
            self.respond(b'{"error":{"message":"Unexpected advertised review tools"}}', status=400)
            return
        if step:
            outputs = [item.get("output") for item in review_input
                       if item.get("call_id") == f"context_{step - 1}" and item.get("type") == "function_call_output"]
            # The output can be a string or a text content array.
            if len(outputs) != 1 or cases[step - 1][2] not in str(outputs[0]):
                self.respond(b'{"error":{"message":"Unexpected context tool output"}}', status=400)
                return
        if step == len(cases):
            self.respond_result()
            return
        name, args, _ = cases[step]
        self.server.context_steps += 1
        self.respond_turn(f"resp_context_{step}", {
            "type": "function_call", "call_id": f"context_{step}", "namespace": "mcp__review_context",
            "name": name, "arguments": json.dumps(args),
        })

    def respond_turn(self, response_id, item):
        response = {
            "id": response_id, "status": "completed", "model": MODEL, "output": [item],
            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
        }
        self.respond(
            event("response.created", response={"id": response_id})
            + event("response.output_item.done", output_index=0, item=item)
            + event("response.completed", response=response),
            "text/event-stream",
        )

    def oauth(self, raw):
        if self.path == "/api/accounts/deviceauth/usercode":
            self.server.oauth_events.append("device-code")
            response = {"device_auth_id": "fixture-device", "user_code": "TEST-CODE", "interval": "0"}
        elif self.path == "/api/accounts/deviceauth/token":
            self.server.oauth_events.append("device-poll")
            response = {
                "authorization_code": "fixture-authorization",
                "code_challenge": "fixture-challenge",
                "code_verifier": "fixture-verifier",
            }
        elif self.path == "/oauth/token":
            if self.headers.get("Content-Type", "").startswith("application/json"):
                fields = json.loads(raw)
            else:
                fields = {key: values[0] for key, values in parse_qs(raw.decode()).items()}
            if fields.get("grant_type") == "authorization_code" and fields.get("code") == "fixture-authorization":
                self.server.oauth_events.append("exchange")
                response = {"id_token": fixture_token(), "access_token": ACCESS_TOKEN, "refresh_token": REFRESH_TOKEN}
            elif fields.get("grant_type") == "refresh_token" and fields.get("refresh_token") == REFRESH_TOKEN:
                self.server.oauth_events.append("refresh")
                response = {
                    "id_token": fixture_token(), "access_token": ROTATED_ACCESS, "refresh_token": ROTATED_REFRESH,
                }
            elif fields.get("grant_type") == "refresh_token" and fields.get("refresh_token") == PROACTIVE_REFRESH:
                self.server.oauth_events.append("proactive-refresh")
                assert not self.server.observed, "Codex sent a model request before automatic refresh"
                response = {
                    "id_token": fixture_token(),
                    "access_token": PROACTIVE_NEW_ACCESS,
                    "refresh_token": PROACTIVE_NEW_REFRESH,
                }
            else:
                self.respond(b"{}", status=400)
                return
        else:
            self.respond(b"{}", status=404)
            return
        self.respond(json.dumps(response).encode())

    def do_DELETE(self):
        self.server.gitlab_writes.append(("DELETE", self.path))
        self.respond(b"{}", status=403)

    def gitlab(self, path):
        self.server.gitlab_reads.append((path, self.headers.get("Authorization") == f"Bearer {GITLAB_TOKEN}"))
        params = parse_qs(urlsplit(self.path).query)
        if path == f"{PROJECT}/repository/tree" and params.get("ref") == ["c" * 40] and params.get("path") == ["pkg"]:
            data = [{"path": CONTEXT_PATH, "type": "blob"}]
        elif path == f"{PROJECT}/repository/files/{CONTEXT_PATH}/raw" and params == {"ref": ["c" * 40], "lfs": ["false"]}:
            self.respond(CONTEXT_CODE.encode(), "text/plain")
            return
        elif path == PROJECT:
            data = {"id": 22}
        elif path == JOB:
            status = "manual"
            if self.server.job_input is not None:
                status = "pending" if self.server.job_polls == 0 else "success"
                self.server.job_polls += 1
            data = {"id": 77, "name": CI_NAME, "archived": False, "commit": {"id": CI_SHA}, "status": status}
        elif path == f"{MR}/pipelines":
            data = [{"id": 151, "sha": "d" * 40}, {"id": 150, "sha": "c" * 40}]
        elif path == f"{PROJECT}/pipelines/150":
            data = {"id": 150, "sha": "c" * 40, "status": "failed"}
        elif path == f"{PROJECT}/pipelines/150/test_report_summary":
            data = {"total": {"count": 2, "failed": 1, "success": 1, "skipped": 0, "error": 0}}
        elif path == MR:
            data = {
                "iid": 42, "state": "opened", "title": "Synthetic change", "author": {"username": "fixture"},
                "source_project_id": 21, "target_project_id": 22,
                "source_branch": "fixture", "target_branch": "main", "sha": "c" * 40,
                "diff_refs": {"base_sha": "a" * 40, "start_sha": "b" * 40, "head_sha": "c" * 40},
                "web_url": "https://gitlab.example.invalid/merge_requests/42",
            }
        elif path == f"{MR}/versions":
            data = [REV]
        elif path == f"{MR}/versions/123":
            data = {**REV, "diffs": [{"old_path": "old.py", "new_path": "new.py", "diff": DIFF}]}
        else:
            self.respond(b"{}", status=404)
            return
        self.respond(json.dumps(data).encode())


def fixture_token(*, expires_at=None):
    def encode(data):
        return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()

    header = encode({"alg": "none", "typ": "JWT"})
    claims = {
        "email": "fixture@example.invalid",
        "https://api.openai.com/auth": {
            "chatgpt_account_id": ACCOUNT_ID,
            "chatgpt_plan_type": "pro",
        },
    }
    if expires_at is not None:
        claims["exp"] = expires_at
    return f"{header}.{encode(claims)}.Zml4dHVyZQ"


def run_as(uid, program, *args):
    return subprocess.run(
        [sys.executable, "-P", "-B", "-c", program, *args],
        env=ENV, user=uid, group=uid, extra_groups=[], text=True, capture_output=True, timeout=55,
    )


def prepare_directory(path, uid):
    path.mkdir(mode=0o700)
    os.chown(path, uid, uid)


def verify_context_gate(origin, server):
    def stale_revision(*_):
        raise GitlabReviewUnavailableError("Synthetic revision change")

    certificate = ssl.create_default_context(cafile=str(FIXTURES / "ca.pem"))
    with httpx.Client(base_url=f"{origin}/api/v4", verify=certificate,
                      headers={"Authorization": f"Bearer {GITLAB_TOKEN}"}, trust_env=False) as client:
        provider = SimpleNamespace(client=client, assert_review_current=stale_revision,
                                   project_url=lambda _: "/projects/22")
        pr = SimpleNamespace(repo_slug="team/my-repo", pr_id=42)
        revision = GitlabRevision(123, "a" * 40, "b" * 40, "c" * 40)
        for pipeline_sha, refused_by in (("f" * 40, ContextError), (CI_SHA, GitlabReviewUnavailableError)):
            broker = GitLabContext(provider, pr, revision, ApprovedJob(93, 77, pipeline_sha, CI_NAME))
            try:
                broker.run_tests()
            except refused_by:
                pass
            else:
                raise AssertionError("An unapproved CI job was admitted")
        assert server.gitlab_writes == []

        readonly = GitLabContext(provider, pr, revision)
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        with serve_context(readonly) as (url, allow_ci):
            assert not allow_ci
            listed = httpx.post(url, json=request, trust_env=False)
            assert [tool["name"] for tool in listed.json()["result"]["tools"]] == [
                "list_files", "read_file", "test_report",
            ]
            assert httpx.post(url + "0", json=request, trust_env=False).status_code == 404
            assert httpx.post(url, json=request, headers={"Origin": "https://example.invalid"},
                              trust_env=False).status_code == 404
        try:
            httpx.post(url, json=request, trust_env=False)
        except httpx.ConnectError:
            pass
        else:
            raise AssertionError("The review context endpoint remained available")


with http.server.ThreadingHTTPServer(("127.0.0.1", 0), FixtureChatGPT) as server:
    models = json.loads((FIXTURES / "models.json").read_text())["models"]
    server.catalog = json.dumps({"models": [next(model for model in models if model["slug"] == MODEL)]}).encode()
    server.observed = []
    server.gitlab_reads = []
    server.gitlab_writes = []
    server.chatgpt_requests = 0
    server.oauth_events = []
    server.shell_call_sent = False
    server.shell_call_rejected = False
    server.context_mode = False
    server.context_steps = 0
    server.job_input = None
    server.job_polls = 0
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(FIXTURES / "cert.pem", FIXTURES / "key.pem")
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    prepare_directory(GITLAB_CONFIG.parent, POLLER_UID)
    prepare_directory(STATE_DB.parent, POLLER_UID)
    prepare_directory(CODEX_HOME, CODEX_UID)
    for filename in ("state_5.sqlite", "logs_2.sqlite"):
        restored = CODEX_HOME / filename
        restored.write_bytes(b"synthetic restored SQLite file")
        restored.chmod(0o600)
        os.chown(restored, 808, 808)
    origin = f"https://127.0.0.1:{server.server_port}"
    # JSON is valid YAML. Read it through Reviewd's normal configuration loader.
    GITLAB_CONFIG.write_text(json.dumps({
        "operator_only": True,
        "cli": "codex",
        "state_db": str(STATE_DB),
        "repos": [{"name": "fixture", "path": "/tmp", "provider": "gitlab", "repo_slug": "team/my-repo",
                   "gitlab_project_id": 22}],
        "gitlab": {"token": GITLAB_TOKEN, "url": origin},
    }))
    GITLAB_CONFIG.chmod(0o600)
    os.chown(GITLAB_CONFIG, POLLER_UID, POLLER_UID)
    auth = CODEX_HOME / "auth.json"
    missing = subprocess.run([QUALIFY, "fixture", "42"], env=ENV, text=True, capture_output=True, timeout=10)
    assert missing.returncode == 1 and "configured private Codex access route is required" in missing.stderr
    assert not SOCKET.parent.exists() and not server.gitlab_reads and server.chatgpt_requests == 0
    auth.write_text(json.dumps({"auth_mode": "apikey", "OPENAI_API_KEY": "synthetic-paid-key"}))
    auth.chmod(0o600)
    os.chown(auth, CODEX_UID, CODEX_UID)
    with open("/run/reviewd-qualify.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        busy = subprocess.run([QUALIFY, "fixture", "42"], env=ENV, text=True, capture_output=True, timeout=10)
        assert busy.returncode == 1 and "qualification is already running" in busy.stderr
    denied = subprocess.run([QUALIFY, "fixture", "42"], env=ENV, text=True, capture_output=True, timeout=10)
    assert denied.returncode == 1 and "configured private Codex access route is required" in denied.stderr
    assert not SOCKET.parent.exists() and not server.gitlab_reads and server.chatgpt_requests == 0

    # The loopback URL and CA are injected only by this fixture's executable wrapper.
    wrapper = FIXTURES / "codex-fixture"
    backend = shlex.quote(f'chatgpt_base_url="{origin}/backend-api"')
    wrapper.write_text(
        '#!/bin/sh\nexport CODEX_CA_CERTIFICATE=/tmp/ca.pem\n'
        f'exec /app/code/codex/bin/codex -c {backend} "$@"\n'
    )
    wrapper.chmod(0o755)
    (FIXTURES / "ca.pem").chmod(0o644)
    device_wrapper = FIXTURES / "codex-device-fixture"
    device_wrapper.write_text(wrapper.read_text().replace(
        "export CODEX_CA_CERTIFICATE", f"export CODEX_APP_SERVER_LOGIN_ISSUER={shlex.quote(origin)}\nexport CODEX_CA_CERTIFICATE",
    ))
    device_wrapper.chmod(0o755)
    auth.unlink()
    console_login = run_as(CODEX_UID, """
import runpy
import sys
from pathlib import Path
import reviewd.cloudron_codex as runner

runner.OAUTH_ISSUER = sys.argv[1]
main = runpy.run_path("/app/code/codex_account.py")["main"]
main.__globals__["CODEX_BINARY"] = Path("/tmp/codex-device-fixture")
main.__globals__["DEVICE_URL"] = sys.argv[1] + "/codex/device"
main("connect")
""", origin)
    assert console_login.returncode == 0, console_login.stderr
    assert json.loads(console_login.stdout) == {"url": origin + "/codex/device", "code": "TEST-CODE"}
    assert server.oauth_events == ["device-code", "device-poll", "exchange"]
    assert auth.stat().st_uid == CODEX_UID and auth.stat().st_mode & 0o777 == 0o600
    assert json.loads(auth.read_bytes())["tokens"]["access_token"] == ACCESS_TOKEN
    auth.write_text('{"auth_mode":"apikey","OPENAI_API_KEY":"synthetic-paid-key"}')
    server.oauth_events.clear()
    server.chatgpt_requests = 0
    print("REVIEWD_WEB_CODEX_DEVICE_PROTOCOL=PASS")
    server_cmd = (
        "from pathlib import Path; import reviewd.cloudron_codex as runner; "
        "runner.CODEX_BINARY = Path('/tmp/codex-fixture'); "
        f"runner.OAUTH_ISSUER = {origin!r}; runner.serve()"
    )
    runner = subprocess.Popen([sys.executable, "-P", "-B", "-c", server_cmd], env=ENV, umask=0o077)
    try:
        for _ in range(100):
            if SOCKET.is_socket() and SOCKET.stat().st_gid == POLLER_UID:
                break
            if runner.poll() is not None:
                raise RuntimeError("Local runner stopped before listening")
            time.sleep(0.05)
        else:
            raise RuntimeError("Local runner socket did not appear")

        access_check = "import os, sys; assert not os.access(sys.argv[1], os.R_OK)"
        for uid, path in ((CODEX_UID, GITLAB_CONFIG), (POLLER_UID, auth)):
            assert run_as(uid, access_check, str(path)).returncode == 0
        denied = run_as(
            POLLER_UID, 'from reviewd.cloudron_codex import request_review; request_review("synthetic input")',
        )
        assert denied.returncode != 0 and "local isolated Codex review failed" in denied.stderr
        assert server.chatgpt_requests == 0 and not server.oauth_events

        # Production ingress accepts only the pinned application auth service.
        assert OAUTH_ISSUER == "https://auth.openai.com"
        auth.write_text(json.dumps({"auth_mode": "chatgpt", "tokens": {
            "access_token": "fixture", "refresh_token": "fixture", "id_token": "fixture",
            "oauth_provenance": {"issuer": "https://unapproved.example.invalid"},
        }}))
        denied = run_as(
            POLLER_UID, 'from reviewd.cloudron_codex import request_review; request_review("synthetic input")',
        )
        assert denied.returncode != 0 and "local isolated Codex review failed" in denied.stderr
        assert server.chatgpt_requests == 0 and not server.oauth_events

        auth.unlink()
        login = subprocess.run(
            [
                str(CODEX_BINARY), "-c", 'forced_login_method="chatgpt"',
                "-c", 'cli_auth_credentials_store="file"',
                "-c", f'chatgpt_base_url="{origin}/backend-api"',
                "login", "--device-auth", "--experimental_issuer", origin,
            ],
            env={
                "PATH": "/usr/bin:/bin", "HOME": str(CODEX_HOME), "CODEX_HOME": str(CODEX_HOME),
                "CODEX_CA_CERTIFICATE": str(FIXTURES / "ca.pem"),
            },
            user=CODEX_UID, group=CODEX_UID, extra_groups=[], umask=0o077,
            capture_output=True, text=True, timeout=40,
        )
        if login.returncode:
            raise SystemExit(f"Synthetic Codex device login failed (exit {login.returncode}): {login.stderr[-1000:]}")
        assert server.oauth_events == ["device-code", "device-poll", "exchange"], server.oauth_events
        initial = json.loads(auth.read_bytes())
        assert initial["auth_mode"] == "chatgpt"
        assert initial["tokens"]["oauth_provenance"]["issuer"] == origin
        assert initial["tokens"]["access_token"] == ACCESS_TOKEN
        assert auth.stat().st_uid == CODEX_UID and auth.stat().st_mode & 0o777 == 0o600
        requests_after_login = server.chatgpt_requests
        # Even with a valid fixture login, only the poller may request a review.
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(2)
            client.connect(str(SOCKET))
            try:
                client.sendall(b"synthetic authorization probe")
                client.shutdown(socket.SHUT_WR)
                assert client.recv(1) == b""
            except (BrokenPipeError, ConnectionResetError):
                pass
        assert server.chatgpt_requests == requests_after_login

    finally:
        runner.terminate()
        runner.wait(timeout=5)
        SOCKET.unlink(missing_ok=True)
        if SOCKET.parent.exists():
            SOCKET.parent.rmdir()

    qualification = [sys.executable, "-P", "-B", "-c", QUALIFICATION_DRIVER, server_cmd, origin]
    denied = subprocess.run([*qualification, "not-enrolled"], env=ENV, text=True, capture_output=True, timeout=15)
    assert denied.returncode == 1 and "requested qualification did not complete" in denied.stderr
    assert not SOCKET.parent.exists()
    assert not server.gitlab_reads and server.chatgpt_requests == requests_after_login

    output = subprocess.run([*qualification, "fixture"], env=ENV, text=True, capture_output=True, timeout=65)
    if output.returncode or RESULT not in output.stdout:
        raise SystemExit(f"Unexpected Reviewd result (exit {output.returncode}): {output.stderr[-2500:]}")
    assert not SOCKET.parent.exists()
    assert (f"{MR}/versions/123", True) in server.gitlab_reads
    assert all(authenticated for _, authenticated in server.gitlab_reads)
    assert server.gitlab_writes == []
    assert all(
        (path, tools, diff_bound, secrets_absent) == ("/backend-api/codex/responses", [], True, True)
        for path, tools, _, diff_bound, secrets_absent in server.observed
    ), server.observed
    stages = [stage for _, _, stage, _, _ in server.observed]
    # The transport can retry the rejected bearer before the single refresh.
    assert stages in (["initial", "rotated", "rotated"], ["initial", "initial", "rotated", "rotated"]), stages
    assert server.shell_call_rejected
    assert server.oauth_events == ["device-code", "device-poll", "exchange", "refresh"], server.oauth_events
    persisted = json.loads(auth.read_bytes())
    assert persisted["tokens"]["access_token"] == ROTATED_ACCESS
    assert persisted["tokens"]["refresh_token"] == ROTATED_REFRESH
    assert auth.stat().st_uid == CODEX_UID and auth.stat().st_mode & 0o777 == 0o600
    assert run_as(POLLER_UID, access_check, str(auth)).returncode == 0
    with sqlite3.connect(STATE_DB) as db:
        assert db.execute("SELECT count(*) FROM reviews").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM posted_comments").fetchone() == (0,)
    print("REVIEWD_CODEX_UNDECLARED_SHELL=REJECTED")
    print("REVIEWD_CODEX_QUALIFICATION_DRY_RUN=PASS")

    verify_context_gate(origin, server)
    server.context_mode = True
    server.observed.clear()
    server.gitlab_reads.clear()
    # Exercise the pinned client's five-minute expiry window with a new fake
    # token that is still valid. The model fixture accepts only the new bearer.
    seeded_expiry = int(time.time()) + 240
    last_refresh = persisted["last_refresh"]
    persisted["tokens"]["access_token"] = fixture_token(expires_at=seeded_expiry)
    persisted["tokens"]["refresh_token"] = PROACTIVE_REFRESH
    auth.write_text(json.dumps(persisted))
    context_output = subprocess.run(
        [*qualification, "fixture", "--context", "--ci-job", "93", "77", CI_SHA, CI_NAME],
        env=ENV, text=True, capture_output=True, timeout=85,
    )
    if context_output.returncode or RESULT not in context_output.stdout:
        raise SystemExit(
            f"Unexpected contextual review result (exit {context_output.returncode}): {context_output.stderr[-2500:]} "
            f"context_steps={server.context_steps} observed={server.observed!r}"
        )
    assert not SOCKET.parent.exists() and server.context_steps == 8
    assert all(verified for _, verified in server.gitlab_reads)
    assert (f"{PROJECT}/repository/files/{CONTEXT_PATH}/raw", True) in server.gitlab_reads
    assert all("outside-fixture" not in path for path, _ in server.gitlab_reads)
    assert server.observed and all(
        path == "/backend-api/codex/responses" and stage == "proactively-renewed" and secrets_absent
        for path, _, stage, _, secrets_absent in server.observed
    )
    assert server.oauth_events == ["device-code", "device-poll", "exchange", "refresh", "proactive-refresh"]
    assert time.time() < seeded_expiry
    proactively_renewed = json.loads(auth.read_bytes())
    assert proactively_renewed["tokens"]["access_token"] == PROACTIVE_NEW_ACCESS
    assert proactively_renewed["tokens"]["refresh_token"] == PROACTIVE_NEW_REFRESH
    assert proactively_renewed["last_refresh"] != last_refresh
    assert auth.stat().st_uid == CODEX_UID and auth.stat().st_mode & 0o777 == 0o600
    assert run_as(POLLER_UID, access_check, str(auth)).returncode == 0
    assert server.gitlab_writes == [("POST", f"{JOB}/play")]
    assert server.job_input == {"job_variables_attributes": [
        {"key": "REVIEW_PROJECT_PATH", "value": "team/my-repo"},
        {"key": "REVIEW_COMMIT_SHA", "value": "c" * 40},
    ]}
    assert "'status': 'success'" in context_output.stdout
    assert "'files_read': 1" in context_output.stdout
    with sqlite3.connect(STATE_DB) as db:
        assert db.execute("SELECT count(*) FROM reviews").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM posted_comments").fetchone() == (0,)
    print("REVIEWD_CODEX_PROACTIVE_EXPIRY_REFRESH=PASS")
    print("REVIEWD_GITLAB_CONTEXT_AND_CI=PASS")
