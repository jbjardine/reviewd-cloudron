"""Read and update operator-owned enrollment as the Reviewd UID."""

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx
import yaml

from reviewd import cloudron_requests as requests
from reviewd import cloudron_usage as usage
from reviewd.cloudron_projects import (
    ProjectIdentityError, enrolled_id, gitlab_origin, legacy_candidate, positive_integer, project_key,
)
from reviewd.providers.gitlab import GitlabRevision

CONFIG = Path("/app/data/config/config.yaml")
STATE_DB = "/app/data/state/state.db"
SLUG = r"[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)+"
TOKEN = r"[A-Za-z0-9_.~-]{12,256}"
PROJECT_BOT = r"project_[0-9]+_bot_[A-Za-z0-9_-]{1,120}"
PROJECT_PAGE_SIZE = 25
ENROLLMENT_LIMIT = 10
RESTORED = Path("/app/data/restore-needs-check")
DEFAULT_REVIEW_OPTIONS = {"tests": True, "security": True, "performance": False, "inline": True}


class EnrollmentError(ValueError):
    """An enrollment failure with a fixed code for the operator interface."""


def api_error(error):
    if isinstance(error, httpx.HTTPStatusError):
        code = error.response.status_code
        if code in {401, 403}:
            return "gitlab-access"
        if code == 429:
            return "gitlab-rate"
    return "gitlab-unavailable"


def fingerprint(origin, token):
    return hashlib.sha256(f"{origin}\0{token}".encode()).hexdigest()


def project_credentials(data, item):
    gitlab = item.get("gitlab", data.get("gitlab", {}))
    return gitlab_origin(gitlab["url"]), gitlab["token"]


def project(data, key):
    matches = [item for item in data.get("repos", []) if enrollment(data, item).get("key") == key]
    if not key or len(matches) != 1:
        raise ProjectIdentityError("Project reference does not identify an active enrollment")
    return matches[0]


def review_options(item):
    values = item.get("operator_review_options", DEFAULT_REVIEW_OPTIONS)
    if (not isinstance(values, dict) or values.keys() != DEFAULT_REVIEW_OPTIONS.keys()
            or any(type(value) is not bool for value in values.values())):
        raise ValueError("Invalid project review options")
    return dict(values)


def options_revision(item, key):
    revision = item.get("operator_review_options_revision")
    if revision is None:
        return "legacy-" + hashlib.sha256(key.encode()).hexdigest() if key else ""
    if not isinstance(revision, str) or not revision:
        raise ValueError("Invalid project review options revision")
    return revision


def save_review_options(data, values):
    item = project(data, values["key"])
    options = review_options(item)
    revision = options_revision(item, values["key"])
    if values.get("revision") != revision:
        return {"conflict": True}
    option, enabled = values.get("option"), values.get("enabled")
    if not isinstance(option, str) or option not in DEFAULT_REVIEW_OPTIONS or type(enabled) is not bool:
        return {"error": "invalid-review-option"}
    options[option] = enabled
    item["operator_review_options"] = options
    item["operator_review_options_revision"] = secrets.token_hex(16)
    write(data)
    return {"ok": True}


def enrollment(data, item):
    if item.get("provider") != "gitlab":
        return {}
    gitlab = item.get("gitlab", data.get("gitlab", {}))
    try:
        origin = gitlab_origin(gitlab["url"])
    except (KeyError, ValueError):
        origin = ""
    try:
        project_id = enrolled_id(item)
    except ValueError:
        project_id = None
    uses_shared = gitlab.get("shared") is True and "gitlab" not in item
    return {"name": item["name"], "slug": item.get("repo_slug", ""), "origin": origin,
            "display_name": item.get("gitlab_display_name") or item.get("repo_slug", "").rsplit("/", 1)[-1],
            "icon": item.get("gitlab_icon") or project_icon(item.get("repo_slug", "").rsplit("/", 1)[-1]),
            "default_branch": item.get("gitlab_default_branch") or None,
            "key": project_key(origin, project_id) if origin and project_id else "",
            "project_id": project_id, "bot": item.get("bot", ""),
            "token_configured": bool(shared_config(data) if uses_shared else gitlab.get("token")),
            "uses_shared": uses_shared, "dedicated": "gitlab" in item,
            "credential_revision": item.get("operator_credential_revision", "legacy"),
            "review_options": review_options(item),
            "review_options_revision": options_revision(item, project_key(origin, project_id) if origin and project_id else ""),
            "hook_enabled": bool(item.get("review_hook"))}


def list_mrs(data, settings):
    item = project(data, settings["name"])
    origin, token = project_credentials(data, item)
    project_id = enrolled_id(item)
    page = positive_integer(int(settings.get("page", "1")))
    if page > 100:
        raise ValueError("Merge request page limit")
    with gitlab_client(origin, token) as client:
        endpoint = f"projects/{project_id}/merge_requests"
        response = client.get(endpoint, params={"state": "opened", "per_page": 25, "page": page,
                                                "order_by": "updated_at", "sort": "desc"}).raise_for_status()
        entries = response.json()
    if not isinstance(entries, list) or len(entries) > 25:
        raise ValueError("Invalid GitLab merge request page")
    choices = [{"iid": positive_integer(mr["iid"]), "title": str(mr["title"])[:160]} for mr in entries
               if mr.get("draft") is False and mr.get("target_project_id") == project_id
               and mr.get("source_project_id") == project_id]
    return {"key": settings["name"], "slug": item["repo_slug"], "choices": choices,
            "page": page, "has_next": page < 100 and bool(response.headers.get("X-Next-Page") or len(entries) == 25)}


