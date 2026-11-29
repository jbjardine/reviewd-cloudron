"""Local Codex runner for the Cloudron qualification image."""

import json
import os
import re
import secrets
import signal
import socket
import socketserver
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import suppress
from copy import deepcopy
from pathlib import Path

from reviewd.reviewer import DEFAULT_TIMEOUT, REVIEW_SCHEMA

POLLER_UID = 10001
CODEX_UID = 10002
SOCKET = Path("/run/reviewd-codex/review.sock")
CODEX_ROOT = Path("/app/code/codex")
CODEX_BINARY = CODEX_ROOT / "bin/codex"
CODEX_HOME = Path("/app/data/codex")
OAUTH_ISSUER = "https://auth.openai.com"
MAX_REQUEST = 2 * 1024 * 1024
MAX_RESULT = 256 * 1024
MAX_RESPONSE = MAX_RESULT + 8192
MAX_AUTH = 64 * 1024
MAX_EVENTS = 2 * 1024 * 1024
MAX_API_KEY = 4096
IO_TIMEOUT = 10
PRIORITIES = ("P0", "P1", "P2", "P3")


class RoutingConflict(ValueError):
    """The operator changed Codex access after this form was opened."""


def private_home():
    directory = CODEX_HOME.lstat()
    if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != CODEX_UID or directory.st_mode & 0o077:
        raise ValueError("Codex storage must be private")


def api_key():
    private_home()
    try:
        raw = read_file(CODEX_HOME / "api-key", MAX_API_KEY, private=True)
    except FileNotFoundError:
        return None
    try:
        key = raw.decode("ascii")
    except UnicodeDecodeError:
        raise ValueError("Invalid API key") from None
    if not key or not re.fullmatch(r"[!-~]+", key):
        raise ValueError("Invalid API key")
    return key


def routing_state():
    private_home()
    try:
        value = json.loads(read_file(CODEX_HOME / "routing.json", 1024, private=True))
    except FileNotFoundError:
        return {"primary": "chatgpt", "fallback": False, "revision": "0" * 32}
    if (not isinstance(value, dict) or set(value) not in ({"primary", "fallback"},
                                                        {"primary", "fallback", "revision"})
            or value["primary"] not in {"chatgpt", "api"} or type(value["fallback"]) is not bool
            or not isinstance(value.get("revision", "0" * 32), str)
            or not re.fullmatch(r"[0-9a-f]{32}", value.get("revision", "0" * 32))):
        raise ValueError("Invalid Codex routing")
    return {**value, "revision": value.get("revision", "0" * 32)}


def routing():
    state = routing_state()
    return {"primary": state["primary"], "fallback": state["fallback"]}


def private_write(name, data):
    private_home()
    with tempfile.NamedTemporaryFile(dir=CODEX_HOME, prefix=".reviewd-", delete=False) as handle:
        pending = Path(handle.name)
        try:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            pending.replace(CODEX_HOME / name)
        finally:
            pending.unlink(missing_ok=True)


def next_routing(revision):
    state = routing_state()
    if (not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{32}", revision)
            or not secrets.compare_digest(revision, state["revision"])):
        raise RoutingConflict("Codex access settings changed")
    state["revision"] = secrets.token_hex(16)
    return state


def save_api_key(value, revision):
    if not isinstance(value, str) or len(value) > MAX_API_KEY or not re.fullmatch(r"[!-~]+", value):
        raise ValueError("Invalid API key")
    state = next_routing(revision)
    # Invalidate stale operators before replacing either credential.
    private_write("routing.json", json.dumps(state).encode())
    private_write("api-key", value.encode("ascii"))


def save_routing(primary, fallback, revision):
    if primary not in {"chatgpt", "api"} or type(fallback) is not bool:
        raise ValueError("Invalid Codex routing")
    state = next_routing(revision)
    state.update(primary=primary, fallback=fallback)
    private_write("routing.json", json.dumps(state).encode())


def remove_api_key(revision):
    state = next_routing(revision)
    private_write("routing.json", json.dumps(state).encode())
    (CODEX_HOME / "api-key").unlink(missing_ok=True)


def require_available_route():
    """Check local credentials before contacting GitLab; no network or model calls."""
    options = routing()
    available = {"api": bool(api_key())}
    try:
        require_chatgpt_auth()
        available["chatgpt"] = True
    except (OSError, ValueError, KeyError, TypeError):
        available["chatgpt"] = False
    if not available[options["primary"]] and not (options["fallback"] and available[
            "api" if options["primary"] == "chatgpt" else "chatgpt"]):
        raise ValueError("No configured Codex route is available")


