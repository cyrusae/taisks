"""Asking the owner about a new tag, through the approval bot, and applying the
answer. Only a tap forwarded by the bot, or the owner's CLI, approves a tag;
nothing an agent can call does.

A proposal is posted after the transaction that created it, never inside it. If
the bot is down the tag stays pending and usable, and the sweep posts the card
later.
"""

from __future__ import annotations

import logging

import psycopg

from taisks import store
from taisks.bot import Bot, BotError

log = logging.getLogger("taisks.approvals")

TONES = {"pending": "pending", "approved": "good", "rejected": "bad"}


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def build_ask(conn: psycopg.Connection, proposal: dict) -> dict:
    """The card, in rtfc's shape. Computed: the proposal exactly as it will be
    stored, and what the store knows around it. Ratified: the parent's scope note,
    which the owner approved earlier. Fresh: the agent's reason, last."""
    path = proposal["path"]
    call = f"path: {path}\nnote: {proposal['note']}\ndoc:  {proposal['doc'] or '(none)'}"
    sections: list[dict] = [{"provenance": "computed", "title": "propose_tag", "text": call}]

    facts: list[dict] = []
    parent_path = path.rsplit("/", 1)[0] if "/" in path else None
    parent = None
    if parent_path:
        parent = conn.execute("SELECT * FROM tag WHERE path = %s", (parent_path,)).fetchone()
        fact = {"label": "Parent", "value": parent_path, "role": "id"}
        if parent and parent["status"] == "pending":
            fact["note"] = "also waiting for approval; approve it first"
        facts.append(fact)
    else:
        facts.append({"label": "Parent", "value": "none: a new top-level tag"})
    if proposal["example_item"]:
        item = conn.execute(
            "SELECT id, name FROM item WHERE id = %s", (proposal["example_item"],)
        ).fetchone()
        facts.append(
            {
                "label": "Example item",
                "value": _clip(f"{store.ref_of(item['id'])} {item['name']}", 80),
            }
        )
    in_use = conn.execute(
        "SELECT count(*) AS n FROM item_tag it JOIN tag t ON t.id = it.tag_id WHERE t.path = %s",
        (path,),
    ).fetchone()["n"]
    if in_use:
        facts.append({"label": "Already on", "value": f"{in_use} item{'s' * (in_use != 1)}"})
    earlier = conn.execute(
        "SELECT decided_at FROM tag_proposal WHERE path = %s AND status = 'rejected' "
        "ORDER BY decided_at DESC LIMIT 1",
        (path,),
    ).fetchone()
    if earlier:
        when = earlier["decided_at"].astimezone(store.timezone()).date().isoformat()
        facts.append({"label": "Rejected before", "value": when})
    sections.append({"provenance": "computed", "title": "Where it sits", "facts": facts})

    near = store.suggest_tags(conn, path)
    if near:
        sections.append(
            {
                "provenance": "computed",
                "title": "Close to",
                "rows": [
                    {
                        "title": n["path"],
                        "facts": [{"value": _clip(n["note"], 80)}] if n["note"] else [],
                    }
                    for n in near
                ],
            }
        )
    if parent and parent["status"] == "approved" and parent["note"]:
        sections.append(
            {
                "provenance": "ratified",
                "title": f"Scope of {parent_path}",
                "text": parent["note"],
            }
        )
    return {
        "request_id": proposal["id"],
        "content_hash": proposal["content_hash"],
        "title": "🏷️ new tag",
        # The name comes from the client's credential, which taisks checked.
        "requester": [{"label": "via", "value": proposal["proposed_by"], "trust": "verified"}],
        "sections": sections,
        "why": [{"provenance": "fresh", "text": proposal["reason"]}],
        "buttons": [
            {"action": "approve", "label": "Approve", "style": "success"},
            {"action": "reject", "label": "Reject", "style": "danger"},
        ],
    }


def post(conn: psycopg.Connection, bot: Bot | None, proposal_id: str) -> bool:
    """Post one pending proposal's card. True if it is now posted."""
    proposal = conn.execute(
        "SELECT * FROM tag_proposal WHERE id = %s AND status = 'pending' AND message_id IS NULL",
        (proposal_id,),
    ).fetchone()
    if proposal is None or bot is None:
        return False
    try:
        posted = bot.post_ask(build_ask(conn, proposal))
    except BotError as error:
        log.warning("could not post proposal %s: %s", proposal_id, error)
        return False
    conn.execute(
        "UPDATE tag_proposal SET channel_id = %s, message_id = %s, thread_id = %s, "
        "card_status = 'pending' WHERE id = %s",
        (posted["channel_id"], posted["message_id"], posted.get("thread_id"), proposal_id),
    )
    conn.commit()
    return True


