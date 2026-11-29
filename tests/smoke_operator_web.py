"""Exercise the installed dashboard, role lookup and write gate without external services."""

import base64
import fcntl
import hashlib
import json
import os
import re
import runpy
import sqlite3
from html import escape
from html.parser import HTMLParser
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlencode, urlsplit

APP_CODE = Path(os.environ.get("REVIEWD_TEST_APP_CODE", "/app/code"))
APP_DATA = Path(os.environ.get("REVIEWD_TEST_APP_DATA", "/app/data"))
HTTP_PORT = int(os.environ.get("REVIEWD_TEST_HTTP_PORT", "8080"))
SCIM_PORT = int(os.environ.get("REVIEWD_TEST_SCIM_PORT", "3007"))


class SCIM(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        path = urlsplit(self.path)
        assert path.path == "/v2/Users"
        assert self.headers["Authorization"] == "Bearer synthetic-scim"
        username = parse_qs(path.query)["filter"][0].split('"')[1]
        person = {"id": f"synthetic-{username}", "userName": username, "active": username != "inactive",
                  "roles": [{"value": "admin"}] if username != "visitor" else []}
        raw = json.dumps({"totalResults": 1, "Resources": [person]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def request(path, *, user=None, data=None, origin="https://reviewd.example.org", source="127.0.0.1", policy=None):
    client = HTTPConnection("127.0.0.1", HTTP_PORT, timeout=20, source_address=(source, 0))
    headers = {"X-Remote-User": user} if user else {}
    if data is not None:
        headers.update({"Content-Type": "application/x-www-form-urlencoded", "Origin": origin})
    try:
        client.request("POST" if data is not None else "GET", path,
                       urlencode(data) if data is not None else None, headers)
        response = client.getresponse()
        body = response.read()
        if policy:
            assert response.getheader("Referrer-Policy") == "same-origin"
            assert response.getheader("Cache-Control") == "no-store"
            csp = response.getheader("Content-Security-Policy")
            assert "default-src 'none'" in csp and "form-action 'self'" in csp
            assert "frame-ancestors 'none'" in csp and "'unsafe-inline'" not in csp
            for tag, directive in ((b"style", "style-src"), (b"script", "script-src")):
                for source in re.findall(rb"<" + tag + rb">(.*?)</" + tag + rb">", body, re.S):
                    digest = base64.b64encode(hashlib.sha256(source).digest()).decode()
                    allowed = next(part for part in csp.split(";") if part.strip().startswith(directive + " "))
                    assert f"'sha256-{digest}'" in allowed.split()
        return response.status, body
    finally:
        client.close()


class Forms(HTMLParser):
    def __init__(self, body):
        super().__init__(convert_charrefs=True)
        self.forms, self.current = [], None
        self.feed(body.decode())

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            assert self.current is None
            self.current = {}
        elif tag == "input" and self.current is not None and attrs.get("type") == "hidden":
            self.current.setdefault(attrs.get("name"), []).append(attrs.get("value", ""))

    def handle_endtag(self, tag):
        if tag == "form":
            assert self.current is not None
            self.forms.append(self.current)
            self.current = None


def mutation(body, action, **values):
    candidates = [form for form in Forms(body).forms if form.get("action") == [action]
                  and ("key" not in values or form.get("key") == [values["key"]])]
    assert candidates, f"Form for {action} was not rendered"
    # Duplicate controls for the same project may share the same form contract.
    payloads = [{key: entries[0] for key, entries in form.items() if key and len(entries) == 1}
                for form in candidates]
    assert all(payload.get("csrf") and payload.get("action") == action for payload in payloads)
    assert all(payload == payloads[0] for payload in payloads), f"Ambiguous form for {action}"
    return {**payloads[0], **values}


manifest = json.loads((APP_CODE / "CloudronManifest.json").read_text())
codex = json.loads((APP_CODE / "codex/codex-package.json").read_text())
versions = (("Paquet Cloudron", manifest["version"]), ("Reviewd", manifest["upstreamVersion"]),
            ("Codex CLI", codex["version"]))

with HTTPServer(("127.0.0.1", SCIM_PORT), SCIM) as scim:
    thread = Thread(target=scim.serve_forever, daemon=True)
    thread.start()
    try:
        assert request("/health") == (200, b"ok\n")
        assert request("/")[0] == 403
        assert request("/", user="admin", source="127.0.0.2")[0] == 403
        assert request("/", user="inactive")[0] == 403
        assert request("/", user="visitor")[0] == 403
        for path, title in (("/", "Vue d’ensemble"), ("/projets", "Projets GitLab"), ("/configuration", "Configuration")):
            assert request(path)[0] == 403 and request(path, user="visitor")[0] == 403
            status, body = request(path, user="admin", policy=True)
            assert status == 200 and f'<h1 tabindex="-1">{title}</h1>'.encode() in body and b"<main>" in body
            assert all(f'<span>{label} <b>{escape(version)}</b></span>'.encode() in body for label, version in versions)
            assert f'href="{path}" aria-current=page'.encode() in body
            assert b"synthetic-access" not in body and b"synthetic-refresh" not in body
        status, body = request("/", user="admin")
        assert status == 200 and "Surveillance en pause".encode() in body and "Connectée".encode() in body, status
        status, body = request("/configuration", user="admin")
        assert status == 200
        payload = {"csrf": mutation(body, "save-interval")["csrf"], "action": "pause"}
        assert request("/settings", user="admin", data=payload, origin="null")[0] == 403
        assert request("/settings", user="admin", data=payload, origin="https://foreign.example.org")[0] == 403
        assert request("/settings", user="other-admin", data=payload)[0] == 403
        assert request("/settings", user="visitor", data=payload)[0] == 403
        assert request("/settings", user="admin", data={**payload, "csrf": "wrong"})[0] == 403
        assert request("/settings", user="admin", data={**payload, "action": "unknown"})[0] == 400
        status, image = request("/icon.png")
        assert status == 200 and image.startswith(b"\x89PNG\r\n\x1a\n")
        assert request("/app/data/codex/auth.json", user="admin")[0] == 404
        assert request("/app/data/worker/id_ed25519", user="admin")[0] == 404
        config = APP_DATA / "config/config.yaml"
        activation = APP_DATA / "poll-repository"
        original = config.read_bytes()
        repos = [{"name": name, "path": f"/app/data/{name}", "provider": "gitlab", "repo_slug": f"team/{name}",
                  "bot": f"project_{i}_bot_fixture",
                  "gitlab_project_id": i, "gitlab": {"url": "https://gitlab.example.org", "token": "synthetic-project-secret"}}
                 for i, name in enumerate(("atlas", "beta"), start=1)]
        with sqlite3.connect(APP_DATA / "state/state.db") as db:
            db.executemany("INSERT INTO reviews(repo_slug,pr_id,source_commit,status) VALUES (?,?,?,?)", [
                ("https://gitlab.example.org/1", 1, "a" * 40, "success"), ("https://gitlab.example.org/2", 2, "b" * 40, "running"),
            ])
        try:
            config.write_text(json.dumps({"operator_only": True, "repos": repos}))
            status, projects = request("/projets", user="admin", policy=True)
            assert status == 200 and b'name="action" value="enable"' not in projects
            assert b'name="key" value="https://gitlab.example.org/1"' in projects
            assert b'name="key" value="https://gitlab.example.org/2"' in projects
            assert b'name="action" value="enable-hook"' in projects
            status, body = request("/", user="admin")
            assert status == 200 and b'name="action" value="list-mrs"' in body
            assert b'/fiche?project=https%3A%2F%2Fgitlab.example.org%2F1&amp;mr=1' in body
            assert request("/gitlab/webhook")[0] == 404
            assert request("/gitlab/webhook", data={"ignored": "true"})[0] == 403
            assert "Terminées</dt><dd>1".encode() in body and b"En cours</dt><dd>0" in body
            assert "À vérifier</dt><dd>1".encode() in body and b"team/atlas" in body
            assert b"synthetic-project-secret" not in projects + body
            card = "/fiche?project=https%3A%2F%2Fgitlab.example.org%2F1"
            assert request(card, user="visitor")[0] == 403
            status, body = request(card, user="admin")
            assert status == 200 and b"team/atlas" in body and b"team/beta" not in body
            assert all(f'<span>{label} <b>{escape(version)}</b></span>'.encode() in body for label, version in versions)
            assert b"Merge request !1" in body
            status, body = request("/fiche/0/acces", user="admin")
            assert status == 409 and b"Lien de fiche ambigu" in body and b"team/atlas" not in body

            # Two pre-existing pages, under different Cloudron accounts.
            with os.fdopen(os.open(activation, os.O_WRONLY | os.O_EXCL | os.O_CREAT, 0o600), "w") as handle:
                handle.write("atlas\n")
            _, tab_a = request("/projets", user="admin")
            _, tab_b = request("/configuration", user="other-admin")
            assert "Projets sélectionnés · 1. Projets effectivement surveillés · 0.".encode() in tab_a
            assert "Projet sélectionné pour la collecte".encode() in request(card, user="admin")[1]
            pause = mutation(tab_a, "pause")
            save = mutation(tab_b, "save-interval", interval="120")
            # Cadence respects the service's idle lease, even from an active page.
            assert request("/settings", user="other-admin", data=save)[0] == 422
            assert request("/settings", user="admin", data=pause)[0] == 303
            assert not activation.exists()

            before = config.read_bytes()
            mode = config.parent.stat().st_mode & 0o777
            config.parent.chmod(0o500)
            try:
                status, rejected = request("/settings", user="other-admin", data=save)
                assert status == 422 and b'role="alert"' in rejected
                assert "Intervalle enregistré · 60 s".encode() in rejected
                assert b'name="interval" type="number" min="60" max="3600" value="120"' in rejected
                assert config.read_bytes() == before
            finally:
                config.parent.chmod(mode)
            assert request("/settings", user="other-admin", data=mutation(rejected, "save-interval", interval="120"))[0] == 303
            assert not activation.exists()
            current = config.read_bytes()
            status, duplicate = request("/settings", user="other-admin", data=save)
            assert status == 409 and "L’intervalle a changé dans une autre session".encode() in duplicate
            assert b'<b>2 min</b>' in duplicate
            assert request("/settings", user="other-admin", data={**save, "interval": "180"})[0] == 409
            assert request("/settings", user="admin", data=pause)[0] == 422
            assert config.read_bytes() == current
            for user in ("admin", "other-admin"):
                status, body = request("/configuration", user=user)
                assert status == 200 and b'<b>2 min</b>' in body
                status, body = request("/", user=user)
                assert status == 200
                assert "Collecte globale suspendue.".encode() in body
                status, card_body = request(card, user=user)
                assert status == 200 and "Surveillance en pause".encode() in card_body
                assert "Collecte globale suspendue.".encode() in card_body
                assert re.search(rb"^poll_interval_seconds: 120$", config.read_bytes(), re.M)

            # While a publication holds the shared lease, a project suspension
            # is refused. Install the current marker format so the supervisor
            # has no legacy inode to replace before the lease is acquired.
            pending = activation.with_name("poll-repository-web-fixture")
            with pending.open("x") as handle:
                handle.write("atlas\nbeta\n")
                os.fchown(handle.fileno(), 0, 10001)
                os.fchmod(handle.fileno(), 0o640)
            pending.replace(activation)
            # Keep the second operator's cadence form from before either pause.
            _, cadence_before_pause = request("/configuration", user="other-admin")
            save_after_pause = mutation(cadence_before_pause, "save-interval", interval="180")
            _, card_body = request(card, user="admin")
            project_pause = mutation(card_body, "pause-project", key="https://gitlab.example.org/1")
            with activation.open("rb") as lease:
                fcntl.flock(lease, fcntl.LOCK_SH)
                status, blocked = request("/settings", user="admin", data=project_pause)
                assert status == 422 and "Une publication GitLab est en cours".encode() in blocked, status
                assert activation.read_text() == "atlas\nbeta\n"
            assert request("/settings", user="admin", data=project_pause)[0] == 303
            assert activation.read_text() == "beta\n"
            _, page = request("/projets", user="admin")
            assert request("/settings", user="admin", data=mutation(page, "pause"))[0] == 303
            assert request("/settings", user="other-admin", data=save_after_pause)[0] == 303
            assert not activation.exists()
            status, cadence_after = request("/configuration", user="other-admin")
            assert status == 200 and b'<b>3 min</b>' in cadence_after
            assert re.search(rb"^poll_interval_seconds: 180$", config.read_bytes(), re.M)
            for project, selection in ((1, "Projet hors sélection de collecte"),
                                       (2, "Surveillance en pause")):
                status, card_after = request(f"/fiche?project=https%3A%2F%2Fgitlab.example.org%2F{project}", user="admin")
                assert status == 200 and selection.encode() in card_after
                if project == 2:
                    assert "Collecte globale suspendue.".encode() in card_after

            shared_repos = [{**{key: value for key, value in repo.items() if key != "gitlab"},
                             "bot": "group_42_bot_fixture"} for repo in repos]
            config.write_text(json.dumps({"operator_only": True, "repos": shared_repos, "gitlab": {
                "url": "https://gitlab.example.org", "token": "synthetic-group-secret",
                "bot": "group_42_bot_fixture", "shared": True,
            }}))
            status, body = request("/projets", user="admin")
            assert status == 200
            assert "Catalogue du groupe".encode() in body and b'name="action" value="browse-projects"' in body
            assert b"synthetic-group-secret" not in body

            remove_group = mutation(body, "remove-shared")
            before = config.read_bytes()
            status, rejected = request("/settings", user="admin", data=remove_group)
            assert status == 422 and config.read_bytes() == before
            assert "Le retrait est refusé tant que des projets utilisent ce jeton".encode() in rejected
            assert b'/fiche?project=https%3A%2F%2Fgitlab.example.org%2F1' in rejected
            assert b'/fiche?project=https%3A%2F%2Fgitlab.example.org%2F2' in rejected
            for identifier in (1, 2):
                key = f"https://gitlab.example.org/{identifier}"
                status, enrolled_card = request(f"/fiche?project=https%3A%2F%2Fgitlab.example.org%2F{identifier}", user="admin")
                assert status == 200
                remove = mutation(enrolled_card, "remove-project", key=key)
                if identifier == 1:
                    assert request("/settings", user="admin", data={**remove, "key": "https://gitlab.example.org/2"})[0] == 403
                assert request("/settings", user="admin", data=remove)[0] == 303
            status, archive = request(card, user="admin")
            assert status == 200 and b"Merge request !1" in archive and b'name="credential" required' in archive
            assert b'<option value="">Choisir un type de jeton</option>' in archive
            restore = mutation(archive, "reenroll", key="https://gitlab.example.org/1", credential="group")
            before = config.read_bytes()
            assert request("/settings", user="admin", data={**restore, "key": "https://gitlab.example.org/2"})[0] == 403
            status, retry = request("/settings", user="admin", data={**restore, "shared_revision": "old"})
            assert status == 422 and b"team/atlas" in retry and b"Merge request !1" in retry
            assert b"Le jeton de groupe est absent ou a chang" in retry and b"synthetic-group-secret" not in retry
            assert config.read_bytes() == before
        finally:
            activation.unlink(missing_ok=True)
            config.write_bytes(original)
    finally:
        scim.shutdown()
        thread.join()

print("REVIEWD_WEB_ADMIN_AND_CSRF=PASS")

status_functions = runpy.run_path(str(APP_CODE / "status.py"))
picker = status_functions["project_picker"]
page = {"origin": "https://gitlab.example.org", "search": '"<query>', "page": 2, "has_next": True, "remaining": 4,
        "choices": {"10": "team/alpha", "11": "team/beta"}, "shared_revision": "synthetic-revision"}
html = picker("synthetic-csrf", page)
assert 'name="interval"' not in html
assert 'name="project" value="10"' in html and 'name="project" value="11"' in html
assert 'name="project" value="10" checked' in html and 'name="project" value="11" checked' not in html
assert "&quot;&lt;query&gt;" in html
assert "Page précédente" in html and "Page suivante" in html
assert ">Ajouter</button>" in html

# The monitored card displays the same confirmed interval; paused cards above
# instead show the selection and reason for the paused collection.
activity = {"completed": 0, "running": 0, "queued": 0, "attention": 0, "recent": [], "manual": []}
card = {"key": "https://gitlab.example.org/1", "origin": "https://gitlab.example.org", "slug": "team/atlas",
        "bot": "project_1_bot_fixture", "uses_shared": False, "dedicated": True, "token_configured": True,
        "credential_revision": "synthetic-revision", "scan": {},
        "collection": {"selected": True, "monitored": True, "reason": None, "access": None}}
result = {"card": card, "activity": activity, "armed": True, "manual_running": False,
          "collection_paused": False, "poll_interval": 180, "activation_revision": "synthetic-revision",
          "legacy_page": 1, "legacy_more": False}
monitored = status_functions["card_view"](result, "synthetic-csrf", project_token="synthetic-project-csrf")
assert "Intervalle global · 3 min".encode() in monitored