def read_file(path, limit, *, private=False):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Expected a regular file")
        if private and (info.st_uid != CODEX_UID or info.st_mode & 0o077 or info.st_nlink != 1):
            raise ValueError("Expected a private file owned by Codex")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("File exceeds size limit")
    return data


def require_chatgpt_auth():
    private_home()
    auth = json.loads(read_file(CODEX_HOME / "auth.json", MAX_AUTH, private=True))
    if auth["auth_mode"] != "chatgpt" or auth.get("OPENAI_API_KEY"):
        raise ValueError("ChatGPT device login required")
    tokens = auth["tokens"]
    if not isinstance(tokens, dict):
        raise ValueError("Invalid ChatGPT credentials")
    provenance = tokens.get("oauth_provenance")
    if provenance is not None:
        issuer = provenance.get("issuer") if isinstance(provenance, dict) else None
        if not isinstance(issuer, str) or issuer.rstrip("/") != OAUTH_ISSUER:
            raise ValueError("Unapproved ChatGPT OAuth issuer")
    for key in ("access_token", "refresh_token", "id_token"):
        token = tokens[key]
        if not isinstance(token, str) or not token:
            raise ValueError("ChatGPT device login required")


def context_config(context):
    if context is None:
        return None
    url, allow_ci = context
    if (
        not isinstance(url, str)
        or not re.fullmatch(r"http://127[.]0[.]0[.]1:[1-9][0-9]{0,4}/mcp/[0-9a-f]{64}", url)
        or type(allow_ci) is not bool
    ):
        raise ValueError("Invalid local review context")
    tools = ["list_files", "read_file", "test_report"]
    approval = ""
    if allow_ci:
        tools.extend(("run_tests", "test_status"))
        approval = ',tools={run_tests={approval_mode="approve"}}'
    return (
        "mcp_servers.review_context={url=" + json.dumps(url)
        + ",required=true,enabled_tools=" + json.dumps(tools)
        + ',default_tools_approval_mode="writes"' + approval + "}"
    )


class Events:
    """Drain JSONL without retaining model output, prompts or provider diagnostics."""

    def __init__(self):
        self.valid = True
        self.saw_item = False
        self.terminal = None
        self.completed = 0
        self.eligible = False
        self.usage = None

    def read(self, stream):
        total = 0
        while True:
            line = stream.readline(MAX_EVENTS + 1)
            if not line:
                return
            total += len(line)
            if total > MAX_EVENTS or not line.endswith(b"\n"):
                self.valid = False
                # Continue draining, but never classify a truncated stream as retryable.
                continue
            try:
                event = json.loads(line)
                if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                    raise ValueError("Invalid event")
                kind = event["type"]
                if self.terminal is not None and kind in {"turn.completed", "turn.failed"}:
                    self.valid = False
                if kind.startswith("item."):
                    item = event.get("item")
                    # CLI transport diagnostics are items too, but do not invoke a model tool.
                    if not (kind == "item.completed" and isinstance(item, dict) and item.get("type") == "error"):
                        self.saw_item = True
                if kind == "turn.completed":
                    self.completed += 1
                    if self.completed != 1:
                        self.valid = False
                    self.usage = None
                    self.terminal = kind
                    data = event.get("usage")
                    names = ("input_tokens", "output_tokens", "cached_input_tokens")
                    if (isinstance(data, dict) and all(type(data.get(name)) is int and
                                                     0 <= data[name] <= 2**63 - 1 for name in names)):
                        self.usage = {"type": kind, "usage": {name: data[name] for name in names}}
                elif kind == "turn.failed":
                    self.terminal = kind
                    error = event.get("error")
                    message = error.get("message") if isinstance(error, dict) else None
                    self.eligible = isinstance(message, str) and bool(re.match(
                        r"^(?:You've hit your usage limit\.|unexpected status (?:401 Unauthorized|"
                        r"403 Forbidden|429 Too Many Requests|502 Bad Gateway|503 Service Unavailable|"
                        r"504 Gateway Timeout):|exceeded retry limit, last status: "
                        r"(?:429 Too Many Requests|502 Bad Gateway|503 Service Unavailable|504 Gateway Timeout))",
                        message,
                    ))
            except (TypeError, ValueError, RecursionError):
                self.valid = False

    def can_retry(self):
        return self.valid and not self.saw_item and not self.completed and self.terminal == "turn.failed" and self.eligible


