"""OpenTelemetry for taisks, kept in one module.

taisks depends only on `opentelemetry-api`. With no SDK installed (laptop runs,
most tests) every call here is a no-op. The container installs the `otel` extra
and starts under `opentelemetry-instrument`, which sets up the SDK and OTLP
exporters from the OTEL_* environment variables and adds zero-code spans for
Starlette (HTTP requests) and psycopg (queries).

A tool call does not run inside its HTTP request's task (the MCP session has a
task of its own), so `tool_span` starts the span by hand and joins the
request's trace from its headers.

Telemetry must never get in the way of a tool call: callbacks swallow their own
errors, and nothing here changes what a tool answers.

Item text never goes on a span, a metric or a log line: names, notes, comments
and evidence stay in Postgres. Spans carry the tool, the client, the item's ref
and how the call ended; metrics carry only the tool, the client and the outcome.
"""

import json
import logging
import os
import sys
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager

from opentelemetry import metrics, propagate, trace
from opentelemetry.metrics import CallbackOptions, Observation
from opentelemetry.trace import SpanKind, Status, StatusCode

tracer = trace.get_tracer("taisks")
meter = metrics.get_meter("taisks")

# Names as Prometheus shows them, with its default OTLP translation and
# job="taisks": taisks_tool_calls_total, taisks_tool_duration_seconds,
# taisks_auth_rejected_total, taisks_taps_total, taisks_sweep_last_success_seconds,
# taisks_items_open, taisks_items_untriaged, taisks_tags_pending.
TOOL_CALLS = meter.create_counter(
    "taisks.tool.calls", unit="{call}", description="Tool calls, by how they ended"
)
TOOL_SECONDS = meter.create_histogram(
    "taisks.tool.duration", unit="s", description="Handling one tool call"
)
AUTH_REJECTED = meter.create_counter(
    "taisks.auth.rejected", unit="{request}", description="Requests with no valid credential"
)
TAPS = meter.create_counter(
    "taisks.taps", unit="{tap}", description="Taps forwarded by the approval bot, by result"
)

# What the last sweep found. The sweep is the server's heartbeat: the liveness
# alert reads taisks.sweep.last_success.
_state: dict[str, float] = {}


def swept(counts: Mapping[str, float]) -> None:
    """Record a finished sweep and the counts it took."""
    _state.update(
        last_success=time.time(),
        items_open=counts.get("open_items", 0),
        items_untriaged=counts.get("untriaged_items", 0),
        tags_pending=counts.get("pending_tags", 0),
    )


def _gauge(key: str):
    def observe(_: CallbackOptions) -> list[Observation]:
        return [Observation(_state[key])] if key in _state else []

    return observe


meter.create_observable_gauge(
    "taisks.sweep.last_success",
    callbacks=[_gauge("last_success")],
    unit="s",
    description="Unix time the background sweep last finished",
)
meter.create_observable_gauge(
    "taisks.items.open", callbacks=[_gauge("items_open")], description="Open items"
)
meter.create_observable_gauge(
    "taisks.items.untriaged",
    callbacks=[_gauge("items_untriaged")],
    description="Open items nobody has sorted yet",
)
meter.create_observable_gauge(
    "taisks.tags.pending",
    callbacks=[_gauge("tags_pending")],
    description="Proposed tags waiting for the owner",
)


def inject(headers: dict[str, str]) -> None:
    """Add traceparent to outgoing headers (the approval bot joins the trace)."""
    propagate.inject(headers)


@contextmanager
def tool_span(tool: str, client: str, headers: Mapping[str, str] | None) -> Iterator[dict]:
    """One tool call. Set `result["outcome"]` to a refusal code before leaving; it
    defaults to ok. `result["ref"]` goes on the span, never on a metric."""
    result: dict = {"outcome": "ok"}
    start = time.perf_counter()
    # Join the caller's trace when it sent one; otherwise nest under whatever
    # span is current (the MCP SDK's own span for the call).
    parent = propagate.extract(headers) if headers and "traceparent" in headers else None
    with tracer.start_as_current_span(
        f"taisks.tool {tool}",
        context=parent,
        kind=SpanKind.SERVER,
        attributes={"taisks.tool": tool, "taisks.client": client},
    ) as span:
        try:
            yield result
        except BaseException:
            result["outcome"] = "error"
            raise
        finally:
            outcome = result["outcome"]
            span.set_attribute("taisks.outcome", outcome)
            if result.get("ref"):
                span.set_attribute("taisks.ref", str(result["ref"]))
            if outcome == "error":
                span.set_status(Status(StatusCode.ERROR, "unhandled error"))
            labels = {"tool": tool, "client": client, "outcome": outcome}
            TOOL_CALLS.add(1, labels)
            TOOL_SECONDS.record(time.perf_counter() - start, labels)


# ------------------------------------------------------------------ logs

_records = logging.getLogger("taisks.record")


def record(event: str, message: str, **fields: object) -> None:
    """One log line about something that happened. In JSON the fields are
    top-level keys next to `event`; in plain text only the message is printed."""
    kept = {key: value for key, value in fields.items() if value not in (None, [], "")}
    _records.info(message, extra={"taisks_fields": {"event": event} | kept})


class JsonFormatter(logging.Formatter):
    """One JSON object per line: ts, level, logger, msg, and trace_id and span_id
    when inside a span. Alloy tails stdout into Loki and lifts level and trace_id
    out of it, so logs are not sent over OTLP as well."""

    def format(self, record: logging.LogRecord) -> str:
        created = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created))
        line = {
            "ts": f"{created}.{int(record.msecs):03d}Z",
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
        }
        context = trace.get_current_span().get_span_context()
        if context.is_valid:
            line["trace_id"] = format(context.trace_id, "032x")
            line["span_id"] = format(context.span_id, "016x")
        line.update(getattr(record, "taisks_fields", {}))
        if record.exc_info:
            line["exception"] = self.formatException(record.exc_info)
        return json.dumps(line, ensure_ascii=False)


def setup_logging() -> None:
    """TAISKS_LOG_FORMAT=json (the image default) sends taisks's, uvicorn's and the
    MCP SDK's logs to stdout as JSON. Anything else leaves logging alone, apart
    from making taisks's own lines visible."""
    level = os.environ.get("TAISKS_LOG_LEVEL", "INFO").upper()
    if os.environ.get("TAISKS_LOG_FORMAT", "text").lower() != "json":
        logging.getLogger("taisks").setLevel(level)
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)
    for name in ("uvicorn", "uvicorn.error", "mcp"):
        logger = logging.getLogger(name)
        logger.handlers = []
        logger.propagate = True
    # One info line per outgoing request; the bot's own span already records it.
    logging.getLogger("httpx2").setLevel(logging.WARNING)
