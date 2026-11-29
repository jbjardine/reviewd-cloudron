"""Run with PYTHONPATH=. python3 tests/smoke_carbone_browser.py (Playwright Chromium)."""

import copy
import io
import json
import os
import ssl
import subprocess
from contextlib import contextmanager, redirect_stderr
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import parse_qs

from playwright.sync_api import expect, sync_playwright

from cloudron import status

SYNTHETIC_TOKEN = "synthetic-gitlab-token"
WEBHOOK_SECRET = "w" * 43
PROJECT = "https://gitlab.example.org/42"
REPO = {
    "name": "atlas", "key": PROJECT, "origin": "https://gitlab.example.org", "slug": "team/atlas",
    "bot": "atlas-bot", "token_configured": True, "hook_enabled": False, "dedicated": True,
    "uses_shared": False, "collection": {"selected": True, "monitored": False, "reason": "global-pause", "access": None},
    "scan": {}, "credential_revision": "fixture", "token": SYNTHETIC_TOKEN,
}
STATE = {
    "mode": "paused", "armed": False, "auth": "connected", "usage_allowed": None, "device": None,
    "recovery_check": False, "repos": [REPO], "remaining": 9, "activation_revision": "fixture",
    "instance_origin": "https://gitlab.example.org", "instance_revision": "fixture",
    "shared_origin": "", "shared_revision": "", "interval_revision": 0, "poll_interval": 60,
    "activity": {"running": 0, "completed": 0, "attention": 0, "uncertain": 0, "queued": 0, "recent": [], "manual": []},
}


class SCIM(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        assert self.headers["Authorization"] == "Bearer synthetic-scim"
        user = "visitor" if "visitor" in self.path else "admin"
        person = {"id": user, "userName": user, "active": True,
                  "roles": [{"value": "admin"}] if user == "admin" else []}
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"totalResults": 1, "Resources": [person]}).encode())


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


@contextmanager
def rendered(page):
    """Wait for the enhanced UI to finish applying an interaction response."""
    page.evaluate("""() => {
        window.__reviewdTestRendered = false;
        document.addEventListener('reviewd:render', () => { window.__reviewdTestRendered = true; }, {once: true});
    }""")
    yield
    page.wait_for_function("() => window.__reviewdTestRendered === true")


class Fixture:
    def __init__(self):
        self.state = copy.deepcopy(STATE)
        self.mutations = []
        self.requests = []
        self.selection_changes = []
        self.option_changes = []
        self.hook_actions = []

    def operator(self, action, _user, values=None):
        if action == "state":
            return copy.deepcopy(self.state)
        if action == "project-card":
            assert values["key"] == PROJECT
            return {**self.state, "card": self.state["repos"][0], "legacy_page": 1, "legacy_more": False,
                    "collection_paused": True, "manual_running": False}
        if action == "enable-hook":
            assert values["name"] == PROJECT
            self.hook_actions.append(action)
            self.state["repos"][0]["hook_enabled"] = True
            return {"hook": {"slug": "team/atlas", "bot": "atlas-bot", "secret": WEBHOOK_SECRET}}
        if action == "disable-hook":
            assert values["name"] == PROJECT
            self.hook_actions.append(action)
            self.state["repos"][0]["hook_enabled"] = False
            return {"hook": {}}
        if action == "list-mrs":
            assert values["name"] == PROJECT
            return {"mrs": {"key": PROJECT, "slug": "team/atlas", "page": 1, "has_next": False,
                            "choices": [{"iid": 7, "title": "MR synthétique"}]}}
        if action == "enqueue":
            assert values == {"name": PROJECT, "iid": "7"}
            self.requests.append(values)
            self.state["activity"]["manual"] = [{"project": copy.deepcopy(self.state["repos"][0]),
                                                  "slug": "team/atlas", "iid": 7, "status": "queued",
                                                  "created_at": "2026-11-28 09:00:00", "finished_at": None}]
            return {"queued": True}
        if action in {"pause-project", "resume-project"}:
            assert values == {"key": PROJECT, "revision": self.state["activation_revision"]}, values
            active = action == "resume-project"
            self.selection_changes.append(action)
            self.state["armed"] = active
            self.state["repos"][0]["collection"].update(selected=active, monitored=active,
                                                         reason=None if active else "outside")
            self.state["activation_revision"] = f"selection-{len(self.selection_changes)}"
            return {"ok": True}
        if action == "save-review-options":
            repo = self.state["repos"][0]
            assert values["key"] == PROJECT and values["revision"] == repo["review_options_revision"], values
            repo["review_options"][values["option"]] = values["enabled"]
            self.option_changes.append(values)
            repo["review_options_revision"] = f"options-{len(self.option_changes)}"
            return {"ok": True}
        if action == "save-interval":
            self.mutations.append(values["interval"])
            value = int(values["interval"])
            if value < 60:
                return {"error": "Entre 60 et 3 600 secondes."}
            if value == 180:
                raise OSError("Synthetic unavailable operator socket")
            self.state["poll_interval"] = value
            self.state["interval_revision"] += 1
            return {"ok": True}
        raise AssertionError(action)


