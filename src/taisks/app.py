"""The service: MCP over streamable HTTP at /mcp, the approval bot's tap endpoint,
health probes, and the background sweep. One process, one replica.

    uv run uvicorn taisks.app:create_app --factory --port 8000

Every request to /mcp needs a client token (taisks.clients). The token's client
name is the identity stamped on what the call writes; nothing the model says
about itself is used.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import time
from contextlib import asynccontextmanager

import anyio
from mcp import types
from mcp.server.lowlevel.server import Server
from mcp.server.transport_security import TransportSecuritySettings
from psycopg_pool import ConnectionPool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from taisks import approvals, bot, clients, db, errors, store, telemetry, tools
from taisks.errors import Refusal

log = logging.getLogger("taisks.app")

SWEEP_SECONDS = 60
TOKEN_CACHE_SECONDS = 30
OPEN_PATHS = ("/healthz", "/readyz", "/approvals/taps")


class State:
    def __init__(self, pool: ConnectionPool, approval_bot: bot.Bot | None):
        self.pool = pool
        self.bot = approval_bot
        self.tap_token = os.environ.get("TAISKS_TAP_TOKEN") or None
        self._tokens: dict[str, tuple[float, clients.Client | None]] = {}

    def client_for(self, token: str) -> clients.Client | None:
        """Look a token up, remembering the answer briefly so a burst of tool
        calls is one query. A revoked token stops working within that window."""
        cached = self._tokens.get(token)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        with self.pool.connection() as conn:
            found = clients.lookup(conn, token)
        if len(self._tokens) > 500:
            self._tokens.clear()
        self._tokens[token] = (time.monotonic() + TOKEN_CACHE_SECONDS, found)
        return found


class ClientAuth:
    """ASGI middleware: no valid client token, no MCP. The client it finds is put
    on the request scope, which is how a tool handler learns who is calling."""

    def __init__(self, app, state: State):
        self.app = app
        self.state = state

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] in OPEN_PATHS:
            return await self.app(scope, receive, send)
        header = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
        token = header[7:].strip() if header[:7].lower() == "bearer " else ""
        client = await anyio.to_thread.run_sync(self.state.client_for, token) if token else None
        if client is None:
            telemetry.AUTH_REJECTED.add(1)
            response = JSONResponse(
                {"error": "A taisks client token is required: Authorization: Bearer <token>."},
                status_code=401,
                headers={"WWW-Authenticate": 'Bearer realm="taisks"'},
            )
            return await response(scope, receive, send)
        scope["taisks.client"] = client
        await self.app(scope, receive, send)


def _result(body: dict, is_error: bool = False) -> types.CallToolResult:
    """The same JSON twice: as text for clients that read text, and structured."""
    text = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text)],
        structured_content=body,
        is_error=is_error,
    )


def _actor(ctx) -> tuple[store.Actor, dict[str, str]]:
    request: Request | None = ctx.request
    client: clients.Client | None = request.scope.get("taisks.client") if request else None
    if client is None:  # stdio or a transport with no HTTP request: not offered
        raise Refusal(errors.FORBIDDEN, "This connection carries no client credential.")
    session = request.headers.get("mcp-session-id")
    return store.Actor(client.name, session, client.can_write), dict(request.headers)


def build_server(state: State) -> Server:
    async def list_tools(ctx, params) -> types.ListToolsResult:
        listed = [
            types.Tool(
                name=tool["name"],
                description=tool["description"],
                input_schema=tools.input_schema(tool),
                annotations=types.ToolAnnotations(
                    read_only_hint=bool(tool.get("read_only")),
                    destructive_hint=False,  # nothing here deletes
                    idempotent_hint=bool(tool.get("read_only")),
                    open_world_hint=False,
                ),
            )
            for tool in tools.TOOLS
        ]
        return types.ListToolsResult(tools=listed)

    def run(actor: store.Actor, name: str, args: dict) -> dict:
        result = store.call(state.pool, lambda conn, a: tools.dispatch(conn, a, name, args), actor)
        if name == "propose_tag":
            # Outside the transaction that made the proposal. If the bot is down
            # the tag stays pending and usable; the sweep posts the card later.
            with state.pool.connection() as conn:
                sent = approvals.post(conn, state.bot, result["proposal"])
            result["sent_for_approval"] = sent
            if not sent:
                result["approval_note"] = (
                    "The approval request could not be sent just now and will be "
                    "retried. The tag is usable meanwhile."
                    if state.bot
                    else "No approval bot is configured; Cyrus approves from the command line."
                )
        return result

    async def call_tool(ctx, params) -> types.CallToolResult:
        name, args = params.name, dict(params.arguments or {})
        try:
            actor, headers = _actor(ctx)
        except Refusal as refusal:
            return _result(refusal.as_dict(), is_error=True)
        with telemetry.tool_span(name, actor.client, headers) as span:
            span["ref"] = tools.ref_in(args)
            try:
                body = await anyio.to_thread.run_sync(run, actor, name, args)
            except Refusal as refusal:
                span["outcome"] = refusal.code
                return _result(refusal.as_dict(), is_error=True)
            except TypeError as error:  # an argument of the wrong shape
                span["outcome"] = errors.INVALID
                refusal = Refusal(errors.INVALID, f"{name} could not use those arguments: {error}")
                return _result(refusal.as_dict(), is_error=True)
            return _result(body)

    return Server(
        "taisks",
        version="0.0.1",
        title="taisks",
        instructions=tools.INSTRUCTIONS,
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )


def sweep_once(state: State) -> dict:
    with state.pool.connection() as conn:
        counts = store.sweep(conn, int(os.environ.get("TAISKS_ARCHIVE_DAYS", "30")))
    with state.pool.connection() as conn:
        cards = approvals.catch_up(conn, state.bot)
    telemetry.swept(counts)
    if counts["archived"] or cards["posted"] or cards["updated"]:
        telemetry.record("sweep", "sweep did some work", **counts, **cards)
    return counts | cards


async def _sweep_forever(state: State) -> None:
    while True:
        try:
            await anyio.to_thread.run_sync(sweep_once, state)
        except Exception:
            log.exception("sweep failed")
        await asyncio.sleep(SWEEP_SECONDS)


def create_app(pool: ConnectionPool | None = None, approval_bot: bot.Bot | None = None):
    telemetry.setup_logging()
    owns_pool = pool is None
    state = State(pool or db.pool(), approval_bot or bot.from_env())
    server = build_server(state)

    async def healthz(request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def readyz(request: Request) -> JSONResponse:
        def ping() -> None:
            with state.pool.connection() as conn:
                conn.execute("SELECT 1")

        try:
            await anyio.to_thread.run_sync(ping)
        except Exception:  # noqa: BLE001
            return JSONResponse({"status": "database unreachable"}, status_code=503)
        return JSONResponse({"status": "ok"})

    async def taps(request: Request) -> JSONResponse:
        """The approval bot delivers a button tap here. Cluster-internal: the
        Ingress routes only /mcp, and the bearer token is the bot's."""
        given = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if not state.tap_token or not hmac.compare_digest(given, state.tap_token):
            telemetry.AUTH_REJECTED.add(1)
            return JSONResponse({"error": "not the approval bot"}, status_code=401)
        tap = await request.json()

        def apply() -> dict:
            with state.pool.connection() as conn:
                return approvals.handle_tap(conn, tap)

        outcome = await anyio.to_thread.run_sync(apply)
        telemetry.TAPS.add(1, {"result": outcome["status"]})
        telemetry.record(
            "tap",
            f"tap {tap.get('action')} on {tap.get('request_id')}: {outcome['status']}",
            request_id=tap.get("request_id"),
            action=tap.get("action"),
            result=outcome["status"],
        )
        return JSONResponse(outcome)

    app = server.streamable_http_app(
        host="0.0.0.0",
        # Every request carries a bearer token and browsers are not clients, so the
        # Host/Origin check (for unauthenticated localhost servers) is off.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        custom_starlette_routes=[
            Route("/healthz", healthz),
            Route("/readyz", readyz),
            Route("/approvals/taps", taps, methods=["POST"]),
        ],
    )
    sessions = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(inner):
        if owns_pool:
            state.pool.open(wait=True)
            with state.pool.connection() as conn:
                applied = db.migrate(conn)
            if applied:
                log.info("applied migrations: %s", ", ".join(applied))
        sweeper = asyncio.create_task(_sweep_forever(state))
        try:
            async with sessions(inner):
                yield
        finally:
            sweeper.cancel()
            if owns_pool:
                state.pool.close()

    app.router.lifespan_context = lifespan
    app.add_middleware(ClientAuth, state=state)
    app.state.taisks = state
    return app
