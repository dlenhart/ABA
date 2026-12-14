# ABA workbench base: Playwright's official image (Node and browsers) plus build tools, service
# clients, and the final pass's scanners. The app's aba/workbench.Dockerfile is appended after
# this by aba.runtime.image_recipe.
FROM mcr.microsoft.com/playwright:v1.66.0-noble
ARG TARGETARCH
RUN apt-get update \
    && apt-get install -y --no-install-recommends git curl ca-certificates build-essential unzip xz-utils \
        postgresql-client redis-tools python3 python3-venv \
    && rm -rf /var/lib/apt/lists/*
# Output scan (final pass): gitleaks for secrets, Semgrep with its default rules. The rules are
# downloaded here, at build time, so scans run offline and give the same answer for one image.
ARG GITLEAKS_VERSION=8.30.1
ARG SEMGREP_VERSION=1.189.0
RUN set -eux; \
    case "$TARGETARCH" in amd64) gitleaks_arch=x64 ;; arm64) gitleaks_arch=arm64 ;; *) echo "unsupported $TARGETARCH"; exit 1 ;; esac; \
    curl -fsSL "https://github.com/gitleaks/gitleaks/releases/download/v${GITLEAKS_VERSION}/gitleaks_${GITLEAKS_VERSION}_linux_${gitleaks_arch}.tar.gz" \
        | tar -xz -C /usr/local/bin gitleaks; \
    gitleaks version; \
    python3 -m venv /opt/semgrep; \
    /opt/semgrep/bin/pip install --no-cache-dir "semgrep==${SEMGREP_VERSION}"; \
    ln -s /opt/semgrep/bin/semgrep /usr/local/bin/semgrep; \
    mkdir -p /opt/semgrep/rules; \
    curl -fsSL -o /opt/semgrep/rules/default.yml https://semgrep.dev/c/p/default; \
    head -c 6 /opt/semgrep/rules/default.yml | grep -q '^rules:'
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    ABA_PLAYWRIGHT_VERSION=1.66.0 \
    SEMGREP_ENABLE_VERSION_CHECK=0 \
    SEMGREP_SEND_METRICS=off
WORKDIR /workspace
