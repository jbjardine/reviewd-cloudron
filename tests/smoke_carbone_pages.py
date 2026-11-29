"""Operator page rendering with synthetic data and no external services."""

import copy
import io
import os
import runpy
import unittest
from email.message import Message
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode


CODE = Path(os.getenv("REVIEWD_CODE_DIR", "/app/code"))
if not (CODE / "status.py").is_file():
    CODE = Path.cwd() / "cloudron"
STATUS = runpy.run_path(str(CODE / "status.py"))
ORIGIN = "https://gitlab.example.invalid"
KEY = ORIGIN + "/22"
REPO = {
    "name": "fixture", "key": KEY, "origin": ORIGIN, "slug": "team/fixture",
    "bot": "fixture_bot", "token_configured": True, "hook_enabled": False,
    "dedicated": True, "uses_shared": False, "scan": {}, "credential_revision": "token-revision",
    "token_expiry": None, "token_days": None, "token_error": "expiry-unknown",
    "review_options": {"tests": True, "security": True, "performance": False, "inline": True},
    "review_options_revision": "options-revision",
    "collection": {"selected": True, "monitored": False, "reason": "global-pause", "access": None},
}
STATE = {
    "mode": "idle", "armed": False, "auth": "disconnected", "usage_allowed": None, "device": None,
    "recovery_check": False, "repos": [REPO], "remaining": 9, "activation_revision": "activation-revision",
    "instance_origin": ORIGIN, "instance_revision": "origin-revision",
    "shared_origin": "", "shared_revision": "", "shared_token": {},
    "interval_revision": 1, "poll_interval": 120,
    "codex_access": {"primary": "chatgpt", "fallback": True, "api_key_set": False, "effective": None,
                     "routing_revision": "routing-revision"},
    "activity": {"running": 0, "completed": 0, "attention": 0, "uncertain": 0, "queued": 0,
                 "recent": [], "manual": []},
}


