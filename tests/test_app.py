"""The whole service over real MCP: a uvicorn server in a thread, the SDK's
client against it."""

import asyncio
import json
import socket
import threading
import time

import httpx2
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from taisks import app as service
from taisks import clients
from tests.test_approvals import FakeBot, tap


@pytest.fixture
def server(conn, dsn, monkeypatch):
    monkeypatch.setenv("TAISKS_TAP_TOKEN", "tap-secret")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setenv("TAISKS_PUBLIC_URL", f"http://127.0.0.1:{port}")
    tokens = {
        "duet": clients.add(conn, "duet", True),
        "code": clients.add(conn, "claude-code", True),
        "reader": clients.add(conn, "reader", False),
    }
    pool = ConnectionPool(dsn, min_size=1, max_size=4, kwargs={"row_factory": dict_row}, open=True)
    bot = FakeBot()
    config = uvicorn.Config(service.create_app(pool, bot), port=port, log_level="warning")
    running = uvicorn.Server(config)
    thread = threading.Thread(target=running.run, daemon=True)
    thread.start()
    while not running.started:
        time.sleep(0.02)
    yield f"http://127.0.0.1:{port}", tokens, bot
    running.should_exit = True
    thread.join(5)
    pool.close()


class Agent:
    """One MCP session for one client."""

    def __init__(self, url: str, token: str):
        self.url, self.token = url, token

    async def __aenter__(self):
        self._http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {self.token}"})
        self._streams = streamable_http_client(self.url + "/mcp", http_client=self._http)
        streams = await self._streams.__aenter__()
        self._session = ClientSession(streams[0], streams[1])
        self.session = await self._session.__aenter__()
        await self.session.initialize()
        return self

    async def __aexit__(self, *exc):
        await self._session.__aexit__(*exc)
        await self._streams.__aexit__(*exc)
        await self._http.aclose()

    async def call(self, tool: str, **args) -> tuple[bool, dict]:
        result = await self.session.call_tool(tool, args)
        body = json.loads(result.content[0].text)
        assert body == result.structured_content
        return bool(result.is_error), body


def test_end_to_end(server):
    url, tokens, bot = server

    async def scenario():
        assert httpx2.post(url + "/mcp", json={}).status_code == 401
        assert httpx2.get(url + "/readyz").json() == {"status": "ok"}

        async with Agent(url, tokens["duet"]) as duet, Agent(url, tokens["code"]) as code:
            listed = (await duet.session.list_tools()).tools
            assert [t.name for t in listed] == [
                "search_items", "view_item", "list_tags", "save_item", "finish_item",
                "comment_item", "propose_tag",
            ]  # fmt: skip

            failed, made = await duet.call("save_item", name="Email Dr. Lee", tags=["email"])
            assert not failed and made["item"]["created_by"] == "duet"

            # Another client has not read it: refused, state attached, retry works.
            failed, refusal = await code.call("save_item", ref="T-1", day="tomorrow")
            assert failed and refusal["error"]["code"] == "not_read"
            assert refusal["error"]["item"]["name"] == "Email Dr. Lee"
            failed, saved = await code.call("save_item", ref="T-1", day="tomorrow")
            assert not failed and saved["item"]["updated_by"] == "claude-code"

            # Now Duet's view is stale. null reaches the server as a clear.
            failed, refusal = await duet.call("save_item", ref="T-1", day=None)
            assert failed and refusal["error"]["code"] == "stale_version"
            failed, saved = await duet.call("save_item", ref="T-1", day=None)
            assert not failed and saved["item"]["day"] is None

            failed, refusal = await duet.call("save_item", name="x", tags=["emial"])
            assert failed and refusal["error"]["suggestions"][0]["path"] == "email"
            failed, refusal = await duet.call("save_item", name="x", nonsense=1)
            assert failed and refusal["error"]["code"] == "invalid"

            # A proposal goes to the approval bot; the bot's tap approves it.
            failed, made = await code.call(
                "propose_tag", path="dev", note="code projects", reason="three items need it"
            )
            assert not failed and made["sent_for_approval"] is True
            answer = httpx2.post(
                url + "/approvals/taps",
                json=tap(bot.asks[0], "approve"),
                headers={"Authorization": "Bearer tap-secret"},
            )
            assert answer.json()["status"] == "approved"
            assert httpx2.post(url + "/approvals/taps", json={}).status_code == 401
            # A client token is not the bot's token.
            wrong = {"Authorization": f"Bearer {tokens['duet']}"}
            assert httpx2.post(url + "/approvals/taps", json={}, headers=wrong).status_code == 401
            _, tags = await duet.call("list_tags", under="dev")
            assert tags["tags"][0]["status"] == "approved"

        # The glance view: one read for a dashboard, any valid token, names only.
        assert httpx2.get(url + "/glance.json").status_code == 401
        reader_auth = {"Authorization": f"Bearer {tokens['reader']}"}
        glance = httpx2.get(url + "/glance.json", headers=reader_auth).json()
        assert set(glance) == {"today_is", "today", "ask_about", "blocked"}

        async with Agent(url, tokens["reader"]) as reader:
            failed, found = await reader.call("search_items", view="anytime")
            assert not failed and [i["ref"] for i in found["items"]] == ["T-1"]
            failed, refusal = await reader.call("comment_item", ref="T-1", body="hi")
            assert failed and refusal["error"]["code"] == "forbidden"

    asyncio.run(scenario())
