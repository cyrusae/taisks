"""Client for the approval bot (cyrusae/rtfc). taisks computes the card; the bot
delivers it. The bodies follow rtfc's contract (rtfc/docs/CONTRACT.md).

`Bot` is the interface the approval code uses, so tests can stand in a fake.
"""

from __future__ import annotations

import os
from typing import Protocol

import httpx2 as httpx

from taisks import telemetry

TIMEOUT_S = 15.0


class BotError(RuntimeError):
    """The bot refused or could not be reached. The proposal stays pending and unposted."""


class Bot(Protocol):
    def post_ask(self, ask: dict) -> dict: ...
    def put_status(self, message_id: str, update: dict) -> None: ...


class HttpBot:
    def __init__(self, base_url: str, token: str, transport=None):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.transport = transport

    def _call(self, method: str, path: str, body: dict, retry: bool = False) -> dict:
        """`retry` sends the same request once more if the first gets no answer. rtfc
        makes that safe for posting a card: the same card sent again within a few
        minutes returns the first card instead of posting a second."""
        headers = {"Authorization": f"Bearer {self.token}"}
        telemetry.inject(headers)  # the bot's request span joins this trace
        last = 1 if retry else 0
        for attempt in range(last + 1):
            try:
                with httpx.Client(transport=self.transport, timeout=TIMEOUT_S) as client:
                    response = client.request(
                        method, self.base_url + path, json=body, headers=headers
                    )
            except httpx.HTTPError as error:
                if attempt == last:
                    raise BotError(f"approval bot unreachable: {error!r}") from error
                continue
            break  # any answer ends it: a 5xx is not retried (rtfc may have removed
            # a half-posted card, and the retry is built for lost answers)
        if response.status_code >= 400:
            raise BotError(f"approval bot answered {response.status_code}: {response.text[:300]}")
        return response.json() if response.content else {}

    def post_ask(self, ask: dict) -> dict:
        return self._call("POST", "/v1/asks", ask, retry=True)

    def put_status(self, message_id: str, update: dict) -> None:
        self._call("PUT", f"/v1/messages/{message_id}/status", update)


def from_env() -> HttpBot | None:
    """None when no bot is configured: proposals then wait for the owner's CLI."""
    url, token = os.environ.get("TAISKS_BOT_URL"), os.environ.get("TAISKS_BOT_TOKEN")
    return HttpBot(url, token) if url and token else None