class Forms(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.forms = []
        self.current = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self.current = {"attrs": attrs, "inputs": [], "buttons": []}
            self.forms.append(self.current)
        elif tag == "input" and self.current is not None:
            self.current["inputs"].append(attrs)
        elif tag == "button" and self.current is not None:
            self.current["buttons"].append(attrs)

    def handle_endtag(self, tag):
        if tag == "form":
            self.current = None

    def action(self, name, **fields):
        matches = [form for form in self.forms if any(
            item.get("name") == "action" and item.get("value") == name for item in form["inputs"])
            and all(any(item.get("name") == key and item.get("value") == value
                        for item in form["inputs"]) for key, value in fields.items())]
        if len(matches) != 1:
            raise AssertionError((name, len(matches)))
        return matches[0]


def field(form, name):
    return next(item for item in form["inputs"] if item.get("name") == name)


def submit(form):
    user, app_origin = "synthetic-admin", "https://console.example.invalid"
    data = {}
    for item in form["inputs"]:
        if not item.get("name") or "disabled" in item:
            continue
        if item.get("type") in {"checkbox", "radio"} and "checked" not in item:
            continue
        data[item["name"]] = item.get("value", "on")
    body = urlencode(data).encode()
    handler = object.__new__(STATUS["StatusHandler"])
    handler.path = "/settings"
    handler.authenticate = lambda: user
    handler.headers = Message()
    handler.headers["Content-Type"] = "application/x-www-form-urlencoded"
    handler.headers["Content-Length"] = str(len(body))
    handler.headers["Origin"] = app_origin
    handler.rfile = io.BytesIO(body)
    calls, replies = [], []
    handler.send = lambda status, *args, **kwargs: replies.append((status, kwargs))
    globals_ = STATUS["StatusHandler"].do_POST.__globals__
    with patch.dict(globals_, APP_ORIGIN=app_origin,
                    operator=lambda action, operator_user, values: calls.append((action, operator_user, values)) or {"ok": True}):
        handler.do_POST()
    return calls, replies


class OperatorPageContract(unittest.TestCase):
    def test_configuration_exposes_real_routing_and_secret_form(self):
        html = STATUS["view"]("/configuration", copy.deepcopy(STATE), "csrf").decode()
        forms = Forms(html)
        routing = forms.action("save-routing")
        self.assertEqual(field(routing, "csrf")["value"], "csrf")
        self.assertEqual(field(routing, "revision")["value"], "routing-revision")
        self.assertEqual(field(routing, "primary")["value"], "chatgpt")
        self.assertIn("checked", field(routing, "fallback"))
        secret = forms.action("save-api-key")
        self.assertTrue('data-dialog="api-key"' in html)
        self.assertEqual(field(secret, "api_key")["type"], "password")
        self.assertNotIn("value", field(secret, "api_key"))
        self.assertEqual(field(secret, "revision")["value"], "routing-revision")
        self.assertIn('href="/configuration/gitlab"', html)
        self.assertIn('href="/configuration/chatgpt"', html)
        self.assertIn("En attente d’un accès disponible", html)
        self.assertNotIn("Simulation locale", html)
        state = copy.deepcopy(STATE)
        state["codex_access"]["api_key_set"] = True
        html = STATUS["view"]("/configuration", state, "csrf").decode()
        self.assertEqual(field(Forms(html).action("remove-api-key"), "revision")["value"], "routing-revision")
        self.assertTrue('data-dialog="remove-api-key"' in html)
        del state["codex_access"]["routing_revision"]
        html = STATUS["view"]("/configuration", state, "csrf").decode()
        self.assertIn("L’état des accès Codex est indisponible", html)
        self.assertIn("disabled", field(Forms(html).action("save-api-key"), "api_key"))

    def test_gitlab_detail_saves_instance_alone_and_retains_private_enrollment(self):
        html = STATUS["view"]("/configuration/gitlab", copy.deepcopy(STATE), "csrf").decode()
        forms = Forms(html)
        origin = forms.action("save-origin")
        self.assertEqual(field(origin, "origin")["value"], ORIGIN)
        self.assertEqual(field(origin, "expected_origin")["value"], ORIGIN)
        self.assertEqual(field(origin, "instance_revision")["value"], "origin-revision")
        self.assertIn("Jeton de groupe", html)
        self.assertIn("Jetons par projet", html)
        self.assertIn("/fiche?project=", html)
        self.assertNotIn("synthetic-project-token", html)

    def test_locked_origin_and_removal_explain_once_and_link_to_collection(self):
        state = copy.deepcopy(STATE)
        state["armed"] = True
        html = STATUS["view"]("/configuration/gitlab", state, "csrf").decode()
        origin_dialog = html[html.index('id="gitlab-origin-title"'):].split("</details>", 1)[0]
        self.assertEqual(origin_dialog.count("<p"), 1)
        self.assertIn('href="/projets#gitlab"', origin_dialog)
        result = {**state, "card": copy.deepcopy(REPO), "legacy_page": 1,
                  "legacy_more": False, "manual_running": False, "collection_paused": False}
        html = STATUS["card_view"](result, "csrf", project_token="scoped-csrf").decode()
        removal_dialog = html[html.index('id="remove-project-title"'):].split("</details>", 1)[0]
        self.assertEqual(removal_dialog.count("<p"), 1)
        self.assertIn('href="/projets#gitlab"', removal_dialog)

    def test_gitlab_check_reports_running_without_claiming_completion(self):
        state = copy.deepcopy(STATE)
        state.update(shared_origin=ORIGIN, shared_revision="group-revision", token_check_running=False)
        user = "synthetic-admin"
        html = STATUS["view"]("/configuration/gitlab", state, STATUS["csrf"](user)).decode()
        form = Forms(html).action("check-gitlab")
        calls, replies = submit(form)
        self.assertEqual(calls, [("check-gitlab", user, {})])
        self.assertEqual(replies[0][0], 303)
        state["token_check_running"] = True
        html = STATUS["view"]("/configuration/gitlab", state, "csrf").decode()
        self.assertIn("Vérification en cours", html)
        self.assertIn('href="/configuration/gitlab"', html)

    def test_chatgpt_disconnect_requires_a_real_confirmation(self):
        state = copy.deepcopy(STATE)
        state["auth"] = "connected"
        html = STATUS["view"]("/configuration/chatgpt", state, "csrf").decode()
        self.assertTrue('data-dialog="chatgpt-disconnect"' in html)
        self.assertEqual(field(Forms(html).action("disconnect"), "csrf")["value"], "csrf")

    def test_service_cards_use_verified_host_expiry_and_account_labels(self):
        state = copy.deepcopy(STATE)
        state.update(auth="connected", chatgpt_account_label="Compte <synthétique>",
                     shared_origin=ORIGIN, shared_token={"token_days": 17, "token_expiry": "2026-12-15",
                                                        "token_checked_at": "2026-11-28 09:40:00"})
        html = STATUS["view"]("/configuration", state, "csrf").decode()
        self.assertTrue('<b title="gitlab.example.invalid">gitlab.example.invalid</b>' in html)
        self.assertTrue("Jeton de groupe · 17 jours" in html)
        self.assertTrue("Compte &lt;synthétique&gt;" in html)
        self.assertTrue('title="Compte &lt;synthétique&gt;"' in html)
        self.assertTrue("Session active · échéance non communiquée" in html)
        self.assertFalse("Compte <synthétique>" in html)
        detail = STATUS["view"]("/configuration/chatgpt", state, "csrf").decode()
        self.assertTrue("Compte &lt;synthétique&gt;" in detail)

    def test_locked_chatgpt_actions_explain_the_block_without_posting(self):
        state = copy.deepcopy(STATE)
        state.update(auth="connected", usage_allowed=True, armed=True)
        html = STATUS["view"]("/configuration/chatgpt", state, "csrf").decode()
        self.assertTrue('data-dialog="chatgpt-locked-refresh"' in html)
        self.assertTrue("Suspends la collecte avant de modifier la connexion ChatGPT" in html)
        self.assertFalse(any(item.get("name") == "action" and item.get("value") in {"refresh", "connect", "disconnect"}
                             for form in Forms(html).forms for item in form["inputs"]))

    def test_credential_timestamps_are_localized_and_keep_utc_in_title(self):
        state = copy.deepcopy(STATE)
        state.update(auth="connected", chatgpt_checked_at="2026-11-28 09:35:00", shared_origin=ORIGIN,
                     shared_token={"token_checked_at": "2026-11-28 09:40:00"})
        for language, chat, git in (("fr", "28 novembre · 09:35", "28 novembre · 09:40"),
                                    ("en", "November 28 · 09:35", "November 28 · 09:40")):
            context = STATUS["LANGUAGE"].set(language)
            try:
                chat_html = STATUS["view"]("/configuration/chatgpt", state, "csrf").decode()
                git_html = STATUS["view"]("/configuration/gitlab", state, "csrf").decode()
            finally:
                STATUS["LANGUAGE"].reset(context)
            self.assertTrue(chat in chat_html)
            self.assertTrue(git in git_html)
            self.assertTrue('title="2026-11-28 09:35:00 UTC"' in chat_html)
            self.assertTrue('title="2026-11-28 09:40:00 UTC"' in git_html)

    def test_project_options_are_bound_to_identity_and_revision(self):
        result = {**copy.deepcopy(STATE), "card": copy.deepcopy(REPO), "legacy_page": 1,
                  "legacy_more": False, "manual_running": False, "collection_paused": True}
        html = STATUS["card_view"](result, "csrf", project_token="scoped-csrf").decode()
        forms = Forms(html)
        for option, enabled in (("tests", "false"), ("security", "false"),
                                ("performance", "true"), ("inline", "false")):
            form = forms.action("save-review-options", option=option)
            self.assertEqual(field(form, "csrf")["value"], "scoped-csrf")
            self.assertEqual(field(form, "key")["value"], KEY)
            self.assertEqual(field(form, "revision")["value"], "options-revision")
            self.assertEqual(field(form, "enabled")["value"], enabled)
        self.assertIn("Options de revue", html)
        self.assertIn("Accès GitLab du projet", html)
        self.assertIn("Tokens utilisés", html)
        self.assertIn("Indisponible", html)

    def test_project_token_counts_are_localized_and_unmeasured_work_is_explicit(self):
        result = {**copy.deepcopy(STATE), "card": copy.deepcopy(REPO), "legacy_page": 1,
                  "legacy_more": False, "manual_running": False, "collection_paused": True,
                  "usage": {"today": {"input": 26000, "output": 180, "measured": 1, "unmeasured": 1}}}
        html = STATUS["card_view"](result, "csrf", project_token="scoped-csrf").decode()
        self.assertTrue("Au moins 26 180 · données incomplètes" in html)
        result["usage"]["today"] = {"input": 0, "output": 0, "measured": 0, "unmeasured": 0}
        html = STATUS["card_view"](result, "csrf", project_token="scoped-csrf").decode()
        self.assertTrue("<dt>Tokens utilisés</dt><dd>Indisponible</dd>" in html)

    def test_api_primary_can_enable_collection_without_chatgpt(self):
        state = copy.deepcopy(STATE)
        state["codex_access"].update(primary="api", api_key_set=True, effective="api")
        html = STATUS["view"]("/projets", state, "csrf", operator_user="admin").decode()
        forms = Forms(html)
        self.assertNotIn('name="action" value="enable"', html)
        resume = forms.action("resume-project")
        self.assertEqual(field(resume, "revision")["value"], "activation-revision")
        self.assertEqual(field(resume, "key")["value"], KEY)
        self.assertEqual(field(resume, "return_to")["value"], "projects")
        self.assertTrue(STATUS["valid_csrf"]("admin", field(resume, "csrf")["value"], target=KEY))

    def test_enrollment_offers_catalog_and_dedicated_token_forms_in_dialog(self):
        state = copy.deepcopy(STATE)
        state.update(shared_origin=ORIGIN, shared_revision="group-revision")
        html = STATUS["view"]("/projets", state, "csrf", operator_user="admin").decode()
        self.assertIn('data-dialog-open="enrollment"', html)
        self.assertIn('data-dialog="enrollment"', html)
        forms = Forms(html)
        self.assertEqual(field(forms.action("save", credential="group"), "origin")["value"], ORIGIN)
        dedicated = forms.action("save", credential="dedicated")
        self.assertEqual(field(dedicated, "token")["type"], "password")
        self.assertNotIn("value", field(dedicated, "token"))

    def test_enrollment_can_be_prepared_but_not_submitted_during_collection(self):
        state = copy.deepcopy(STATE)
        state.update(armed=True, shared_origin=ORIGIN, shared_revision="group-revision")
        html = STATUS["view"]("/projets", state, "csrf", operator_user="admin").decode()
        forms = Forms(html)
        dedicated = forms.action("save", credential="dedicated")
        self.assertEqual(field(dedicated, "token")["type"], "password")
        self.assertTrue(any("disabled" in button for button in dedicated["buttons"]))
        self.assertIn("Suspends la collecte avant d’inscrire", html)
        self.assertTrue(any(any(item.get("name") == "action" and item.get("value") == "pause"
                                for item in form["inputs"]) and field(form, "csrf")["value"] == "csrf"
                            for form in forms.forms))

    def test_catalog_remains_browsable_while_collection_is_active(self):
        state = copy.deepcopy(STATE)
        state.update(armed=True, shared_origin=ORIGIN, shared_revision="group-revision")
        initial = STATUS["view"]("/projets", state, "csrf", operator_user="admin").decode()
        self.assertTrue('data-autoload="1"' in initial)
        self.assertTrue('data-catalog-search' in initial)
        projects = {"origin": ORIGIN, "search": "", "page": 1, "has_next": False, "remaining": 9,
                    "shared_revision": "group-revision", "choices": {"26": "team/service"},
                    "project_labels": {"26": {"gitlab_display_name": "Service API", "gitlab_icon": "server"}}}
        html = STATUS["view"]("/projets", state, "csrf", projects=projects, operator_user="admin").decode()
        self.assertTrue('class="repo-choice"' in html)
        self.assertTrue('class="repo-check"' in html)
        self.assertTrue("Service API" in html and "team/service" in html)
        form = Forms(html).action("enroll-projects")
        self.assertEqual(field(form, "project")["value"], "26")
        self.assertEqual(field(form, "shared_revision")["value"], "group-revision")
        self.assertTrue(any("disabled" in button for button in form["buttons"] if button.get("type") != "button"))
        self.assertTrue('id="catalog-locked-reason" class="sr-only"' in html)
        self.assertTrue('aria-describedby="catalog-locked-reason"' in html)
        self.assertTrue('class="text-act" href="/projets#gitlab"' in html)
        state["armed"] = False
        html = STATUS["view"]("/projets", state, "csrf", projects=projects, operator_user="admin").decode()
        form = Forms(html).action("enroll-projects")
        self.assertTrue(any("disabled" not in button for button in form["buttons"] if button.get("type") != "button"))

    def test_cadence_editor_retains_revision_and_reference_controls(self):
        html = STATUS["view"]("/configuration", copy.deepcopy(STATE), "csrf").decode()
        self.assertIn('class="cadence-edit"', html)
        self.assertIn('class="dial-range"', html)
        form = Forms(html).action("save-interval")
        self.assertEqual(field(form, "revision")["value"], "1")
        self.assertEqual(field(form, "interval")["value"], "120")
        state = copy.deepcopy(STATE)
        state["armed"] = True
        html = STATUS["view"]("/configuration", state, "csrf").decode()
        self.assertTrue(any("disabled" in button for button in Forms(html).action("save-interval")["buttons"]))
        self.assertTrue('id="cadence-limit" class="sr-only"' in html)
        self.assertTrue('aria-describedby="cadence-limit"' in html)
        self.assertTrue("Suspends la collecte pour enregistrer" in html)

    def test_rendered_options_and_routing_reach_http_handler_with_boolean_values(self):
        user = "synthetic-admin"
        result = {**copy.deepcopy(STATE), "card": copy.deepcopy(REPO), "legacy_page": 1,
                  "legacy_more": False, "manual_running": False, "collection_paused": True}
        html = STATUS["card_view"](result, STATUS["csrf"](user),
                                   project_token=STATUS["csrf"](user, target=KEY)).decode()
        calls, replies = submit(Forms(html).action("save-review-options", option="tests"))
        self.assertEqual(calls, [("save-review-options", user, {"key": KEY, "revision": "options-revision",
                                                               "option": "tests", "enabled": False})])
        self.assertEqual(replies[0][0], 303)
        state = copy.deepcopy(STATE)
        state["codex_access"]["fallback"] = False
        html = STATUS["view"]("/configuration", state, STATUS["csrf"](user)).decode()
        calls, replies = submit(Forms(html).action("save-routing"))
        self.assertEqual(calls, [("save-routing", user, {"primary": "chatgpt", "fallback": False,
                                                        "revision": "routing-revision"})])
        self.assertEqual(replies[0][0], 303)


if __name__ == "__main__":
    unittest.main()
