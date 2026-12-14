# Python via uv for a small CLI.
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/
ENV UV_PYTHON_INSTALL_DIR=/opt/uv-python UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv
RUN uv python install 3.12