def chatgpt_usage_allowed():
    """Confirm quota before choosing an explicitly enabled API fallback."""
    with subprocess.Popen(
        (sys.executable, "-P", "-B", "/app/code/codex_account.py", "refresh"),
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": "/app/code/reviewd/src"},
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as child:
        try:
            output, _ = child.communicate(timeout=IO_TIMEOUT + 2)
        except (subprocess.TimeoutExpired, SystemExit, KeyboardInterrupt):
            with suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            raise
    if child.returncode or len(output) > 1024:
        raise ValueError("ChatGPT usage could not be verified")
    value = json.loads(output).get("included_usage_allowed")
    if type(value) is not bool:
        raise ValueError("ChatGPT usage could not be verified")
    return value


def route_available(route, *, verify_usage=False):
    if route == "api":
        return bool(api_key())
    try:
        require_chatgpt_auth()
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return chatgpt_usage_allowed() if verify_usage else True


def review_once(prompt, context, route, attempts, *, timeout=DEFAULT_TIMEOUT, attempt_event=None):
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="reviewd-codex-", dir="/tmp") as directory:
        work = Path(directory)
        schema = work / "schema.json"
        result = work / "review.json"
        codex_home = CODEX_HOME
        if route == "api":
            key = api_key()
            if not key:
                raise ValueError("The API key is unavailable")
            codex_home = work / "api-home"
            codex_home.mkdir(mode=0o700)
            auth = codex_home / "auth.json"
            fd = os.open(auth, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"auth_mode": "apikey", "OPENAI_API_KEY": key}, handle)
            del key
        review_schema = deepcopy(REVIEW_SCHEMA)
        findings = review_schema["properties"]["findings"]["items"]
        findings["properties"]["priority"] = {"type": "string", "enum": list(PRIORITIES)}
        findings["required"].append("priority")
        schema.write_text(json.dumps(review_schema), encoding="utf-8")
        permissions = {
            ":minimal": "read",
            ":workspace_roots": "deny",
            str(CODEX_ROOT): "read",
            "/app/data/config": "deny",
            "/app/data/state": "deny",
            str(CODEX_HOME): "deny",
            str(codex_home): "deny",
        }
        policy = ", ".join(f"{json.dumps(path)}={json.dumps(access)}" for path, access in permissions.items())
        command = [
            str(CODEX_BINARY), "exec", "--json", "--strict-config", "--ignore-user-config",
            "--ignore-rules", "--ephemeral", "--skip-git-repo-check", "--model", "gpt-6.2-sol",
        ]
        for feature in (
            "shell_tool", "apps", "hooks", "plugins", "remote_plugin", "browser_use", "computer_use",
            "view_image", "multi_agent", "multi_agent_v2", "sleep_tool", "send_message_to_user_async",
            "request_permissions_tool", "goals", "image_generation", "apply_patch_freeform",
            "responses_websockets", "responses_websockets_v2",
        ):
            command.extend(["--disable", feature])
        for config in (
            "project_doc_max_bytes=0", 'default_permissions="reviewd"',
            f"permissions.reviewd.filesystem={{{policy}}}", "permissions.reviewd.network.enabled=false",
            f'forced_login_method="{route}"', 'approval_policy="never"',
            'cli_auth_credentials_store="file"', 'web_search="disabled"', "mcp_servers={}",
            f"sqlite_home={json.dumps(directory)}",
            f"model_catalog_json={json.dumps(str(CODEX_ROOT / 'review-models.json'))}",
            "tools.experimental_request_user_input.enabled=false",
            "allow_login_shell=false", 'shell_environment_policy.inherit="none"',
        ):
            command.extend(["-c", config])
        if config := context_config(context):
            command.extend(["-c", config])
        command.extend(["--output-schema", str(schema), "-o", str(result), "-"])
        child_env = {"PATH": "/usr/bin:/bin", "HOME": directory, "TMPDIR": directory, "CODEX_HOME": str(codex_home)}
        events = Events()
        attempt = {"attempt": len(attempts), "route": route, "usage": None}
        if attempt_event is not None:
            # The poller persists and acknowledges this before the child can start.
            attempt_event({"phase": "begin", "attempt": attempt["attempt"], "route": route})
        attempts.append(attempt)
        try:
            remaining = timeout - (time.monotonic() - started)
            if remaining <= 0:
                raise ValueError("Codex review timed out")
            with subprocess.Popen(
                command, cwd=work, env=child_env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, start_new_session=True,
            ) as child:
                reader = threading.Thread(target=events.read, args=(child.stdout,), daemon=True)
                reader.start()

                def send():
                    try:
                        child.stdin.write(prompt)
                        child.stdin.close()
                    except (BrokenPipeError, OSError):
                        pass

                writer = threading.Thread(target=send, daemon=True)
                writer.start()
                try:
                    child.wait(timeout=remaining)
                except (subprocess.TimeoutExpired, SystemExit, KeyboardInterrupt):
                    with suppress(ProcessLookupError):
                        os.killpg(child.pid, signal.SIGKILL)
                    raise
                finally:
                    reader.join(timeout=IO_TIMEOUT)
                    writer.join(timeout=IO_TIMEOUT)
                    if reader.is_alive() or writer.is_alive():
                        events.valid = False
                    attempt["usage"] = events.usage if events.valid and events.terminal == "turn.completed" else None
        finally:
            if attempt_event is not None:
                attempt_event({"phase": "complete", **attempt})
        if child.returncode:
            return None, events.can_retry()
        return read_file(result, MAX_RESULT), False


