# Multi-stage production build for Smart MCP Gateway (Python 3.11 + uv)
FROM python:3.11-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
COPY mock_servers ./mock_servers
COPY config ./config
RUN uv sync --frozen --no-dev

FROM python:3.11-slim AS runtime

RUN useradd --create-home --uid 10001 gateway && \
    mkdir -p /app/data && chown -R gateway:gateway /app

WORKDIR /app
COPY --from=builder --chown=gateway:gateway /app/.venv /app/.venv
COPY --from=builder --chown=gateway:gateway /app/src /app/src
COPY --from=builder --chown=gateway:gateway /app/mock_servers /app/mock_servers
COPY --from=builder --chown=gateway:gateway /app/config /app/config

ENV PATH="/app/.venv/bin:$PATH" \
    GATEWAY_CONFIG="/app/config/gateway.yaml" \
    PYTHONUNBUFFERED=1

USER gateway
EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"

CMD ["uvicorn", "mcp_gateway.main:app", "--host", "0.0.0.0", "--port", "8000"]
