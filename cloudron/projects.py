"""Stable identifiers for the operator's GitLab enrollments."""

import re
from urllib.parse import urlsplit


class ProjectIdentityError(ValueError):
    """A project reference cannot be used to select an enrollment."""


def gitlab_origin(value):
    url = urlsplit(value)
    if (url.scheme != "https" or not re.fullmatch(r"[a-z0-9][a-z0-9.-]+", url.hostname or "")
            or url.username or url.password or url.path not in {"", "/"} or url.query or url.fragment
            or url.port == 0):
        raise ValueError("Use the GitLab HTTPS origin")
    return f"https://{url.hostname}" + (f":{url.port}" if url.port and url.port != 443 else "")


def gitlab_endpoint(value):
    """Compare old terminal-only base URLs as well as console origins."""
    try:
        return gitlab_origin(value)
    except ValueError:
        return value.rstrip("/")


def positive_integer(value):
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError("Invalid GitLab identifier")
    return value


def enrolled_id(item):
    value = item.get("gitlab_project_id")
    return positive_integer(value) if value is not None else None


def legacy_candidate(item):
    # These values are hints until the numeric GitLab project confirms the stored path.
    name = re.fullmatch(r"project-([0-9]{1,19})", item["name"])
    bot = re.fullmatch(r"project_([0-9]{1,19})_bot_[A-Za-z0-9_-]+", item.get("bot", ""))
    candidates = {int(match[1]) for match in (name, bot) if match}
    return positive_integer(candidates.pop()) if len(candidates) == 1 else None


def project_key(origin, project_id):
    return f"{gitlab_origin(origin)}/{positive_integer(project_id)}"
