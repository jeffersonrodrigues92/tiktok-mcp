FROM ghcr.io/astral-sh/uv:0.13.9 AS uv
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS deps
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN --mount=type=secret,id=ca,target=/run/secrets/ca \
    if test -f /run/secrets/ca; then export SSL_CERT_FILE=/run/secrets/ca; fi \
    && uv sync --frozen --no-dev --no-install-project --no-cache

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
WORKDIR /app
COPY --from=deps /app/.venv /app/.venv
COPY --chmod=0644 tiktok_mcp/*.py ./tiktok_mcp/
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN chmod 755 /app/tiktok_mcp && mkdir -p /state && chown 10001:10001 /state
ENV TT_STATE=/state
USER 10001:10001
ENTRYPOINT ["/app/.venv/bin/python", "-m", "tiktok_mcp"]
