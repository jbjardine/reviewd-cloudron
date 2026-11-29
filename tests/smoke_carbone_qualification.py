"""Browser-to-persistence qualification with fake services; no container or real account.

Run with PYTHONPATH=<patched-reviewd-src>:. python3 tests/smoke_carbone_qualification.py.
"""

import io
import itertools
import json
import os
import ssl
import subprocess
from contextlib import ExitStack, contextmanager, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch

import httpx
import yaml
from playwright.sync_api import expect, sync_playwright

from cloudron import service, settings, status
from reviewd import cloudron_requests as requests
from reviewd.state import StateDB
from smoke_carbone_browser import rendered

ORIGIN_A = "https://a.gitlab.example.invalid"
ORIGIN_B = "https://b.gitlab.example.invalid"
KEY_A, KEY_B = (f"{origin}/42" for origin in (ORIGIN_A, ORIGIN_B))
TOKEN = "synthetic-project-token"


class SCIM(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        assert self.headers.get("Authorization") == "Bearer synthetic-scim"
        raw = json.dumps({"totalResults": 1, "Resources": [{"id": "fixture-admin", "userName": "admin",
                          "active": True, "roles": [{"value": "admin"}]}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@contextmanager
def running(server):
    with server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


def gitlab(request):
    assert request.url.host == "b.gitlab.example.invalid"
    assert request.headers["PRIVATE-TOKEN"] == TOKEN
    if request.url.path == "/api/v4/user":
        return httpx.Response(200, json={"username": "project_42_bot_fixture", "bot": True, "is_admin": False})
    assert request.url.path == "/api/v4/projects/team/atlas"
    return httpx.Response(200, json={"id": 42, "path_with_namespace": "team/atlas", "visibility": "private",
                                     "archived": False})


def fixture_client(origin, token):
    return httpx.Client(base_url=f"{origin}/api/v4/", headers={"PRIVATE-TOKEN": token},
                        transport=httpx.MockTransport(gitlab))


def exercise(browser, origin, config, activation):
    with browser.new_context(ignore_https_errors=True, locale="fr-FR", extra_http_headers={"X-Remote-User": "admin"}) as context:
        external = []
        def only_fixture(route):
            if not route.request.url.startswith(origin + "/"):
                external.append(route.request.url)
                route.abort()
            else:
                route.continue_()
        context.route("**/*", only_fixture)
        projects, cadence = context.new_page(), context.new_page()
        projects.goto(origin + "/projets")
        with rendered(projects):
            projects.locator(".proline .project").filter(has_text="team/atlas").click()
        bookmark = projects.url
        projects.get_by_role("link", name="Détails de surveillance").click()
        expect(projects.get_by_text(ORIGIN_A, exact=False)).to_be_visible()
        assert ORIGIN_A in projects.locator("main").inner_text()
        expect(projects.get_by_text("Surveillance en pause", exact=True)).to_be_visible()
        cadence.goto(origin + "/configuration")

        # A remembered selection starts off; turning it on arms only this
        # project, and turning off the last project suspends collection.
        monitoring = projects.get_by_role("switch", name="Surveillance du projet").first
        expect(monitoring).to_have_attribute("aria-checked", "false")
        with rendered(projects):
            monitoring.click()
        expect(monitoring).to_have_attribute("aria-checked", "true")
        assert activation.is_file()
        with rendered(projects):
            monitoring.click()
        expect(monitoring).to_have_attribute("aria-checked", "false")
        assert not activation.exists()

        # Both pages were open before either mutation; use ordinary controls.
        cadence.get_by_role("button", name="Modifier la fréquence").click()
        cadence.get_by_label("Minutes : secondes").fill("2:00")
        with rendered(cadence):
            cadence.locator("#cadence-form").get_by_role("button", name="Enregistrer", exact=True).click()
        projects.reload()
        cadence.reload()
        projects.get_by_role("link", name="Détails de surveillance").click()
        expect(projects.get_by_text("Projet hors sélection de collecte", exact=True)).to_be_visible()
        expect(cadence.locator("#cadence .cadence-read b")).to_have_text("2 min")
        stored = yaml.safe_load(config.read_text())
        assert KEY_A not in stored["operator_selection"] and stored["poll_interval_seconds"] == 120
        print("F02_BROWSER_TO_PERSISTENCE=PASS")

        # Remove A, then enroll the same numeric ID and slug on B through the UI.
        if projects.get_by_text("Retirer de Reviewd", exact=True).count():
            projects.get_by_text("Retirer de Reviewd", exact=True).click()
            with rendered(projects):
                projects.get_by_role("button", name="Confirmer le retrait").click()
        else:
            projects.goto(origin + "/projets")
            projects.locator('.management-link a[href="#gitlab"]').click()
            removal = projects.locator("details").filter(has=projects.get_by_text("Retirer un projet", exact=True))
            removal.locator("summary").click()
            with rendered(projects):
                removal.get_by_role("button", name="Retirer", exact=True).click()
        expect(projects.get_by_text("Projet archivé")).to_be_visible()
        projects.goto(origin + "/projets")
        projects.get_by_role("link", name="Ajouter un projet").click()
        enrollment = projects.get_by_role("dialog", name="Ajouter un projet")
        expect(enrollment).to_be_visible()
        enrollment.get_by_label("Avec un jeton dédié", exact=True).check()
        enrollment.get_by_label("URL GitLab (pour un chemin seul)").fill(ORIGIN_B)
        enrollment.get_by_label("Chemin ou URL HTTPS du projet").fill("team/atlas")
        enrollment.get_by_label("Jeton du projet").fill(TOKEN)
        with rendered(projects):
            enrollment.get_by_role("button", name="Ajouter", exact=True).click()
        with rendered(projects):
            projects.locator(".proline .project").filter(has_text="team/atlas").click()
        card_b = projects.url
        projects.get_by_role("link", name="Détails de surveillance").click()
        expect(projects.get_by_text(ORIGIN_B, exact=False)).to_be_visible()
        assert ORIGIN_B in projects.locator("main").inner_text()
        projects.goto(bookmark)
        expect(projects.get_by_text("Projet archivé")).to_be_visible()
        assert ORIGIN_A in projects.locator("main").inner_text() and ORIGIN_B not in projects.locator("main").inner_text()
        projects.get_by_text("Réinscrire le projet", exact=True).click()
        expect(projects.get_by_text("Les inscriptions actuelles utilisent une autre instance GitLab.")).to_be_visible()
        assert projects.get_by_role("button", name="Réinscrire ce projet").count() == 0
        assert TOKEN not in projects.content()
        assert not external, external
        print("F01_BOOKMARK_TWO_ORIGINS=PASS")

        if os.environ.get("REVIEWD_QUALIFY_LAYOUT") == "1":
            # The JBJ-492 smoke exercises long names and three mobile sizes.
            # This extends layout coverage to desktop widths and active/archive cards.
            for width in (320, 360, 390, 480, 768, 1024, 1280, 1440):
                projects.set_viewport_size({"width": width, "height": 844})
                for url in (origin + "/", origin + "/projets", card_b, bookmark, origin + "/configuration", origin + "/configuration/gitlab", origin + "/configuration/chatgpt"):
                    projects.goto(url)
                    assert projects.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), (width, url)
                    versions = projects.locator(".version-row span")
                    assert versions.count() == 3, (width, url)
                    elements = [versions.nth(index) for index in range(3)] + [projects.locator(".iconswitch")]
                    boxes = [element.bounding_box() for element in elements]
                    assert all(boxes), (width, url, boxes)
                    for first, second in itertools.combinations(boxes, 2):
                        assert (first["x"] + first["width"] <= second["x"] or
                                second["x"] + second["width"] <= first["x"] or
                                first["y"] + first["height"] <= second["y"] or
                                second["y"] + second["height"] <= first["y"]), (width, url, boxes)
            print("CARBONE_LAYOUT_320_1440=PASS")


def main():
    with TemporaryDirectory() as directory, ExitStack() as stack:
        root = Path(directory)
        config, database = root / "config.yaml", root / "state.db"
        config.write_text(yaml.safe_dump({"operator_only": True, "repos": [{
            "name": "project-42", "provider": "gitlab", "repo_slug": "team/atlas", "gitlab_project_id": 42,
            "bot": "project_42_bot_fixture", "gitlab": {"url": ORIGIN_A, "token": TOKEN},
        }], "operator_selection": [KEY_A]}))
        StateDB(str(database)).close()
        stack.enter_context(patch.object(settings, "CONFIG", config))
        stack.enter_context(patch.object(settings, "STATE_DB", str(database)))
        stack.enter_context(patch.object(settings, "RESTORED", root / "restored"))
        stack.enter_context(patch.object(settings, "gitlab_client", fixture_client))
        stack.enter_context(patch.object(requests, "STATE_DB", str(database)))
        stack.enter_context(patch.object(service, "ACTIVATION", root / "activation"))
        stack.enter_context(patch.object(service, "RESTORED", root / "restored"))
        stack.enter_context(patch.object(service, "LOCK", str(root / "lease.lock")))
        # The local synthetic marker cannot have Cloudron's root ownership.
        stack.enter_context(patch.object(service, "POLLER_UID", os.getgid()))
        stack.enter_context(patch.object(service, "selected_repositories", lambda path: path.read_text().splitlines()))
        requests.initialize()
        operator = service.Operator()

        def child(_uid, module, action, data=None, **_kwargs):
            if module == "codex_account" and action == "check":
                return {"auth": "connected"}
            if module == "codex_account" and action == "access":
                return {"primary": "chatgpt", "fallback": False, "api_key_set": False}
            if module == "codex_account" and action == "refresh":
                return {"auth": "connected", "included_usage_allowed": True}
            assert module == "settings", (module, action)
            output = io.StringIO()
            with patch("sys.stdin", io.StringIO(json.dumps(data or {}))), redirect_stdout(output):
                settings.main(action)
            return json.loads(output.getvalue() or "{}")

        stack.enter_context(patch.object(service, "run_child", child))
        stack.enter_context(patch.object(status, "operator", lambda action, user, values=None: operator.handle(action, user, values or {})))
        stack.enter_context(patch.dict(os.environ, {"CLOUDRON_PROXY_AUTH": "1"}))
        cert, key = root / "cert.pem", root / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=127.0.0.1", "-out", str(cert), "-keyout", str(key)],
                       check=True, capture_output=True)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        with running(HTTPServer(("127.0.0.1", 0), SCIM)) as scim:
            web = HTTPServer(("127.0.0.1", 0), status.StatusHandler)
            web.socket = tls.wrap_socket(web.socket, server_side=True)
            stack.enter_context(patch.object(status, "PROXY_IP", "127.0.0.1"))
            stack.enter_context(patch.object(status, "SCIM_TOKEN", "synthetic-scim"))
            stack.enter_context(patch.object(status, "SCIM_ORIGIN", f"http://127.0.0.1:{scim}"))
            stack.enter_context(patch.object(status, "APP_ORIGIN", f"https://127.0.0.1:{web.server_port}"))
            stack.enter_context(patch.object(status, "ICON", Path(__file__).resolve().parents[1] / "icon.png"))
            with running(web), sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                exercise(browser, status.APP_ORIGIN, config, root / "activation")
                browser.close()


if __name__ == "__main__":
    main()
