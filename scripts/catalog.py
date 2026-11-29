"""Add the exact GHCR candidate to a Cloudron catalog and promote it explicitly."""

import argparse
import json
import re
from datetime import UTC, datetime
from email.utils import format_datetime
from pathlib import Path
from urllib.parse import urlsplit

IMAGE = r"ghcr\.io/jbjardine/reviewd-cloudron(?:-public)?@sha256:[0-9a-f]{64}"
VERSION = r"[0-9]+\.[0-9]+\.[0-9]+-[0-9]+"
APP_ID = "io.github.jbjardine.reviewd-cloudron"


def icon_url(base, version):
    url = urlsplit(base)
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment:
        raise ValueError("The catalog requires a stable HTTPS base URL")
    return base.rstrip("/") + f"/icons/{version}.png"


def add_candidate(catalog, manifest, receipt, base, state, now, existing_bases=()):
    version = receipt["version"]
    if (not re.fullmatch(VERSION, version) or manifest["version"] != version or manifest["id"] != APP_ID
            or not re.fullmatch(IMAGE, receipt["image"])):
        raise ValueError("Candidate manifest and publication receipt do not match")
    icon = icon_url(base, version)
    existing = catalog["versions"].get(version)
    if existing:
        old_icon = existing["manifest"].get("iconUrl")
        if old_icon in [icon_url(old_base, version) for old_base in existing_bases]:
            icon = old_icon
    if not manifest.get("tags") or not manifest.get("changelog"):
        raise ValueError("Cloudron catalog metadata is incomplete")
    manifest = {**manifest, "iconUrl": icon, "mediaLinks": [icon], "dockerImage": receipt["image"]}
    if existing:
        if existing["manifest"] != manifest or existing["publishState"] == "revoked":
            raise ValueError("Published versions and revoked digests are immutable")
        if existing["publishState"] == "published" and state == "testing":
            raise ValueError("A published version cannot return to testing")
        if existing["publishState"] == state:
            return
    elif state == "published":
        raise ValueError("Qualify the testing candidate before promoting it")
    catalog["versions"][version] = {
        "manifest": manifest, "publishState": state, "ts": now,
        "creationDate": existing["creationDate"] if existing else now,
    }
    if state == "published":
        catalog["stable"] = True


def mirror_legacy(catalog, legacy, base, legacy_base, candidate_version):
    """Bring forward legacy entries without rewriting either catalog's history."""
    versions = catalog["versions"]
    legacy_versions = legacy["versions"]
    if not isinstance(versions, dict) or not isinstance(legacy_versions, dict):
        raise ValueError("Invalid catalog versions")
    if set(versions) - set(legacy_versions):
        raise ValueError("The main catalog contains versions missing from the legacy catalog")
    if catalog["stable"] and not legacy["stable"]:
        raise ValueError("The legacy catalog cannot downgrade the main catalog's stability")
    catalog["stable"] = legacy["stable"]
    states = {"testing": 0, "published": 1, "revoked": 2}
    for version, entry in legacy_versions.items():
        manifest = entry["manifest"]
        if (not re.fullmatch(VERSION, version) or manifest.get("version") != version
                or manifest.get("id") != APP_ID or not re.fullmatch(IMAGE, manifest.get("dockerImage", ""))
                or entry.get("publishState") not in states):
            raise ValueError("Invalid legacy catalog entry")
        if version == candidate_version:
            continue
        existing = versions.get(version)
        if existing is None:
            versions[version] = entry
            continue
        old_manifest = existing["manifest"]
        if old_manifest != manifest:
            valid_icons = {icon_url(base, version), icon_url(legacy_base, version)}
            for value in (manifest, old_manifest):
                if value.get("iconUrl") not in valid_icons or value.get("mediaLinks") != [value["iconUrl"]]:
                    raise ValueError("Catalog artwork does not match either versioned location")
            without_art = lambda value: {k: v for k, v in value.items() if k not in ("iconUrl", "mediaLinks")}
            if without_art(old_manifest) != without_art(manifest):
                raise ValueError("Published versions and revoked digests are immutable")
        old_state = existing["publishState"]
        new_state = entry["publishState"]
        if old_state not in states or states[old_state] > states[new_state]:
            raise ValueError("The legacy catalog would reverse a version state")
        if old_state != new_state:
            existing["publishState"] = new_state
            existing["ts"] = entry["ts"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalog", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--state", choices=("testing", "published"), required=True)
    parser.add_argument("--mirror-legacy", type=Path)
    parser.add_argument("--legacy-base-url")
    args = parser.parse_args()
    catalog = json.loads(args.catalog.read_bytes())
    manifest = json.loads((args.candidate / "CloudronManifest.json").read_bytes())
    receipt = json.loads((args.candidate / "receipt.json").read_bytes())
    now = format_datetime(datetime.now(UTC), usegmt=True)
    existing_bases = ()
    if args.mirror_legacy:
        if not args.legacy_base_url:
            parser.error("--mirror-legacy requires --legacy-base-url")
        legacy = json.loads(args.mirror_legacy.read_bytes())
        mirror_legacy(catalog, legacy, args.base_url, args.legacy_base_url, receipt["version"])
        # The legacy workflow has already validated and published this exact candidate.
        legacy_entry = legacy["versions"][receipt["version"]]
        legacy_icon = icon_url(args.legacy_base_url, receipt["version"])
        expected = {**manifest, "iconUrl": legacy_icon, "mediaLinks": [legacy_icon], "dockerImage": receipt["image"]}
        if legacy_entry["manifest"] != expected or legacy_entry["publishState"] != args.state:
            raise ValueError("The legacy catalog did not accept this exact candidate")
        existing_bases = (args.legacy_base_url,)
        if receipt["version"] not in catalog["versions"] and args.state == "published":
            add_candidate(catalog, manifest, receipt, args.base_url, "testing", now, existing_bases)
    add_candidate(catalog, manifest, receipt, args.base_url, args.state, now, existing_bases)
    pending = args.catalog.with_suffix(".tmp")
    pending.write_text(json.dumps(catalog, indent=2) + "\n", encoding="utf-8")
    pending.replace(args.catalog)


if __name__ == "__main__":
    main()
