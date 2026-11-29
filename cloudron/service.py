"""Manage the poller and a fixed local operator protocol inside Cloudron."""

import fcntl
import json
import os
import re
import secrets
import select
import signal
import socket
import socketserver
import stat
import struct
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

ACTIVATION = Path("/app/data/poll-repository")
RESTORED = Path("/app/data/restore-needs-check")
ALL_ENROLLED = "*"
LOCK = "/run/reviewd-qualify.lock"
SOCKET = "/run/reviewd-operator.sock"
STATUS_UID, POLLER_UID, CODEX_UID = 65534, 10001, 10002
ENV = {"PATH": "/usr/bin:/bin", "PYTHONPATH": "/app/code/reviewd/src"}
PYTHON = "/app/code/reviewd/.venv/bin/python"
RETRY_SECONDS = 60
INTERRUPT_RETRY_SECONDS = 5
DEVICE_SECONDS = 900
TOKEN_CHECK_SECONDS = 12 * 3600
MAX_SELECTED = 10
REPO_NAME = rb"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}"
STATUS_ENV = ("CLOUDRON_PROXY_AUTH", "CLOUDRON_PROXY_IP", "CLOUDRON_APP_ORIGIN",
              "CLOUDRON_SCIM_ORIGIN", "CLOUDRON_SCIM_TOKEN")


class OperatorError(ValueError):
    """A fixed message suitable for the authenticated operator."""


@contextmanager
def activation_file(path, *, lock=None):
    while True:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
            details = os.fstat(handle.fileno())
            if lock is not None:
                fcntl.flock(handle.fileno(), lock)
                if not os.path.samestat(details, path.stat(follow_symlinks=False)):
                    continue
            if (not stat.S_ISREG(details.st_mode) or details.st_uid != 0
                    or (details.st_gid, stat.S_IMODE(details.st_mode)) not in {(0, 0o600), (POLLER_UID, 0o640)}
                    or details.st_nlink != 1 or details.st_size > 129 * MAX_SELECTED):
                raise ValueError("Invalid activation file permissions or size")
            yield handle
            return


def selected_repositories(path):
    with activation_file(path) as handle:
        names = handle.read(129 * MAX_SELECTED + 1).removesuffix(b"\n").split(b"\n")
    if names == [b"*"]:
        return ALL_ENROLLED
    if (not 1 <= len(names) <= MAX_SELECTED or len(set(names)) != len(names)
            or not all(re.fullmatch(REPO_NAME, name) for name in names)):
        raise ValueError("Invalid repository selection in activation file")
    return [name.decode("ascii") for name in names]


def stop(process, timeout, *, group=False):
    if process is None or process.poll() is not None:
        return
    send = (lambda sig: os.killpg(process.pid, sig)) if group else process.send_signal
    try:
        send(signal.SIGTERM)
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        send(signal.SIGKILL)
        process.wait(timeout=1)
    except ProcessLookupError:
        process.wait(timeout=1)


def child_command(module, action):
    return (PYTHON, "-P", "-B", f"/app/code/{module}.py", action)


