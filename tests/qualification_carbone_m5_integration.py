"""Browser-to-storage integration of M5 with synthetic projects and credentials.

Run with the packaged-source fixture on PYTHONPATH, for example:
PYTHONPATH=/tmp/reviewd-m5-source/src:. python3 tests/qualification_carbone_m5_integration.py

The operator's child-process boundary is replaced in-process; no real SCIM,
GitLab, OpenAI, Codex executable, Unix identities, or deployment is exercised.
"""

import io
import json
import os
import runpy
import ssl
import subprocess
from contextlib import ExitStack, nullcontext, redirect_stdout
from datetime import datetime, timedelta, timezone
from http.server import HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx
import yaml
from playwright.sync_api import expect, sync_playwright

from cloudron import service, settings, status
from reviewd import cloudron_codex as codex
from reviewd import cloudron_requests as requests
from reviewd import cloudron_usage as usage
from reviewd import daemon
from reviewd.state import StateDB
from smoke_carbone_browser import rendered
from smoke_operator_publication import Publication, SLUG

ORIGIN = "https://gitlab.example.invalid"
PROJECT_A = ORIGIN + "/42"
PROJECT_B = ORIGIN + "/43"
API_KEY = "synthetic-api-key-for-integration"
REVISION = ":".join(("a" * 40, "b" * 40, "c" * 40, "42"))


