"""JBJ-492: Chromium coverage with synthetic SCIM and operator fixtures only."""

import copy
import io
import json
import os
import re
import ssl
import subprocess
from contextlib import redirect_stderr
from http.server import HTTPServer
from itertools import combinations
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from cloudron import status
from smoke_carbone_browser import Fixture, PROJECT, REPO, SCIM, SYNTHETIC_TOKEN, WEBHOOK_SECRET, rendered, running

ROOT = Path(__file__).resolve().parents[1]
LONG_SLUG = "team/" + "long_project_name_" * 12 + "module"  # 227 characters, below the 240-character enrollment limit
NEW_KEY = "https://gitlab.example.org/43"
NEW_SLUG = "groupe/sous-groupe/projet"


class ConsoleFixture(Fixture):
    def __init__(self):
        super().__init__()
        self.state["repos"][0]["slug"] = LONG_SLUG
        self.state.update(shared_origin="https://gitlab.example.org", shared_revision="fixture",
                          shared_token={})
        self.archived = None
        self.removals = []
        self.enrollments = []
        self.errors = {}
        self.retries = []

    def operator(self, action, user, values=None):
        if action in self.errors:
            return {"error": self.errors[action]}
        if action == "state" and values and "publications_page" in values:
            state = copy.deepcopy(self.state)
            state["activity"]["publications_page"] = int(values["publications_page"])
            state["activity"]["publications_uncertain"] = []
            return state
        if action == "retry":
            self.retries.append(values)
            return {"queued": False}
        if action == "save-interval" and values["revision"] != str(self.state["interval_revision"]):
            self.mutations.append(values["interval"])
            return {"conflict": True}
        if action == "project-card":
            assert values["key"] == PROJECT
            card = self.archived or self.state["repos"][0]
            return {**copy.deepcopy(self.state), "card": copy.deepcopy(card), "legacy_page": 1,
                    "legacy_more": False, "collection_paused": True, "manual_running": False,
                    "enrollment_allowed": True}
        if action == "remove":
            assert values == {"name": PROJECT}, values
            self.removals.append(values["name"])
            self.archived = {**self.state["repos"].pop(0), "archived": True}
            return {"ok": True}
        if action == "browse-projects":
            return {"projects": {"origin": self.state["shared_origin"], "shared_revision": "fixture",
                                 "search": values["search"], "page": 1, "has_next": False,
                                 "remaining": 9, "choices": {"43": NEW_SLUG}}}
        if action == "enroll-projects":
            assert values["project"] == ["43"], values
            self.enrollments.append(values["project"])
            self.state["repos"].append({**copy.deepcopy(REPO), "key": NEW_KEY, "slug": NEW_SLUG})
            return {"ok": True}
        return super().operator(action, user, values)


def no_overlap(first, second):
    return (first["x"] + first["width"] <= second["x"] or second["x"] + second["width"] <= first["x"]
            or first["y"] + first["height"] <= second["y"] or second["y"] + second["height"] <= first["y"])


def check_layout(page, versions):
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), page.url
    items = page.locator(".version-row span")
    assert items.count() == 3
    expected = versions if page.locator("html").get_attribute("lang") == "fr" else [versions[0].replace("Paquet Cloudron", "Cloudron package"), *versions[1:]]
    assert items.all_text_contents() == expected
    rectangles = [items.nth(i).bounding_box() for i in range(3)] + [page.locator(".iconswitch").bounding_box()]
    assert all(no_overlap(a, b) for a, b in combinations(rectangles, 2)), rectangles