def run_child(uid, module, action, data=None, timeout=12):
    payload = json.dumps(data).encode() if data is not None else b""
    with subprocess.Popen(child_command(module, action), user=uid, group=uid, extra_groups=[],
                          env=ENV, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          start_new_session=True) as child:
        try:
            output, _ = child.communicate(payload, timeout=timeout)
            if child.returncode:
                messages = {
                    "project-mr": "Impossible de vérifier la fiche GitLab. Vérifie l’accès au projet.",
                    "list-mrs": "Impossible de charger les MR. Vérifie le jeton et l’accès au projet GitLab.",
                    "enqueue": "La file est pleine ou la MR n’est plus accessible. Actualise avant de réessayer.",
                    "enable-hook": "Impossible d’activer la commande. Vérifie l’accès au projet GitLab.",
                    "save": "Vérifie l’adresse GitLab, le chemin du projet privé et le jeton de son bot.",
                    "renew-project": "GitLab n’a pas confirmé le nouveau jeton du même bot pour ce projet.",
                    "reenroll": "GitLab n’a pas confirmé l’accès à ce projet privé. Vérifie le jeton choisi et réessaie.",
                    "save-interval": "L’intervalle n’a pas pu être enregistré. Vérifie la valeur et réessaie.",
                    "save-origin": "L’instance n’a pas été enregistrée. Vérifie son adresse et les travaux en attente.",
                    "save-review-options": "Les options de revue n’ont pas été enregistrées. Actualise la fiche du projet.",
                    "save-shared": "Vérifie l’adresse GitLab et le jeton du bot de groupe.",
                    "browse-projects": "Impossible de charger les projets. Vérifie le jeton partagé et l’accès à GitLab.",
                    "enroll-projects": "La sélection a changé ou dépasse la limite de projets. Recharge la liste.",
                    "remove-shared": "Retire les projets qui utilisent le jeton partagé avant de le retirer.",
                    "refresh": "La session ChatGPT n’a pas pu être vérifiée. Réessaie ou reconnecte-la.",
                    "disconnect": "Codex n’a pas pu déconnecter la session ChatGPT.",
                }
                raise OperatorError(messages.get(action, "L’action n’a pas pu être effectuée."))
            result = json.loads(output) if output else {}
            if result.get("identity_error"):
                raise OperatorError("Le projet ou l’instance GitLab a changé. Ouvre sa fiche actuelle avant de réessayer.")
            if reason := result.get("enrollment_error"):
                messages = {
                    "full": "Les dix places sont occupées. Retire un projet avant de réessayer.",
                    "duplicate": "Le projet est déjà inscrit ou son chemin est déjà utilisé.",
                    "shared-changed": "Le jeton de groupe est absent ou a changé. Actualise et vérifie l’accès avant de réessayer.",
                    "credential-changed": "Ce jeton dédié a changé depuis l’ouverture de la fiche. Vérifie son état avant de réessayer.",
                }
                raise OperatorError(messages.get(reason, "L’inscription n’a pas pu être effectuée."))
            return result
        finally:
            stop(child, 0.5, group=True)


