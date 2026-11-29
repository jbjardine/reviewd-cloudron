#!/bin/sh
set -eu

REVIEWD_VERSION=0.8.0
REVIEWD_COMMIT=0ab1006eec0b233d0f8857118a55e8c64e9f6165
REVIEWD_SHA256=aa6c152bf49cedd3ab6b27e393f4d4e52cba5dbfe0bf541557110ca0ef6d1a15
download() {
    curl -fsSL --retry 3 -o "$1" "$2"
    printf '%s  %s\n' "$3" "$1" | sha256sum -c -
}

download /tmp/reviewd.tar.gz \
    "https://codeload.github.com/simion/reviewd/tar.gz/${REVIEWD_COMMIT}" "$REVIEWD_SHA256"
mkdir /app/code/reviewd
tar -xzf /tmp/reviewd.tar.gz --strip-components=1 -C /app/code/reviewd
cd /app/code/reviewd
for patch in operator-policy pinned-gitlab-isolation local-codex operator-polling review-context operator-publication runtime-security operator-requests project-identity live-scope review-options; do
    git apply --check "/tmp/patches/reviewd-${REVIEWD_VERSION}-${patch}.patch"
    git apply "/tmp/patches/reviewd-${REVIEWD_VERSION}-${patch}.patch"
done
# Run the pinned source directly and install wheels from the upstream lock.
uv sync --locked --no-dev --no-build --no-install-project --no-cache --no-python-downloads
