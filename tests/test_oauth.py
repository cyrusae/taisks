"""Signing in over OAuth, with the owner's tap on a card as the only login."""

import asyncio
import base64
import hashlib
import re
import secrets
from urllib.parse import parse_qs, urlparse

import httpx2

from tests.test_app import Agent
from tests.test_approvals import tap

CALLBACK = "http://localhost:9999/callback"
TAP = {"Authorization": "Bearer tap-secret"}


class Browser:
    """A client registering itself and its user's browser following the flow."""

    def __init__(self, url: str, name: str = "Claude Code"):
        self.url, self.http = url, httpx2.Client(base_url=url)
        registered = self.http.post(
            "/register",
            json={
                "client_name": name,
                "redirect_uris": [CALLBACK],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            },
        )
        assert registered.status_code == 201, registered.text
        self.client_id = registered.json()["client_id"]
        self.verifier = secrets.token_urlsafe(48)

    def authorize(self) -> httpx2.Response:
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest())
        return self.http.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": self.client_id,
                "redirect_uri": CALLBACK,
                "code_challenge": challenge.rstrip(b"=").decode(),
                "code_challenge_method": "S256",
                "state": "xyz",
                "scope": "read write",
                "resource": self.url + "/mcp",
            },
        )

    def tokens(self, **form) -> httpx2.Response:
        return self.http.post("/token", data={"client_id": self.client_id, **form})


def test_sign_in_by_card(server):
    url, _, bot = server
    # A client with no token is told where to sign in.
    challenge = httpx2.post(url + "/mcp", json={})
    assert challenge.status_code == 401
    assert "resource_metadata" in challenge.headers["www-authenticate"]
    meta = httpx2.get(url + "/.well-known/oauth-authorization-server").json()
    assert meta["registration_endpoint"] == url + "/register"

    browser = Browser(url)
    sent = browser.authorize()
    assert sent.status_code == 302 and "/oauth/wait/" in sent.headers["location"]
    wait = sent.headers["location"]

    # The page and the card show the same code; nothing is connected yet.
    ask = bot.asks[-1]
    facts = {f["label"]: f["value"] for f in ask["sections"][0]["facts"]}
    page = httpx2.get(wait).text
    assert facts["Check code"] in page and "Claude Code" in page
    assert facts["Writes as"] == "claude-code" and facts["Returns to"] == "localhost:9999"
    assert ask["requester"][0]["trust"] == "client"  # the name is the client's own claim
    assert httpx2.get(wait + "/status").json()["status"] == "pending"

    answer = httpx2.post(url + "/approvals/taps", json=tap(ask, "read_only"), headers=TAP).json()
    assert answer["status"] == "connected, read only" and answer["buttons"] == []
    # A second tap changes nothing.
    again = httpx2.post(url + "/approvals/taps", json=tap(ask, "approve"), headers=TAP).json()
    assert again["status"] == "connected, read only"

    done = httpx2.get(wait + "/status").json()
    back = parse_qs(urlparse(done["redirect"]).query)
    assert done["redirect"].startswith(CALLBACK) and back["state"] == ["xyz"]
    assert httpx2.get(wait + "/status").json() == {"status": "continued"}  # handed out once

    code = back["code"][0]
    wrong = browser.tokens(
        grant_type="authorization_code", code=code, redirect_uri=CALLBACK, code_verifier="x" * 50
    )
    assert wrong.status_code == 400  # PKCE
    issued = browser.tokens(
        grant_type="authorization_code",
        code=code,
        redirect_uri=CALLBACK,
        code_verifier=browser.verifier,
    ).json()
    assert issued["scope"] == "read"  # what the owner allowed, not what was asked
    reused = browser.tokens(
        grant_type="authorization_code",
        code=code,
        redirect_uri=CALLBACK,
        code_verifier=browser.verifier,
    )
    assert reused.status_code == 400

    async def use(token: str):
        async with Agent(url, token) as agent:
            failed, found = await agent.call("search_items")
            assert not failed and found["items"] == []
            failed, refusal = await agent.call("save_item", name="x")
            assert failed and "claude-code is connected read-only" in refusal["error"]["message"]

    asyncio.run(use(issued["access_token"]))

    # Refreshing rotates both tokens; the old ones stop working at once.
    fresh = browser.tokens(grant_type="refresh_token", refresh_token=issued["refresh_token"]).json()
    assert fresh["access_token"] != issued["access_token"]
    old = {"Authorization": f"Bearer {issued['access_token']}"}
    assert httpx2.post(url + "/mcp", json={}, headers=old).status_code == 401
    replay = browser.tokens(grant_type="refresh_token", refresh_token=issued["refresh_token"])
    assert replay.status_code == 400


def test_deny_and_limits(server):
    url, _, bot = server
    browser = Browser(url, "Somebody's Script")
    wait = browser.authorize().headers["location"]
    answer = httpx2.post(url + "/approvals/taps", json=tap(bot.asks[-1], "deny"), headers=TAP)
    assert answer.json()["status"] == "denied"
    back = httpx2.get(wait + "/status").json()
    assert back["status"] == "denied" and "error=access_denied" in back["redirect"]

    # Each waiting sign-in pings the owner, so only a few may wait at once.
    for _ in range(3):
        assert "/oauth/wait/" in browser.authorize().headers["location"]
    refused = browser.authorize()
    assert "/oauth/wait/" not in refused.headers.get("location", "")
    assert re.search(r"access_denied", refused.headers.get("location", "") + refused.text)
    assert len(bot.asks) == 4
    assert httpx2.get(url + "/oauth/wait/nope/status").json() == {"status": "unknown"}


def test_the_sdks_own_oauth_client_can_sign_in(server):
    """Discovery, registration, PKCE and the token swap as a real MCP client does
    them, with the owner's tap standing in for the browser's wait."""
    from mcp import ClientSession
    from mcp.client.auth import OAuthClientProvider
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared.auth import AuthorizationCodeResult, OAuthClientMetadata

    url, _, bot = server
    kept: dict = {}

    class Storage:
        async def get_tokens(self):
            return kept.get("tokens")

        async def set_tokens(self, tokens):
            kept["tokens"] = tokens

        async def get_client_info(self):
            return kept.get("client")

        async def set_client_info(self, client_info):
            kept["client"] = client_info

    async def open_browser(authorize_url: str) -> None:
        async with httpx2.AsyncClient() as http:
            kept["wait"] = (await http.get(authorize_url)).headers["location"]
            ask = bot.asks[-1]
            await http.post(url + "/approvals/taps", json=tap(ask, "approve"), headers=TAP)

    async def callback() -> AuthorizationCodeResult:
        async with httpx2.AsyncClient() as http:
            done = (await http.get(kept["wait"] + "/status")).json()
        back = parse_qs(urlparse(done["redirect"]).query)
        return AuthorizationCodeResult(code=back["code"][0], state=back["state"][0])

    async def scenario():
        auth = OAuthClientProvider(
            server_url=url + "/mcp",
            client_metadata=OAuthClientMetadata(
                client_name="Gemini CLI",
                redirect_uris=[CALLBACK],
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"],
                token_endpoint_auth_method="none",
            ),
            storage=Storage(),
            redirect_handler=open_browser,
            callback_handler=callback,
        )
        async with (
            httpx2.AsyncClient(auth=auth) as http,
            streamable_http_client(url + "/mcp", http_client=http) as streams,
            ClientSession(streams[0], streams[1]) as session,
        ):
            await session.initialize()
            made = await session.call_tool("save_item", {"name": "signed in"})
            return made.structured_content

    made = asyncio.run(scenario())
    assert made["item"]["created_by"] == "gemini-cli"