def project_mr(data, settings):
    item = project(data, settings["name"])
    iid = positive_integer(int(settings["iid"]))
    target = enrolled_id(item)
    origin, token = project_credentials(data, item)
    with gitlab_client(origin, token) as client:
        result = client.get(f"projects/{target}").raise_for_status().json()
    slug = result.get("path_with_namespace")
    if (result.get("id") != target or result.get("visibility") != "private"
            or result.get("archived") is not False or not isinstance(slug, str) or not valid_slug(slug)):
        raise ProjectIdentityError("GitLab could not confirm the enrolled project")
    return {"url": f"{origin}/{quote(slug, safe='/')}/-/merge_requests/{iid}"}


def set_hook(data, settings, *, enable):
    item = project(data, settings["name"])
    if not enable:
        item.pop("review_hook", None)
        return {}
    origin, token = project_credentials(data, item)
    project_id = enrolled_id(item)
    with gitlab_client(origin, token) as client:
        result = client.get(f"projects/{project_id}").raise_for_status().json()
    if result.get("id") != project_id or result.get("visibility") != "private" or result.get("archived") is not False:
        raise ValueError("Use an active private project")
    secret = secrets.token_urlsafe(32)
    item["review_hook"] = {"project": project_id,
                           "digest": hashlib.sha256(secret.encode()).hexdigest()}
    return {"secret": secret, "slug": item["repo_slug"], "bot": item["bot"]}


def webhook_target(data, values):
    project_id, iid, note_id = (positive_integer(values[key]) for key in ("project", "iid", "note"))
    secret = values["secret"]
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", secret):
        return {}
    digest = hashlib.sha256(secret.encode()).hexdigest()
    item = next((item for item in data.get("repos", []) if item.get("provider") == "gitlab"
                 and (hook := item.get("review_hook", {})).get("project") == project_id
                 and hmac.compare_digest(hook["digest"], digest)), None)
    if not item or enrolled_id(item) != project_id:
        return {}
    origin, token = project_credentials(data, item)
    with gitlab_client(origin, token) as client:
        canonical = client.get(f"projects/{project_id}").raise_for_status().json()
        if (canonical.get("id") != project_id or canonical.get("visibility") != "private"
                or canonical.get("archived") is not False):
            return {}
        path = f"projects/{project_id}"
        note = client.get(f"{path}/merge_requests/{iid}/notes/{note_id}").raise_for_status().json()
        author = note.get("author", {})
        expected = f"@{item['bot']} review"
        if (note.get("system") is not False or note.get("id") != note_id or author.get("username") == item["bot"]
                or note.get("body", "").strip() != expected):
            return {"authorized": True}
        created_at = datetime.fromisoformat(note["created_at"].replace("Z", "+00:00"))
        if not timedelta(seconds=-60) <= datetime.now(timezone.utc) - created_at <= timedelta(minutes=10):
            return {"authorized": True}
        author_id = positive_integer(author["id"])
        membership = client.get(f"{path}/members/all/{author_id}")
        if membership.status_code == 404:
            return {"authorized": True}
        member = membership.raise_for_status().json()
        if (member.get("id") != author_id or member.get("state") != "active"
                or type(member.get("access_level")) is not int or member["access_level"] < 30):
            return {"authorized": True}
    return {"authorized": True, "name": project_key(origin, project_id), "iid": iid, "note": note_id}


def check_tokens(data):
    credentials = set()
    shared = shared_config(data)
    if shared:
        credentials.add((gitlab_origin(shared["url"]), shared["token"]))
    for item in data.get("repos", []):
        if item.get("provider") == "gitlab":
            try:
                credentials.add(project_credentials(data, item))
            except (KeyError, ValueError):
                continue
    for origin, token in credentials:
        key = fingerprint(origin, token)
        try:
            with gitlab_client(origin, token) as client:
                result = client.get("personal_access_tokens/self").raise_for_status().json()
            if result.get("active") is False or result.get("revoked") is True:
                requests.update_token(key, None, "token-revoked")
                continue
            if result.get("active") is not True:
                raise ValueError("GitLab did not confirm token status")
            expiry = result["expires_at"]
            requests.update_token(key, date.fromisoformat(expiry).isoformat() if expiry else None, None)
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
            reason = api_error(error)
            if isinstance(error, httpx.HTTPStatusError) and error.response.status_code == 404:
                reason = "expiry-unknown"
            requests.update_token(key, None, reason)
    # Refresh presentation metadata for older enrollments on the scheduled
    # credential check, without rewriting config or blocking a page render.
    for item in data.get("repos", []):
        current = enrollment(data, item)
        if not current.get("key") or not current["token_configured"]:
            continue
        try:
            with gitlab_client(*project_credentials(data, item)) as client:
                record = client.get(f"projects/{current['project_id']}", timeout=1.5).raise_for_status().json()
            if (not isinstance(record, dict) or record.get("id") != current["project_id"]
                    or record.get("visibility") != "private" or record.get("archived") is not False):
                continue
            labels = project_metadata(record)
            if labels:
                with requests.database(STATE_DB) as db:
                    db.execute("INSERT OR REPLACE INTO gitlab_project_labels VALUES (?,?,?)",
                               (current["key"], labels.get("gitlab_display_name"), labels.get("gitlab_default_branch")))
        except (httpx.HTTPError, KeyError, TypeError, ValueError):
            continue