def exercise(browser, origin, fixture, versions):
    with browser.new_context(ignore_https_errors=True, locale="fr-FR", extra_http_headers={"X-Remote-User": "admin"},
                             viewport={"width": 390, "height": 844}, color_scheme="light") as context:
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
        card = origin + status.card_url(PROJECT)
        for width in (320, 360, 390):
            page.set_viewport_size({"width": width, "height": 844})
            for path in ("/", "/projets", status.card_url(PROJECT), "/configuration", "/configuration/gitlab", "/configuration/chatgpt"):
                page.goto(origin + path)
                check_layout(page, versions)
                assert page.get_by_role("group", name="Français / English").count() == (1 if path == "/configuration" else 0)
            page.goto(card)
            page.get_by_text("Retirer de Reviewd", exact=True).click()
            check_layout(page, versions)
            expect(page.get_by_role("button", name="Confirmer le retrait")).to_be_visible()

        page.set_viewport_size({"width": 390, "height": 844})
        page.goto(origin + "/projets")
        project = page.locator(".proline .project").filter(has_text=LONG_SLUG)
        project.focus()
        page.keyboard.press("Enter")
        expect(page.get_by_role("heading", name=LONG_SLUG.rsplit("/", 1)[-1])).to_be_focused()
        expect(page.locator(".caption")).to_contain_text(LONG_SLUG)
        summary = page.get_by_text("Retirer de Reviewd", exact=True)
        summary.focus()
        page.keyboard.press("Enter")
        confirmation = page.get_by_role("button", name="Confirmer le retrait")
        removal = confirmation.locator("xpath=ancestor::form")
        scoped_token = removal.locator('input[name="csrf"]').input_value()
        assert removal.locator('input[name="key"]').input_value() == PROJECT
        for csrf, key in ((scoped_token, NEW_KEY), (status.csrf("admin"), PROJECT)):
            response = context.request.post(origin + "/settings", headers={"Origin": origin}, form={
                "csrf": csrf, "action": "remove-project", "key": key})
            assert response.status == 403 and fixture.removals == []
        confirmation.focus()
        page.keyboard.press("Escape")
        expect(summary).to_be_focused()
        assert not summary.locator("..").evaluate("el => el.open")
        page.keyboard.press("Enter")
        confirmation.focus()
        with rendered(page):
            page.keyboard.press("Enter")
        expect(page.get_by_text("Projet archivé")).to_be_visible()
        assert fixture.removals == [PROJECT]

        page.get_by_role("link", name="Projets", exact=True).click()
        expect(page.get_by_role("heading", name="Projets GitLab")).to_be_focused()
        with rendered(page):
            page.get_by_role("link", name="Ajouter un projet").click()
        dialog = page.get_by_role("dialog", name="Ajouter un projet")
        expect(dialog).to_be_visible()
        search = dialog.locator(".catalog-search > summary")
        expect(search).to_have_text("Rechercher")
        search.click()
        browse = dialog.get_by_role("button", name="Afficher les projets")
        browse.focus()
        with rendered(page):
            page.keyboard.press("Enter")
        expect(dialog).to_be_visible()
        expect(dialog.get_by_role("radio", name="Catalogue du groupe")).to_be_focused()
        dialog.get_by_role("checkbox", name=NEW_SLUG).check()
        with rendered(page):
            dialog.get_by_role("button", name="Ajouter", exact=True).click()
        expect(page.get_by_role("heading", name="Projets GitLab")).to_be_visible()
        assert fixture.enrollments == [["43"]]

        page.goto(origin + "/configuration")
        page.get_by_role("button", name="Modifier la fréquence").click()
        cadence = page.get_by_label("Minutes : secondes")
        token = page.locator('#cadence-form input[name="csrf"]').input_value()
        response = context.request.post(origin + "/language", headers={"Origin": origin}, form={
            "csrf": "invalid", "action": "save-interval", "language": "en", "interval": "900"})
        assert response.status == 403 and fixture.mutations == []
        response = context.request.post(origin + "/language", headers={"Origin": origin}, form={
            "csrf": token, "action": "save-interval", "language": "xx", "interval": "900"})
        assert response.status == 400 and fixture.mutations == []
        cadence.fill("15:00")
        with rendered(page):
            page.get_by_role("button", name="English", exact=True).click()
        expect(page.locator("html")).to_have_attribute("lang", "en")
        cookie = next(item for item in context.cookies() if item["name"] == "reviewd_lang")
        assert cookie["secure"] and cookie["httpOnly"] and cookie["sameSite"] == "Lax"
        expect(page.get_by_role("button", name="English", exact=True)).to_be_focused()
        expect(page.get_by_label("Minutes : seconds")).to_have_value("15:00")
        with rendered(page):
            page.locator("#cadence-form").get_by_role("button", name="Save", exact=True).click()
        expect(page.locator("#cadence .cadence-read b")).to_have_text("15 min")
        assert fixture.mutations == ["900"]

        theme = page.get_by_role("group", name="Appearance")
        light = page.locator("body").evaluate("e => getComputedStyle(e).backgroundColor")
        theme.get_by_role("radio", name="Dark").check()
        dark = page.locator("body").evaluate("e => getComputedStyle(e).backgroundColor")
        assert light != dark
        page.reload()
        expect(page.get_by_role("radio", name="Dark", exact=True)).to_be_checked()
        assert page.locator("body").evaluate("e => getComputedStyle(e).backgroundColor") == dark
        page.get_by_role("radio", name="System", exact=True).check()
        page.emulate_media(color_scheme="light")
        assert page.locator("body").evaluate("e => getComputedStyle(e).backgroundColor") == light
        page.emulate_media(color_scheme="dark")
        assert page.locator("body").evaluate("e => getComputedStyle(e).backgroundColor") == dark
        page.get_by_role("radio", name="Light", exact=True).check()
        page.reload()
        expect(page.get_by_role("radio", name="Light", exact=True)).to_be_checked()
        assert page.locator("body").evaluate("e => getComputedStyle(e).backgroundColor") == light

        page.goto(origin + "/projets")
        expect(page.get_by_role("heading", name="GitLab projects")).to_be_visible()
        expect(page.locator(".proline .project").filter(has_text=NEW_SLUG)).to_be_visible()  # GitLab data is not translated.
        assert page.get_by_role("group", name="Français / English").count() == 0
        expect(page.locator('input[name="origin"][type="url"]').first).to_have_attribute("placeholder", "https://gitlab.example.com")
        expect(page.locator('input[name="slug"]').first).to_have_attribute("placeholder", "group/subgroup/project")
        for width in (320, 360, 390):
            page.set_viewport_size({"width": width, "height": 844})
            check_layout(page, versions)
        assert SYNTHETIC_TOKEN not in page.content() and WEBHOOK_SECRET not in page.content()
        assert page.evaluate("({local: localStorage.length, session: sessionStorage.length})") == {"local": 0, "session": 0}
        assert not errors, errors


