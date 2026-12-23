"""The service: MCP over streamable HTTP at /mcp, the approval bot's tap endpoint,
health probes, and the background sweep. One process, one replica.

    uv run uvicorn taisks.app:create_app --factory --port 8000

Every request to /mcp needs a bearer token: an OAuth access token (taisks.oauth:
the owner approved the connection on a card) or a client token made by hand
(taisks.clients). Either way the name stamped on what the call writes comes from
the credential; nothing the model says about itself is used.
"""

from __future__ import annotations

import asyncio
import hmac
import html
import json
import logging
import os
from contextlib import asynccontextmanager

import anyio
from mcp import types
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.lowlevel.server import Server
from mcp.server.transport_security import TransportSecuritySettings
from psycopg_pool import ConnectionPool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from taisks import approvals, bot, db, errors, oauth, store, telemetry, tools
from taisks.errors import Refusal

log = logging.getLogger("taisks.app")

SWEEP_SECONDS = 60


class State:
    def __init__(self, pool: ConnectionPool, approval_bot: bot.Bot | None):
        self.pool = pool
        self.bot = approval_bot
        self.tap_token = os.environ.get("TAISKS_TAP_TOKEN") or None
        # Where clients reach this server. OAuth metadata is built from it.
        self.public_url = os.environ.get("TAISKS_PUBLIC_URL", "http://localhost:8000").rstrip("/")


def _result(body: dict, is_error: bool = False) -> types.CallToolResult:
    """The same JSON twice: as text for clients that read text, and structured."""
    text = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text)],
        structured_content=body,
        is_error=is_error,
    )


def _actor(ctx) -> tuple[store.Actor, dict[str, str]]:
    """Who is calling, from the token the SDK's auth layer verified."""
    request: Request | None = ctx.request
    token = getattr(request.scope.get("user"), "access_token", None) if request else None
    claims = getattr(token, "claims", None)
    if not claims:  # stdio or a transport with no HTTP request: not offered
        raise Refusal(errors.FORBIDDEN, "This connection carries no client credential.")
    session = request.headers.get("mcp-session-id")
    actor = store.Actor(claims["actor"], session, bool(claims["can_write"]))
    return actor, dict(request.headers)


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
    with state.pool.connection() as conn:
        lapsed = oauth.expire(conn)
    for grant in lapsed:  # say so on the card; best effort
        if state.bot and grant["message_id"]:
            try:
                state.bot.put_status(
                    grant["message_id"],
                    {
                        **oauth.outcome(grant),
                        "channel_id": grant["channel_id"],
                        "request_id": grant["id"],
                        "content_hash": grant["content_hash"],
                    },
                )
            except bot.BotError:
                pass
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
    provider = oauth.Provider(state.pool, state.bot, state.public_url)

    async def wait_page(request: Request) -> HTMLResponse:
        """Where the browser waits while the owner answers the card."""

        def look() -> dict:
            with state.pool.connection() as conn:
                return conn.execute(
                    "SELECT g.confirm, g.status, c.name FROM oauth_grant g "
                    "JOIN oauth_client c ON c.client_id = g.client_id WHERE g.wait_key = %s",
                    (request.path_params["key"],),
                ).fetchone()

        grant = await anyio.to_thread.run_sync(look)
        if grant is None:
            return HTMLResponse("<p>This sign-in link is not valid.</p>", status_code=404)
        page = WAIT_PAGE.replace("{{client}}", html.escape(grant["name"] or "A client"))
        return HTMLResponse(
            page.replace("{{confirm}}", grant["confirm"]),
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )

    async def wait_status(request: Request) -> JSONResponse:
        def poll() -> dict:
            with state.pool.connection() as conn:
                return oauth.poll(conn, request.path_params["key"])

        answer = await anyio.to_thread.run_sync(poll)
        return JSONResponse(answer, headers={"Cache-Control": "no-store"})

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
                if str(tap.get("request_id", "")).startswith("conn-"):
                    return oauth.handle_tap(conn, tap)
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

    async def glance(request: Request) -> JSONResponse:
        """Today, Ask about and Blocked as JSON, for a dashboard or widget. Takes
        any valid token (a read-only client token is the right one to give it)."""
        given = request.headers.get("authorization", "")
        token = given[7:].strip() if given[:7].lower() == "bearer " else ""
        if not token or await provider.verify_token(token) is None:
            return JSONResponse(
                {"error": "A token is required: Authorization: Bearer <token>."},
                status_code=401,
                headers={"WWW-Authenticate": 'Bearer realm="taisks"'},
            )

        def read() -> dict:
            with state.pool.connection() as conn:
                return store.glance(conn)

        body = await anyio.to_thread.run_sync(read)
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    app = server.streamable_http_app(
        host="0.0.0.0",
        # Every request carries a bearer token and browsers are not clients, so the
        # Host/Origin check (for unauthenticated localhost servers) is off.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        # The SDK serves the OAuth endpoints (/authorize, /token, /register, /revoke
        # and the .well-known metadata) and guards /mcp; taisks.oauth decides.
        auth=AuthSettings(
            issuer_url=state.public_url,
            resource_server_url=state.public_url + "/mcp",
            required_scopes=["read"],
            # taisks issues and checks its own tokens; hand-made client tokens
            # name no resource.
            validate_token_resource=False,
            scopes_supported=oauth.SCOPES,
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=oauth.SCOPES, default_scopes=oauth.SCOPES
            ),
            revocation_options=RevocationOptions(enabled=True),
        ),
        token_verifier=provider,
        auth_server_provider=provider,
        custom_starlette_routes=[
            Route("/healthz", healthz),
            Route("/readyz", readyz),
            Route("/approvals/taps", taps, methods=["POST"]),
            Route("/glance.json", glance),
            Route("/oauth/wait/{key}", wait_page),
            Route("/oauth/wait/{key}/status", wait_status),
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
    app.state.taisks = state
    return app


WAIT_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>taisks: waiting for approval</title>
<style>
  body { font: 16px/1.5 system-ui, sans-serif; max-width: 30rem; margin: 15vh auto; padding: 0 1.25rem;
         color: #1c1c1c; background: #fafaf7; }
  @media (prefers-color-scheme: dark) { body { color: #eee; background: #161616; } }
  .code { font: 600 3rem/1 ui-monospace, monospace; letter-spacing: .2em; margin: 1.5rem 0; }
  .quiet { opacity: .7; font-size: .9rem; }
</style></head><body>
<h1>Waiting for approval</h1>
<p><strong>{{client}}</strong> wants to connect to taisks. A card has been sent to the
approval channel. Approve it only if it shows this code:</p>
<p class="code">{{confirm}}</p>
<p id="state" class="quiet">Waiting for an answer…</p>
<script>
  const state = document.getElementById("state");
  const words = {
    expired: "Nobody answered in time. Close this page and start the sign-in again.",
    continued: "This sign-in has already continued in a browser. You can close this page.",
    unknown: "This sign-in link is not valid.",
  };
  async function check() {
    let answer;
    try { answer = await (await fetch(location.pathname + "/status", {cache: "no-store"})).json(); }
    catch (error) { return setTimeout(check, 4000); }
    if (answer.redirect) { state.textContent = "Answered. Returning…"; location.replace(answer.redirect); return; }
    if (answer.status === "pending") return setTimeout(check, 2000);
    state.textContent = words[answer.status] || answer.status;
  }
  check();
</script>
</body></html>
"""