def dashboard_gitlab(data, settings):
    today = datetime.now(timezone.utc).date()
    with requests.database(STATE_DB) as db:
        scans = {row["slug"]: dict(row) for row in db.execute("SELECT * FROM gitlab_scan")}
        tokens = {row["fingerprint"]: dict(row) for row in db.execute("SELECT * FROM gitlab_tokens")}
        labels = {row["project_key"]: row for row in db.execute("SELECT * FROM gitlab_project_labels")}
    def token_status(origin, credential):
        token = tokens.get(fingerprint(origin, credential), {})
        expiry = token.get("expires_at")
        return {"token_expiry": expiry, "token_error": token.get("error"), "token_checked_at": token.get("checked_at"),
                "token_days": (date.fromisoformat(expiry) - today).days if expiry else None}

    shared = shared_config(data)
    settings["shared_token"] = token_status(settings["shared_origin"], shared["token"]) if shared else {}
    for summary in settings["repos"]:
        if cached := labels.get(summary["key"]):
            summary["display_name"] = cached["display_name"] or summary["display_name"]
            summary["default_branch"] = cached["default_branch"] or summary["default_branch"]
        summary["scan"] = scans.get(summary["key"], {})
        if summary["uses_shared"]:
            summary.update(settings["shared_token"])
        else:
            try:
                details = token_status(*project_credentials(data, project(data, summary["key"])))
            except (KeyError, ValueError):
                continue
            summary.update(details)
    return settings


def gitlab_client(origin, token):
    if not re.fullmatch(TOKEN, token):
        raise ValueError("Invalid GitLab token")
    return httpx.Client(base_url=f"{origin}/api/v4/", trust_env=False, follow_redirects=False,
                        timeout=4, headers={"PRIVATE-TOKEN": token})


def shared_config(data):
    gitlab = data.get("gitlab", {})
    return gitlab if gitlab.get("shared") is True and gitlab.get("token") and gitlab.get("bot") else {}


def shared_bot(user):
    username = user.get("username", "")
    if (not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", username)
            or re.fullmatch(PROJECT_BOT, username) or user.get("bot") is not True or user.get("is_admin") is True):
        raise ValueError("Use a non-admin GitLab group bot token")
    return username


def verify_token(origin, target, token, shared=None):
    with gitlab_client(origin, token) as client:
        user = client.get("user").raise_for_status().json()
        project = client.get(f"projects/{quote(str(target), safe='')}").raise_for_status().json()
    username = user.get("username", "")
    if (not isinstance(username, str) or project.get("visibility") != "private"
            or project.get("archived") is not False or type(project.get("id")) is not int):
        raise ValueError("Use an active private project")
    if shared and shared_bot(user) != shared["bot"]:
        raise ValueError("The shared token belongs to another bot")
    if not shared and (user.get("bot") is not True or user.get("is_admin") is True
                       or not re.fullmatch(rf"project_{project['id']}_bot_[A-Za-z0-9_-]{{1,120}}", username)):
        raise ValueError("Use the dedicated project bot token for an active private project")
    project_id = positive_integer(project["id"])
    if isinstance(target, int) and project_id != target:
        raise ProjectIdentityError("GitLab did not confirm the archived project ID")
    slug = project.get("path_with_namespace")
    if not isinstance(slug, str) or not valid_slug(slug):
        raise ValueError("GitLab did not confirm the project path")
    return project_id, username, slug, project_metadata(project)


def project_icon(name, topics=()):
    types = (("book-open", {"docs", "doc", "documentation", "wiki"}),
             ("app-window", {"web", "frontend", "ui", "browser"}),
             ("server", {"api", "server", "backend", "worker"}))
    for label in (*topics, name):
        if isinstance(label, str):
            words = set(re.findall(r"[a-z0-9]+", label.lower()))
            for icon, values in types:
                if words & values:
                    return icon
    return "projects"


def project_metadata(record):
    """Cache only public-facing labels returned by the verified project endpoint."""
    labels = {target: record[source][:255] for source, target in
              (("name", "gitlab_display_name"), ("default_branch", "gitlab_default_branch"))
              if isinstance(record.get(source), str) and record[source]}
    topics = record.get("topics", [])
    labels["gitlab_icon"] = project_icon(labels.get("gitlab_display_name", record.get("path", "")),
                                          topics if isinstance(topics, list) else ())
    return labels


def summarize(data):
    repos = [enrollment(data, item) for item in data.get("repos", []) if item.get("provider") == "gitlab"]
    shared = shared_config(data)
    return {"repos": repos, "poll_interval": data.get("poll_interval_seconds", 60),
            "instance_origin": data.get("operator_instance_origin") or
                               (gitlab_origin(shared["url"]) if shared else next((r["origin"] for r in repos if r["origin"]), "")),
            "instance_revision": data.get("operator_instance_revision", "legacy"),
            "interval_revision": data.get("operator_interval_revision", 0),
            "selected": data.get("operator_selection", []),
            "shared_origin": gitlab_origin(shared["url"]) if shared else "",
            "shared_revision": shared_revision(shared), "remaining": remaining_slots(data)}


def save_interval(data, values):
    interval = values["interval"]
    if not isinstance(interval, str) or not re.fullmatch(r"[0-9]{2,4}", interval):
        raise ValueError("Invalid polling interval")
    interval = int(interval)
    if not 60 <= interval <= 3600:
        raise ValueError("Invalid polling interval")
    revision = data.get("operator_interval_revision", 0)
    if values.get("revision") != str(revision):
        return {"conflict": True}
    data["poll_interval_seconds"] = interval
    data["operator_interval_revision"] = revision + 1
    write(data)
    return {"ok": True}


def check_origin(data, origin):
    previous = summarize(data)
    if (previous["instance_origin"] and origin != previous["instance_origin"]
            or any(item["origin"] and item["origin"] != origin for item in previous["repos"])):
        raise ValueError("Use the configured GitLab origin")
    return previous["repos"]


