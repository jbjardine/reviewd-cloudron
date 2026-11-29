"""Run official Codex account operations under the dedicated Codex UID."""

import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from reviewd.cloudron_codex import (CODEX_BINARY, CODEX_HOME, RoutingConflict, api_key, remove_api_key,
                                    require_chatgpt_auth, routing_state, save_api_key, save_routing)

DEVICE_URL = "https://auth.openai.com/codex/device"


def emit(**result):
    print(json.dumps(result), flush=True)


class AccountServer:
    def __init__(self, process):
        self.process = process
        self.sequence = 0
        self.call("initialize", {"clientInfo": {"name": "reviewd-cloudron", "version": "1"}})
        self.send({"method": "initialized"})

    def send(self, message):
        self.process.stdin.write(json.dumps(message).encode() + b"\n")
        self.process.stdin.flush()

    def receive(self):
        raw = self.process.stdout.readline(1024 * 1024)
        if not raw.endswith(b"\n"):
            raise RuntimeError("Codex account service closed")
        return json.loads(raw)

    def call(self, method, params=None):
        self.sequence += 1
        request = {"id": self.sequence, "method": method}
        if params is not None:
            request["params"] = params
        self.send(request)
        while True:
            message = self.receive()
            if message.get("id") == self.sequence:
                if "result" not in message:
                    raise RuntimeError("Codex account service refused the request")
                return message["result"]

    def connect(self):
        device = self.call("account/login/start", {"type": "chatgptDeviceCode"})
        code = device.get("userCode", "")
        if (device.get("type") != "chatgptDeviceCode" or device.get("verificationUrl") != DEVICE_URL
                or not isinstance(code, str) or not re.fullmatch(r"[A-Z0-9-]{5,24}", code)):
            raise RuntimeError("Codex returned an unexpected device authorization")
        emit(url=DEVICE_URL, code=code)
        while True:
            message = self.receive()
            if message.get("method") != "account/login/completed":
                continue
            data = message["params"]
            if data.get("loginId") == device["loginId"]:
                if data.get("success") is not True:
                    raise RuntimeError("Device authorization did not complete")
                require_chatgpt_auth()
                return

    def refresh(self):
        account = self.call("account/read", {"refreshToken": True}).get("account") or {}
        if account.get("type") != "chatgpt":
            raise RuntimeError("ChatGPT sign-in is required")
        require_chatgpt_auth()
        limits = self.call("account/rateLimits/read", {
            "supportsLunaReserve": False, "excludeResetCreditDetails": True,
        })
        allowed = limits.get("ordinaryUsageAllowed")
        # Expose just the account label returned by account/read to the authenticated
        # operator. Never forward the device vault or the rest of the provider reply.
        email = account.get("email")
        label = {"account_label": email} if isinstance(email, str) and re.fullmatch(r"[^\s<>@]{1,64}@[^\s<>@]{1,189}", email) else {}
        emit(auth="connected", included_usage_allowed=allowed if type(allowed) is bool else None, **label)


def main(action):
    if action == "access":
        state = routing_state()
        emit(primary=state["primary"], fallback=state["fallback"], api_key_set=bool(api_key()),
             routing_revision=state["revision"])
        return
    if action in {"save-api-key", "remove-api-key", "save-routing"}:
        raw = sys.stdin.buffer.read(8193)
        if len(raw) > 8192:
            raise ValueError("Operator input too large")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("Invalid operator input")
        revision = data.get("revision")
        if action == "remove-api-key":
            remove_api_key(revision)
        elif action == "save-api-key":
            save_api_key(data.get("api_key"), revision)
        else:
            save_routing(data.get("primary"), data.get("fallback"), revision)
        emit(ok=True)
        return
    if action == "check":
        if not (CODEX_HOME / "auth.json").exists():
            emit(auth="disconnected")
            return
        require_chatgpt_auth()
        emit(auth="connected")
        return

    # Keep the device-login vault persistent and rebuild SQLite runtime on each invocation.
    with tempfile.TemporaryDirectory(prefix="reviewd-account-", dir="/tmp") as sqlite_home:
        command = [str(CODEX_BINARY), "app-server", "--strict-config", "-c", 'forced_login_method="chatgpt"',
                   "-c", 'cli_auth_credentials_store="file"', "-c", f"sqlite_home={json.dumps(sqlite_home)}"]
        env = {"PATH": "/usr/bin:/bin", "HOME": str(CODEX_HOME), "CODEX_HOME": str(CODEX_HOME)}
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              cwd="/tmp", env=env, umask=0o077) as process:
            try:
                server = AccountServer(process)
                if action == "connect":
                    server.connect()
                elif action == "refresh":
                    server.refresh()
                elif action == "disconnect":
                    server.call("account/logout")
                    if Path(CODEX_HOME / "auth.json").exists():
                        raise RuntimeError("The Codex vault remains present")
                    emit(auth="disconnected")
            finally:
                if process.poll() is None:
                    process.terminate()


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except RoutingConflict:
        emit(routing_conflict=True)
    except Exception:
        # Protocol errors may include sensitive provider payloads.
        raise SystemExit(1) from None