def exercise(browser, origin, fixture):
    for identity in ({}, {"X-Remote-User": "visitor"}):
        with browser.new_context(ignore_https_errors=True, locale="fr-FR", extra_http_headers=identity) as denied:
            page = denied.new_page()
            for route in ("/", "/projets", "/configuration", "/configuration/gitlab", "/configuration/chatgpt"):
                assert page.goto(origin + route).status == 403

    with browser.new_context(ignore_https_errors=True, locale="fr-FR", extra_http_headers={"X-Remote-User": "admin"}) as admin:
        log = []
        page = admin.new_page()
        fixture.state["chatgpt_checked_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%d 09:35:00")
        fixture.state["repos"][0]["icon"] = "server"
        fixture.state["armed"] = True
        page.on("console", lambda message: log.append(message.text) if message.type == "error" else None)
        page.on("pageerror", lambda error: log.append(str(error)))
        def check_document():
            html = page.content()
            assert SYNTHETIC_TOKEN not in html and WEBHOOK_SECRET not in html and "synthetic-scim" not in html
            assert page.evaluate("({local: localStorage.length, session: sessionStorage.length})") == {"local": 0, "session": 0}

        home = page.goto(origin)
        expect(page.get_by_role("heading", name="Vue d’ensemble")).to_be_visible()
        expect(page.locator(".workarea .panel")).to_contain_text("Aucune revue en cours")
        expect(page.locator(".workarea .projects")).to_contain_text("atlas")
        expect(page.locator(".workarea .projects .picon svg rect")).to_have_count(2)
        expect(page.get_by_role("navigation", name="Application").locator("svg")).to_have_count(3)
        expect(page.get_by_role("group", name="Apparence").get_by_role("radio")).to_have_count(3)
        assert "'unsafe-inline'" not in home.headers["content-security-policy"]
        assert home.headers["cache-control"] == "no-store"
        assert page.locator(".frame").evaluate("frame => getComputedStyle(frame).display") == "grid"
        expect(page.locator(".lower .facts dd").nth(1)).to_contain_text("Connectée · vérifiée à 09:35")
        assert page.locator(".lower .facts dd").nth(1).locator("time").get_attribute("title").endswith(" UTC")
        fixture.state["chatgpt_checked_at"] = None
        fixture.state["repos"][0]["icon"] = "unrecognized"
        page.reload()
        expect(page.locator(".lower .facts dd").nth(1)).to_contain_text("Connectée · date inconnue")
        expect(page.locator(".workarea .projects .picon svg circle")).to_have_count(1)
        fixture.state["armed"] = False
        check_document()
        page.get_by_role("link", name="Revue à la demande").click()
        expect(page.locator("#review-tools")).to_have_attribute("open", "")
        page.get_by_role("button", name="Voir les MR ouvertes").click()
        expect(page.get_by_role("button", name="Demander une revue")).to_be_visible()
        expect(page.get_by_label("Merge request")).to_have_value("7")
        page.get_by_role("button", name="Demander une revue").click()
        expect(page).to_have_url(origin + "/#review")
        expect(page.locator("#review-tools")).to_have_attribute("open", "")
        expect(page.get_by_text("En file d’attente")).to_be_visible()
        assert fixture.requests == [{"name": PROJECT, "iid": "7"}]
        check_document()
        nav = page.get_by_role("navigation", name="Application")
        nav.get_by_role("link", name="Projets").click()
        expect(nav.get_by_role("link", name="Projets")).to_have_attribute("aria-current", "page")
        project_form = page.locator('.projectops form')
        assert status.valid_csrf("admin", project_form.locator('input[name="csrf"]').input_value(), target=PROJECT)
        assert project_form.locator('input[name="key"]').input_value() == PROJECT
        check_document()
        page.locator(".proline .project").filter(has_text="team/atlas").click()
        expect(page.get_by_role("heading", name="atlas", exact=True)).to_be_visible()
        expect(page.locator(".caption")).to_contain_text("team/atlas")
        check_document()
        nav.get_by_role("link", name="Configuration").click()
        expect(page.get_by_role("heading", name="Configuration")).to_be_visible()
        page.locator('a[href="/configuration/gitlab"]').click()
        expect(page).to_have_url(origin + "/configuration/gitlab")
        expect(page.get_by_role("heading", name="GitLab", exact=True)).to_be_visible()
        page.get_by_text("Configurer l’instance", exact=True).click()
        expect(page.get_by_label("Adresse HTTPS de l’instance")).to_have_value("https://gitlab.example.org")
        instance_form = page.locator('form:has(input[name="action"][value="save-origin"])')
        assert status.valid_csrf("admin", instance_form.locator('input[name="csrf"]').input_value())
        check_document()
        page.get_by_role("dialog").get_by_role("button", name="Fermer").click()
        page.locator("a.back").click()
        page.locator('a[href="/configuration/chatgpt"]').click()
        expect(page).to_have_url(origin + "/configuration/chatgpt")
        expect(page.get_by_role("heading", name="ChatGPT", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="Vérifier la connexion")).to_be_visible()
        chat_form = page.locator('form:has(input[name="action"][value="refresh"])')
        assert status.valid_csrf("admin", chat_form.locator('input[name="csrf"]').input_value())
        check_document()
        page.locator("a.back").click()
        page.get_by_role("button", name="Modifier la fréquence").click()
        field = page.get_by_label("Minutes : secondes")
        submit = page.locator("#cadence-form").get_by_role("button", name="Enregistrer", exact=True)
        field.fill("0:59")
        submit.click()
        assert fixture.mutations == [] and field.evaluate("input => input.validity.customError")
        field.evaluate("input => input.form.noValidate = true")
        field.evaluate("input => input.form.elements.csrf.value = 'invalid'")
        with rendered(page), page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/settings")) as forbidden:
            submit.click()
        assert forbidden.value.status == 403 and fixture.mutations == []
        expect(page.get_by_text("Actualise Reviewd avant de réessayer.")).to_be_visible()

        page.goto(origin + "/configuration")
        page.get_by_role("button", name="Modifier la fréquence").click()
        field.fill("0:59")
        field.evaluate("input => input.form.noValidate = true")
        with rendered(page), page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/settings")) as rejected:
            submit.click()
        assert rejected.value.status == 422
        expect(page.get_by_role("alert")).to_have_text("Entre 60 et 3 600 secondes.")
        expect(page.get_by_text("Intervalle enregistré · 60 s")).to_be_visible()
        check_document()

        field.fill("3:00")
        with rendered(page), page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/settings")) as unavailable:
            submit.click()
        assert unavailable.value.status == 503
        expect(page.get_by_role("alert")).to_contain_text("n’a pas confirmé l’action")
        expect(page.get_by_text("Intervalle enregistré · 60 s")).to_be_visible()
        check_document()

        field.fill("2:00")
        submit.click()
        expect(page).to_have_url(origin + "/configuration")
        expect(page.locator("#cadence .cadence-read b")).to_have_text("2 min")
        check_document()
        assert fixture.mutations == ["59", "180", "120"]

        page.goto(origin + "/#/projets")
        expect(page).to_have_url(origin + "/projets")
        page.locator(".proline .project").filter(has_text="team/atlas").click()
        page.get_by_role("link", name="Configurer le webhook").click()
        expect(page.locator("#webhook-info")).to_have_attribute("open", "")
        expect(page.locator("#webhook-info")).to_contain_text("Paramètres → Webhooks")
        hook_posts = []
        def record_hook(request):
            if request.method == "POST" and request.url.endswith("/settings"):
                fields = parse_qs(request.post_data or "")
                if fields.get("action", [""])[0] in {"enable-hook", "disable-hook"}:
                    hook_posts.append(fields["action"][0])
        page.on("request", record_hook)
        with rendered(page), page.expect_download() as download:
            page.get_by_role("switch", name="Commande dans GitLab").click()
        assert download.value.suggested_filename == "reviewd-webhook.txt"
        assert WEBHOOK_SECRET in download.value.path().read_text()
        download.value.delete()
        expect(page.get_by_role("heading", name="atlas", exact=True)).to_be_visible()
        hook = page.get_by_role("switch", name="Commande dans GitLab")
        expect(hook).to_have_attribute("aria-checked", "true")
        assert fixture.hook_actions == ["enable-hook"] and hook_posts == ["enable-hook"]
        with rendered(page):
            hook.click()
        assert page.url.split("#", 1)[0] == origin + status.card_url(PROJECT)
        expect(hook).to_have_attribute("aria-checked", "false")
        assert fixture.hook_actions == ["enable-hook", "disable-hook"] and hook_posts == fixture.hook_actions
        page.remove_listener("request", record_hook)
        check_document()

        page.goto(origin + "/#/fiche/0/acces")
        expect(page.get_by_role("alert")).to_contain_text("Lien de fiche ambigu")
        check_document()

        expires_soon = (datetime.now(timezone.utc).date() + timedelta(days=5)).isoformat()
        expired_on = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
        fixture.state["repos"][0].update(token_expiry=expires_soon, token_days=5)
        page.goto(origin + status.card_url(PROJECT))
        expect(page.locator(".token-panel")).to_contain_text(f"À renouveler avant le {expires_soon}")
        fixture.state["repos"][0].update(token_expiry=expired_on, token_days=-1)
        page.reload()
        expect(page.locator(".token-panel")).to_contain_text(f"Expiré le {expired_on}")
        expect(page.locator(".token-panel .collection")).to_contain_text("À vérifier")
        fixture.state["repos"][0].pop("token_expiry")
        fixture.state["repos"][0].pop("token_days")

        fixture.state["armed"] = True
        fixture.state["codex_access"] = {"primary": "chatgpt", "fallback": False, "api_key_set": False,
                                           "effective": "chatgpt", "routing_revision": "fixture"}
        page.goto(origin + "/configuration")
        route = page.locator(".routing-result a")
        expect(route).to_have_attribute("href", "/projets#gitlab")
        assert "Suspends la collecte" in route.get_attribute("title")
        assert "Gérer la collecte" in route.get_attribute("aria-label")
        assert page.locator('.ordered input[name="primary"]:disabled').count() == 2
        route.click()
        expect(page).to_have_url(origin + "/projets#gitlab")
        expect(page.locator("#gitlab")).to_have_attribute("open", "")
        fixture.state["armed"] = False
        assert admin.cookies() == []
        assert all(message.startswith("Failed to load resource:") for message in log), log

    with browser.new_context(ignore_https_errors=True, java_script_enabled=False,
                             extra_http_headers={"X-Remote-User": "admin"}) as no_script:
        page = no_script.new_page()
        page.goto(origin)
        page.get_by_role("link", name="Revue à la demande").click()
        page.locator("#review-tools > summary").click()
        expect(page.get_by_role("button", name="Voir les MR ouvertes")).to_be_visible()
        page.goto(origin + status.card_url(PROJECT))
        page.get_by_role("link", name="Détails de surveillance").click()
        page.locator("#project-diagnostics > summary").click()
        expect(page.locator("#project-diagnostics")).to_contain_text("https://gitlab.example.org")
        page.get_by_role("link", name="Configurer le webhook").click()
        page.locator("#webhook-info > summary").click()
        expect(page.locator("#webhook-info")).to_contain_text("Paramètres → Webhooks")


