# Pinned by digest so every build starts from the same image. To pick up
# security fixes, update both the tag and the digest (see README, "Updating dependencies").
FROM python:3.11.18-slim-trixie@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34

ARG CALENDAR_BOT_BUILD_REF=unknown

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    CALENDAR_BOT_BUILD_REF=${CALENDAR_BOT_BUILD_REF}

LABEL org.opencontainers.image.revision=${CALENDAR_BOT_BUILD_REF}

WORKDIR /app

RUN groupadd --gid 1000 app \
    && useradd --uid 1000 --gid app --home-dir /app --shell /usr/sbin/nologin app

# Exact versions and hashes from the lock file; pip refuses anything else.
# Copied before the source so code changes reuse this cached layer.
COPY requirements.txt ./
RUN pip install --no-cache-dir --require-hashes -r requirements.txt

COPY src ./src
COPY scripts ./scripts

RUN mkdir -p /data && chown app:app /data

USER app

# Run from /app/src (PYTHONPATH) rather than installing the package, so the
# build never fetches an unpinned build backend.
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-m", "calendar_slack_bot.healthcheck"]

# The image intentionally does not include credentials.json, token.json, Slack tokens, or SQLite state.
CMD ["python", "-m", "calendar_slack_bot.main"]
