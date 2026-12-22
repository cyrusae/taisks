from taisks import approvals, store
from taisks.bot import BotError


class FakeBot:
    def __init__(self, down: bool = False):
        self.down = down
        self.asks: list[dict] = []
        self.statuses: list[tuple[str, dict]] = []

    def post_ask(self, ask: dict) -> dict:
        if self.down:
            raise BotError("down")
        self.asks.append(ask)
        return {"channel_id": "1", "message_id": str(100 + len(self.asks)), "thread_id": None}

    def put_status(self, message_id: str, update: dict) -> None:
        if self.down:
            raise BotError("down")
        self.statuses.append((message_id, update))


def tap(ask: dict, action: str, **changes) -> dict:
    return {
        "caller": "taisks",
        "request_id": ask["request_id"],
        "hash_prefix": ask["content_hash"][:12],
        "action": action,
        "user_id": "1",
        "user_name": "Cyrus",
    } | changes


def propose(conn, duet, bot, path="research/lab/gadget"):
    made = store.propose_tag(conn, duet, path, "the paper of that name", "five new to-dos need it")
    conn.commit()
    approvals.post(conn, bot, made["proposal"])
    return made


def test_the_card(conn, duet):
    store.save_item(conn, duet, {"name": "Email the Gadget authors"})
    bot = FakeBot()
    made = store.propose_tag(conn, duet, "research/lab/gadget", "the paper", "need it", None, "T-1")
    conn.commit()
    assert approvals.post(conn, bot, made["proposal"]) is True
    ask = bot.asks[0]
    assert ask["sections"][0]["provenance"] == "computed"
    assert "path: research/lab/gadget" in ask["sections"][0]["text"]
    facts = {f["label"]: f["value"] for f in ask["sections"][1]["facts"]}
    assert facts["Parent"] == "research/lab"
    assert facts["Example item"] == "T-1 Email the Gadget authors"
    assert ask["sections"][-1] == {
        "provenance": "ratified",
        "title": "Scope of research/lab",
        "text": "about research/lab",
    }
    # The agent's words are the only fresh text, and the name is from the credential.
    assert ask["why"] == [{"provenance": "fresh", "text": "need it"}]
    assert ask["requester"] == [{"label": "via", "value": "duet", "trust": "verified"}]
    assert approvals.post(conn, bot, made["proposal"]) is False  # never posted twice


def test_approve_by_tap_and_repeat(conn, duet):
    bot = FakeBot()
    propose(conn, duet, bot)
    answer = approvals.handle_tap(conn, tap(bot.asks[0], "approve"))
    assert answer["status"] == "approved" and answer["tone"] == "good" and answer["buttons"] == []
    assert approvals.handle_tap(conn, tap(bot.asks[0], "reject"))["status"] == "approved"
    tags = {t["path"]: t["status"] for t in store.list_tags(conn)["tags"]}
    assert tags["research/lab/gadget"] == "approved"


def test_stale_and_unknown_taps_change_nothing(conn, duet):
    bot = FakeBot()
    propose(conn, duet, bot)
    assert approvals.handle_tap(conn, tap(bot.asks[0], "approve", hash_prefix="0" * 12))[
        "status"
    ] == ("out of date")
    assert approvals.handle_tap(conn, tap(bot.asks[0], "approve", request_id="tag-999"))[
        "status"
    ] == ("unknown request")
    assert "buttons" not in approvals.handle_tap(conn, tap(bot.asks[0], "explode"))
    pending = conn.execute("SELECT status FROM tag_proposal").fetchone()["status"]
    assert pending == "pending"


def test_reject_by_tap(conn, duet):
    bot = FakeBot()
    propose(conn, duet, bot)
    store.save_item(conn, duet, {"name": "x", "tags": ["research/lab/gadget"]})
    answer = approvals.handle_tap(conn, tap(bot.asks[0], "reject"))
    assert answer["status"] == "rejected" and "1 item" in answer["detail"]
    assert store.view_item(conn, duet, "T-1")["triaged"] is False


def test_child_waits_for_its_parent_and_falls_with_it(conn, duet):
    bot = FakeBot()
    propose(conn, duet, bot, "dev")
    propose(conn, duet, bot, "dev/taisks")
    parent, child = bot.asks
    waiting = approvals.handle_tap(conn, tap(child, "approve"))
    assert waiting["status"] == "waiting on parent" and "buttons" not in waiting
    assert approvals.handle_tap(conn, tap(parent, "reject"))["status"] == "rejected"
    conn.commit()
    # The child's card was never tapped; the sweep corrects it.
    assert approvals.catch_up(conn, bot) == {"posted": 0, "updated": 1}
    message_id, update = bot.statuses[0]
    assert message_id == "102" and update["status"] == "rejected" and update["request_id"]
    assert approvals.catch_up(conn, bot) == {"posted": 0, "updated": 0}


def test_bot_down_then_back(conn, duet):
    bot = FakeBot(down=True)
    made = propose(conn, duet, bot)
    assert made["tag"]["status"] == "pending"  # usable anyway
    assert approvals.catch_up(conn, bot) == {"posted": 0, "updated": 0}
    bot.down = False
    assert approvals.catch_up(conn, bot) == {"posted": 1, "updated": 0}
    # Decided from the command line: the card is brought up to date.
    store.decide_tag(conn, "research/lab/gadget", True, by="owner", via="cli")
    conn.commit()
    assert approvals.catch_up(conn, bot)["updated"] == 1
    assert "command line" in bot.statuses[0][1]["detail"]
