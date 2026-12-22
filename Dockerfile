# taisks: the to-do server. One process: MCP over HTTP at /mcp, the approval
# bot's tap endpoint, and the background sweep (see src/taisks/app.py).
FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1 PATH="/app/.venv/bin:$PATH"

WORKDIR /app
# Dependencies first, so code edits reuse this layer from the builder's cache.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --extra otel --no-install-project
COPY src ./src
# Applied at startup; taisks.db finds them next to src/.
COPY migrations ./migrations
RUN uv sync --frozen --no-dev --extra otel

# Telemetry: started under opentelemetry-instrument (SDK, plus spans for HTTP
# requests and Postgres queries; tool calls get their own spans in
# taisks/telemetry.py). Traces and metrics go to OTEL_EXPORTER_OTLP_ENDPOINT,
# which the manifest sets. Logs stay on stdout as JSON for Alloy to tail into
# Loki, not OTLP. Probe requests get no spans, and requests get one span each
# (no per-message ASGI send/receive spans). The semconv opt-in gives
# http.server.request.duration in seconds, as xteiro and rtfc have.
ENV OTEL_SERVICE_NAME=taisks OTEL_LOGS_EXPORTER=none TAISKS_LOG_FORMAT=json \
    OTEL_PYTHON_STARLETTE_EXCLUDED_URLS="healthz,readyz" \
    OTEL_PYTHON_ASGI_EXCLUDE_SPANS="send,receive" \
    OTEL_SEMCONV_STABILITY_OPT_IN=http

RUN useradd --uid 1000 --no-create-home taisks
USER 1000
EXPOSE 8000

# No access log: every request already has a span, and probes would fill Loki.
CMD ["opentelemetry-instrument", "uvicorn", "taisks.app:create_app", "--factory", \
     "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