def save_origin(data, values):
    """Switch the active instance under the supervisor's idle lease, without contacting GitLab."""
    origin = gitlab_origin(values["origin"].strip())
    previous = summarize(data)
    current = previous["instance_origin"]
    if (values.get("expected_origin") != current or values.get("instance_revision") != previous["instance_revision"]):
        return {"conflict": True}
    if current != origin:
        if requests.pending() or RESTORED.exists():
            raise ValueError("Resolve outstanding work before switching GitLab instance")
        # Credentials remain in the private operator configuration and can only be
        # restored to their original normalized HTTPS origin.
        saved = data.setdefault("operator_instances", {})
        keys = ("gitlab", "repos", "operator_selection")
        previous_settings = {key: data.pop(key) for key in keys if key in data}
        if current:
            for repo in previous["repos"]:
                if repo["key"]:
                    requests.archive(repo["key"], repo["slug"])
            saved[current] = previous_settings
        data.update({key: value for key, value in saved.pop(origin, {}).items() if key in keys})
        data.setdefault("repos", [])
    data["operator_instance_origin"] = origin
    data["operator_instance_revision"] = secrets.token_hex(16)
    write(data)
    return {"ok": True}


def save_shared(data, settings):
    origin = gitlab_origin(settings["origin"])
    previous = check_origin(data, origin)
    with gitlab_client(origin, settings["token"]) as client:
        bot = shared_bot(client.get("user").raise_for_status().json())
    if data.get("gitlab") and data["gitlab"].get("shared") is not True and any(
            "gitlab" not in item for item in data.get("repos", [])):
        raise ValueError("Resolve legacy shared enrollments before changing their credential")
    if any(item["uses_shared"] and item["bot"] != bot for item in previous):
        raise ValueError("Rotate the token of the same GitLab bot")
    data["gitlab"] = {"url": origin, "token": settings["token"], "bot": bot, "shared": True,
                      "operator_revision": secrets.token_hex(16)}
    return data


def shared_revision(shared):
    return shared.get("operator_revision", "legacy") if shared else ""


def group_credential(data, settings, origin):
    shared = shared_config(data)
    if (not shared or gitlab_origin(shared["url"]) != origin
            or settings.get("shared_revision") != shared_revision(shared)):
        raise EnrollmentError("shared-changed")
    return shared


def remaining_slots(data):
    return max(0, ENROLLMENT_LIMIT - len(data.get("repos", [])))


def discover_projects(data, settings):
    shared = shared_config(data)
    if not shared:
        raise ValueError("Configure the shared GitLab token first")
    search = settings.get("search", "").strip()
    page = int(settings.get("page", "1"))
    if len(search) > 120 or page < 1:
        raise ValueError("Invalid project search")
    origin = gitlab_origin(shared["url"])
    enrolled = check_origin(data, origin)
    params = {"membership": "true", "min_access_level": 20, "visibility": "private", "archived": "false",
              "order_by": "id", "sort": "asc", "page": page, "per_page": PROJECT_PAGE_SIZE}
    if search:
        params.update(search=search, search_namespaces="true")
    with gitlab_client(origin, shared["token"]) as client:
        if shared_bot(client.get("user").raise_for_status().json()) != shared["bot"]:
            raise ValueError("The shared token belongs to another bot")
        projects = client.get("projects", params=params).raise_for_status().json()
    if not isinstance(projects, list) or len(projects) > PROJECT_PAGE_SIZE:
        raise ValueError("Invalid GitLab project page")
    enrolled_paths = {item["slug"].casefold() for item in enrolled}
    enrolled_names = {item["name"] for item in data.get("repos", [])}
    enrolled_ids = {item["project_id"] for item in enrolled}
    choices = {}
    metadata = {}
    for project in projects:
        project_id, slug = project.get("id"), project.get("path_with_namespace")
        if (project.get("visibility") == "private" and project.get("archived") is False
                and type(project_id) is int and 0 < project_id < 2**63
                and isinstance(slug, str) and valid_slug(slug)
                and slug.casefold() not in enrolled_paths and project_id not in enrolled_ids
                and f"project-{project_id}" not in enrolled_names):
            choices[str(project_id)] = slug
            metadata[str(project_id)] = project_metadata(project)
    return {"origin": origin, "search": search, "page": page, "has_next": len(projects) == PROJECT_PAGE_SIZE,
            "choices": choices, "project_labels": metadata, "remaining": remaining_slots(data), "shared_revision": shared_revision(shared)}


def valid_slug(slug):
    return (len(slug) <= 240 and re.fullmatch(SLUG, slug)
            and all(part not in {".", ".."} for part in slug.split("/")))


def enroll_projects(data, settings):
    project_ids = settings["project"]
    if (not isinstance(project_ids, list) or not 1 <= len(project_ids) <= ENROLLMENT_LIMIT
            or any(not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", value)
                   for value in project_ids)):
        raise ValueError("Invalid project selection")
    selected = set(project_ids)
    if len(selected) != len(project_ids):
        raise ValueError("Select private projects to enroll")
    # Recheck permissions and identity at submission on the pinned GitLab origin.
    origin = gitlab_origin(settings["origin"])
    shared = group_credential(data, settings, origin)
    projects = discover_projects(data, settings)
    if not selected <= projects["choices"].keys():
        raise ValueError("Selection is no longer available")
    entries = [{**project_entry(f"project-{project_id}", slug, shared["bot"], int(project_id)),
                **projects.get("project_labels", {}).get(project_id, {})}
               for project_id, slug in projects["choices"].items() if project_id in selected]
    return add_enrollments(data, origin, entries)