def exercise_concurrent_draft(browser, origin, fixture):
    with browser.new_context(ignore_https_errors=True, locale="fr-FR", extra_http_headers={"X-Remote-User": "admin"}) as context:
        tab_a, tab_b = context.new_page(), context.new_page()
        tab_a.goto(origin + "/configuration")
        tab_b.goto(origin + "/configuration")
        tab_a.get_by_role("button", name="Modifier la fréquence").click()
        tab_a.get_by_label("Minutes : secondes").fill("600:00")
        with rendered(tab_a):
            tab_a.get_by_role("button", name="English", exact=True).click()
        expect(tab_a.get_by_label("Minutes : seconds")).to_have_value("600:00")
        with rendered(tab_a):
            tab_a.get_by_role("button", name="Français", exact=True).click()
        expect(tab_a.get_by_label("Minutes : secondes")).to_have_value("600:00")
        tab_a.get_by_label("Minutes : secondes").fill("15:00")
        assert tab_a.locator('#cadence-form input[name="revision"]').input_value() == "0"
        tab_b.get_by_role("button", name="Modifier la fréquence").click()
        tab_b.get_by_label("Minutes : secondes").fill("2:00")
        with rendered(tab_b):
            tab_b.locator("#cadence-form").get_by_role("button", name="Enregistrer", exact=True).click()
        expect(tab_b.locator("#cadence .cadence-read b")).to_have_text("2 min")
        with rendered(tab_a):
            tab_a.get_by_role("button", name="English", exact=True).click()
        expect(tab_a.get_by_label("Minutes : seconds")).to_have_value("15:00")
        assert tab_a.locator('#cadence-form input[name="revision"]').input_value() == "0"
        with rendered(tab_a), tab_a.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/settings")) as attempt:
            tab_a.locator("#cadence-form").get_by_role("button", name="Save", exact=True).click()
        assert attempt.value.status == 409
        expect(tab_a.get_by_role("alert")).to_contain_text("The interval changed in another session")
        expect(tab_a.get_by_text("Saved interval · 120 s")).to_be_visible()
        expect(tab_a.get_by_label("Minutes : seconds")).to_have_value("15:00")
        assert fixture.state["poll_interval"] == 120 and fixture.state["interval_revision"] == 1
        assert fixture.mutations == ["120", "900"]


