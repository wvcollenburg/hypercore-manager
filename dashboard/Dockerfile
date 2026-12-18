# the Debian release is named: package names (apt) differ between releases, and a rebuild must not
# move to the next one unasked
FROM python:3.11-slim-trixie
WORKDIR /app

# system dependencies: curl for vendor assets, git for the updater; Debian's security fixes on top of the base image
# (it can lag behind them). For the updater: the docker CLI, buildx and docker compose, from Docker's releases for the
# image's own CPU architecture (Apply Update works on arm64 hosts too), each checked against the SHA-256 below. Only
# the CLI: the dashboard drives the host's Docker through its socket, so no daemon, containerd or runc in the image
# (Debian's docker.io package brought all of them, and their vulnerabilities, along).
ARG DOCKER_CLI=29.10.2 COMPOSE=5.8.1 BUILDX=0.39.1
RUN apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends curl ca-certificates git \
    && rm -rf /var/lib/apt/lists/* && \
    ARCH="$(uname -m)" && \
    case "$ARCH" in \
      x86_64)  GOARCH=amd64; \
               SHA_CLI=6813af07af22b513006ef8c5a06ce9de8e19342274fdd300999ebd11ef5501d9; \
               SHA_COMPOSE=cf2713394ca63900da5d00e0be12045634cea93a504e1ab2f2ae24eed7f2d359; \
               SHA_BUILDX=903090816da68f8bc1a2ff5346dd163a5adacfce4548d003c75df42cd47a9bf4 ;; \
      aarch64) GOARCH=arm64; \
               SHA_CLI=99b00c61e432feedd1c723fb95c9d8b639e7d46948d527346764f467611d205f; \
               SHA_COMPOSE=e169103deb35aa6633a78eca0a2a0658275d573dd689a33c839c71badfa00cce; \
               SHA_BUILDX=05c88e0f9152825e609a1cdb391faf14d5f94d23d071eaecb87bae69d98da8b8 ;; \
      *) echo "unsupported architecture $ARCH" && exit 1 ;; \
    esac && \
    mkdir -p /usr/local/lib/docker/cli-plugins && cd /tmp && \
    curl -fsSL "https://download.docker.com/linux/static/stable/${ARCH}/docker-${DOCKER_CLI}.tgz" -o docker.tgz && \
    echo "${SHA_CLI}  docker.tgz" | sha256sum -c - && \
    tar -xzf docker.tgz docker/docker && mv docker/docker /usr/local/bin/docker && rm -rf docker docker.tgz && \
    curl -fsSL "https://github.com/docker/compose/releases/download/v${COMPOSE}/docker-compose-linux-${ARCH}" \
      -o /usr/local/bin/docker-compose && \
    echo "${SHA_COMPOSE}  /usr/local/bin/docker-compose" | sha256sum -c - && \
    curl -fsSL "https://github.com/docker/buildx/releases/download/v${BUILDX}/buildx-v${BUILDX}.linux-${GOARCH}" \
      -o /usr/local/lib/docker/cli-plugins/docker-buildx && \
    echo "${SHA_BUILDX}  /usr/local/lib/docker/cli-plugins/docker-buildx" | sha256sum -c - && \
    chmod +x /usr/local/bin/docker /usr/local/bin/docker-compose /usr/local/lib/docker/cli-plugins/docker-buildx && \
    ln -s /usr/local/bin/docker-compose /usr/local/lib/docker/cli-plugins/docker-compose && \
    cd / && docker --version && docker-compose version && docker buildx version && \
    pip install --no-cache-dir setuptools==84.2.1 && \
    git config --global --add safe.directory /repo

ARG SWAGGER_UI=5.36.0 SHA_SWAGGER_UI=685a2b38b5d6eab2dbc096a8596db11cc7409cdb671d2e3bec8f9b017d0d566b
# External assets for offline/dark-site support. Before the application files, so the layer is cached
# from one release to the next; -f so a CDN error page fails the build instead of shipping as chart.js.
RUN mkdir -p static/vendor && \
    curl -fsSL "https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.min.js" -o static/vendor/chart.umd.min.js && \
    curl -fsSL "https://cdn.jsdelivr.net/npm/chartjs-adapter-date-fns@3.0.0/dist/chartjs-adapter-date-fns.bundle.min.js" -o static/vendor/chartjs-adapter-date-fns.bundle.min.js && \
    curl -fsSL "https://fonts.googleapis.com/css2?family=IBM+Plex+Sans:ital,wght@0,400;0,500;0,600;1,400&family=IBM+Plex+Mono:wght@400;500&display=swap" -o static/vendor/fonts.css && \
    grep -q 'url(' static/vendor/fonts.css && \
    # Download the actual font files referenced in the CSS
    grep -oP 'url\(\K[^)]+' static/vendor/fonts.css | while read url; do \
        FILENAME=$(echo "$url" | sed 's/.*\///;s/?.*//' ); \
        curl -fsSL "$url" -o "static/vendor/${FILENAME}" || exit 1; \
        sed -i "s|${url}|/static/vendor/${FILENAME}|g" static/vendor/fonts.css; \
    done && \
    # noVNC (VM console): the release's ES modules (core/) and its vendored pako, MPL-2.0
    curl -fsSL "https://github.com/novnc/noVNC/archive/refs/tags/v1.5.0.tar.gz" | tar -xz -C /tmp && \
    mkdir -p static/vendor/novnc && \
    cp -r /tmp/noVNC-1.5.0/core /tmp/noVNC-1.5.0/vendor /tmp/noVNC-1.5.0/LICENSE.txt static/vendor/novnc/ && \
    rm -rf /tmp/noVNC-1.5.0 && \
    # Swagger UI for the public API's documentation page (/api/docs), Apache-2.0: the npm release, checked
    curl -fsSL "https://registry.npmjs.org/swagger-ui-dist/-/swagger-ui-dist-${SWAGGER_UI}.tgz" -o /tmp/swagger-ui.tgz && \
    echo "${SHA_SWAGGER_UI}  /tmp/swagger-ui.tgz" | sha256sum -c - && \
    mkdir -p static/vendor/swagger-ui && \
    tar -xzf /tmp/swagger-ui.tgz -C static/vendor/swagger-ui --strip-components=1 \
        package/swagger-ui-bundle.js package/swagger-ui.css package/LICENSE package/NOTICE && \
    rm -f /tmp/swagger-ui.tgz