def main():
    with TemporaryDirectory(prefix="reviewd-m5-integration-") as temporary, ExitStack() as stack:
        root = Path(temporary)
        config, database = root / "config.yaml", root / "state.db"
        codex_home = root / "codex"
        codex_home.mkdir(mode=0o700)
        config.write_text(yaml.safe_dump({
            "operator_only": True, "operator_instance_origin": ORIGIN,
            "gitlab": {"url": ORIGIN, "token": "synthetic-group-token", "bot": "fixture-bot", "shared": True},
            "repos": [{"name": name, "provider": "gitlab", "repo_slug": f"team/{name}",
                       "gitlab_project_id": ident, "bot": "fixture-bot"}
                      for name, ident in (("atlas", 42), ("phare", 43))],
            "operator_selection": [PROJECT_A, PROJECT_B],
        }))
        StateDB(str(database)).close()
        for module, name, value in (
            (settings, "CONFIG", config), (settings, "STATE_DB", str(database)),
            (settings, "RESTORED", root / "restored"), (requests, "STATE_DB", str(database)),
            (service, "ACTIVATION", root / "activation"), (service, "RESTORED", root / "restored"),
            (service, "LOCK", str(root / "lease.lock")), (codex, "CODEX_HOME", codex_home),
            (codex, "CODEX_UID", os.getuid()),
        ):
            stack.enter_context(patch.object(module, name, value))
        requests.initialize()
        usage.initialize(str(database))
        operator = service.Operator()
        requests_seen = []

        def gitlab_response(request):
            assert request.url.host == "gitlab.example.invalid"
            assert request.headers["PRIVATE-TOKEN"] == "synthetic-group-token"
            requests_seen.append(request.url.path)
            if request.url.path.endswith("/personal_access_tokens/self"):
                expiration = (datetime.now(timezone.utc).date() + timedelta(days=17)).isoformat()
                return httpx.Response(200, json={"active": True, "revoked": False, "expires_at": expiration})
            if request.url.path == "/api/v4/user":
                return httpx.Response(200, json={"username": "fixture-bot", "bot": True, "is_admin": False})
            if request.url.path == "/api/v4/projects":
                projects = [
                    {"id": 44, "path_with_namespace": "team/balise-worker", "visibility": "private", "archived": False,
                     "name": "Balise Worker", "default_branch": "main"},
                    {"id": 45, "path_with_namespace": "team/quartz-ui", "visibility": "private", "archived": False,
                     "name": "Quartz UI", "default_branch": "main"}]
                search = request.url.params.get("search", "").casefold()
                return httpx.Response(200, json=[item for item in projects if search in item["name"].casefold()])
            labels = {"/api/v4/projects/42": "Atlas API", "/api/v4/projects/43": "Phare Web",
                      "/api/v4/projects/44": "Balise Worker", "/api/v4/projects/45": "Quartz UI"}
            assert request.url.path in labels, request.url.path
            return httpx.Response(200, json={"id": int(request.url.path.rsplit("/", 1)[-1]),
                "visibility": "private", "archived": False, "name": labels[request.url.path], "default_branch": "main"})

        def gitlab_client(origin, token):
            assert origin == ORIGIN
            return httpx.Client(base_url=origin + "/api/v4/", headers={"PRIVATE-TOKEN": token},
                                transport=httpx.MockTransport(gitlab_response))

        stack.enter_context(patch.object(settings, "gitlab_client", gitlab_client))

        def child(_uid, module, action, values=None, **_kwargs):
            if module == "codex_account":
                if action == "check":
                    return {"auth": "connected"}
                if action == "refresh":
                    return {"auth": "connected", "included_usage_allowed": True,
                            "account_label": "fixture-reviewer@example.invalid"}
                if action == "access":
                    return {**codex.routing(), "api_key_set": bool(codex.api_key()),
                            "routing_revision": codex.routing_state()["revision"]}
                try:
                    if action == "save-api-key":
                        codex.save_api_key(values["api_key"], values.get("revision"))
                    elif action == "remove-api-key":
                        codex.remove_api_key(values.get("revision"))
                    elif action == "save-routing":
                        codex.save_routing(values["primary"], values["fallback"], values.get("revision"))
                    else:
                        raise AssertionError((module, action))
                except codex.RoutingConflict:
                    return {"routing_conflict": True}
                return {"ok": True}
            assert module == "settings", (module, action)
            output = io.StringIO()
            with patch("sys.stdin", io.StringIO(json.dumps(values or {}))), redirect_stdout(output):
                settings.main(action)
            return json.loads(output.getvalue() or "{}")

        stack.enter_context(patch.object(service, "run_child", child))
        stack.enter_context(patch.object(status, "operator", lambda action, user, values=None: operator.handle(action, user, values or {})))
        stack.enter_context(patch.object(status, "admin_user", lambda *_: "fixture-admin"))
        stack.enter_context(patch.object(status, "ICON", Path(__file__).resolve().parents[1] / "icon.png"))
        cert, key = root / "cert.pem", root / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj",
                        "/CN=127.0.0.1", "-out", str(cert), "-keyout", str(key)],
                       env={"PATH": os.defpath}, check=True, capture_output=True)
        server = HTTPServer(("127.0.0.1", 0), status.StatusHandler)
        stack.callback(server.server_close)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        stack.callback(thread.join)
        stack.callback(server.shutdown)
        web_origin = f"https://127.0.0.1:{server.server_port}"
        stack.enter_context(patch.object(status, "APP_ORIGIN", web_origin))

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            with browser.new_context(ignore_https_errors=True, locale="fr-FR") as context:
                blocked, page_errors = [], []
                def local_only(route):
                    if route.request.url.startswith(web_origin + "/"):
                        route.continue_()
                    else:
                        blocked.append(route.request.url)
                        route.abort()
                context.route("**/*", local_only)
                page = context.new_page()
                page.on("pageerror", lambda error: page_errors.append(str(error)))
                card_a, card_b = web_origin + status.card_url(PROJECT_A), web_origin + status.card_url(PROJECT_B)

                page.goto(web_origin + "/projets#gitlab")
                expect(page.locator("#gitlab")).to_have_attribute("open", "")
                page.goto(web_origin + "/projets#enrollment")
                expect(page.locator("dialog[open]")).to_be_visible()
                assert page.evaluate("!!document.activeElement.closest('dialog[open]')")
                group = page.locator('dialog[open] input[name="enrollment_source"][value="group"]')
                dedicated = page.locator('dialog[open] input[name="enrollment_source"][value="dedicated"]')
                group.check()
                expect(page.locator('dialog[open] [data-enroll-variant="group"]')).to_be_visible()
                expect(page.locator('dialog[open] [data-enroll-variant="dedicated"]')).to_be_hidden()
                dedicated.check()
                expect(page.locator('dialog[open] [data-enroll-variant="dedicated"]')).to_be_visible()
                expect(page.locator('dialog[open] [data-enroll-variant="group"]')).to_be_hidden()
                page.keyboard.press("Escape")
                expect(page.locator("dialog[open]")).to_have_count(0)
                expect(page.locator('[data-dialog-open="enrollment"]')).to_be_focused()
                page.goto(card_a + "#remove-project")
                expect(page.locator("dialog[open]")).to_be_visible()
                assert page.evaluate("!!document.activeElement.closest('dialog[open]')")
                page.keyboard.press("Escape")
                expect(page.locator("dialog[open]")).to_have_count(0)
                expect(page.locator("#remove-project > summary")).to_be_focused()
                print("M5_BROWSER_DEEP_LINKS_AND_FOCUS=PASS")

                # An activation marker exercises the service's actual idle
                # guard. Only the marker's Unix ownership check is substituted.
                (root / "activation").write_text("*\n")
                try:
                  with patch.object(service, "selected_repositories", return_value=service.ALL_ENROLLED):
                    page.goto(web_origin + "/projets")
                    add_project = page.locator('[data-dialog-open="enrollment"]')
                    requests_seen.clear()
                    with rendered(page), page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/settings")) as catalog:
                        add_project.click()
                    assert catalog.value.status == 200
                    expect(page.locator("dialog[open] .repo-choice")).to_have_count(2)
                    expect(page.locator("dialog[open]")).to_contain_text("Balise Worker")
                    assert {"/api/v4/user", "/api/v4/projects"}.issubset(set(requests_seen))
                    for width in (390, 1078):
                        page.set_viewport_size({"width": width, "height": 844})
                        summary = page.locator("dialog[open] .catalog-search > summary")
                        summary.focus()
                        search_box = summary.bounding_box()
                        first_choice = page.locator("dialog[open] .repo-choice").first.bounding_box()
                        outline = summary.evaluate("e => { const s=getComputedStyle(e); return parseFloat(s.outlineWidth) + parseFloat(s.outlineOffset); }")
                        assert search_box and first_choice
                        overlaps = (search_box["x"] - outline < first_choice["x"] + first_choice["width"] and
                                    search_box["x"] + search_box["width"] + outline > first_choice["x"] and
                                    search_box["y"] - outline < first_choice["y"] + first_choice["height"] and
                                    search_box["y"] + search_box["height"] + outline > first_choice["y"])
                        assert not overlaps, (width, search_box, first_choice, outline)
                    selection_form = page.locator('dialog[open] form').filter(has=page.locator('input[name="action"][value="enroll-projects"]'))
                    add_button = selection_form.get_by_role("button", name="Ajouter", exact=True)
                    expect(add_button).to_be_disabled()
                    expect(add_button).to_have_accessible_description("Suspends la collecte avant d’inscrire ces projets.")
                    expect(add_button).to_have_attribute("title", "Suspends la collecte avant d’inscrire ces projets.")
                    stale_csrf = selection_form.locator('input[name="csrf"]').input_value()
                    result = context.request.post(web_origin + "/settings", headers={"Origin": web_origin}, form={
                        "action": "enroll-projects", "csrf": stale_csrf, "origin": ORIGIN,
                        "shared_revision": "legacy", "search": "", "page": "1", "project": "44"})
                    assert result.status in (409, 422, 503), result.status
                    assert len(yaml.safe_load(config.read_text())["repos"]) == 2
                    marker_before = (root / "activation").read_bytes()
                    revision_before = operator.activation_revision
                    pause_link = page.locator("dialog[open]").get_by_role("link", name="Suspends la collecte avant d’inscrire ces projets.")
                    expect(pause_link).to_have_text("Suspendre")
                    pause_link.focus()
                    page.keyboard.press("Enter")
                    expect(page.locator("#gitlab")).to_have_attribute("open", "")
                    assert (root / "activation").read_bytes() == marker_before
                    # Reopening an already loaded catalog is local to this view.
                    page.locator('[data-dialog-open="enrollment"]').click()
                    expect(page.locator("dialog[open]")).to_be_visible()
                    search_panel = page.locator("dialog[open] details.catalog-search")
                    search_panel.locator("summary").click()
                    search_panel.get_by_label("Rechercher un projet").fill("Quartz")
                    with rendered(page), page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/settings")) as searched:
                        search_panel.get_by_role("button", name="Afficher les projets").click()
                    assert searched.value.status == 200
                    expect(page.locator("dialog[open] .repo-choice")).to_have_count(1)
                    expect(page.locator("dialog[open]")).to_contain_text("Quartz UI")
                    assert (root / "activation").read_bytes() == marker_before
                    assert operator.activation_revision == revision_before
                    page.locator('dialog[open] input[name="enrollment_source"][value="dedicated"]').check()
                    project_token = page.locator('dialog[open] input[name="token"]')
                    project_token.fill("synthetic-cancelled-project-token")
                    expect(page.locator('dialog[open] [data-enroll-variant="dedicated"]').get_by_role("button", name="Ajouter", exact=True)).to_be_disabled()
                    page.keyboard.press("Escape")
                    expect(page.locator("dialog[open]")).to_have_count(0)
                    expect(add_project).to_be_focused()
                    add_project.click()
                    page.locator('dialog[open] input[name="enrollment_source"][value="dedicated"]').check()
                    expect(page.locator('dialog[open] input[name="token"]')).to_have_value("")
                    page.keyboard.press("Escape")
                    for path, trigger, field in (
                        ("/configuration", "#api-key > summary", "openai-api-key"),
                        ("/configuration/gitlab", "#gitlab-origin > summary", "gitlab-origin-url"),
                    ):
                        page.goto(web_origin + path)
                        page.locator(trigger).click()
                        dialog = page.locator("dialog[open]")
                        expect(dialog.locator(f"#{field}")).to_be_disabled()
                        expect(dialog.locator('form button:not([type]), form button[type="submit"]')).to_be_disabled()
                        expect(dialog.get_by_role("link", name="Gérer la collecte")).to_be_visible()
                        page.keyboard.press("Escape")
                    page.goto(web_origin + "/configuration")
                    page.locator("#edit-cadence").click()
                    expect(page.locator('#cadence-form button[type="submit"], #cadence-form button:not([type])')).to_be_disabled()
                    expect(page.locator("#dial-time")).to_have_accessible_description("Une revue au maximum par intervalle.")
                    expect(page.get_by_role("slider", name="Durée de l’intervalle")).to_have_accessible_description("Une revue au maximum par intervalle.")
                    expect(page.locator("#cadence-form").get_by_role("link", name="Suspends la collecte pour enregistrer.")).to_be_visible()
                    page.goto(web_origin + "/projets")
                    with rendered(page), page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/settings")):
                        page.locator('[data-dialog-open="enrollment"]').click()
                    expect(page.locator("dialog[open]")).to_be_visible()
                    page.locator("dialog[open]").get_by_role("link", name="Suspends la collecte avant d’inscrire ces projets.").click()
                    expect(page.locator("#gitlab")).to_have_attribute("open", "")
                    with rendered(page), \
                            page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/settings")) as paused:
                        page.locator("#gitlab").get_by_role("button", name="Suspendre la collecte").click()
                    assert paused.value.status == 303 and not (root / "activation").exists()
                    page.goto(web_origin + "/projets")
                    with rendered(page), page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/settings")):
                        page.locator('[data-dialog-open="enrollment"]').click()
                    search_panel = page.locator("dialog[open] details.catalog-search")
                    search_panel.locator("summary").click()
                    search_panel.get_by_label("Rechercher un projet").fill("Quartz")
                    with rendered(page), page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/settings")):
                        search_panel.get_by_role("button", name="Afficher les projets").click()
                    expect(page.locator("dialog[open] .repo-choice")).to_have_count(1)
                    selected_form = page.locator('dialog[open] form').filter(has=page.locator('input[name="action"][value="enroll-projects"]'))
                    with rendered(page), \
                            page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/settings")) as enrolled:
                        selected_form.get_by_role("button", name="Ajouter", exact=True).click()
                    assert enrolled.value.status == 303
                    sent = parse_qs(enrolled.value.request.post_data or "", keep_blank_values=True)
                    assert {key: sent[key] for key in ("origin", "shared_revision", "page", "search", "project")} == {
                        "origin": [ORIGIN], "shared_revision": ["legacy"], "page": ["1"], "search": ["Quartz"], "project": ["45"]}
                    repos = yaml.safe_load(config.read_text())["repos"]
                    assert any(item.get("gitlab_project_id") == 45 and item.get("repo_slug") == "team/quartz-ui" for item in repos)
                    print("M5_BROWSER_CATALOG_SEARCH_PAUSE_AND_ENROLL=PASS")
                finally:
                    (root / "activation").unlink(missing_ok=True)
                print("M5_BROWSER_ACTIVE_ENROLLMENT_LOCK_AND_CANCEL=PASS")

                # Unknown is not zero: no attempts have a measurement yet.
                page.goto(web_origin + "/")
                expect(page.locator('[data-usage-values="today"]').get_by_text("Aucune mesure enregistrée")).to_be_visible()
                page.goto(card_a)
                activity = page.locator("section.panel").filter(has=page.get_by_role("heading", name="Activité du jour"))
                expect(activity.get_by_text("Indisponible", exact=True)).to_be_visible()

                def observed(project, iid, inputs, outputs, cached):
                    attempt = usage.AttemptGroup(str(database), project, iid, REVISION)
                    attempt.observe({"attempt": 0, "route": "chatgpt", "usage": {"type": "turn.completed", "usage": {
                        "input_tokens": inputs, "output_tokens": outputs, "cached_input_tokens": cached}}})
                observed(PROJECT_A, 41, 1000, 100, 200)
                observed(PROJECT_B, 42, 400, 60, 50)
                usage.AttemptGroup(str(database), PROJECT_A, 43, REVISION).observe(
                    {"attempt": 0, "route": "chatgpt", "usage": None})
                page.goto(web_origin + "/")
                expect(page.locator(".usage")).to_contain_text("1 560")
                expect(page.locator(".usage")).to_contain_text("partiels")
                page.goto(card_a)
                expect(page.locator("main")).to_contain_text("1 100")
                expect(page.locator("main")).to_contain_text("données incomplètes")
                page.goto(card_b)
                expect(page.locator("main")).to_contain_text("460")
                assert "1 100" not in page.locator("main").inner_text()
                print("M5_BROWSER_USAGE_INCOMPLETE_CACHE_PROJECT_ISOLATION=PASS")

                # UI -> StatusHandler -> Operator -> settings -> durable YAML.
                page.goto(card_a)
                stale = context.new_page()
                stale.goto(card_a)
                performance = page.get_by_role("switch", name="Performances")
                expect(performance).to_have_attribute("aria-checked", "false")
                with rendered(page), \
                        page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/settings")) as change:
                    performance.focus()
                    page.keyboard.press("Space")
                assert change.value.status in (200, 303), change.value.status
                page.reload()
                expect(page.get_by_role("switch", name="Performances")).to_have_attribute("aria-checked", "true")
                stored = yaml.safe_load(config.read_text())
                assert stored["repos"][0]["operator_review_options"]["performance"] is True
                page.goto(card_b)
                expect(page.get_by_role("switch", name="Performances")).to_have_attribute("aria-checked", "false")
                with rendered(stale), stale.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/settings")) as conflict:
                    stale.get_by_role("switch", name="Tests", exact=True).click()
                assert conflict.value.status == 409, conflict.value.status
                assert yaml.safe_load(config.read_text())["repos"][0]["operator_review_options"]["tests"] is True
                stale.close()
                print("M5_BROWSER_REVIEW_OPTIONS_PERSISTENCE_AND_CONFLICT=PASS")

                # An API key alone must never change the selected route.
                page.goto(web_origin + "/configuration")
                page.locator('a.service-card[href="/configuration/gitlab"]').click()
                expect(page.get_by_role("heading", name="GitLab", exact=True)).to_be_visible()
                def synchronous_fixture_check(_now):
                    settings.check_tokens(yaml.safe_load(config.read_text()))
                # Substitute the process launch only: the token and project
                # checks, SQLite storage and UI are the application code.
                requests_seen.clear()
                with patch.object(operator, "check_tokens", side_effect=synchronous_fixture_check):
                    with rendered(page), \
                            page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/settings")):
                        page.get_by_role("button", name="Vérifier la connexion").click()
                assert set(requests_seen) == {"/api/v4/personal_access_tokens/self", "/api/v4/projects/42",
                                             "/api/v4/projects/43", "/api/v4/projects/45"}
                expect(page.get_by_text("17 jours", exact=True)).to_be_visible()
                page.goto(card_a)
                expect(page.get_by_role("heading", name="Atlas API")).to_be_visible()
                expect(page.locator("main")).to_contain_text("main")
                print("M5_MOCK_GITLAB_CHECK_AND_PROJECT_METADATA=PASS")
                page.goto(web_origin + "/configuration/gitlab")
                original_viewport = page.viewport_size
                page.set_viewport_size({"width": 390, "height": 844})
                page.locator("#gitlab-origin > summary").click()
                origin_field = page.locator("dialog[open] #gitlab-origin-url")
                expect(origin_field).to_be_focused()
                expect(origin_field).to_have_accessible_description("Aucun jeton requis. Les projets et les jetons restent rattachés à leur instance.")
                assert origin_field.evaluate("input => input.selectionStart === 0 && input.selectionEnd === input.value.length")
                requests_seen.clear()
                with rendered(page), page.expect_response(
                    lambda r: r.request.method == "POST" and r.url.endswith("/settings")
                ) as address_saved:
                    page.get_by_role("button", name="Enregistrer l’adresse").click()
                assert address_saved.value.status == 303 and not requests_seen
                expect(page.locator("#gitlab-origin")).to_be_visible()
                expect(page.locator(".host-panel code")).to_have_text(ORIGIN)
                page.set_viewport_size(original_viewport)
                print("M5_BROWSER_GITLAB_ORIGIN_EDITOR=PASS")
                page.get_by_role("link", name="← Configuration").click()
                page.locator('a.service-card[href="/configuration/chatgpt"]').click()
                expect(page.get_by_role("heading", name="ChatGPT", exact=True)).to_be_visible()
                with rendered(page), \
                        page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/settings")):
                    page.get_by_role("button", name="Vérifier la connexion").click()
                expect(page.get_by_text("fixture-reviewer@example.invalid", exact=True)).to_be_visible()
                print("M5_BROWSER_SYNTHETIC_CHATGPT_ACCOUNT_LABEL=PASS")
                page.get_by_role("link", name="← Configuration").click()
                expect(page.get_by_role("radio", name="ChatGPT")).to_be_checked()
                key_opener = page.get_by_text("Ajouter une clé", exact=True)
                page.set_viewport_size({"width": 390, "height": 844})
                key_opener.click()
                key_field = page.locator("dialog[open] #openai-api-key")
                key_save = page.locator("dialog[open]").get_by_role("button", name="Enregistrer", exact=True)
                expect(key_field).to_be_focused()
                expect(key_save).to_be_disabled()
                expect(page.locator("dialog[open]").get_by_role("link", name="Ouvrir les clés API OpenAI")).to_have_attribute(
                    "href", "https://platform.openai.com/api-keys")
                key_field.fill("synthetic-cancelled-key")
                expect(key_save).to_be_enabled()
                page.keyboard.press("Escape")
                expect(page.locator("dialog[open]")).to_have_count(0)
                expect(key_opener).to_be_focused()
                key_opener.click()
                expect(key_field).to_have_value("")
                expect(key_save).to_be_disabled()
                key_field.fill(API_KEY)
                with rendered(page), \
                        page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/settings")) as saved:
                    page.locator("dialog[open] form").get_by_role("button", name="Enregistrer", exact=True).click()
                assert saved.value.status in (200, 303), saved.value.status
                assert codex.api_key() == API_KEY and codex.routing() == {"primary": "chatgpt", "fallback": False}
                assert API_KEY not in page.content()
                page.set_viewport_size(original_viewport)
                page.get_by_role("button", name="Modifier la fréquence").click()
                page.get_by_label("Minutes : secondes").fill("12:34")
                cadence_revision = page.locator('#cadence-form input[name="revision"]').input_value()
                with rendered(page), \
                        page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/settings")) as routed:
                    page.get_by_role("radio", name="API OpenAI").click()
                assert routed.value.status in (200, 303), routed.value.status
                assert codex.routing() == {"primary": "api", "fallback": False}
                expect(page.get_by_label("Minutes : secondes")).to_have_value("12:34")
                assert page.locator('#cadence-form input[name="revision"]').input_value() == cadence_revision
                seen = []
                def fake_review(_prompt, _context, route, attempts, **_kwargs):
                    seen.append(route)
                    return b'{"summary":"synthetic","findings":[]}', False
                with patch.object(codex, "review_once", fake_review):
                    codex.review(b"synthetic prompt")
                assert seen == ["api"]
                fallback = page.locator('.ordered input[name="fallback"]')
                with rendered(page), \
                        page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/settings")) as enabled:
                    fallback.focus()
                    page.keyboard.press("Space")
                assert enabled.value.status in (200, 303)
                assert codex.routing() == {"primary": "api", "fallback": True}
                seen.clear()
                def failing_primary(_prompt, _context, route, attempts, **_kwargs):
                    seen.append(route)
                    return (None, True) if route == codex.routing()["primary"] else (b'{"summary":"synthetic","findings":[]}', False)
                with patch.object(codex, "review_once", failing_primary), \
                     patch.object(codex, "require_chatgpt_auth"), patch.object(codex, "chatgpt_usage_allowed", return_value=True):
                    codex.review(b"synthetic prompt")
                assert seen == ["api", "chatgpt"]
                with rendered(page), \
                        page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/settings")) as swapped:
                    page.get_by_role("radio", name="ChatGPT").click()
                assert swapped.value.status in (200, 303)
                assert codex.routing() == {"primary": "chatgpt", "fallback": True}
                seen.clear()
                with patch.object(codex, "review_once", failing_primary), \
                     patch.object(codex, "require_chatgpt_auth"), patch.object(codex, "chatgpt_usage_allowed", return_value=True):
                    codex.review(b"synthetic prompt")
                assert seen == ["chatgpt", "api"]
                seen.clear()
                with patch.object(codex, "review_once", fake_review), \
                     patch.object(codex, "require_chatgpt_auth"), patch.object(codex, "chatgpt_usage_allowed", return_value=True):
                    codex.review(b"synthetic prompt")
                assert seen == ["chatgpt"]
                assert API_KEY not in page.content() and API_KEY not in "\n".join(page_errors)
                # An old tab cannot reactivate a billable fallback after the
                # operator has disabled it in another tab.
                old_config = context.new_page()
                old_config.goto(web_origin + "/configuration")
                old_config.get_by_role("button", name="Modifier la fréquence").click()
                old_config.get_by_label("Minutes : secondes").fill("7:45")
                old_cadence_revision = old_config.locator('#cadence-form input[name="revision"]').input_value()
                with rendered(page), \
                        page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/settings")):
                    page.locator('.ordered input[name="fallback"]').click()
                assert codex.routing() == {"primary": "chatgpt", "fallback": False}
                with rendered(old_config), old_config.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/settings")) as stale_route:
                    old_config.get_by_role("radio", name="API OpenAI").click()
                assert stale_route.value.status == 409, stale_route.value.status
                assert codex.routing() == {"primary": "chatgpt", "fallback": False}
                expect(old_config.get_by_label("Minutes : secondes")).to_have_value("7:45")
                assert old_config.locator('#cadence-form input[name="revision"]').input_value() == old_cadence_revision
                old_config.close()
                print("M5_BROWSER_STALE_BILLABLE_FALLBACK_REJECTED=PASS")
                # Keep the operator's preference when removing the key. First
                # establish API primary with no fallback: no route remains usable.
                with rendered(page), \
                        page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/settings")):
                    page.get_by_role("radio", name="API OpenAI").click()
                page.locator("#remove-api-key > summary").click()
                with rendered(page), \
                        page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/settings")) as removed:
                    page.locator("dialog[open]").get_by_role("button", name="Retirer la clé").click()
                assert removed.value.status in (200, 303), removed.value.status
                assert codex.api_key() is None and codex.routing() == {"primary": "api", "fallback": False}
                expect(page.locator(".ordered")).to_contain_text("En attente d’un accès disponible")
                with patch.object(codex, "require_chatgpt_auth"):
                    try:
                        codex.review(b"synthetic prompt")
                    except ValueError:
                        pass
                    else:
                        raise AssertionError("Missing API key must not switch routes without fallback")
                # With explicit fallback, ChatGPT is selected while the key is
                # absent; adding the key restores API on the next review.
                with rendered(page), \
                        page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/settings")):
                    page.locator('.ordered input[name="fallback"]').click()
                assert codex.routing() == {"primary": "api", "fallback": True}
                expect(page.locator(".ordered")).to_contain_text("ChatGPT · secours")
                seen.clear()
                with patch.object(codex, "review_once", fake_review), \
                     patch.object(codex, "require_chatgpt_auth"), patch.object(codex, "chatgpt_usage_allowed", return_value=True):
                    codex.review(b"synthetic prompt")
                assert seen == ["chatgpt"]
                page.get_by_text("Ajouter une clé", exact=True).click()
                page.locator('dialog[open] input[name="api_key"]').fill(API_KEY)
                with rendered(page), \
                        page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/settings")):
                    page.locator("dialog[open] form").get_by_role("button", name="Enregistrer", exact=True).click()
                seen.clear()
                with patch.object(codex, "review_once", fake_review), \
                     patch.object(codex, "require_chatgpt_auth"), patch.object(codex, "chatgpt_usage_allowed", return_value=True):
                    codex.review(b"synthetic prompt")
                assert seen == ["api"]
                page.locator("#remove-api-key > summary").click()
                with rendered(page), \
                        page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/settings")):
                    page.locator("dialog[open]").get_by_role("button", name="Retirer la clé").click()
                assert codex.api_key() is None and codex.routing() == {"primary": "api", "fallback": True}
                expect(page.locator(".ordered")).to_contain_text("ChatGPT · secours")
                print("M5_BROWSER_API_ROUTE_FALLBACK_AND_REMOVAL=PASS")

                # A mocked GitLab MR goes through the packaged review worker;
                # its stored, revision-bound title is then rendered by the UI.
                data = yaml.safe_load(config.read_text())
                data["repos"].append({"name": "fixture", "provider": "gitlab", "repo_slug": SLUG,
                                      "gitlab_project_id": 22, "bot": "fixture-bot",
                                      "gitlab_display_name": "Fixture API", "gitlab_default_branch": "main"})
                config.write_text(yaml.safe_dump(data))
                harness = Publication("test_requested_review_reconciles_uncertain_write_and_deduplicates")
                harness.setUp()
                try:
                    harness.state.close()
                    harness.db_path = str(database)
                    harness.state = StateDB(str(database))
                    harness.config.state_db = str(database)
                    harness.repo.gitlab_project_key = ORIGIN + "/22"
                    harness.repo.gitlab_project_id = 22
                    review = runpy.run_path(str(Path(__file__).resolve().parents[1] / "cloudron" / "qualify.py"))["review"]
                    with (patch.dict(review.__globals__, STATE_DB=str(database), CONFIG=config,
                            load_global_config=lambda _: harness.config,
                            review_options_snapshot=lambda _: {"tests": True, "security": True, "performance": False, "inline": True},
                            get_provider=lambda *_: harness.provider(project_id=22),
                            review_gitlab_diff=lambda revision, files, instructions, **_: harness.model(None, None, revision, files, instructions),
                            serve_context=lambda _: nullcontext("synthetic-context")),
                          patch.object(daemon, "get_provider", side_effect=lambda *_: harness.provider(project_id=22)),
                          patch("signal.signal"), patch("logging.disable")):
                        assert requests.enqueue(ORIGIN + "/22", SLUG, 42, 1)
                        assert review(None, None, publish=True, requests_only=True) == 0
                    page.goto(web_origin + "/")
                    expect(page.get_by_text("Synthetic <fixture>")).to_be_visible()
                    assert "Synthetic &lt;fixture&gt;" in page.content()
                    print("M5_MOCK_GITLAB_MR_TITLE_TO_BROWSER=PASS")
                finally:
                    harness.doCleanups()
                assert not blocked, blocked
                assert not page_errors, page_errors
            # The JS enhancement must leave the native forms available without JS.
            with browser.new_context(ignore_https_errors=True, locale="fr-FR", java_script_enabled=False) as no_js:
                blocked_no_js = []
                def no_js_local_only(route):
                    if route.request.url.startswith(web_origin + "/"):
                        route.continue_()
                    else:
                        blocked_no_js.append(route.request.url)
                        route.abort()
                no_js.route("**/*", no_js_local_only)
                page = no_js.new_page()
                page.goto(web_origin + "/projets#enrollment")
                expect(page.locator("#enrollment > summary")).to_be_visible()
                page.locator("#enrollment > summary").click()
                expect(page.locator('#enrollment input[name="token"]')).to_be_visible()
                page.goto(web_origin + "/configuration")
                page.goto(web_origin + "/projets")
                page.locator('[data-dialog-open="enrollment"]').click()
                page.locator("#enrollment > summary").click()
                expect(page.locator("#enrollment")).to_have_attribute("open", "")
                expect(page.locator('#enrollment input[name="token"]')).to_be_visible()
                page.goto(web_origin + "/configuration")
                page.locator("#api-key > summary").click()
                expect(page.locator('#api-key input[name="api_key"]')).to_be_visible()
                expect(page.locator('#cadence-form input[name="interval"]')).to_be_visible()
                expect(page.locator('#cadence-form button[type="submit"], #cadence-form button:not([type])')).to_be_visible()
                assert not blocked_no_js, blocked_no_js
                print("M5_BROWSER_NATIVE_FORMS_WITHOUT_JS=PASS")
            browser.close()


if __name__ == "__main__":
    main()