class Operator:
    def __init__(self):
        self.poller = None
        self.retry_at = 0
        self.mode = "idle"
        self.activation_revision = secrets.token_hex(16)
        self.poll_run = None
        self.login = None
        self.login_owner = None
        self.login_lease = None
        self.device = None
        self.login_deadline = 0
        self.next_login = 0
        self.auth_override = None
        self.usage_allowed = None
        self.chatgpt_checked_at = None
        self.chatgpt_account_label = None
        self.requests_only = False
        self.interruption_pending = None
        self.interruption_retry_at = 0
        self.pending_requests = None
        self.token_check = None
        self.next_token_check = 0
        self.token_deadline = 0

    def check_tokens(self, now):
        if self.token_check is not None:
            if self.token_check.poll() is None and now < self.token_deadline:
                return
            stop(self.token_check, 1, group=True)
            if self.token_check.returncode:
                self.next_token_check = min(self.next_token_check, now + 300)
            self.token_check = None
        if now < self.next_token_check:
            return
        self.token_check = subprocess.Popen(child_command("settings", "check-tokens"), user=POLLER_UID,
                                            group=POLLER_UID, extra_groups=[], env=ENV,
                                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                            stderr=subprocess.DEVNULL, start_new_session=True)
        self.token_deadline = now + 75
        self.next_token_check = now + TOKEN_CHECK_SECONDS

    def tick(self):
        now = time.monotonic()
        self.check_tokens(now)
        if self.login is not None:
            result = self.login.poll()
            if result is not None or now >= self.login_deadline:
                self.close_login()
                self.auth_override = None if result == 0 else "expired"
        if self.poller is not None:
            result = self.poller.poll()
            if result is None:
                return
            self.poller = None
            if self.requests_only:
                self.requests_only = False
                if result:
                    self.interruption_pending = "queue-unavailable"
                self.pending_requests = None
            else:
                self.poll_run = None
                self.mode = "paused"
                self.retry_at = now + RETRY_SECONDS
                self.interruption_pending = "interrupt"
                print("Reviewd poller exited. Retrying in one minute.", flush=True)
        if not self.settle_interruption():
            return
        if self.login is not None or now < self.retry_at or RESTORED.exists():
            return
        try:
            selected = selected_repositories(ACTIVATION)
            if ACTIVATION.stat().st_gid == 0:
                # Convert the old root-only marker before handing it to a running poller.
                settings = run_child(POLLER_UID, "settings", "read")
                self.remember(self.selected_keys(settings, selected))
                self.write_scope([ALL_ENROLLED] if selected == ALL_ENROLLED else selected)
        except FileNotFoundError:
            self.mode = "idle"
            if self.pending_requests is None:
                self.pending_requests = run_child(POLLER_UID, "settings", "queue-pending")["pending"]
            if self.pending_requests:
                self.poller = subprocess.Popen(("/app/code/reviewd-qualify", "--publish", "--requests-only"),
                                               env=ENV, stdin=subprocess.DEVNULL)
                self.requests_only = True
        except (OSError, ValueError, subprocess.TimeoutExpired):
            self.mode = "paused"
            self.retry_at = now + RETRY_SECONDS
            print("Reviewd rejected the activation file.", flush=True)
        else:
            target = (["--all-enrolled"] if selected == ALL_ENROLLED else
                      [argument for name in selected for argument in ("--selected", name)])
            poll_run = secrets.token_hex(16)
            self.poller = subprocess.Popen(("/app/code/reviewd-qualify", "--publish", "--poll",
                                            "--accept-requests", *target),
                                           env={**ENV, "REVIEWD_POLL_RUN": poll_run}, stdin=subprocess.DEVNULL)
            self.poll_run = poll_run
            self.mode = "running"

    def close_login(self):
        try:
            stop(self.login, 1, group=True)
        finally:
            if self.login is not None:
                self.login.stdout.close()
            if self.login_lease is not None:
                self.login_lease.close()
            self.login = self.login_lease = self.device = self.login_owner = None

    def begin_login(self, user):
        now = time.monotonic()
        if self.login is not None or now < self.next_login:
            raise OperatorError("Another login is active or the one-minute cooldown has not elapsed.")
        self.next_login = now + 60
        self.login_lease = self.reserve_idle()
        self.usage_allowed = None
        self.chatgpt_checked_at = None
        self.chatgpt_account_label = None
        try:
            self.login = subprocess.Popen(child_command("codex_account", "connect"), user=CODEX_UID,
                                          group=CODEX_UID, extra_groups=[], env=ENV, stdin=subprocess.DEVNULL,
                                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
            if not select.select([self.login.stdout], [], [], 12)[0]:
                raise OperatorError("OpenAI did not start device authorization in time.")
            response = self.login.stdout.readline(1024)
            if not response.endswith(b"\n"):
                raise OperatorError("OpenAI device authorization could not start. Check the device code setting in ChatGPT Security.")
            self.device = json.loads(response)
            self.login_owner = user
            self.login_deadline = time.monotonic() + DEVICE_SECONDS
        except (OSError, ValueError):
            self.close_login()
            raise

    def reserve_idle(self):
        if self.poller is not None or ACTIVATION.exists() or ACTIVATION.is_symlink():
            raise OperatorError("Pause polling before changing credentials or enrollment.")
        return self.reserve_execution()

    def reserve_execution(self):
        fd = os.open(LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        lease = os.fdopen(fd, "r+")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return lease
        except BlockingIOError:
            lease.close()
            raise OperatorError("A review or account operation is already running.") from None

    def settle_interruption(self):
        if self.interruption_pending is None:
            return True
        now = time.monotonic()
        if now < self.interruption_retry_at:
            return False
        # A surviving worker or a separate qualification still owns the lease.
        try:
            with self.reserve_execution():
                run_child(POLLER_UID, "settings", self.interruption_pending)
        except (OperatorError, OSError, subprocess.TimeoutExpired, ValueError):
            self.interruption_retry_at = now + INTERRUPT_RETRY_SECONDS
            return False
        self.interruption_pending = None
        self.interruption_retry_at = 0
        return True

    def pause(self):
        if self.requests_only:
            return
        ACTIVATION.unlink(missing_ok=True)
        self.activation_revision = secrets.token_hex(16)
        stop(self.poller, 8)
        self.poller = None
        self.poll_run = None
        self.retry_at = 0
        self.pending_requests = None
        self.mode = "idle"
        if self.interruption_pending is None:
            self.interruption_pending = "interrupt"
        self.settle_interruption()

    def scope(self):
        try:
            return selected_repositories(ACTIVATION)
        except (OSError, ValueError):
            return None

    def runtime(self):
        try:
            auth = run_child(CODEX_UID, "codex_account", "check")["auth"]
        except (subprocess.TimeoutExpired, ValueError):
            auth = "expired"
        if self.login is not None:
            auth = "authorizing"
        elif self.auth_override:
            auth = self.auth_override
        access = run_child(CODEX_UID, "codex_account", "access")
        if (access.get("primary") not in {"chatgpt", "api"} or type(access.get("fallback")) is not bool
                or type(access.get("api_key_set")) is not bool):
            raise ValueError("Invalid Codex access state")
        ready = {"chatgpt": auth == "connected" and self.usage_allowed is not False,
                 "api": access["api_key_set"]}
        primary = access["primary"]
        alternate = "api" if primary == "chatgpt" else "chatgpt"
        access = {**access, "effective": primary if ready[primary] else
                  alternate if access["fallback"] and ready[alternate] else None}
        mode = self.mode
        if mode == "running" and (self.poller is None or self.poller.poll() is not None):
            mode = "paused"
        return {"mode": mode, "armed": ACTIVATION.exists(), "scope": self.scope(),
                "activation_revision": self.activation_revision,
                "recovery_check": RESTORED.exists(), "auth": auth,
                "codex_access": access,
                "usage_allowed": self.usage_allowed, "chatgpt_checked_at": self.chatgpt_checked_at,
                "chatgpt_account_label": self.chatgpt_account_label if auth == "connected" else None,
                "manual_running": self.requests_only,
                "interruption_pending": self.interruption_pending is not None}

    def route_ready(self, runtime):
        access = runtime["codex_access"]
        ready = {"chatgpt": runtime["auth"] == "connected" and runtime["usage_allowed"] is not False,
                 "api": access["api_key_set"]}
        primary = access["primary"]
        alternate = "api" if primary == "chatgpt" else "chatgpt"
        return ready[primary] or (access["fallback"] and ready[alternate])

    def token_block(self, item):
        if item.get("token_days") is not None and item["token_days"] <= 0:
            return "expired"
        scan = item.get("scan", {})
        scan_current = self.poll_run is not None and scan.get("poll_run") == self.poll_run
        if (item.get("token_error") == "token-revoked"
                and (not scan_current or scan.get("error")
                     or (item.get("token_checked_at") or "") >= (scan.get("checked_at") or ""))):
            return "revoked"
        return None

    def require_project_token(self, item):
        if not item["bot"] or not item["token_configured"]:
            raise OperatorError("Vérifie le jeton de chaque projet GitLab sélectionné.")
        if block := self.token_block(item):
            messages = {
                "expired": "Le jeton GitLab de ce projet a expiré. Renouvelle-le avant de reprendre.",
                "revoked": "Le jeton GitLab de ce projet est révoqué. Renouvelle-le avant de reprendre.",
            }
            raise OperatorError(messages[block])

    def project_collection(self, item, selected, runtime):
        picked = item["key"] in selected
        scan = item["scan"]
        scan_current = self.poll_run is not None and scan.get("poll_run") == self.poll_run
        token_block = self.token_block(item)
        access = None
        if not item["key"]:
            access = "identity"
        elif not item["bot"]:
            access = "bot"
        elif not item["token_configured"]:
            access = "group-missing" if item["uses_shared"] else "token-missing"
        elif token_block == "expired":
            access = "token-expired"
        elif token_block == "revoked":
            access = "group-access" if item["uses_shared"] else "gitlab-access"
        elif scan_current:
            access = scan.get("error")
        elif item.get("token_error") == "gitlab-access":
            access = "group-access" if item["uses_shared"] else "gitlab-access"
        reason = None
        if not picked:
            reason = "outside"
        elif runtime["recovery_check"]:
            reason = "restore"
        elif not runtime["armed"]:
            reason = "global-pause"
        elif not self.route_ready(runtime) and runtime["auth"] != "connected":
            reason = "chatgpt"
        elif not self.route_ready(runtime):
            reason = "quota"
        elif runtime["mode"] == "paused":
            reason = "poller-stopped"
        elif not scan_current:
            reason = "awaiting-scan"
        return {"selected": picked, "monitored": reason is None and access is None,
                "reason": reason, "access": access}

    def selected_keys(self, settings, scope):
        if scope is None:
            return settings["selected"]
        return [item["key"] for item in settings["repos"]
                if item["key"] and (scope == ALL_ENROLLED or item["name"] in scope)]

    def state(self, user, publication_page=1):
        settings = (run_child(POLLER_UID, "settings", "read-publications", {"page": publication_page})
                    if publication_page != 1 else run_child(POLLER_UID, "settings", "read"))
        runtime = self.runtime()
        self.limit_retries(settings["activity"], runtime)
        selected = self.selected_keys(settings, runtime["scope"])
        for item in settings["repos"]:
            item["collection"] = self.project_collection(item, selected, runtime)
        return {**settings, **runtime,
                "token_check_running": self.token_check is not None and self.token_check.poll() is None,
                "device": self.device if user == self.login_owner else None}

    def limit_retries(self, activity, runtime):
        if runtime["recovery_check"] or runtime["interruption_pending"] or not self.route_ready(runtime):
            for event in activity["recent"] + activity["manual"]:
                event["retry_eligible"] = False

    def change_selection(self, values, *, project_pause=False, project_resume=False):
        scope = self.scope()
        if self.requests_only:
            raise OperatorError("Une revue à la demande est en cours. Réessaie après sa fin.")
        if not (project_pause or project_resume):
            try:
                if scope is not None:
                    settings = run_child(POLLER_UID, "settings", "read")
                    self.remember(self.selected_keys(settings, scope))
            finally:
                self.pause()
            return
        if project_resume and scope is None:
            with self.reserve_idle():
                self.enable({"project": [values.get("key")]})
            return
        settings = run_child(POLLER_UID, "settings", "read")
        previous = list(self.selected_keys(settings, scope))
        selected = previous.copy()
        key = values.get("key")
        if project_resume:
            if RESTORED.exists():
                raise OperatorError("Vérifie les publications GitLab après la restauration avant de reprendre.")
            if self.login is not None:
                raise OperatorError("Termine la connexion ChatGPT avant de surveiller ce projet.")
            if not self.route_ready(self.runtime()):
                raise OperatorError("Vérifie l’accès Codex avant de surveiller ce projet.")
            matches = [repo for repo in settings["repos"] if repo["key"] == key and key]
            if len(matches) != 1 or not re.fullmatch(REPO_NAME.decode("ascii"), matches[0]["name"]):
                raise OperatorError("Vérifie le jeton de chaque projet GitLab sélectionné.")
            self.require_project_token(matches[0])
            if key in selected:
                raise OperatorError("La sélection de collecte a changé. Vérifie son état avant de réessayer.")
            selected.append(key)
        else:
            if key not in selected:
                raise OperatorError("Ce projet ne fait plus partie de la sélection.")
            selected.remove(key)
        if scope is not None and selected:
            try:
                with activation_file(ACTIVATION, lock=fcntl.LOCK_EX | fcntl.LOCK_NB):
                    self.remember(selected)
                    try:
                        self.write_scope([item["name"] for item in settings["repos"] if item["key"] in selected])
                    except OSError:
                        self.remember(previous)
                        raise
            except BlockingIOError:
                raise OperatorError("Une publication GitLab est en cours. Réessaie après sa fin.") from None
        else:
            self.remember(selected)
            if scope is not None:
                try:
                    self.pause()
                except OSError:
                    if self.scope() is not None:
                        self.remember(previous)
                    raise
        self.activation_revision = secrets.token_hex(16)

    def remember(self, keys):
        run_child(POLLER_UID, "settings", "remember-selection", {"keys": keys})

    def handle(self, action, user, values):
        if action == "state":
            page = values.get("publications_page", "1")
            if not isinstance(page, str) or not re.fullmatch(r"[1-9][0-9]{0,5}", page):
                raise ValueError("Invalid publication page")
            return self.state(user, int(page))
        if action == "project-card":
            card = run_child(POLLER_UID, "settings", action, values)
            item = card.get("card")
            if item and not item.get("archived"):
                runtime = self.runtime()
                self.limit_retries(card["activity"], runtime)
                scope = runtime["scope"]
                selected = self.selected_keys({"repos": [item], "selected": card["selected"]}, scope)
                item["collection"] = self.project_collection(item, selected, runtime)
                card.update(activation_revision=self.activation_revision, **{
                    key: runtime[key] for key in ("armed", "manual_running", "recovery_check", "usage_allowed")
                })
            return {**card, "collection_paused": not ACTIVATION.exists() and self.poller is None}
        if action == "project-mr":
            return run_child(POLLER_UID, "settings", action, values)
        if action == "check-gitlab":
            self.next_token_check = 0
            self.check_tokens(time.monotonic())
            return {"ok": True}
        if action == "list-mrs":
            return {"mrs": run_child(POLLER_UID, "settings", action, values)}
        if action == "browse-projects":
            # Discovery only reads the group catalog. Enrollment still needs
            # the idle lease and rechecks both the credential and the selection.
            return {"projects": run_child(POLLER_UID, "settings", action, values)}
        if action == "webhook":
            target = run_child(POLLER_UID, "settings", "webhook-target", values)
            if not target.get("authorized"):
                return {"status": 403}
            if "name" in target:
                if RESTORED.exists() or self.login is not None:
                    return {"status": 503}
                self.queue(target)
            return {"status": 202}
        if action in {"enqueue", "retry"}:
            target = {"name": values["name"], "iid": values["iid"]}
            if action == "retry":
                target.update(kind=values["kind"], event=values["event"])
            return self.queue(target, retry=action == "retry")
        if action in {"pause", "pause-project", "resume-project", "enable"} and values.get("revision") != self.activation_revision:
            raise OperatorError("La sélection de collecte a changé. Vérifie son état avant de réessayer.")
        if action == "save-review-options":
            return run_child(POLLER_UID, "settings", action, values)
        if action in {"pause", "pause-project", "resume-project"}:
            self.change_selection(values, project_pause=action == "pause-project", project_resume=action == "resume-project")
        elif action == "connect":
            self.begin_login(user)
        elif action == "cancel":
            if self.login_owner != user:
                raise OperatorError("No device authorization is pending for this operator.")
            self.close_login()
        else:
            with self.reserve_idle():
                if action == "save-origin":
                    result = run_child(POLLER_UID, "settings", action, values)
                    if result.get("ok"):
                        self.next_token_check = 0
                        self.activation_revision = secrets.token_hex(16)
                    return result
                if action == "save-interval":
                    return run_child(POLLER_UID, "settings", action, values)
                if action in {"enable-hook", "disable-hook"}:
                    return {"hook": run_child(POLLER_UID, "settings", action, values)}
                if action == "verify-legacy-enrollment":
                    return run_child(POLLER_UID, "settings", action, values)
                if action in {"save", "remove", "save-shared", "remove-shared", "renew-project",
                              "enroll-projects", "reenroll", "retire-legacy-enrollment"}:
                    run_child(POLLER_UID, "settings", action, values)
                    self.next_token_check = 0
                elif action in {"save-api-key", "remove-api-key", "save-routing"}:
                    result = run_child(CODEX_UID, "codex_account", action, values)
                    if result.get("routing_conflict"):
                        return {"routing_conflict": True,
                                "error": "Les réglages Codex ont changé. Actualise avant de réessayer."}
                elif action in {"refresh", "disconnect"}:
                    try:
                        account = run_child(CODEX_UID, "codex_account", action)
                    except (subprocess.TimeoutExpired, ValueError):
                        self.auth_override = "expired"
                        self.usage_allowed = None
                        raise OperatorError("La session ChatGPT n’a pas pu être vérifiée. Réessaie ou reconnecte-la.") from None
                    self.auth_override = None
                    self.usage_allowed = account.get("included_usage_allowed")
                    self.chatgpt_account_label = account.get("account_label") if action == "refresh" else None
                    self.chatgpt_checked_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S") if action == "refresh" else None
                elif action == "enable":
                    self.enable(values)
                elif action == "confirm-restore":
                    if values.get("confirm") != "yes":
                        raise OperatorError("Vérifie les publications GitLab en attente avant de reprendre.")
                    RESTORED.unlink(missing_ok=True)
                else:
                    raise ValueError("Unknown operator action.")
        return {"ok": True}

    def ensure_usage(self):
        self.usage_allowed = None
        access = run_child(CODEX_UID, "codex_account", "access")
        if access["primary"] == "api":
            if access["api_key_set"]:
                return
            if not access["fallback"]:
                raise OperatorError("Ajoute une clé API avant de demander une revue.")
        api_fallback = access["primary"] == "chatgpt" and access["fallback"] and access["api_key_set"]
        try:
            account = run_child(CODEX_UID, "codex_account", "check")
            if account.get("auth") != "connected":
                if api_fallback:
                    return
                raise OperatorError("Connecte ChatGPT avant de demander une revue.")
        except (subprocess.TimeoutExpired, ValueError):
            if api_fallback:
                return
            raise
        account = run_child(CODEX_UID, "codex_account", "refresh")
        self.chatgpt_checked_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        self.chatgpt_account_label = account.get("account_label")
        self.usage_allowed = account.get("included_usage_allowed")
        if self.usage_allowed is not True and not (self.usage_allowed is False and api_fallback):
            raise OperatorError("L’usage Codex inclus est indisponible ou n’a pas pu être vérifié.")
        self.auth_override = None

    def queue(self, values, *, retry=False):
        if RESTORED.exists():
            raise OperatorError("Confirme la reprise après restauration avant de demander une revue.")
        if self.interruption_pending is not None:
            raise OperatorError("Attends la confirmation de l’arrêt de la revue précédente avant de réessayer.")
        if self.login is not None:
            raise OperatorError("Termine la connexion ChatGPT avant de demander une revue.")
        if retry and not self.route_ready(self.runtime()):
            raise OperatorError("Vérifie l’accès Codex avant de relancer une revue.")
        if self.poller is None:
            with self.reserve_execution():
                run_child(POLLER_UID, "settings", "check-project", values)
                self.ensure_usage()
        result = run_child(POLLER_UID, "settings", "retry" if retry else "enqueue", values)
        if result["queued"]:
            self.pending_requests = True
        return result

    def enable(self, values):
        restoring = RESTORED.exists()
        if restoring and values.get("confirm") != "yes":
            raise OperatorError("Vérifie les publications GitLab après la restauration avant de reprendre.")
        settings = run_child(POLLER_UID, "settings", "read")
        enrolled = settings["repos"]
        keys = values.get("project", [])
        all_projects = values.get("scope") == "all"
        selection = [item for item in enrolled if item["key"] in keys]
        names = [item["name"] for item in selection]
        if (not 1 <= len(keys) <= MAX_SELECTED or len(keys) != len(selection)
                or len(set(keys)) != len(keys) or (all_projects and len(selection) != len(enrolled))
                or not all(item["key"] and re.fullmatch(REPO_NAME.decode("ascii"), item["name"]) for item in selection)):
            raise OperatorError("La sélection GitLab a changé. Actualise les projets à surveiller.")
        for item in selection:
            self.require_project_token(item)
        self.ensure_usage()
        if ACTIVATION.exists() or ACTIVATION.is_symlink():
            raise OperatorError("La collecte est déjà activée.")
        self.remember([item["key"] for item in selection])
        try:
            self.write_scope(names)
        except OSError:
            self.remember(settings["selected"])
            raise
        RESTORED.unlink(missing_ok=True)
        self.activation_revision = secrets.token_hex(16)
        self.retry_at = 0

    def write_scope(self, names):
        with tempfile.NamedTemporaryFile(mode="w", encoding="ascii", dir=ACTIVATION.parent,
                                         prefix=".poll-", delete=False) as handle:
            pending = Path(handle.name)
            try:
                handle.write("\n".join(names) + "\n")
                os.fchown(handle.fileno(), -1, POLLER_UID)
                os.fchmod(handle.fileno(), 0o640)
                handle.flush()
                os.fsync(handle.fileno())
                pending.replace(ACTIVATION)
            finally:
                pending.unlink(missing_ok=True)


class OperatorRequest(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(2)
        _, uid, _ = struct.unpack("3i", self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != STATUS_UID:
            return
        try:
            data = self.rfile.readline(8193)
            if len(data) > 8192 or not data.endswith(b"\n"):
                return
            request = json.loads(data)
            result = self.server.operator.handle(request["action"], request["user"], request.get("values", {}))
        except OperatorError as error:
            result = {"error": str(error)}
        except (KeyError, TypeError, OSError, subprocess.TimeoutExpired, ValueError):
            result = {"error": "Reviewd n’a pas pu terminer l’action. Vérifie les réglages et réessaie."}
        try:
            self.wfile.write(json.dumps(result).encode() + b"\n")
        except OSError:
            pass


def run():
    shutdown = False

    def request_shutdown(*_):
        nonlocal shutdown
        shutdown = True

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, request_shutdown)
    operator = Operator()
    with socketserver.UnixStreamServer(SOCKET, OperatorRequest) as server:
        server.operator = operator
        server.timeout = 0.5
        os.chown(SOCKET, 0, STATUS_UID)
        os.chmod(SOCKET, 0o660)
        env = {"PATH": "/usr/bin:/bin", **{name: os.environ[name] for name in STATUS_ENV if name in os.environ}}
        status = subprocess.Popen((sys.executable, "-I", "-B", "/app/code/status.py"), user=STATUS_UID,
                                  group=STATUS_UID, extra_groups=[], env=env, stdin=subprocess.DEVNULL)
        try:
            while not shutdown and status.poll() is None:
                operator.tick()
                server.handle_request()
            return 0 if shutdown else 1
        finally:
            stop(status, 1)
            operator.close_login()
            stop(operator.poller, 8)
            stop(operator.token_check, 1, group=True)
            Path(SOCKET).unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(run())