def exercise_operator_errors(browser, origin, fixture):
    with browser.new_context(ignore_https_errors=True, locale="fr-FR", extra_http_headers={"X-Remote-User": "admin"}) as context:
        context.add_cookies([{"name": "reviewd_lang", "value": "en", "url": origin, "httpOnly": True, "secure": True}])
        page = context.new_page()
        fixture.errors["resume-project"] = "L’usage Codex inclus est indisponible ou n’a pas pu être vérifié."
        page.goto(origin + "/projets")
        with rendered(page):
            page.get_by_role("switch", name=f"Monitoring for {LONG_SLUG}").click()
        expect(page.get_by_role("alert")).to_have_text("Included Codex usage is unavailable or could not be verified.")

        fixture.errors["renew-project"] = "GitLab n’a pas confirmé le nouveau jeton du même bot pour ce projet."
        page.goto(origin + status.card_url(PROJECT))
        page.get_by_text("Renew project token", exact=True).click()
        page.get_by_label("New token for the same bot").fill("synthetic-token-for-test")
        with rendered(page):
            page.get_by_role("button", name="Save the new token").click()
        expect(page.get_by_role("alert")).to_have_text("GitLab did not confirm the new token for the same bot on this project.")

        raw_error = "Diagnostic GitLab arbitraire <not-translated>"
        fixture.errors["renew-project"] = raw_error
        page.get_by_label("New token for the same bot").fill("synthetic-token-for-test")
        with rendered(page):
            page.get_by_role("button", name="Save the new token").click()
        expect(page.get_by_role("alert")).to_have_text(raw_error)
        assert page.locator("not-translated").count() == 0

        context.add_cookies([{"name": "reviewd_lang", "value": "fr", "url": origin, "httpOnly": True, "secure": True}])
        fixture.errors["resume-project"] = "Pause polling before changing credentials or enrollment."
        page.goto(origin + "/projets")
        with rendered(page):
            page.get_by_role("switch", name=f"Surveillance de {LONG_SLUG}").click()
        expect(page.get_by_role("alert")).to_have_text("Suspends la collecte avant de modifier les accès ou les inscriptions.")

        fixture.errors.clear()
        page.goto(origin + status.card_url(PROJECT))
        page.get_by_text("Retirer de Reviewd", exact=True).click()
        with rendered(page):
            page.get_by_role("button", name="Confirmer le retrait").click()
        expect(page.get_by_text("Projet archivé")).to_be_visible()
        assert fixture.removals == [PROJECT]