def exercise_navigation(browser, origin, fixture):
    fixture.state["repos"][0].update(
        review_options={"tests": True, "security": True, "performance": False, "inline": True},
        review_options_revision="options-0",
    )
    with browser.new_context(ignore_https_errors=True, locale="fr-FR", extra_http_headers={"X-Remote-User": "admin"},
                             viewport={"width": 390, "height": 360}) as context:
        page = context.new_page()
        posts, documents, errors = [], [], []
        page.on("request", lambda request: posts.append(parse_qs(request.post_data or ""))
                if request.method == "POST" and request.url.endswith("/settings") else None)
        page.on("request", lambda request: documents.append(request.url) if request.resource_type == "document" else None)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(origin)
        page.evaluate("""() => {
            window.__reviewdNodes = {document, main: document.querySelector('main'),
                                     nav: document.querySelector('nav[aria-label="Application"]')};
        }""")

        def unchanged_shell():
            assert page.evaluate("""() => document === window.__reviewdNodes.document &&
                document.querySelector('main') === window.__reviewdNodes.main &&
                document.querySelector('nav[aria-label="Application"]') === window.__reviewdNodes.nav""")
            assert len(documents) == 1, documents

        nav = page.get_by_role("navigation", name="Application")
        with rendered(page):
            nav.get_by_role("link", name="Projets").click()
        expect(page).to_have_url(origin + "/projets")
        unchanged_shell()

        # A remembered selection is off while the collector is globally paused.
        switch = page.get_by_role("switch", name="Surveillance de team/atlas")
        expect(switch).to_have_attribute("aria-checked", "false")
        assert switch.locator("xpath=ancestor::form").locator('input[name="action"]').input_value() == "resume-project"
        switch.focus()
        scroll_before = page.evaluate("window.scrollY")
        history_before = page.evaluate("history.length")
        with rendered(page):
            page.keyboard.press("Space")
        expect(page).to_have_url(origin + "/projets")
        expect(switch).to_have_attribute("aria-checked", "true")
        expect(switch).to_be_focused()
        assert abs(page.evaluate("window.scrollY") - scroll_before) <= 1
        assert page.evaluate("history.length") == history_before
        assert fixture.selection_changes == ["resume-project"] and len(posts) == 1
        unchanged_shell()

        with rendered(page):
            switch.click()
        expect(switch).to_have_attribute("aria-checked", "false")
        assert fixture.selection_changes == ["resume-project", "pause-project"] and len(posts) == 2
        assert [post["action"][0] for post in posts] == fixture.selection_changes
        unchanged_shell()

        with rendered(page):
            page.locator(".proline .project").filter(has_text="team/atlas").click()
        expect(page.get_by_role("heading", name="atlas", exact=True)).to_be_visible()
        unchanged_shell()
        option = page.get_by_role("switch", name="Tests", exact=True)
        expect(option).to_have_attribute("aria-checked", "true")
        option.focus()
        scroll_before = page.evaluate("window.scrollY")
        assert scroll_before > 0
        with rendered(page):
            page.keyboard.press("Space")
        expect(option).to_have_attribute("aria-checked", "false")
        expect(option).to_be_focused()
        assert abs(page.evaluate("window.scrollY") - scroll_before) <= 1
        assert len(fixture.option_changes) == 1 and len(posts) == 3
        assert fixture.option_changes[0]["revision"] == "options-0"
        unchanged_shell()

        with rendered(page):
            page.evaluate("history.back()")
        expect(page).to_have_url(origin + "/projets")
        with rendered(page):
            page.evaluate("history.forward()")
        expect(page.get_by_role("switch", name="Tests", exact=True)).to_have_attribute("aria-checked", "false")
        with rendered(page):
            page.get_by_role("switch", name="Tests", exact=True).click()
        expect(page.get_by_role("switch", name="Tests", exact=True)).to_have_attribute("aria-checked", "true")
        assert len(fixture.option_changes) == 2 and len(posts) == 4
        assert fixture.option_changes[1]["revision"] == "options-1"
        unchanged_shell()

        # Each fragment on a card has its own reading position in history.
        card_url = page.url
        configure = page.get_by_role("link", name="Configurer le webhook")
        configure.scroll_into_view_if_needed()
        card_scroll = page.evaluate("window.scrollY")
        configure.click()
        expect(page).to_have_url(card_url + "#webhook-info")
        expect(page.locator("#webhook-info")).to_have_attribute("open", "")
        page.evaluate("window.scrollBy(0, 90)")
        fragment_scroll = page.evaluate("window.scrollY")
        assert abs(fragment_scroll - card_scroll) > 2
        page.evaluate("history.back()")
        expect(page).to_have_url(card_url)
        page.wait_for_function("y => Math.abs(scrollY - y) <= 1", arg=card_scroll, timeout=3000)
        page.evaluate("history.forward()")
        expect(page).to_have_url(card_url + "#webhook-info")
        page.wait_for_function("y => Math.abs(scrollY - y) <= 1", arg=fragment_scroll, timeout=3000)
        unchanged_shell()
        assert not errors, errors