def project_entry(name, slug, bot, project_id):
    return {"name": name, "path": f"/app/data/{name}", "provider": "gitlab", "repo_slug": slug, "bot": bot,
            "gitlab_project_id": project_id, "operator_review_options_revision": secrets.token_hex(16)}


def with_repos(data, repos):
    updated = {"operator_only": True, "auto_approve": {"enabled": False}, "cli": "codex",
               "max_concurrent_reviews": 1, "state_db": STATE_DB, "repos": repos}
    if data.get("gitlab"):
        updated["gitlab"] = data["gitlab"]
    for key in ("poll_interval_seconds", "operator_interval_revision", "operator_selection",
                "operator_instance_origin", "operator_instance_revision", "operator_instances"):
        if key in data:
            updated[key] = data[key]
    return updated


def add_enrollments(data, origin, entries):
    enrolled = check_origin(data, origin)
    repos = data.get("repos", [])
    if len(entries) > remaining_slots(data):
        raise EnrollmentError("full")
    names = {item["name"] for item in repos}
    keys = {item["key"] for item in enrolled}
    paths = {item["slug"].casefold() for item in enrolled}
    for entry in entries:
        name, path = entry["name"], entry["repo_slug"].casefold()
        key = project_key(origin, enrolled_id(entry))
        if key in keys or path in paths:
            raise EnrollmentError("duplicate")
        if name in names:
            raise ProjectIdentityError("This enrollment name is already in use")
        names.add(name)
        keys.add(key)
        paths.add(path)
    return with_repos(data, [*repos, *entries])


def enrollment_target(settings):
    slug = settings["slug"].strip()
    origin = settings.get("origin", "").strip()
    if "://" in slug:
        url = urlsplit(slug)
        if url.query or url.fragment:
            raise ValueError("Use the HTTPS URL of the GitLab project")
        pasted_origin = gitlab_origin(f"{url.scheme}://{url.netloc}")
        if origin and gitlab_origin(origin) != pasted_origin:
            raise ProjectIdentityError("The GitLab URL belongs to another origin")
        origin, slug = pasted_origin, url.path.removeprefix("/").removesuffix("/")
    if not valid_slug(slug):
        raise ValueError("Invalid enrollment path")
    return gitlab_origin(origin), slug


def credential_entry(data, settings, origin, target):
    check_origin(data, origin)
    credential = settings.get("credential")
    token = settings.get("token", "")
    if credential == "group" and not token:
        shared = group_credential(data, settings, origin)
        token = shared["token"]
    elif credential == "dedicated" and token:
        shared = None
    else:
        raise ValueError("Choose the group token or enter a dedicated project token")
    project_id, bot, slug, metadata = verify_token(origin, target, token, shared)
    entry = project_entry(f"project-{project_id}", slug, bot, project_id)
    entry.update(metadata)
    if not shared:
        entry["gitlab"] = {"url": origin, "token": token}
        entry["operator_credential_revision"] = secrets.token_hex(16)
    return entry


def save(data, settings):
    origin, slug = enrollment_target({**settings, "origin": settings.get("origin") or summarize(data)["instance_origin"]})
    entry = credential_entry(data, settings, origin, slug)
    return add_enrollments(data, origin, [entry])


def renew_project(data, values):
    item = project(data, values["key"])
    summary = enrollment(data, item)
    if "gitlab" not in item:
        raise ProjectIdentityError("The enrollment does not use a dedicated credential")
    if values.get("revision") != summary["credential_revision"]:
        raise EnrollmentError("credential-changed")
    _, bot, slug, metadata = verify_token(summary["origin"], summary["project_id"], values["token"])
    if bot != summary["bot"]:
        raise ValueError("Rotate the token of the same GitLab bot")
    if any(repo is not item and repo.get("repo_slug", "").casefold() == slug.casefold()
           for repo in data["repos"]):
        raise EnrollmentError("duplicate")
    item.update(gitlab={"url": summary["origin"], "token": values["token"]}, repo_slug=slug,
                operator_credential_revision=secrets.token_hex(16))
    item.update(metadata)
    write(data)


def reenroll(data, settings):
    key = settings["key"]
    origin, _, identifier = key.rpartition("/")
    if not re.fullmatch(r"[1-9][0-9]{0,18}", identifier) or project_key(origin, int(identifier)) != key:
        raise ProjectIdentityError("Invalid archived project reference")
    with requests.database(STATE_DB) as db:
        archived = db.execute("SELECT 1 FROM gitlab_project_archives WHERE project_key = ?", (key,)).fetchone()
    if not archived:
        raise ProjectIdentityError("The project is not archived")
    if any(item["key"] == key for item in summarize(data)["repos"]):
        raise EnrollmentError("duplicate")
    entry = credential_entry(data, settings, origin, int(identifier))
    return add_enrollments(data, origin, [entry])


def event_rows(connection, kind, repo_key=None, origin=None):
    if kind == "recent":
        return [dict(row) for row in connection.execute("""SELECT id, repo_slug AS project_ref, pr_id, source_commit, status,
            created_at, finished_at, CASE WHEN error_message LIKE 'operator:%' THEN substr(error_message, 10) END AS reason
            FROM reviews WHERE (? IS NULL OR repo_slug = ?)
            AND (? IS NULL OR substr(repo_slug, 1, length(?) + 1) = ? || '/')
            ORDER BY CASE WHEN status = 'running' THEN 0 ELSE 1 END,
            COALESCE(finished_at, created_at) DESC, id DESC LIMIT 6""", (repo_key, repo_key, origin, origin, origin))]
    return [dict(row) for row in connection.execute("""SELECT id, repo AS project_ref, slug, iid, status,
        created_at, finished_at FROM review_requests WHERE status <> 'coalesced' AND (? IS NULL OR repo = ?)
        AND (? IS NULL OR substr(repo, 1, length(?) + 1) = ? || '/')
        ORDER BY CASE status WHEN 'running' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END, id DESC LIMIT 6""",
                                                     (repo_key, repo_key, origin, origin, origin))]


