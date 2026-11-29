"""One group credential enrolls distinct private projects and rotates in one place."""

import json
import os
import runpy
import tempfile
from pathlib import Path
from unittest.mock import patch

import httpx

from reviewd.config import get_provider, load_global_config

ORIGIN = "https://gitlab.example.org"
TOKEN = "synthetic-group-token"
ROTATED = "synthetic-rotated-token"
HUMAN = "synthetic-human-token"
DIFFERENT = "synthetic-other-group-token"
PROJECT_TOKEN = "synthetic-project-token"
PROJECTS = {"team/one": (10, "private"), "team/two": (11, "private"), "team/public": (12, "public"),
            "team/dedicated": (13, "private")}
BOT = "group_42_bot_fixture"
calls = []
client = httpx.Client


def gitlab(request):
    assert request.url.host == "gitlab.example.org"
    credential = request.headers["PRIVATE-TOKEN"]
    calls.append((request.url.path, credential))
    if request.url.path == "/api/v4/user":
        name, bot = {
            TOKEN: (BOT, True), ROTATED: (BOT, True), DIFFERENT: ("group_43_bot_fixture", True),
            HUMAN: ("operator", False), PROJECT_TOKEN: ("project_13_bot_fixture", True),
        }[credential]
        return httpx.Response(200, json={"username": name, "bot": bot, "is_admin": False})
    if request.url.path == "/api/v4/projects":
        params = request.url.params
        assert params["membership"] == "true" and params["visibility"] == "private"
        assert params["archived"] == "false" and params["min_access_level"] == "20"
        assert params["page"] == "1" and params["per_page"] == "25"
        assert params.get("search") in (None, "team")
        projects = [{"id": project_id, "path_with_namespace": slug, "visibility": visibility, "archived": False}
                    for slug, (project_id, visibility) in PROJECTS.items()]
        projects.append({"id": 14, "path_with_namespace": "team/archive", "visibility": "private", "archived": True})
        return httpx.Response(200, json=projects)
    slug = request.url.path.removeprefix("/api/v4/projects/")
    project, visibility = PROJECTS[slug]
    return httpx.Response(200, json={"id": project, "path_with_namespace": slug,
                                     "visibility": visibility, "archived": False})


def refuse(callback):
    try:
        callback()
    except ValueError:
        return
    raise AssertionError("An invalid shared token operation was admitted")


module = runpy.run_path(str(Path(os.getenv("REVIEWD_CODE_DIR", "/app/code")) / "settings.py"))
save_shared, save, summarize = (module[name] for name in ("save_shared", "save", "summarize"))
discover_projects, enroll_projects = (module[name] for name in ("discover_projects", "enroll_projects"))
with patch("httpx.Client", side_effect=lambda *args, **kwargs: client(*args, **kwargs, transport=httpx.MockTransport(gitlab))):
    base = {"operator_only": True, "repos": []}
    refuse(lambda: save_shared(base, {"origin": ORIGIN, "token": HUMAN}))
    refuse(lambda: save_shared(base, {"origin": ORIGIN, "token": PROJECT_TOKEN}))
    configured = save_shared(base, {"origin": ORIGIN, "token": TOKEN})
    visible = discover_projects(configured, {"search": "team"})
    group = {"origin": ORIGIN, "shared_revision": visible["shared_revision"]}
    assert visible["choices"] == {"10": "team/one", "11": "team/two", "13": "team/dedicated"}
    assert TOKEN not in json.dumps(visible) and configured["repos"] == []
    refuse(lambda: enroll_projects(configured, {**group, "project": ["10", "12"]}))
    refuse(lambda: enroll_projects(configured, {**group, "project": ["14"]}))
    assert configured["repos"] == []
    configured.update(poll_interval_seconds=120, operator_interval_revision=4)
    selected = enroll_projects(configured, {**group, "project": ["10", "11"], "interval": "90"})
    assert [item["repo_slug"] for item in selected["repos"]] == ["team/one", "team/two"]
    assert selected["poll_interval_seconds"] == 120 and selected["operator_interval_revision"] == 4
    assert discover_projects(selected, {})["choices"] == {"13": "team/dedicated"}
    refuse(lambda: enroll_projects(selected, {**group, "project": ["10"]}))
    for slug in ("team/one", "team/two"):
        configured = save(configured, {**group, "slug": slug, "credential": "group"})
    refuse(lambda: save(configured, {**group, "slug": "team/public", "credential": "group"}))
    refuse(lambda: save_shared(configured, {"origin": ORIGIN, "token": DIFFERENT}))
    assert json.dumps(configured).count(TOKEN) == 1
    assert all(repo["uses_shared"] and repo["token_configured"] for repo in summarize(configured)["repos"])
    assert TOKEN not in json.dumps(summarize(configured))
    configured = save_shared(configured, {"origin": ORIGIN, "token": ROTATED})
    assert TOKEN not in json.dumps(configured) and json.dumps(configured).count(ROTATED) == 1
    refuse(lambda: enroll_projects(configured, {**group, "project": ["13"]}))
    dedicated = save(configured, {"credential": "dedicated", "token": PROJECT_TOKEN,
                                  "slug": f"{ORIGIN}/team/dedicated", "interval": "60"})
    assert dedicated["poll_interval_seconds"] == 120 and dedicated["operator_interval_revision"] == 4
    legacy = save({"gitlab": {}}, {"origin": ORIGIN, "token": PROJECT_TOKEN, "slug": "team/dedicated",
                                  "credential": "dedicated"})
    assert "gitlab" not in legacy and summarize(legacy)["poll_interval"] == 60
    assert dedicated["gitlab"] == configured["gitlab"]
    assert dedicated["repos"][-1]["gitlab"]["token"] == PROJECT_TOKEN
    assert ("/api/v4/projects/team/one", TOKEN) in calls and ("/api/v4/projects/team/two", TOKEN) in calls
    with tempfile.TemporaryDirectory() as directory:
        config = Path(directory) / "config.yaml"
        config.write_text(json.dumps(dedicated))
        loaded = load_global_config(config)
        for repo, credential in zip(loaded.repos, (ROTATED, ROTATED, PROJECT_TOKEN), strict=True):
            provider = get_provider(loaded, repo)
            assert provider.operator_only and provider.client.headers["Authorization"] == f"Bearer {credential}"
            assert provider.client.base_url.host == "gitlab.example.org"
            provider.client.close()
        dedicated["repos"][-1]["gitlab"]["url"] = "https://foreign.example.org"
        config.write_text(json.dumps(dedicated))
        loaded = load_global_config(config)
        refuse(lambda: get_provider(loaded, loaded.repos[0]))
print("REVIEWD_SHARED_GITLAB_TOKEN=PASS")
