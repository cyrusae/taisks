"""OAuth 2.1 for clients that reach taisks over the public endpoint, with the
owner as the only sign-in: each new connection is a card from the approval bot,
and a tap approves it. No password, no login page.

How a connection is made:

  1. The client registers itself (dynamic client registration). That alone gives
     access to nothing.
  2. The client sends the owner's browser to /authorize. taisks records the
     attempt, posts a card, and sends the browser to a waiting page that shows a
     four-digit code.
  3. The card shows the same code. The owner checks they match (so the card is
     for the sign-in in front of them, not one someone else started) and taps
     Approve, Read only or Deny.
  4. The waiting page notices, and sends the browser back to the client with an
     authorization code, which the client swaps for tokens. PKCE is required and
     checked by the MCP SDK.

The name stamped on what a connection writes is the client's registered name,
normalised: the owner saw it on the card when approving.

The store functions are plain and synchronous, like the rest of taisks;
`Provider` adapts them to the MCP SDK's async interface.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import time
from datetime import UTC, datetime

import anyio
import psycopg
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from taisks import clients, telemetry
from taisks.bot import Bot, BotError

log = logging.getLogger("taisks.oauth")

SCOPES = ["read", "write"]
ATTEMPT_SECONDS = 10 * 60  # how long a card can be answered
CODE_SECONDS = 5 * 60
ACCESS_SECONDS = 60 * 60
REFRESH_SECONDS = 90 * 24 * 60 * 60
# Registration is open to the internet, and every attempt pings the owner.
MAX_PENDING = 3


class Declined(Exception):
    """Raised inside a transaction; turned into the SDK's OAuth error outside it.
    (The SDK's error types are frozen and cannot travel through a context manager.)"""


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def actor_name(client_name: str | None) -> str:
    """'Claude Code' -> 'claude-code'. What gets stamped on the connection's writes."""
    slug = re.sub(r"[^a-z0-9]+", "-", (client_name or "").lower()).strip("-")[:40]
    return slug or "unnamed-client"


# ------------------------------------------------------------------ attempts


def begin(
    conn: psycopg.Connection, client: OAuthClientInformationFull, params: AuthorizationParams
) -> dict:
    """Record an attempt to connect. Returns the grant row."""
    pending = conn.execute(
        "SELECT count(*) AS n FROM oauth_grant WHERE status = 'pending' AND expires_at > now()"
    ).fetchone()["n"]
    if pending >= MAX_PENDING:
        raise Declined(
            "Too many sign-ins are waiting for approval. Answer or wait out the ones "
            "already in the approval channel, then try again."
        )
    actor = actor_name(client.client_name)
    scopes = [s for s in (params.scopes or SCOPES) if s in SCOPES] or SCOPES
    confirm = f"{secrets.randbelow(10000):04d}"
    redirect_uri = str(params.redirect_uri)
    content_hash = _hash(
        json.dumps(
            [client.client_id, actor, redirect_uri, scopes, confirm, params.code_challenge],
            separators=(",", ":"),
        )
    )
    return conn.execute(
        "INSERT INTO oauth_grant (id, wait_key, client_id, actor, confirm, redirect_uri, "
        "redirect_uri_explicit, code_challenge, state, scopes, resource, content_hash, "
        "expires_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
        "now() + make_interval(secs => %s)) RETURNING *",
        (
            "conn-" + secrets.token_hex(8),
            secrets.token_urlsafe(32),
            client.client_id,
            actor,
            confirm,
            redirect_uri,
            params.redirect_uri_provided_explicitly,
            params.code_challenge,
            params.state,
            scopes,
            params.resource,
            content_hash,
            ATTEMPT_SECONDS,
        ),
    ).fetchone()


def build_ask(conn: psycopg.Connection, grant: dict) -> dict:
    """The card. Everything on it is computed by taisks except the client's name,
    which is the client's own claim and marked as such."""
    client = conn.execute(
        "SELECT name, created_at FROM oauth_client WHERE client_id = %s", (grant["client_id"],)
    ).fetchone()
    host = re.sub(r"^[a-z]+://([^/]+).*$", r"\1", grant["redirect_uri"])
    before = conn.execute(
        "SELECT count(*) AS n FROM oauth_grant WHERE actor = %s AND status = 'approved'",
        (grant["actor"],),
    ).fetchone()["n"]
    facts = [
        {"label": "Check code", "value": grant["confirm"], "role": "id",
         "note": "must match the page in your browser"},
        {"label": "Writes as", "value": grant["actor"], "role": "id"},
        {"label": "Returns to", "value": host[:80], "role": "id"},
        {"label": "Asks for", "value": ", ".join(grant["scopes"])},
        {"label": "Connected before", "value": f"{before} time{'s' * (before != 1)}"
         if before else "never under this name"},
    ]  # fmt: skip
    return {
        "request_id": grant["id"],
        "content_hash": grant["content_hash"],
        "title": "🔑 new connection to taisks",
        "requester": [
            {"label": "client", "value": (client["name"] or "unnamed")[:120], "trust": "client"}
        ],
        "sections": [{"provenance": "computed", "title": "Sign-in", "facts": facts}],
        "why": [
            {
                "provenance": "ratified",
                "text": "Approve only a sign-in you started yourself just now, and only "
                "if the check code matches.",
            }
        ],
        "buttons": [
            {"action": "approve", "label": "Approve", "style": "success"},
            {"action": "read_only", "label": "Read only", "style": "secondary"},
            {"action": "deny", "label": "Deny", "style": "danger"},
        ],
        "expires_at": grant["expires_at"].astimezone(UTC).isoformat(),
    }


def post(conn: psycopg.Connection, bot: Bot | None, grant: dict) -> bool:
    if bot is None:
        return False
    try:
        posted = bot.post_ask(build_ask(conn, grant))
    except BotError as error:
        log.warning("could not post the card for %s: %s", grant["id"], error)
        return False
    conn.execute(
        "UPDATE oauth_grant SET channel_id = %s, message_id = %s WHERE id = %s",
        (posted["channel_id"], posted["message_id"], grant["id"]),
    )
    return True


def decide(conn: psycopg.Connection, grant_id: str, action: str) -> dict:
    """Apply approve, read_only or deny. Returns the grant as it now is, with
    `changed` saying whether this call did anything."""
    grant = conn.execute(
        "SELECT * FROM oauth_grant WHERE id = %s FOR UPDATE", (grant_id,)
    ).fetchone()
    if grant is None:
        return {"status": "unknown", "changed": False}
    if grant["status"] == "pending" and grant["expires_at"] < datetime.now(UTC):
        grant = conn.execute(
            "UPDATE oauth_grant SET status = 'expired' WHERE id = %s RETURNING *", (grant_id,)
        ).fetchone()
    if grant["status"] != "pending":
        return {**grant, "changed": False}
    status = "denied" if action == "deny" else "approved"
    grant = conn.execute(
        "UPDATE oauth_grant SET status = %s, can_write = %s, decided_at = now() "
        "WHERE id = %s RETURNING *",
        (status, action == "approve", grant_id),
    ).fetchone()
    return {**grant, "changed": True}


def handle_tap(conn: psycopg.Connection, tap: dict) -> dict:
    """A tap on a connection card, as rtfc's Outcome."""
    grant = conn.execute(
        "SELECT content_hash FROM oauth_grant WHERE id = %s", (tap.get("request_id"),)
    ).fetchone()
    if grant is None or not grant["content_hash"].startswith(str(tap.get("hash_prefix", "?"))):
        return {
            "status": "unknown request",
            "tone": "warn",
            "detail": "taisks has no such sign-in. Nothing changed.",
            "buttons": [],
        }
    action = tap.get("action")
    if action not in ("approve", "read_only", "deny"):
        return {"status": "pending", "tone": "warn", "detail": f"Unknown button {action!r}."}
    done = decide(conn, tap["request_id"], action)
    return outcome(done)


def outcome(grant: dict) -> dict:
    status = grant["status"]
    if status == "approved":
        access = "read and write" if grant["can_write"] else "read only"
        return {
            "status": "connected" if grant["can_write"] else "connected, read only",
            "tone": "good",
            "detail": f"Writes as {grant['actor']}; {access}. To disconnect: "
            f"python -m taisks.clients disconnect {grant['id']}",
            "buttons": [],
        }
    detail = {
        "denied": "Nothing was connected.",
        "expired": "Nobody answered in time. Nothing was connected; start the sign-in again.",
        "revoked": "This connection was disconnected.",
    }.get(status, "")
    return {"status": status, "tone": "bad" if status == "denied" else "neutral",
            "detail": detail, "buttons": []}  # fmt: skip


def poll(conn: psycopg.Connection, wait_key: str) -> dict:
    """What the waiting page should do now. On approval, hands out the
    authorization code, once."""
    grant = conn.execute(
        "SELECT * FROM oauth_grant WHERE wait_key = %s FOR UPDATE", (wait_key,)
    ).fetchone()
    if grant is None:
        return {"status": "unknown"}
    if grant["status"] == "pending" and grant["expires_at"] < datetime.now(UTC):
        conn.execute("UPDATE oauth_grant SET status = 'expired' WHERE id = %s", (grant["id"],))
        grant["status"] = "expired"
    if grant["status"] == "denied":
        # Tell the client, as OAuth says to, so it can show its own message.
        return {
            "status": "denied",
            "redirect": construct_redirect_uri(
                grant["redirect_uri"], error="access_denied", state=grant["state"]
            ),
        }
    if grant["status"] != "approved":
        return {"status": grant["status"], "confirm": grant["confirm"]}
    if grant["code_hash"]:
        return {"status": "continued"}  # the code already went to a browser
    code = secrets.token_urlsafe(32)
    conn.execute(
        "UPDATE oauth_grant SET code_hash = %s, "
        "code_expires_at = now() + make_interval(secs => %s) WHERE id = %s",
        (_hash(code), CODE_SECONDS, grant["id"]),
    )
    return {
        "status": "approved",
        "redirect": construct_redirect_uri(grant["redirect_uri"], code=code, state=grant["state"]),
    }


def expire(conn: psycopg.Connection) -> list[dict]:
    """End attempts nobody answered. Returns them, for their cards."""
    return conn.execute(
        "UPDATE oauth_grant SET status = 'expired' WHERE status = 'pending' "
        "AND expires_at < now() RETURNING *"
    ).fetchall()


def disconnect(conn: psycopg.Connection, grant_id: str) -> dict | None:
    grant = conn.execute(
        "UPDATE oauth_grant SET status = 'revoked' WHERE id = %s AND status = 'approved' "
        "RETURNING *",
        (grant_id,),
    ).fetchone()
    if grant:
        conn.execute(
            "UPDATE oauth_token SET revoked_at = now() WHERE grant_id = %s AND revoked_at IS NULL",
            (grant_id,),
        )
    return grant


# ------------------------------------------------------------------ tokens


def _issue(conn: psycopg.Connection, grant: dict) -> OAuthToken:
    access, refresh = "tko_" + secrets.token_urlsafe(32), "tkr_" + secrets.token_urlsafe(32)
    for token, kind, seconds in (
        (access, "access", ACCESS_SECONDS),
        (refresh, "refresh", REFRESH_SECONDS),
    ):
        conn.execute(
            "INSERT INTO oauth_token (token_hash, kind, grant_id, expires_at) "
            "VALUES (%s, %s, %s, now() + make_interval(secs => %s))",
            (_hash(token), kind, grant["id"], seconds),
        )
    return OAuthToken(
        access_token=access,
        token_type="Bearer",
        expires_in=ACCESS_SECONDS,
        scope=" ".join(_scopes(grant)),
        refresh_token=refresh,
    )


def _scopes(grant: dict) -> list[str]:
    """What the owner allowed, whatever the client asked for."""
    return [s for s in grant["scopes"] if s == "read" or grant["can_write"]]


def _token(conn: psycopg.Connection, token: str, kind: str) -> dict | None:
    return conn.execute(
        "SELECT g.*, t.expires_at AS token_expires_at FROM oauth_token t "
        "JOIN oauth_grant g ON g.id = t.grant_id "
        "WHERE t.token_hash = %s AND t.kind = %s AND t.revoked_at IS NULL "
        "AND t.expires_at > now() AND g.status = 'approved'",
        (_hash(token), kind),
    ).fetchone()


def verify(conn: psycopg.Connection, token: str) -> AccessToken | None:
    """Who a bearer token is: an OAuth connection, or a client token made with
    `python -m taisks.clients add`. The name and write permission ride in claims."""
    if token.startswith("tko_"):
        grant = _token(conn, token, "access")
        if grant is None:
            return None
        return AccessToken(
            token=token,
            client_id=grant["client_id"],
            scopes=_scopes(grant),
            expires_at=int(grant["token_expires_at"].timestamp()),
            resource=grant["resource"],
            claims={"actor": grant["actor"], "can_write": grant["can_write"]},
        )
    client = clients.lookup(conn, token)
    if client is None:
        return None
    return AccessToken(
        token=token,
        client_id=client.name,
        scopes=SCOPES if client.can_write else ["read"],
        claims={"actor": client.name, "can_write": client.can_write},
    )


class Provider:
    """The MCP SDK's OAuthAuthorizationServerProvider, over the functions above."""

    def __init__(self, pool: ConnectionPool, bot: Bot | None, public_url: str):
        self.pool = pool
        self.bot = bot
        self.public_url = public_url.rstrip("/")
        self._verified: dict[str, tuple[float, AccessToken | None]] = {}

    async def _run(self, fn, *args):
        def work():
            with self.pool.connection() as conn:
                return fn(conn, *args)

        return await anyio.to_thread.run_sync(work)

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        def load(conn):
            return conn.execute(
                "SELECT info FROM oauth_client WHERE client_id = %s", (client_id,)
            ).fetchone()

        row = await self._run(load)
        return OAuthClientInformationFull.model_validate(row["info"]) if row else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        def save(conn):
            conn.execute(
                "INSERT INTO oauth_client (client_id, name, info) VALUES (%s, %s, %s)",
                (client_info.client_id, client_info.client_name,
                 Jsonb(client_info.model_dump(mode="json", exclude_none=True))),
            )  # fmt: skip

        await self._run(save)
        telemetry.record("oauth.registered", "a client registered", client_id=client_info.client_id)

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        def start(conn):
            grant = begin(conn, client, params)
            conn.commit()
            post(conn, self.bot, grant)
            return grant

        try:
            grant = await self._run(start)
        except Declined as declined:
            raise AuthorizeError("access_denied", str(declined)) from None
        telemetry.record("oauth.asked", "a sign-in is waiting for approval", grant=grant["id"])
        return f"{self.public_url}/oauth/wait/{grant['wait_key']}"

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        def load(conn):
            return conn.execute(
                "SELECT * FROM oauth_grant WHERE code_hash = %s AND client_id = %s "
                "AND status = 'approved' AND NOT code_used AND code_expires_at > now()",
                (_hash(authorization_code), client.client_id),
            ).fetchone()

        grant = await self._run(load)
        if grant is None:
            return None
        return AuthorizationCode(
            code=authorization_code,
            scopes=_scopes(grant),
            expires_at=grant["code_expires_at"].timestamp(),
            client_id=grant["client_id"],
            code_challenge=grant["code_challenge"],
            redirect_uri=grant["redirect_uri"],
            redirect_uri_provided_explicitly=grant["redirect_uri_explicit"],
            resource=grant["resource"],
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        def swap(conn):
            grant = conn.execute(
                "UPDATE oauth_grant SET code_used = true WHERE code_hash = %s AND NOT code_used "
                "AND status = 'approved' RETURNING *",
                (_hash(authorization_code.code),),
            ).fetchone()
            if grant is None:
                raise Declined("That code was already used.")
            return _issue(conn, grant)

        try:
            return await self._run(swap)
        except Declined as declined:
            raise TokenError("invalid_grant", str(declined)) from None

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        grant = await self._run(_token, refresh_token, "refresh")
        if grant is None or grant["client_id"] != client.client_id:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=grant["client_id"],
            scopes=_scopes(grant),
            expires_at=int(grant["token_expires_at"].timestamp()),
            resource=grant["resource"],
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        def rotate(conn):
            grant = _token(conn, refresh_token.token, "refresh")
            if grant is None:
                raise Declined("That refresh token is no longer valid.")
            # Each refresh token works once; the old access tokens go with it.
            conn.execute(
                "UPDATE oauth_token SET revoked_at = now() WHERE grant_id = %s "
                "AND revoked_at IS NULL",
                (grant["id"],),
            )
            return _issue(conn, grant)

        try:
            tokens = await self._run(rotate)
        except Declined as declined:
            raise TokenError("invalid_grant", str(declined)) from None
        self._verified.clear()  # the old access token must stop working now
        return tokens

    async def load_access_token(self, token: str) -> AccessToken | None:
        """Remembered briefly, so a burst of tool calls is one query. A revoked
        token stops working within that window."""
        cached = self._verified.get(token)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        found = await self._run(verify, token)
        if found is None:
            telemetry.AUTH_REJECTED.add(1)
        if len(self._verified) > 500:
            self._verified.clear()
        self._verified[token] = (time.monotonic() + 30, found)
        return found

    verify_token = load_access_token  # the SDK's TokenVerifier protocol

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        def revoke(conn):
            conn.execute(
                "UPDATE oauth_token SET revoked_at = now() WHERE token_hash = %s",
                (_hash(token.token),),
            )

        await self._run(revoke)
        self._verified.pop(token.token, None)

    async def exchange_identity_assertion(self, client, params) -> OAuthToken:
        raise TokenError("unsupported_grant_type", "taisks does not accept identity assertions.")