def review(prompt, context=None, *, attempts=None, attempt_event=None):
    attempts = [] if attempts is None else attempts
    deadline = time.monotonic() + DEFAULT_TIMEOUT
    options = routing()
    primary = options["primary"]
    routes = [primary]
    if options["fallback"]:
        routes.append("api" if primary == "chatgpt" else "chatgpt")
    for route in routes:
        if not route_available(route, verify_usage=options["fallback"]):
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("Codex review timed out")
        result, retryable = review_once(prompt, context, route, attempts, timeout=remaining,
                                        attempt_event=attempt_event)
        if result is not None:
            return result
        if not retryable:
            break
    raise ValueError("Codex did not complete")


class ReviewRequest(socketserver.StreamRequestHandler):
    timeout = IO_TIMEOUT

    def handle(self):
        layout = "3i"  # Linux struct ucred: pid, uid, gid.
        peer = self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize(layout))
        if struct.unpack(layout, peer)[1] != POLLER_UID:
            return
        attempts = []
        result = None
        protocol = 1
        try:
            raw = self.rfile.readline(MAX_REQUEST + 1)
            if not raw or len(raw) > MAX_REQUEST:
                return
            request = json.loads(raw)
            if not isinstance(request, dict):
                raise ValueError("Invalid runner request")
            protocol = request.get("protocol", 1)
            if type(protocol) is not int or protocol not in (1, 2) or (protocol == 2 and not raw.endswith(b"\n")):
                raise ValueError("Invalid runner protocol")

            def send_event(event):
                self.wfile.write(json.dumps(event).encode() + b"\n")
                self.wfile.flush()
                if event["phase"] == "begin":
                    ack = self.rfile.readline(1025)
                    if not ack.endswith(b"\n") or len(ack) > 1024:
                        raise ValueError("Codex attempt was not acknowledged")
                    response = json.loads(ack)
                    if (not isinstance(response, dict) or set(response) != {"ack"}
                            or type(response["ack"]) is not int or response["ack"] != event["attempt"]):
                        raise ValueError("Codex attempt was not acknowledged")

            result = json.loads(review(request["prompt"].encode("utf-8"), request.get("context"), attempts=attempts,
                                       attempt_event=send_event if protocol == 2 else None))
            if not isinstance(result, dict):
                raise ValueError("Invalid Codex review")
        except (KeyError, TypeError, ValueError, OSError, RecursionError, subprocess.TimeoutExpired):
            # Never expose prompt, tokens, child diagnostics or paths over this endpoint.
            print("Codex review refused or failed", flush=True)
            result = None
        try:
            if protocol == 2:
                self.wfile.write(json.dumps({"phase": "result", "review": result, "error": result is None},
                                            ensure_ascii=False, separators=(",", ":")).encode() + b"\n")
            else:
                self.wfile.write(json.dumps({"review": result, "attempts": attempts, "error": result is None},
                                            ensure_ascii=False, separators=(",", ":")).encode())
        except OSError:
            pass


def serve():
    SOCKET.parent.mkdir(mode=0o700)
    os.chown(SOCKET.parent, 0, POLLER_UID)
    SOCKET.parent.chmod(0o750)
    with socketserver.UnixStreamServer(str(SOCKET), ReviewRequest) as server:
        os.chown(SOCKET, 0, POLLER_UID)
        SOCKET.chmod(0o660)
        os.setgroups([])
        os.setgid(CODEX_UID)
        os.setuid(CODEX_UID)
        status = Path("/proc/self/status").read_text().splitlines()
        if (
            os.geteuid() != CODEX_UID
            or "NoNewPrivs:\t1" not in status
            or "CapEff:\t0000000000000000" not in status
        ):
            raise RuntimeError("Codex must run unprivileged")
        signal.signal(signal.SIGTERM, stop)
        server.serve_forever()