def activity(repos, repo_key=None, publication_page=1, *, origin=None):
    active = {item["key"]: item for item in repos if item["key"]}
    with closing(sqlite3.connect(f"file:{STATE_DB}?mode=ro", uri=True, timeout=2)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")
        totals = connection.execute("""SELECT status, count(*) AS total,
            sum(CASE WHEN date(finished_at) = date('now') THEN 1 ELSE 0 END) AS today
            FROM reviews WHERE (? IS NULL OR repo_slug = ?)
            AND (? IS NULL OR substr(repo_slug, 1, length(?) + 1) = ? || '/') GROUP BY status""",
                                    (repo_key, repo_key, origin, origin, origin)).fetchall()
        counts = {row["status"]: row["total"] for row in totals}
        completed_today = next((row["today"] for row in totals if row["status"] == "success"), 0)
        recent = event_rows(connection, "recent", repo_key, origin)
        manual = event_rows(connection, "manual", repo_key, origin)
        if connection.execute("SELECT 1 FROM sqlite_master WHERE name='operator_mr_titles'").fetchone():
            for row in recent:
                match = connection.execute("SELECT title FROM operator_mr_titles WHERE project_key=? AND iid=? AND revision=?",
                                           (row["project_ref"], row["pr_id"], row["source_commit"])).fetchone()
                if match:
                    row["title"] = match[0]
        for event in recent + manual:
            ref = event.pop("project_ref")
            entry = active.get(ref)
            kind = "review" if "pr_id" in event else "request"
            iid = event.get("pr_id", event.get("iid"))
            event["retry_eligible"] = bool(entry and entry["bot"] and entry["token_configured"]
                                           and requests.retry_candidate(connection, ref, iid) == (kind, event["id"]))
            if not entry:
                archived = connection.execute("SELECT slug FROM gitlab_project_archives WHERE project_key = ?",
                                              (ref,)).fetchone()
                if archived:
                    entry = {"key": ref, "origin": ref.rsplit("/", 1)[0], "slug": archived["slug"], "archived": True}
            event["project"] = {key: entry[key] for key in ("key", "origin", "slug")} if entry else None
            if entry and entry.get("display_name"):
                event["project"]["display_name"] = entry["display_name"]
            if entry and entry.get("archived"):
                event["project"]["archived"] = True
            event["slug"] = entry["slug"] if entry else event.get("slug", ref)
        queued = connection.execute("""SELECT count(*) FROM review_requests
            WHERE status = 'queued' AND (? IS NULL OR repo = ?)
            AND (? IS NULL OR substr(repo, 1, length(?) + 1) = ? || '/')""",
                                    (repo_key, repo_key, origin, origin, origin)).fetchone()[0]
        has_outbox = connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'gitlab_review_outbox'").fetchone()
        publications = []
        uncertain = 0
        if has_outbox:
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(gitlab_review_outbox)")}
            # A legacy repo slug (or a missing binding) cannot identify the
            # enrolled project; only the verified project_key may create a link.
            identity = "project_key" if "project_key" in columns else "NULL"
            recorded_origin = "origin" if "origin" in columns else "NULL"
            origins = {origin} if origin else set()
            if origin and "origin" in columns:
                origins.update(requests.legacy_origins(connection, origin))
            where = (f"uncertain = 1 AND (? IS NULL OR {identity} = ?) "
                     f"AND (? IS NULL OR {recorded_origin} IN (SELECT value FROM json_each(?)) "
                     f"OR substr({identity},1,length(?) + 1) = ? || '/')")
            filters = (repo_key, repo_key, origin, json.dumps(sorted(origins)), origin, origin)
            uncertain = connection.execute(f"SELECT count(*) FROM gitlab_review_outbox WHERE {where}",
                                           filters).fetchone()[0]
            for row in connection.execute(f"""SELECT {identity} AS project_ref, repo, iid, revision
                FROM gitlab_review_outbox WHERE {where} ORDER BY rowid DESC LIMIT 6 OFFSET ?""",
                                          (*filters, (publication_page - 1) * 6)):
                ref = row["project_ref"]
                entry = active.get(ref)
                if not entry:
                    archived = connection.execute("SELECT slug FROM gitlab_project_archives WHERE project_key = ?",
                                                  (ref,)).fetchone()
                    if archived:
                        entry = {"key": ref, "origin": ref.rsplit("/", 1)[0], "slug": archived["slug"], "archived": True}
                project = {key: entry[key] for key in ("key", "origin", "slug")} if entry else None
                if entry and entry.get("archived"):
                    project["archived"] = True
                publications.append({"project": project, "slug": entry["slug"] if entry else row["repo"],
                                     "iid": row["iid"], "revision": row["revision"]})
    return {"completed": counts.pop("success", 0), "completed_today": completed_today, "running": counts.pop("running", 0),
            "attention": sum(counts.values()), "uncertain": uncertain, "publications_uncertain": publications,
            "publications_page": publication_page, "recent": recent, "queued": queued, "manual": manual}


def verify_legacy_enrollment(data, item):
    if item.get("provider") != "gitlab" or "gitlab_project_id" in item:
        return False
    try:
        project_id = legacy_candidate(item)
        if not project_id:
            return False
        origin, token = project_credentials(data, item)
        with gitlab_client(origin, token) as client:
            result = client.get(f"projects/{project_id}", timeout=1.5).raise_for_status().json()
        slug = result.get("path_with_namespace", "")
        if (result.get("id") == project_id and result.get("visibility") == "private"
                and result.get("archived") is False and isinstance(slug, str)
                and slug.casefold() == item["repo_slug"].casefold()):
            item["gitlab_project_id"] = project_id
            return True
    except (httpx.HTTPError, AttributeError, KeyError, TypeError, ValueError):
        pass
    return False


def legacy_enrollment(data, values):
    matches = []
    for item in data.get("repos", []):
        summary = enrollment(data, item)
        if (summary and not summary["key"] and summary["origin"] and
                all(summary[field] == values.get(field) for field in ("name", "origin", "slug"))):
            matches.append(item)
    if len(matches) != 1:
        raise ProjectIdentityError("This legacy enrollment has changed")
    return matches[0]


def legacy_page(card, page):
    with requests.database(STATE_DB) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'gitlab_review_outbox'").fetchone():
            return [], False
        bases = requests.legacy_origins(db, card["origin"])
        # Keep verified and rejected candidates in the ordering so that checking
        # one page cannot move the starting point of the next.
        rows = db.execute("""SELECT rowid AS plan_id, origin, repo, iid, revision, project_key
            FROM gitlab_review_outbox WHERE repo NOT LIKE 'https://%'
                AND origin IN (SELECT value FROM json_each(?))
            ORDER BY repo = ? DESC, rowid DESC LIMIT 7 OFFSET ?""",
                          (json.dumps(sorted(bases)), card["slug"], (page - 1) * 6)).fetchall()
    return rows[:6], len(rows) > 6


def verify_legacy_history(data, card, plans):
    """Recover recorded publications by verifying their old revision on the numeric project."""
    candidates = [tuple(row)[1:5] for row in plans if not row["project_key"]]
    if not candidates:
        return
    origin, token = project_credentials(data, project(data, card["key"]))
    verified = []
    with gitlab_client(origin, token) as client:
        for plan_key in candidates:
            _, _, iid, revision = plan_key
            version = revision.rsplit(":", 1)[-1]
            if not re.fullmatch(r"[1-9][0-9]{0,18}", version):
                continue
            try:
                iid, version_id = positive_integer(iid), positive_integer(int(version))
                endpoint = f'projects/{card["project_id"]}/merge_requests/{iid}/versions/{version_id}'
                value = client.get(endpoint, timeout=1.5).raise_for_status().json()
                actual = GitlabRevision(positive_integer(value["id"]), value["base_commit_sha"],
                                        value["start_commit_sha"], value["head_commit_sha"])
                if actual.state_key == revision:
                    verified.append(plan_key)
            except (httpx.HTTPError, KeyError, TypeError, ValueError):
                continue
    if verified:
        with requests.database(STATE_DB, write=True) as db:
            for plan_key in verified:
                requests.bind_verified_plan(db, plan_key, card["key"])


def prior_publications(connection, key, plans):
    # The old reviews table could contain a later attempt from any instance.
    # The outbox confirms a publication, but has no trustworthy timestamp.
    return [dict(row) for row in connection.execute("""SELECT DISTINCT outbox.iid AS pr_id, outbox.revision
        FROM gitlab_review_outbox AS outbox
        WHERE outbox.project_key = ? AND outbox.rowid IN (SELECT value FROM json_each(?))
            AND outbox.uncertain = 0 AND outbox.cursor >= json_array_length(outbox.plan) AND json_array_length(outbox.plan) > 0
            AND NOT EXISTS (SELECT 1 FROM reviews AS review WHERE review.repo_slug = outbox.project_key
                AND review.pr_id = outbox.iid AND review.source_commit = outbox.revision)
        ORDER BY outbox.iid DESC""", (key, json.dumps([row["plan_id"] for row in plans])))]


def project_card(data, key, page=1):
    settings = dashboard_gitlab(data, summarize(data))
    candidates = [item for item in settings["repos"] if item["key"] == key]
    if not key or len(candidates) > 1:
        return {}
    if candidates:
        card = candidates[0]
    else:
        with requests.database(STATE_DB) as db:
            archived = db.execute("SELECT slug FROM gitlab_project_archives WHERE project_key = ?", (key,)).fetchone()
        if not archived:
            return {}
        card = {"key": key, "origin": key.rsplit("/", 1)[0], "slug": archived["slug"], "archived": True}
    plans, has_next = legacy_page(card, page)
    if candidates and card["token_configured"]:
        verify_legacy_history(data, card, plans)
    prior = []
    if plans:
        with requests.database(STATE_DB) as db:
            prior = prior_publications(db, key, plans)
    result = {"card": card, "activity": activity(candidates, key), "prior_publications": prior,
              "usage": usage.summarize(STATE_DB, project=key),
              "selected": settings["selected"],
              "poll_interval": data.get("poll_interval_seconds", 60),
              "legacy_page": page, "legacy_more": has_next}
    if card.get("archived"):
        fixed_origin = settings["instance_origin"]
        result.update(remaining=settings["remaining"],
                      enrollment_allowed=not fixed_origin or fixed_origin == card["origin"],
                      shared_revision=settings["shared_revision"] if settings["shared_origin"] == card["origin"] else "")
    return result


def write(data):
    with tempfile.NamedTemporaryFile(mode="w", dir=CONFIG.parent, prefix=".operator-", delete=False) as handle:
        pending = Path(handle.name)
        try:
            yaml.safe_dump(data, handle, sort_keys=False)
            handle.flush()
            os.fsync(handle.fileno())
            pending.replace(CONFIG)
        finally:
            pending.unlink(missing_ok=True)


def remove_enrollment(data, item):
    key = enrollment(data, item)["key"]
    data["repos"].remove(item)
    if "operator_selection" in data:
        data["operator_selection"] = [selected for selected in data["operator_selection"] if selected != key]
    if not data["repos"] and not shared_config(data):
        data.pop("gitlab", None)
    write(data)


def main(action):
    if action in {"boot", "interrupt", "queue-unavailable"}:
        if action == "boot":
            requests.initialize()
            requests.prepare_legacy_history()
            usage.initialize(STATE_DB)
            stored = CONFIG.read_bytes()
            data = yaml.safe_load(stored)
            verified = sum(verify_legacy_enrollment(data, item) for item in data.get("repos", []))
            if verified and CONFIG.read_bytes() == stored:
                write(data)
        requests.interrupt(restore=action == "boot" and RESTORED.exists(), unavailable=action == "queue-unavailable")
        with closing(sqlite3.connect(STATE_DB, timeout=2)) as connection, connection:
            connection.execute("UPDATE reviews SET status = 'interrupted', finished_at = CURRENT_TIMESTAMP WHERE status = 'running'")
        return
    if action == "queue-pending":
        print(json.dumps({"pending": requests.pending()}))
        return
    data = yaml.safe_load(CONFIG.read_bytes())
    if action == "save":
        write(save(data, json.load(sys.stdin)))
    elif action == "save-origin":
        print(json.dumps(save_origin(data, json.load(sys.stdin))))
    elif action == "renew-project":
        renew_project(data, json.load(sys.stdin))
    elif action == "remember-selection":
        keys = json.load(sys.stdin)["keys"]
        if keys != data.get("operator_selection", []):
            data["operator_selection"] = keys
            write(data)
    elif action == "reenroll":
        write(reenroll(data, json.load(sys.stdin)))
    elif action == "save-interval":
        print(json.dumps(save_interval(data, json.load(sys.stdin))))
    elif action == "save-review-options":
        print(json.dumps(save_review_options(data, json.load(sys.stdin))))
    elif action == "save-shared":
        write(save_shared(data, json.load(sys.stdin)))
    elif action == "browse-projects":
        print(json.dumps(discover_projects(data, json.load(sys.stdin))))
    elif action == "enroll-projects":
        write(enroll_projects(data, json.load(sys.stdin)))
    elif action == "remove-shared":
        values = json.load(sys.stdin)
        group_credential(data, values, values.get("origin"))
        if any(item["uses_shared"] for item in summarize(data)["repos"]):
            raise ValueError("Remove projects that use the shared token first")
        if shared_config(data):
            data.pop("gitlab")
            write(data)
    elif action == "remove":
        key = json.load(sys.stdin)["name"]
        item = project(data, key)
        requests.archive(key, item["repo_slug"])
        remove_enrollment(data, item)
    elif action == "retire-legacy-enrollment":
        # An unverified entry only identifies local settings, so there is no
        # project identity to archive or link to historical review rows.
        remove_enrollment(data, legacy_enrollment(data, json.load(sys.stdin)))
    elif action == "verify-legacy-enrollment":
        item = legacy_enrollment(data, json.load(sys.stdin))
        verified = verify_legacy_enrollment(data, item)
        if verified:
            write(data)
        print(json.dumps({"verified": verified}))
    elif action == "list-mrs":
        print(json.dumps(list_mrs(data, json.load(sys.stdin))))
    elif action in {"enable-hook", "disable-hook"}:
        result = set_hook(data, json.load(sys.stdin), enable=action == "enable-hook")
        write(data)
        print(json.dumps(result))
    elif action == "webhook-target":
        print(json.dumps(webhook_target(data, json.load(sys.stdin))))
    elif action in {"enqueue", "retry"}:
        values = json.load(sys.stdin)
        item = project(data, values["name"])
        iid = positive_integer(int(values["iid"]))
        retry = None
        if action == "retry":
            if values["kind"] not in {"request", "review"}:
                raise ValueError("Invalid review history reference")
            retry = (values["kind"], positive_integer(int(values["event"])))
            current = enrollment(data, item)
            if not current["bot"] or not current["token_configured"]:
                print(json.dumps({"queued": False}))
                return
        print(json.dumps({"queued": requests.enqueue(values["name"], item["repo_slug"], iid, values.get("note"), retry=retry)}))
    elif action == "check-tokens":
        check_tokens(data)
    elif action == "check-project":
        project(data, json.load(sys.stdin)["name"])
    elif action == "project-mr":
        print(json.dumps(project_mr(data, json.load(sys.stdin))))
    elif action == "project-card":
        values = json.load(sys.stdin)
        print(json.dumps(project_card(data, values["key"], positive_integer(int(values.get("page", "1"))))))
    elif action in {"read", "read-publications"}:
        page = positive_integer(int(json.load(sys.stdin)["page"])) if action == "read-publications" else 1
        if page > 999999:
            raise ValueError("Publication page limit")
        state = dashboard_gitlab(data, summarize(data))
        print(json.dumps({**state, "activity": activity(state["repos"], publication_page=page,
                                                        origin=data.get("operator_instance_origin")),
                          "usage": usage.summarize(STATE_DB, origin=data.get("operator_instance_origin"))}))


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except EnrollmentError as error:
        print(json.dumps({"enrollment_error": str(error)}))
    except ProjectIdentityError:
        print(json.dumps({"identity_error": True}))
    except Exception:
        # GitLab responses and malformed config must stay out of diagnostics.
        raise SystemExit(1) from None
