# syntax=docker/dockerfile:1
FROM python:3.12-slim-trixie@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

# git reads declared Git projects, over HTTPS. tini passes on stop signals and reaps what Git leaves.
RUN apt-get update \
    && apt-get install --yes --no-install-recommends ca-certificates git tini \
    && rm -rf /var/lib/apt/lists/*

# Into the image's own Python, so that `minerva` and `python3` work however a shell is opened,
# and so that a team's own program can take the command's place. --inexact keeps the image's pip.
ENV UV_PROJECT_ENVIRONMENT=/usr/local UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /src
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN --mount=from=ghcr.io/astral-sh/uv:0.12.19@sha256:04d046b13e60d6bcec73cbc5e1cad25d680dea90c8573340950a0ac2d1aef424,source=/uv,target=/bin/uv \
    --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --inexact --no-dev --extra serve --no-install-project
COPY minerva minerva
COPY lazar_library lazar_library
RUN --mount=from=ghcr.io/astral-sh/uv:0.12.19@sha256:04d046b13e60d6bcec73cbc5e1cad25d680dea90c8573340950a0ac2d1aef424,source=/uv,target=/bin/uv \
    --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --inexact --no-dev --extra serve --no-editable

COPY --chmod=755 docker/start.py /usr/local/bin/minerva-server
COPY --chmod=755 docker/git-credential.sh /usr/local/bin/git-credential-minerva
COPY --chmod=755 docker/wait-for-backup.py /usr/local/bin/wait-for-backup
RUN ln -s minerva-server /usr/local/bin/lazar-library-server \
    && ln -s git-credential-minerva /usr/local/bin/git-credential-lazar-library \
    && git config --system credential.helper minerva \
    && useradd --uid 1000 --create-home library \
    && install --directory --owner library --group library --mode 0700 /data

# Everything that has to outlast the container is under /data. The backup's folder is too, because
# without its record of what it uploaded, each start would begin a new history in the bucket.
ENV LAZAR_LIBRARY_DATA_DIR=/data LAZAR_LIBRARY_BACKUP_DIR=/data/backup PYTHONUNBUFFERED=1
WORKDIR /data
USER library
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --start-interval=1s \
    CMD ["python3", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8000/health', timeout=8)"]
ENTRYPOINT ["tini", "--"]
CMD ["minerva-server"]