def stop(*_):
    raise SystemExit(0)


def validate_usage(usage):
    if usage is None:
        return
    names = {"input_tokens", "output_tokens", "cached_input_tokens"}
    if (not isinstance(usage, dict) or set(usage) != {"type", "usage"}
            or usage["type"] != "turn.completed" or not isinstance(usage["usage"], dict)
            or set(usage["usage"]) != names
            or any(type(usage["usage"][name]) is not int or not 0 <= usage["usage"][name] <= 2**63 - 1
                   for name in names)):
        raise ValueError("Invalid runner usage")


def legacy_response(envelope, usage_event):
    if (not isinstance(envelope, dict) or set(envelope) != {"review", "attempts", "error"}
            or type(envelope["error"]) is not bool or not isinstance(envelope["attempts"], list)
            or len(envelope["attempts"]) > 2):
        raise ValueError("Invalid runner response")
    for ordinal, attempt in enumerate(envelope["attempts"]):
        if (not isinstance(attempt, dict) or set(attempt) != {"attempt", "route", "usage"}
                or type(attempt["attempt"]) is not int or attempt["attempt"] != ordinal
                or attempt["route"] not in {"chatgpt", "api"}):
            raise ValueError("Invalid runner attempt")
        validate_usage(attempt["usage"])
    if usage_event is not None:
        for attempt in envelope["attempts"]:
            usage_event({"phase": "begin", "attempt": attempt["attempt"], "route": attempt["route"]})
            usage_event({"phase": "complete", **attempt})
    if envelope["error"] or not isinstance(envelope["review"], dict):
        raise ValueError("Codex did not complete")
    return envelope["review"]


def request_review(prompt, *, context=None, usage_event=None):
    data = json.dumps({"protocol": 2, "prompt": prompt, "context": context}, ensure_ascii=False).encode("utf-8") + b"\n"
    if len(data) > MAX_REQUEST:
        raise RuntimeError("Review request exceeds size limit")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(IO_TIMEOUT)
            connection.connect(str(SOCKET))
            connection.sendall(data)
            connection.settimeout(DEFAULT_TIMEOUT + 4 * IO_TIMEOUT)
            ordinal, active = 0, None
            with connection.makefile("rb") as response:
                while True:
                    raw = response.readline(MAX_RESPONSE + 1)
                    if not raw or len(raw) > MAX_RESPONSE:
                        raise ValueError("Invalid runner response")
                    event = json.loads(raw)
                    if isinstance(event, dict) and set(event) == {"review", "attempts", "error"} and ordinal == 0:
                        return legacy_response(event, usage_event)
                    if not raw.endswith(b"\n") or not isinstance(event, dict):
                        raise ValueError("Invalid runner response")
                    phase = event.get("phase")
                    if phase == "begin":
                        if (set(event) != {"phase", "attempt", "route"} or active is not None or ordinal >= 2
                                or type(event["attempt"]) is not int or event["attempt"] != ordinal
                                or event["route"] not in {"chatgpt", "api"}):
                            raise ValueError("Invalid runner attempt")
                        if usage_event is not None:
                            usage_event(event)
                        active = event["route"]
                        connection.sendall(json.dumps({"ack": ordinal}).encode() + b"\n")
                    elif phase == "complete":
                        if (set(event) != {"phase", "attempt", "route", "usage"} or active is None
                                or type(event["attempt"]) is not int or event["attempt"] != ordinal
                                or event["route"] != active):
                            raise ValueError("Invalid runner attempt")
                        validate_usage(event["usage"])
                        if usage_event is not None:
                            usage_event(event)
                        active = None
                        ordinal += 1
                    elif phase == "result":
                        if (set(event) != {"phase", "review", "error"} or active is not None
                                or type(event["error"]) is not bool or event["error"]
                                or not isinstance(event["review"], dict) or ordinal == 0):
                            raise ValueError("Codex did not complete")
                        return event["review"]
                    else:
                        raise ValueError("Invalid runner response")
    except (KeyError, TypeError, ValueError, OSError, RecursionError):
        raise RuntimeError("The local isolated Codex review failed") from None


if __name__ == "__main__":
    serve()