def exercise_english_publications(browser, origin, fixture):
    repo = {"key": PROJECT, "slug": LONG_SLUG, "origin": "https://gitlab.example.org"}
    event = {"project": repo, "slug": LONG_SLUG, "pr_id": 7, "id": 11, "status": "error",
             "reason": "review-failed", "finished_at": "", "created_at": "", "retry_eligible": True}
    manual = {"project": repo, "slug": LONG_SLUG, "iid": 8, "id": 12, "status": "interrupted",
              "finished_at": "", "created_at": "", "retry_eligible": True}
    publication = {"project": repo, "slug": LONG_SLUG, "iid": 7, "revision": "<synthetic_revision>"}
    fixture.state["activity"].update(recent=[event], manual=[manual], publications_uncertain=[publication],
                                     publications_page=1, uncertain=7)
    with browser.new_context(ignore_https_errors=True, locale="fr-FR", extra_http_headers={"X-Remote-User": "admin"},
                             viewport={"width": 320, "height": 844}) as context:
        context.add_cookies([{"name": "reviewd_lang", "value": "en", "url": origin, "httpOnly": True, "secure": True}])
        page = context.new_page()
        page.goto(origin + "/")
        expect(page.get_by_role("heading", name="Publications to check")).to_be_visible()
        expect(page.get_by_text("Recorded revision", exact=False)).to_contain_text("<synthetic_revision>")
        assert page.locator("synthetic_revision").count() == 0
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        retries = page.locator('form:has(input[name="action"][value="retry"])')
        assert retries.count() == 2
        assert sorted(retries.locator('input[name="kind"]').evaluate_all("nodes => nodes.map(n => n.value)")) == ["request", "review"]
        with rendered(page):
            retries.first.get_by_role("button", name="Retry").click()
        expect(page.get_by_role("status")).to_have_text("This retry is no longer available. Check the status before retrying.")
        assert fixture.retries[0]["name"] == PROJECT
        assert fixture.retries[0]["kind"] in {"request", "review"}
        page.get_by_role("link", name="Next page").click()
        expect(page).to_have_url(origin + "/?publications=2#publications")
        expect(page.get_by_text("No publications to check on this page.")).to_be_visible()
        expect(page.get_by_role("link", name="Return to the first page")).to_be_visible()

        fixture.state["recovery_check"] = True
        page.goto(origin + "/")
        expect(page.get_by_text("Only publications present in the backup are shown.", exact=False)).to_be_visible()
        fixture.state["recovery_check"] = False
        fixture.state["interruption_pending"] = True
        event["retry_eligible"] = manual["retry_eligible"] = False
        page.goto(origin + "/")
        expect(page.get_by_text("The previous review is being checked for termination.", exact=False)).to_be_visible()
        assert page.locator('form:has(input[name="action"][value="retry"])').count() == 0


def main():
    fixture = ConsoleFixture()
    logs = io.StringIO()
    manifest = json.loads((ROOT / "CloudronManifest.json").read_text())
    codex, = re.findall(r"^CODEX_VERSION=([0-9.]+)$", (ROOT / "cloudron/install-codex.sh").read_text(), re.M)
    versions = [f'Paquet Cloudron {manifest["version"]}', f'Reviewd {manifest["upstreamVersion"]}', f"Codex CLI {codex}"]
    with TemporaryDirectory() as directory, running(HTTPServer(("127.0.0.1", 0), SCIM)) as scim:
        directory = Path(directory)
        (directory / "CloudronManifest.json").write_text(json.dumps(manifest))
        (directory / "codex").mkdir()
        (directory / "codex/codex-package.json").write_text(json.dumps({"version": codex}))
        cert, key = directory / "cert.pem", directory / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=127.0.0.1", "-out", str(cert), "-keyout", str(key)],
                       check=True, capture_output=True)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        web = HTTPServer(("127.0.0.1", 0), status.StatusHandler)
        web.socket = tls.wrap_socket(web.socket, server_side=True)
        os.environ["CLOUDRON_PROXY_AUTH"] = "1"
        status.APP_DIR = directory
        status.PROXY_IP, status.SCIM_TOKEN = "127.0.0.1", "synthetic-scim"
        status.SCIM_ORIGIN = f"http://127.0.0.1:{scim}"
        status.APP_ORIGIN = f"https://127.0.0.1:{web.server_port}"
        status.ICON = ROOT / "icon.png"
        status.operator = fixture.operator
        with redirect_stderr(logs), running(web), sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            exercise(browser, status.APP_ORIGIN, fixture, versions)
            fixture = ConsoleFixture()
            status.operator = fixture.operator
            exercise_concurrent_draft(browser, status.APP_ORIGIN, fixture)
            exercise_operator_errors(browser, status.APP_ORIGIN, fixture)
            fixture = ConsoleFixture()
            status.operator = fixture.operator
            exercise_english_publications(browser, status.APP_ORIGIN, fixture)
            browser.close()
    assert not logs.getvalue(), logs.getvalue()
    print("REVIEWD_JBJ_492_CHROMIUM=PASS")


if __name__ == "__main__":
    main()
