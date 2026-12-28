FROM ghcr.io/astral-sh/uv:0.9.22@sha256:2320e6c239737dc73cccce393a8bb89eba2383d17018ee91a59773df802c20e6 AS uv
FROM docker.io/library/python:3.13-bookworm@sha256:ee1a30c36c5cf43df939eb664489fb167e1bbe07cd884ea694054f6aff4dd9d9 AS build
WORKDIR /app/code

COPY --from=uv /uv /usr/local/bin/uv
COPY cloudron/build.sh /tmp/build-reviewd.sh
COPY cloudron/install-codex.sh /tmp/install-codex.sh
COPY patches/ /tmp/patches/
RUN /bin/sh /tmp/build-reviewd.sh && /bin/sh /tmp/install-codex.sh

FROM docker.io/library/python:3.13-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3
WORKDIR /app/code
# Upgrade affected runtime packages and enforce the Debian security-fixed floors
# (CVE-2026-53613, CVE-2026-136270, CVE-2026-150246), before creating users.
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends sqlite3=3.40.1-2+deb12u2 \
        libzstd1=1.5.4+dfsg2-5+deb12u1 \
        zlib1g \
        bsdutils libblkid1 libmount1 libsmartcols1 libuuid1 mount util-linux util-linux-extra \
        libc-bin libc6 login passwd \
        libpam-modules=1.5.2-6+deb12u3 libpam-modules-bin=1.5.2-6+deb12u3 \
        libpam-runtime=1.5.2-6+deb12u3 libpam0g=1.5.2-6+deb12u3 \
    && dpkg --compare-versions "$(dpkg-query -W -f='${Version}' zlib1g)" ge '1:1.2.13.dfsg-1+deb12u1' \
    && dpkg --compare-versions "$(dpkg-query -W -f='${Version}' bsdutils)" ge '1:2.38.1-5+deb12u4' \
    && for package in libblkid1 libmount1 libsmartcols1 libuuid1 mount util-linux util-linux-extra; do \
        dpkg --compare-versions "$(dpkg-query -W -f='${Version}' "$package")" ge '2.38.1-5+deb12u4' || exit 1; \
    done \
    && for package in libc-bin libc6; do \
        dpkg --compare-versions "$(dpkg-query -W -f='${Version}' "$package")" ge '2.36-9+deb12u15' || exit 1; \
    done \
    && for package in login passwd; do \
        dpkg --compare-versions "$(dpkg-query -W -f='${Version}' "$package")" ge '1:4.13.1+dfsg1-0+deb12u1' || exit 1; \
    done \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 reviewd \
    && useradd --uid 10001 --gid reviewd --no-create-home --home-dir /app/data --shell /usr/sbin/nologin reviewd \
    && groupadd --gid 10002 reviewd-codex \
    && useradd --uid 10002 --gid reviewd-codex --no-create-home --home-dir /app/data/codex --shell /usr/sbin/nologin reviewd-codex
# Runtime wheels come from the builder's locked uv environment.
RUN python -m pip --disable-pip-version-check uninstall --yes pip \
    && rm -rf -- /usr/local/lib/python3.13/ensurepip
COPY --from=build /app/code/reviewd/src/ /app/code/reviewd/src/
COPY cloudron/codex_runner.py /app/code/reviewd/src/reviewd/cloudron_codex.py
COPY cloudron/context.py /app/code/reviewd/src/reviewd/cloudron_context.py
COPY cloudron/publisher.py /app/code/reviewd/src/reviewd/cloudron_publisher.py
COPY cloudron/projects.py /app/code/reviewd/src/reviewd/cloudron_projects.py
COPY cloudron/review_requests.py /app/code/reviewd/src/reviewd/cloudron_requests.py
COPY cloudron/usage.py /app/code/reviewd/src/reviewd/cloudron_usage.py
COPY --from=build /app/code/reviewd/.venv/ /app/code/reviewd/.venv/
COPY --from=build /app/code/reviewd/LICENSE /app/code/reviewd/LICENSE
COPY LICENSE LICENSES/Reviewd-MIT.txt LICENSES/Codex-Apache-2.0.txt LICENSES/Codex-NOTICE.txt /app/code/licenses/
COPY --from=build /app/code/codex/ /app/code/codex/
COPY CloudronManifest.json icon.png start.sh /app/code/
COPY cloudron/config.example.yaml cloudron/codex_account.py cloudron/service.py cloudron/settings.py cloudron/status.py cloudron/navigation.js cloudron/carbone.css /app/code/
COPY cloudron/CARBONE-NOTICES.txt /app/code/CARBONE-NOTICES.txt
COPY cloudron/qualify.py /app/code/reviewd-qualify
COPY tests/probe_linux_codex_sandbox.sh /app/code/
RUN chmod 0755 /app/code/start.sh /app/code/reviewd-qualify && mkdir /app/data && command -v setpriv

EXPOSE 8080
CMD ["/app/code/start.sh"]