def main():
    fixture = Fixture()
    logs = io.StringIO()
    with TemporaryDirectory() as directory, running(HTTPServer(("127.0.0.1", 0), SCIM)) as scim:
        cert, key = Path(directory) / "cert.pem", Path(directory) / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=127.0.0.1", "-out", str(cert), "-keyout", str(key)],
                       check=True, capture_output=True)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        web = HTTPServer(("127.0.0.1", 0), status.StatusHandler)
        web.socket = tls.wrap_socket(web.socket, server_side=True)
        os.environ["CLOUDRON_PROXY_AUTH"] = "1"
        status.PROXY_IP, status.SCIM_TOKEN = "127.0.0.1", "synthetic-scim"
        status.SCIM_ORIGIN = f"http://127.0.0.1:{scim}"
        status.APP_ORIGIN = f"https://127.0.0.1:{web.server_port}"
        status.ICON = Path(__file__).resolve().parents[1] / "icon.png"
        status.operator = fixture.operator
        with redirect_stderr(logs), running(web), sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            exercise(browser, status.APP_ORIGIN, fixture)
            navigation_fixture = Fixture()
            status.operator = navigation_fixture.operator
            exercise_navigation(browser, status.APP_ORIGIN, navigation_fixture)
            browser.close()
    assert not logs.getvalue(), logs.getvalue()
    print("REVIEWD_CARBONE_CHROMIUM=PASS")


if __name__ == "__main__":
    main()
