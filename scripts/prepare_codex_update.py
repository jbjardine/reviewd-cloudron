"""Prepare a candidate from the latest stable official Codex release."""

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from urllib.request import Request, urlopen

from watch_upstream import VERSION, build_pin, check, stable_tags

FILES = ("cloudron/install-codex.sh", "CloudronManifest.json", "CHANGELOG.md")


def download(url, limit):
    request = Request(url, headers={"User-Agent": "reviewd-cloudron-upstream"})
    with urlopen(request, timeout=30) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Upstream metadata exceeds its size limit")
    return data


def release_checksums(tag):
    release = json.loads(download(f"https://api.github.com/repos/openai/codex/releases/tags/{tag}", 4 << 20))
    if release["tag_name"] != tag or release["draft"] is not False or release["prerelease"] is not False:
        raise ValueError("The upstream release is not a published stable Codex version")
    checksums = {}
    for arch in ("x86_64", "aarch64"):
        name = f"codex-package-{arch}-unknown-linux-musl.tar.gz"
        asset, = (asset for asset in release["assets"] if asset["name"] == name)
        digest = asset.get("digest", "")
        expected_url = f"https://github.com/openai/codex/releases/download/{tag}/{name}"
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest or "") or asset["browser_download_url"] != expected_url:
            raise ValueError("Official Codex release asset digest is missing or invalid")
        checksums[arch] = digest.removeprefix("sha256:")
    return checksums


def replace_pin(text, pattern, value):
    result, count = re.subn(pattern, lambda match: match[1] + value, text, flags=re.MULTILINE)
    if count != 1:
        raise ValueError("Expected exactly one build pin")
    return result


def prepare(installed, version, commit):
    tag = f"rust-v{version}"
    sums = release_checksums(tag)
    models = download(f"https://raw.githubusercontent.com/openai/codex/{commit}/codex-rs/models-manager/models.json",
                      4 << 20)
    plan, manifest, changelog = map(Path, FILES)
    source = plan.read_text(encoding="utf-8")
    source = replace_pin(source, rf"^(CODEX_VERSION=){re.escape(installed)}$", version)
    source = replace_pin(source, r"^(MODEL_CATALOG_SHA256=)[0-9a-f]{64}$", hashlib.sha256(models).hexdigest())
    for arch, digest in sums.items():
        source = replace_pin(source, rf"^(\s*{arch}\) CODEX_SHA256=)[0-9a-f]{{64}}", digest)
    manifest_text = manifest.read_text(encoding="utf-8")
    data = json.loads(manifest_text)
    upstream, revision = data["version"].rsplit("-", 1)
    next_version = f"{upstream}-{int(revision) + 1}"
    notes = f"Update the verified Codex CLI from {installed} to {version}."
    manifest_text = replace_pin(manifest_text, r'^( +"version": )"[^"\n]+"', json.dumps(next_version))
    manifest_text = replace_pin(manifest_text, r'^( +"changelog": )"[^"\n]+"', json.dumps(notes))
    changes = changelog.read_text(encoding="utf-8")
    changes = replace_pin(changes, r"^(# Changelog\n)", f"\n## {next_version}\n\n- {notes}\n")
    plan.write_text(source, encoding="utf-8")
    manifest.write_text(manifest_text, encoding="utf-8")
    changelog.write_text(changes, encoding="utf-8")
    return next_version


def main(destination):
    reviewd = check("Reviewd", "simion/reviewd", "v", build_pin("build.sh", "REVIEWD_VERSION", VERSION),
                    build_pin("build.sh", "REVIEWD_COMMIT", "[0-9a-f]{40}"))
    installed = build_pin("install-codex.sh", "CODEX_VERSION", VERSION)
    tags = stable_tags("openai/codex", "rust-v")
    latest = max(tags)
    if latest <= tuple(map(int, installed.split("."))):
        print(f"- Codex CLI {installed} is current.")
        if reviewd:
            raise SystemExit("Reviewd downstream patches need review before changing the pin.")
        return
    version = ".".join(map(str, latest))
    commit = tags[latest]
    package = prepare(installed, version, commit)
    destination.parent.mkdir(parents=True, exist_ok=True)
    delta = subprocess.check_output(["git", "diff", "--", *FILES])
    if not delta:
        raise RuntimeError("The update generated no tracked changes")
    destination.write_bytes(delta)
    print(f"- Codex CLI {installed} → [{version}](https://github.com/openai/codex/tree/{commit}) for Reviewd {package}.")
    print(f"- Candidate patch SHA-256 `{hashlib.sha256(delta).hexdigest()}`.")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
