# ABA workbench base: Playwright's official image (Node and browsers) plus build tools and service
# clients. Toolchain fragments are appended after this by aba.runtime.image_recipe.
FROM mcr.microsoft.com/playwright:v1.66.0-noble
ARG TARGETARCH
RUN apt-get update \
    && apt-get install -y --no-install-recommends git curl ca-certificates build-essential unzip xz-utils \
        postgresql-client redis-tools python3 \
    && rm -rf /var/lib/apt/lists/*
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    ABA_PLAYWRIGHT_VERSION=1.66.0
WORKDIR /workspace
