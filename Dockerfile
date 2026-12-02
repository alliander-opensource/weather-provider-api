# SPDX-FileCopyrightText: 2021-2026 Alliander N.V.
#
# SPDX-License-Identifier: MPL-2.0
FROM python:3.15-slim-trixie@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS dependency-builder

COPY --from=ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f /uv /uvx /bin/

WORKDIR /app
COPY ./pyproject.toml ./uv.lock ./
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy
RUN uv sync --locked --no-dev --no-install-project --no-build --no-install-package pyyaml && \
    PYYAML_FORCE_LIBYAML=0 uv pip install --no-deps \
      'pyyaml @ https://files.pythonhosted.org/packages/05/8e/961c0007c59b8dd7729d542c61a4d537767a59645b82a0b521206e1e25c2/pyyaml-6.0.3.tar.gz#sha256=d76623373421df22fb4cf8817020cbb7ef15c725b9d5e45f17e189bfc384190f'

FROM cgr.dev/chainguard/python:latest@sha256:5ead6b6baafa42750708f927b9caf2d724b8cefe436c95eec76de4deb678c429 AS base-image

WORKDIR /app
COPY --from=dependency-builder --chown=65532:65532 /app/.venv/lib/python3.15/site-packages /app/site-packages
COPY --chown=65532:65532 ./weather_provider_api ./weather_provider_api
COPY --chown=65532:65532 ./var_maps ./var_maps

ENV PYTHONPATH=/app/site-packages

# --- DEV image --
FROM base-image AS dev-image

CMD ["-c", "import os; print(os.listdir('/app'))"]

# --- UVICORN image --
FROM base-image AS uvicorn-image

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["/usr/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8000/metrics', timeout=4).close()"]
CMD ["-m", "uvicorn", "--host", "0.0.0.0", "--port", "8000", "weather_provider_api.core.application:WPLA_APPLICATION"]

# --- GUNICORN image --
FROM base-image AS gunicorn-image

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["/usr/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8000/metrics', timeout=4).close()"]
CMD ["-m", "gunicorn", "-k", "uvicorn.workers.UvicornWorker", "-b", "0.0.0.0:8000", "weather_provider_api.core.application:WPLA_APPLICATION", "--timeout", "180"]