def catch_up(conn: psycopg.Connection, bot: Bot | None) -> dict:
    """Post cards that never went out, and correct cards whose proposal was decided
    somewhere other than on the card. Run by the sweep."""
    if bot is None:
        return {"posted": 0, "updated": 0}
    unposted = conn.execute(
        "SELECT id FROM tag_proposal WHERE status = 'pending' AND message_id IS NULL ORDER BY id"
    ).fetchall()
    posted = sum(post(conn, bot, row["id"]) for row in unposted)
    behind = conn.execute(
        "SELECT * FROM tag_proposal WHERE message_id IS NOT NULL "
        "AND card_status IS DISTINCT FROM status ORDER BY id"
    ).fetchall()
    updated = 0
    for proposal in behind:
        update = {
            **_decided(proposal),
            "channel_id": proposal["channel_id"],
            "request_id": proposal["id"],
            "content_hash": proposal["content_hash"],
        }
        try:
            bot.put_status(proposal["message_id"], update)
        except BotError as error:
            log.warning("could not update the card for %s: %s", proposal["id"], error)
            continue
        conn.execute(
            "UPDATE tag_proposal SET card_status = status WHERE id = %s", (proposal["id"],)
        )
        conn.commit()
        updated += 1
    return {"posted": posted, "updated": updated}


def _decided(proposal: dict) -> dict:
    status = proposal["status"]
    how = {"tap": "on another card", "cli": "from the command line"}.get(
        proposal["decided_via"], ""
    )
    detail = {
        "approved": f"{proposal['path']} is in the vocabulary.",
        "rejected": f"{proposal['path']} was rejected and taken off its items.",
        "pending": "Waiting for an answer.",
    }[status]
    if how and status != "pending":
        detail += f" Decided {how}."
    return {"status": status, "tone": TONES[status], "detail": detail, "buttons": []}


def handle_tap(conn: psycopg.Connection, tap: dict) -> dict:
    """Apply a tap the bot forwarded and say what the card should now show (rtfc's
    Outcome). The bearer token was checked before this. A stale card changes
    nothing; the same tap twice changes nothing new."""
    proposal = conn.execute(
        "SELECT * FROM tag_proposal WHERE id = %s FOR UPDATE", (tap.get("request_id"),)
    ).fetchone()
    if proposal is None:
        return {
            "status": "unknown request",
            "tone": "warn",
            "detail": "taisks has no record of this proposal. Nothing changed.",
            "buttons": [],
        }
    if not proposal["content_hash"].startswith(str(tap.get("hash_prefix", "?"))):
        return {
            "status": "out of date",
            "tone": "warn",
            "detail": "This card shows an older version of the proposal. Nothing changed.",
            "buttons": [],
        }
    if proposal["status"] != "pending":
        conn.execute(
            "UPDATE tag_proposal SET card_status = status WHERE id = %s", (proposal["id"],)
        )
        return _decided({**proposal, "decided_via": None})

    action, path = tap.get("action"), proposal["path"]
    if action not in ("approve", "reject"):
        return {"status": "pending", "tone": "warn", "detail": f"Unknown button {action!r}."}
    done = store.decide_tag(conn, path, action == "approve", by="owner", via="tap")
    result = done["result"]
    if result == "parent_pending":
        return {
            "status": "waiting on parent",
            "tone": "pending",
            "detail": f"Approve {done['parent']} first, then tap this again.",
        }
    if result == "has_approved_children":
        return {
            "status": "pending",
            "tone": "warn",
            "detail": "Not rejected: approved tags sit under it ("
            + _clip(", ".join(done["children"]), 200)
            + ").",
        }
    if result in ("approved", "repeat"):
        answer = {"status": "approved", "tone": "good", "detail": f"{path} is in the vocabulary."}
    else:  # rejected, or gone because an earlier rejection took it along
        freed = done.get("untriaged", [])
        detail = f"{path} is not in the vocabulary."
        if freed:
            detail += f" Taken off {len(freed)} item{'s' * (len(freed) != 1)}, now untriaged."
        if done.get("also"):
            detail += " Pending tags under it went too: " + ", ".join(done["also"]) + "."
        answer = {"status": "rejected", "tone": "bad", "detail": _clip(detail, 300)}
        if result == "gone":
            conn.execute(
                "UPDATE tag_proposal SET status = 'rejected', decided_at = now(), "
                "decided_by = 'owner', decided_via = 'tap' WHERE id = %s",
                (proposal["id"],),
            )
    conn.execute("UPDATE tag_proposal SET card_status = status WHERE id = %s", (proposal["id"],))
    return {**answer, "buttons": []}
