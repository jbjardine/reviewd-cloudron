"""Report stable upstream tags and immutable commits without executing upstream code."""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = r"([0-9]+)\.([0-9]+)\.([0-9]+)"


def build_pin(file, name, pattern):
    text = (ROOT / "cloudron" / file).read_text(encoding="utf-8")
    match, = re.finditer(rf"^{name}=({pattern})$", text, re.MULTILINE)
    return match.group(1)


def stable_tags(repo, prefix):
    output = subprocess.check_output(
        ["git", "ls-remote", "--tags", f"https://github.com/{repo}.git", f"refs/tags/{prefix}*"],
        text=True, timeout=60,
    )
    tags = {}
    pattern = rf"([0-9a-f]{{40}})\s+refs/tags/{prefix}{VERSION}(\^\{{\}})?"
    for line in output.splitlines():
        match = re.fullmatch(pattern, line)
        if match:
            sha, major, minor, patch, peeled = match.groups()
            version = (int(major), int(minor), int(patch))
            if peeled or version not in tags:
                tags[version] = sha
    return tags


def check(name, repo, prefix, installed, installed_sha=None):
    tags = stable_tags(repo, prefix)
    current = tuple(map(int, installed.split(".")))
    latest = max(tags)
    version = ".".join(map(str, latest))
    print(f"- {name} {installed} pinned, [{prefix}{version}](https://github.com/{repo}/tree/{tags[latest]}) upstream.")
    if installed_sha and tags.get(current) != installed_sha:
        print(f"  The tag for pinned {name} {installed} is missing or resolves to another commit.")
        return True
    if latest > current:
        print("  Prepare a candidate with this commit and verified archive checksums, then run the package CI.")
        return True
    return False


if __name__ == "__main__":
    print("## Reviewd Cloudron upstream")
    reviewd = check("Reviewd", "simion/reviewd", "v", build_pin("build.sh", "REVIEWD_VERSION", VERSION),
                    build_pin("build.sh", "REVIEWD_COMMIT", "[0-9a-f]{40}"))
    codex = check("Codex CLI", "openai/codex", "rust-v", build_pin("install-codex.sh", "CODEX_VERSION", VERSION))
    if reviewd or codex:
        print("\nUpstream review required before changing the pinned Cloudron package.")
        raise SystemExit(1)
