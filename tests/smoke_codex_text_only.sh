#!/bin/sh
set -eu

image=${1:?Usage: sh tests/smoke_codex_text_only.sh IMAGE}
test_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
codex_version=$(sed -n 's/^CODEX_VERSION=//p' "$test_dir/../cloudron/install-codex.sh")
expected=$(sed -n 's/^MODEL_CATALOG_SHA256=//p' "$test_dir/../cloudron/install-codex.sh")
fixtures=$(mktemp -d)
trap 'rm -rf -- "$fixtures"' EXIT
umask 077

cd "$fixtures"
curl -fsSL --retry 3 -o models.json \
    "https://raw.githubusercontent.com/openai/codex/rust-v${codex_version}/codex-rs/models-manager/models.json"
actual=$(openssl dgst -sha256 -r models.json | cut -d ' ' -f 1)
test "$actual" = "$expected"

openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 1 \
    -subj '/CN=Reviewd synthetic test CA' -addext 'basicConstraints=critical,CA:TRUE' \
    -addext 'keyUsage=critical,keyCertSign,cRLSign' -addext 'subjectKeyIdentifier=hash' \
    -keyout ca-key.pem -out ca.pem >/dev/null 2>&1
openssl req -new -newkey rsa:2048 -nodes -subj '/CN=127.0.0.1' \
    -keyout key.pem -out leaf.csr >/dev/null 2>&1
printf '%s\n' 'subjectAltName=IP:127.0.0.1' 'basicConstraints=critical,CA:FALSE' \
    'extendedKeyUsage=serverAuth' 'authorityKeyIdentifier=keyid,issuer' \
    'keyUsage=critical,digitalSignature,keyEncipherment' > leaf.ext
openssl x509 -req -sha256 -days 1 -CA ca.pem -CAkey ca-key.pem -CAcreateserial \
    -in leaf.csr -extfile leaf.ext -out cert.pem >/dev/null 2>&1
cp "$test_dir/smoke_codex_text_only.py" mock-review.py

tar --no-xattrs -cf - cert.pem key.pem ca.pem mock-review.py models.json | docker run --rm -i --pull=never \
    --network=none --ipc=none --read-only --cap-drop=ALL --cap-add=CHOWN --cap-add=SETUID --cap-add=SETGID \
    --cap-add=DAC_OVERRIDE --cap-add=KILL \
    --security-opt=no-new-privileges --memory=512m --pids-limit=64 \
    --tmpfs /tmp:rw,exec,nosuid,nodev,size=64m,mode=1777 \
    --tmpfs /run:rw,nosuid,nodev,size=8m,mode=755 \
    --tmpfs /app/data:rw,nosuid,nodev,size=8m,mode=755 \
    --entrypoint /bin/sh "$image" -ec '
        cd /tmp
        tar --no-same-owner -xf -
        export PYTHONPATH=/app/code/reviewd/src
        exec /app/code/reviewd/.venv/bin/python -P -B /tmp/mock-review.py
    '