COPY dashboard/requirements.txt dashboard/constraints.txt ./
# constraints.txt: every transitive package at the version this release was tested with
RUN pip install --no-cache-dir -r requirements.txt -c constraints.txt
# the version this image was built from: what the updater reports as installed (the checkout may be newer)
COPY VERSION .
COPY dashboard/app.py .
COPY dashboard/config_db.py .
COPY dashboard/user_db.py .
COPY dashboard/versioning.py .
COPY dashboard/verify_mail.py .
COPY dashboard/vuln_mail.py .
COPY dashboard/forwarding.py .
COPY dashboard/alerts.py .
COPY dashboard/storage_summary.py .
COPY dashboard/cluster_stats.py .
COPY dashboard/vm_rows.py .
COPY dashboard/media.py .
COPY dashboard/media_api.py .
COPY dashboard/manual.py .
COPY dashboard/cluster_registry.py .
COPY dashboard/hypercore_tasks.py .
COPY dashboard/hcm_crypto.py .
COPY dashboard/migrations.py .
COPY dashboard/rbac.py .
COPY dashboard/backup_scope.py .
COPY dashboard/vuln_scope.py .
COPY dashboard/access_db.py .
COPY dashboard/access_api.py .
COPY dashboard/guest_api.py .
COPY dashboard/mailer.py .
COPY dashboard/mail_texts.py .
COPY dashboard/mail_api.py .
COPY dashboard/invite_api.py .
COPY dashboard/account_api.py .
COPY dashboard/login_texts.py .
COPY dashboard/api_tokens.py .
COPY dashboard/api_clients_db.py .
COPY dashboard/api_clients_api.py .
COPY dashboard/api_lifecycle.py .
COPY dashboard/public_api.py .
COPY dashboard/public_data.py .
COPY dashboard/hcm_events.py .
COPY dashboard/event_sources.py .
COPY dashboard/push.py .
COPY dashboard/push_format.py .
COPY dashboard/openapi/ openapi/
COPY dashboard/reports/ reports/
COPY dashboard/static/ static/
COPY dashboard/templates/ templates/
# the user manual and the guides it links, served by the dashboard at /manual
COPY docs/manual/ manual/
COPY docs/administration.md manual/extra/

EXPOSE 5000
# threaded workers: a VM console is a long-lived websocket (/console/ws) that holds one thread for
# its duration; sync workers would be blocked by it and killed by their request timeout
CMD ["gunicorn", "-k", "gthread", "-w", "4", "--threads", "16", "-b", "0.0.0.0:5000", "app:app"]