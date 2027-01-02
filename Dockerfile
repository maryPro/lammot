# LammotBot — production image (built by docker compose on the VPS)

# Deno: the JavaScript runtime yt-dlp needs for YouTube (since yt-dlp 2025.11)
FROM denoland/deno:bin-2.7.7 AS deno

FROM python:3.12-slim-bookworm

COPY --from=deno /deno /usr/local/bin/deno

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    # caches that Deno and yt-dlp write; /tmp is writable for the app user
    DENO_DIR=/tmp/deno \
    XDG_CACHE_HOME=/tmp/cache \
    DATABASE_PATH=/data/lammot.db \
    # Persistent yt-dlp cache: the preprocessed player analysis is reused
    # across tracks; app/resolver.py prunes old player versions.
    YTDLP_CACHE_DIR=/data/cache \
    # Cap each Deno JSC solver.  The preprocessed player cache (enabled in
    # app/resolver.py) is much heavier than a plain n/sig challenge: 160 MB
    # aborts with "JavaScript out of memory" and leaves the cache empty, so
    # every resolve pays the full EJS analysis.  384 MB completes the player
    # preprocessing; two solvers plus Python fit the 1400m APP_MEM_LIMIT of the
    # 2 GB VPS, so production keeps YTDLP_EXTRACT_CONCURRENCY=2.
    DENO_V8_FLAGS=--max-old-space-size=384,--max-semi-space-size=4

# Build facts for /status. .git is not in the image (.dockerignore), so
# deploy/deploy.sh passes these as build args; empty values become "unknown"
# and the report says so instead of inventing a commit.
ARG GIT_SHA=unknown
ARG GIT_COMMIT_DATE=unknown
ARG GIT_SUBJECT=unknown
ARG GIT_BRANCH=unknown
ARG BUILD_TIME=unknown
ENV GIT_SHA=${GIT_SHA} \
    GIT_COMMIT_DATE=${GIT_COMMIT_DATE} \
    GIT_SUBJECT=${GIT_SUBJECT} \
    GIT_BRANCH=${GIT_BRANCH} \
    BUILD_TIME=${BUILD_TIME}

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app
COPY frontend ./frontend
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

# The app runs as an unprivileged user (see docker-entrypoint.sh)
RUN chmod 755 /usr/local/bin/docker-entrypoint.sh \
 && groupadd --system --gid 10001 lammot \
 && useradd --system --uid 10001 --gid lammot --no-create-home --shell /usr/sbin/nologin lammot

EXPOSE 8000
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
