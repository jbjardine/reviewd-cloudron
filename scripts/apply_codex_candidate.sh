#!/bin/sh
set -eu

patch=${1:?Expected an upstream candidate patch}
expected=${2:?Expected the candidate checksum}
test "${#expected}" -eq 64
case "$expected" in *[!0-9a-f]*) exit 1 ;; esac
printf '%s  %s\n' "$expected" "$patch" | sha256sum -c -
git apply --include=cloudron/install-codex.sh --include=CloudronManifest.json --include=CHANGELOG.md "$patch"
git diff --check
for file in cloudron/install-codex.sh CloudronManifest.json CHANGELOG.md; do
    if git diff --quiet -- "$file"; then
        printf 'Candidate did not update %s\n' "$file" >&2
        exit 1
    fi
done
