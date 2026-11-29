#!/bin/sh
set -eu

CODEX_VERSION=0.172.0
MODEL_CATALOG_SHA256=d50b6749506d97e5f334dbabcb666eb1689f423cf3e88cfabdcf3c536b873068
destination=/app/code/codex
test "$(uname -s)" = Linux
test "$(id -u)" = 0
test ! -e "$destination"
test ! -L "$destination"

machine=$(uname -m)
case "$machine" in
    x86_64) CODEX_SHA256=63e3b00065ed7f62166d0522e17f663cb866a31d80d03e63365482ed34a1d991 ;;
    aarch64) CODEX_SHA256=faf17b8071927f33346a805dc8cb45de4e08c0d75cf0e5e68cecddca28b8861e ;;
    *) printf '%s\n' 'Unsupported Codex architecture' >&2; exit 1 ;;
esac

workdir=$(mktemp -d /app/code/.codex.XXXXXX)
trap 'rm -rf -- "$workdir"' EXIT
url="https://github.com/openai/codex/releases/download/rust-v${CODEX_VERSION}/codex-package-${machine}-unknown-linux-musl.tar.gz"
curl -fsSL --retry 3 -o "$workdir/codex.tar.gz" "$url"
printf '%s  %s\n' "$CODEX_SHA256" "$workdir/codex.tar.gz" | sha256sum -c -
tar -xzf "$workdir/codex.tar.gz" --no-same-owner -C "$workdir" \
    bin/codex bin/codex-code-mode-host bin/codex-exec-server codex-resources/bwrap codex-path/rg codex-package.json
rm "$workdir/codex.tar.gz"

catalog_url="https://raw.githubusercontent.com/openai/codex/rust-v${CODEX_VERSION}/codex-rs/models-manager/models.json"
curl -fsSL --retry 3 -o "$workdir/models.json" "$catalog_url"
printf '%s  %s\n' "$MODEL_CATALOG_SHA256" "$workdir/models.json" | sha256sum -c -
python3 - "$workdir/models.json" "$workdir/review-models.json" <<'PYTHON'
import json
import sys
from pathlib import Path

upstream_catalog, review_catalog = map(Path, sys.argv[1:])
model, = (entry for entry in json.loads(upstream_catalog.read_text())["models"] if entry["slug"] == "gpt-6.2-sol")
# Keep the upstream provider and transport. Omit capabilities outside code review.
model.update(
    tool_mode="direct",
    multi_agent_version="disabled",
    experimental_supported_tools=[],
    supports_search_tool=False,
    apply_patch_tool_type=None,
)
review_catalog.write_text(json.dumps({"models": [model]}) + "\n", encoding="utf-8")
PYTHON
rm "$workdir/models.json"
chmod 0755 "$workdir"
mv -T "$workdir" "$destination"
