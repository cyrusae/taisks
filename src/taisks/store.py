"""Everything the tools do, as plain functions over a database connection.

Each public function is one transaction: the caller (`call`, or a test) commits
on return and rolls back on a `Refusal`. Nothing here knows about MCP or HTTP.

Rules that live here because they are the point of the server:
  - a tag must be in the vocabulary (approved or pending) to go on an item;
  - blocking loops are refused;
  - an external item cannot be finished without saying what was seen;
  - a write that depends on what the caller read is refused if the caller's
    session has not read the item, or read an older version.
"""

from __future__ import annotations

import base64
import difflib
import hashlib
import hmac
import json
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg
from psycopg_pool import ConnectionPool

from taisks import errors
from taisks.errors import Refusal

NAME_MAX = 500
# Short on purpose: a long note belongs in Notion, with the item linking there.
NOTE_MAX = 2000
COMMENT_MAX = 5000
COMMENTS_SHOWN = 20
PAGE_DEFAULT = 50
PAGE_MAX = 100
VIEWS = ("today", "ask_about", "anytime", "upcoming", "blocked", "untriaged")
KINDS = ("task", "external")
TAG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*(/[a-z0-9][a-z0-9-]*)*$")


def timezone() -> ZoneInfo:
    return ZoneInfo(os.environ.get("TAISKS_TZ", "America/Los_Angeles"))


def dormant_days() -> int:
    return int(os.environ.get("TAISKS_DORMANT_DAYS", "60"))


def today() -> date:
    return datetime.now(timezone()).date()


@dataclass(frozen=True)
class Actor:
    """Who is calling. `client` comes from the credential, never from the model."""

    client: str
    session: str | None = None  # the MCP session id; None when there is none
    can_write: bool = True

    @property
    def read_key(self) -> str | None:
        return f"{self.client}:{self.session}" if self.session else None


def call(pool: ConnectionPool, fn, actor: Actor, *args, **kwargs):
    """Run one store function in a transaction. A refusal that showed the caller
    an item's current state still counts as a read of it."""
    try:
        with pool.connection() as conn:
            return fn(conn, actor, *args, **kwargs)
    except Refusal as refusal:
        if refusal.seen and actor.read_key:
            with pool.connection() as conn:
                _record_reads(conn, actor, [refusal.seen])
        raise


# ------------------------------------------------------------------ small parsers


def ref_of(item_id: int) -> str:
    return f"T-{item_id}"


def parse_ref(ref: object) -> int:
    """T-45, t-45, #45 and 45 all name item 45."""
    match = re.fullmatch(r"(?:[Tt]-|#)?(\d{1,15})", str(ref).strip()) if ref is not None else None
    if not match:
        raise Refusal(errors.NOT_FOUND, f"{ref!r} is not an item ref. Refs look like T-45.")
    return int(match.group(1))


def parse_day(value: object, field: str = "day") -> date:
    """YYYY-MM-DD, or relative to today in the owner's time zone: today, tomorrow,
    P3D, P2W, -P1D. Agents often do not know the owner's date; the server does."""
    text = str(value).strip()
    lowered = text.lower()
    if lowered == "today":
        return today()
    if lowered == "tomorrow":
        return today() + timedelta(days=1)
    match = re.fullmatch(r"(-)?p(\d{1,4})([dw])", lowered)
    if match:
        days = int(match.group(2)) * (7 if match.group(3) == "w" else 1)
        return today() + timedelta(days=-days if match.group(1) else days)
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise Refusal(
            errors.INVALID,
            f"{field} {text!r} is not a day. Send YYYY-MM-DD, today, tomorrow, or a "
            "duration from today such as P3D or P2W.",
        ) from None


def norm_tag(path: object) -> str:
    return str(path).strip().strip("/").lower()


def _text(value: object, field: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise Refusal(errors.INVALID, f"{field} must be text and cannot be blank.")
    if len(value) > limit:
        hint = " Put the long version in Notion and link it in doc." if field == "note" else ""
        raise Refusal(
            errors.INVALID, f"{field} holds up to {limit} characters; this is {len(value)}.{hint}"
        )
    return value.strip()


def _list(value: object, field: str) -> list:
    if value is None:
        return []
    if not isinstance(value, list):
        raise Refusal(errors.INVALID, f"{field} must be a list.")
    return value


def _iso(value):
    return value.isoformat() if isinstance(value, (date, datetime)) else value


# ------------------------------------------------------------------ tags


def suggest_tags(conn: psycopg.Connection, name: str, limit: int = 5) -> list[dict]:
    """Close matches for a tag that is not in the vocabulary: similar whole paths,
    tags whose last part is similar, and tags that contain the text."""
    tags = conn.execute("SELECT path, note, status FROM tag ORDER BY path").fetchall()
    by_path = {t["path"]: t for t in tags}
    leaf = name.rsplit("/", 1)[-1]
    picked: list[str] = []
    picked += difflib.get_close_matches(name, list(by_path), n=limit, cutoff=0.6)
    leaves: dict[str, list[str]] = {}
    for path in by_path:
        leaves.setdefault(path.rsplit("/", 1)[-1], []).append(path)
    for close in difflib.get_close_matches(leaf, list(leaves), n=limit, cutoff=0.75):
        picked += leaves[close]
    if len(leaf) >= 3:
        picked += [p for p in by_path if leaf in p]
    # The nearest tags above it that do exist: often the right one to use.
    picked = [p for p in _ancestors(name) if p in by_path] + picked
    seen: list[str] = []
    for path in picked:
        if path not in seen and path != name:
            seen.append(path)
    return [
        {"path": p, "note": by_path[p]["note"], "status": by_path[p]["status"]}
        for p in seen[:limit]
    ]


def _resolve_tags(conn: psycopg.Connection, names: list, field: str) -> list[dict]:
    """Tag rows for the given paths, in order. Unknown ones refuse the whole call."""
    found = []
    for raw in names:
        path = norm_tag(raw)
        row = conn.execute("SELECT id, path, status FROM tag WHERE path = %s", (path,)).fetchone()
        if row is None:
            suggestions = suggest_tags(conn, path) if TAG_RE.match(path) else []
            flat = conn.execute(
                "SELECT path FROM tag WHERE path = ANY(%s) AND flat", (_ancestors(path),)
            ).fetchone()
            advice = (
                f"{flat['path']!r} is an activity tag and nothing nests under it: put "
                f"{flat['path']!r} and a topic tag on the item instead."
                if flat
                else "Use one from the vocabulary (list_tags), or ask for it with propose_tag."
            )
            raise Refusal(
                errors.UNKNOWN_TAG,
                f"{field}: there is no tag {path!r}. {advice} Nothing was saved.",
                suggestions=suggestions,
            )
        if row not in found:
            found.append(row)
    return found


def _parent(path: str) -> str | None:
    return path.rsplit("/", 1)[0] if "/" in path else None


def _ancestors(path: str) -> list[str]:
    parts = path.split("/")
    return ["/".join(parts[:n]) for n in range(len(parts) - 1, 0, -1)]


def _tag_public(row: dict) -> dict:
    return {
        "path": row["path"],
        "status": row["status"],
        "note": row["note"],
        "doc": row["doc"],
        "flat": row["flat"],
    }


def check_new_tag(conn: psycopg.Connection, path: str) -> dict | None:
    """Refuse a path that is malformed, taken, orphaned, or under an activity tag.
    Returns the parent's row, or None for a top-level tag."""
    if not TAG_RE.match(path):
        raise Refusal(
            errors.INVALID,
            f"{path!r} is not a tag path. Use lowercase letters, digits and hyphens, "
            "with / between levels: research/lab/paper-a.",
        )
    existing = conn.execute("SELECT * FROM tag WHERE path = %s", (path,)).fetchone()
    if existing:
        state = (
            "is already in the vocabulary"
            if existing["status"] == "approved"
            else ("has already been proposed and is waiting for approval; it can be used meanwhile")
        )
        raise Refusal(errors.TAG_EXISTS, f"{path!r} {state}.", suggestions=[_tag_public(existing)])
    for ancestor in _ancestors(path):
        row = conn.execute("SELECT * FROM tag WHERE path = %s", (ancestor,)).fetchone()
        if row and row["flat"]:
            raise Refusal(
                errors.FLAT_PARENT,
                f"{ancestor!r} is an activity tag and nothing nests under it. Put "
                f"{ancestor!r} and a topic tag on the same item instead "
                "(search_items takes tags_all for the combination).",
                suggestions=suggest_tags(conn, path.rsplit("/", 1)[-1]),
            )
    parent = _parent(path)
    if parent is None:
        return None
    row = conn.execute("SELECT * FROM tag WHERE path = %s", (parent,)).fetchone()
    if row is None:
        raise Refusal(
            errors.MISSING_PARENT,
            f"{path!r} needs its parent {parent!r} to exist first. Propose {parent!r}, "
            "with its own scope note, then this one.",
            suggestions=suggest_tags(conn, parent),
        )
    return row


def add_tag(
    conn: psycopg.Connection,
    path: str,
    *,
    note: str | None = None,
    doc: str | None = None,
    flat: bool = False,
    status: str = "approved",
    by: str = "owner",
) -> dict:
    """Put a tag straight into the vocabulary. For the owner's CLI and for seeding;
    no tool reaches this."""
    path = norm_tag(path)
    check_new_tag(conn, path)
    return conn.execute(
        "INSERT INTO tag (path, note, doc, flat, status, created_by) "
        "VALUES (%s, %s, %s, %s, %s, %s) RETURNING *",
        (path, note, doc, flat, status, by),
    ).fetchone()


def list_tags(
    conn: psycopg.Connection,
    actor: Actor | None = None,
    include_dormant: bool = False,
    under: str | None = None,
) -> dict:
    """The vocabulary, most recently used first. A tag counts as used when
    anything under it is, so a parent never goes dormant ahead of its children."""
    where, params = "", []
    if under:
        prefix = norm_tag(under)
        where = "WHERE t.path = %s OR t.path LIKE %s"
        params = [prefix, prefix + "/%"]
    rows = conn.execute(
        f"""
        SELECT t.path, t.status, t.note, t.doc, t.flat, t.created_at,
               (SELECT count(DISTINCT i.id)
                  FROM tag d JOIN item_tag it ON it.tag_id = d.id
                  JOIN item i ON i.id = it.item_id
                 WHERE (d.path = t.path OR d.path LIKE t.path || '/%%')
                   AND i.outcome IS NULL) AS open_items,
               (SELECT max(d.last_used_at) FROM tag d
                 WHERE d.path = t.path OR d.path LIKE t.path || '/%%') AS last_used
          FROM tag t {where}
         ORDER BY last_used DESC NULLS LAST, t.path
        """,
        params,
    ).fetchall()
    cutoff = datetime.now(timezone()) - timedelta(days=dormant_days())
    shown, hidden = [], 0
    for row in rows:
        dormant = row["open_items"] == 0 and (row["last_used"] or row["created_at"]) < cutoff
        if dormant and not include_dormant:
            hidden += 1
            continue
        entry = {
            "path": row["path"],
            "status": row["status"],
            "note": row["note"],
            "doc": row["doc"],
            "open_items": row["open_items"],
            "last_used": _iso(row["last_used"]),
        }
        if row["flat"]:
            entry["flat"] = True  # an activity tag: combine it with a topic, never nest under it
        if dormant:
            entry["dormant"] = True
        shown.append(entry)
    result: dict = {"tags": shown}
    if hidden:
        result["dormant_hidden"] = hidden
    return result


def propose_tag(
    conn: psycopg.Connection,
    actor: Actor,
    path: object,
    note: object,
    reason: object,
    doc: object = None,
    example_ref: object = None,
) -> dict:
    """Create a pending tag and the proposal that asks the owner about it. The
    caller posts the ask afterwards (`approvals.post`), outside this transaction."""
    path = norm_tag(path)
    note = _text(note, "note", 300)
    reason = _text(reason, "reason", 1000)
    doc = _text(doc, "doc", 500) if doc is not None else None
    parent = check_new_tag(conn, path)
    example = None
    if example_ref is not None:
        example = conn.execute(
            "SELECT id, name FROM item WHERE id = %s", (parse_ref(example_ref),)
        ).fetchone()
        if example is None:
            raise Refusal(errors.NOT_FOUND, f"There is no item {example_ref}.")
    near = suggest_tags(conn, path)
    earlier = conn.execute(
        "SELECT decided_at FROM tag_proposal WHERE path = %s AND status = 'rejected' "
        "ORDER BY decided_at DESC LIMIT 1",
        (path,),
    ).fetchone()
    tag = conn.execute(
        "INSERT INTO tag (path, note, doc, status, created_by) "
        "VALUES (%s, %s, %s, 'pending', %s) RETURNING *",
        (path, note, doc, actor.client),
    ).fetchone()
    proposal_id = f"tag-{tag['id']}"
    content_hash = _hash_proposal(path, note, doc)
    conn.execute(
        "INSERT INTO tag_proposal (id, path, note, doc, reason, example_item, proposed_by, "
        "content_hash) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (
            proposal_id,
            path,
            note,
            doc,
            reason,
            example and example["id"],
            actor.client,
            content_hash,
        ),
    )
    _notify(conn, "tag.proposed", path=path, by=actor.client)
    result: dict = {"tag": _tag_public(tag), "proposal": proposal_id}
    if near:
        result["near"] = near  # look before using: one of these may already cover it
    if earlier:
        result["rejected_before"] = _iso(earlier["decided_at"])
    if parent is not None and parent["status"] == "pending":
        result["parent_pending"] = parent["path"]
    return result


def _hash_proposal(path: str, note: str | None, doc: str | None) -> str:
    canonical = json.dumps(
        {"doc": doc, "note": note, "path": path},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def decide_tag(conn: psycopg.Connection, path: str, approve: bool, *, by: str, via: str) -> dict:
    """Approve or reject a pending tag. Returns {"result": ..., ...}; never raises
    for a state the owner can reach by tapping twice or tapping an old card.

    result is one of: approved, rejected, repeat (already approved), gone (no such
    tag: rejected earlier), parent_pending, has_approved_children.
    """
    path = norm_tag(path)
    tag = conn.execute("SELECT * FROM tag WHERE path = %s FOR UPDATE", (path,)).fetchone()
    if tag is None:
        return {"result": "gone", "path": path}
    if tag["status"] == "approved":
        return {"result": "repeat" if approve else "already_approved", "path": path}
    if approve:
        parent = _parent(path)
        if parent:
            row = conn.execute("SELECT status FROM tag WHERE path = %s", (parent,)).fetchone()
            if row and row["status"] != "approved":
                return {"result": "parent_pending", "path": path, "parent": parent}
        conn.execute("UPDATE tag SET status = 'approved' WHERE id = %s", (tag["id"],))
        conn.execute(
            "UPDATE tag_proposal SET status = 'approved', decided_at = now(), decided_by = %s, "
            "decided_via = %s WHERE path = %s AND status = 'pending'",
            (by, via, path),
        )
        _notify(conn, "tag.approved", path=path)
        return {"result": "approved", "path": path}

    # Rejecting takes pending tags under it along; an approved one under it is the
    # owner's earlier decision and stops the rejection.
    under = conn.execute(
        "SELECT id, path, status FROM tag WHERE path = %s OR path LIKE %s ORDER BY path DESC",
        (path, path + "/%"),
    ).fetchall()
    kept = [t["path"] for t in under if t["status"] == "approved"]
    if kept:
        return {"result": "has_approved_children", "path": path, "children": kept}
    ids = [t["id"] for t in under]
    # Items that carried the tag go back to the untriaged queue, minus the tag.
    touched = conn.execute(
        "UPDATE item SET triaged = false, version = version + 1, updated_by = %s, "
        "updated_at = now() WHERE id IN (SELECT item_id FROM item_tag WHERE tag_id = ANY(%s)) "
        "RETURNING id",
        (by, ids),
    ).fetchall()
    conn.execute("DELETE FROM item_tag WHERE tag_id = ANY(%s)", (ids,))
    conn.execute("DELETE FROM tag WHERE id = ANY(%s)", (ids,))
    paths = [t["path"] for t in under]
    conn.execute(
        "UPDATE tag_proposal SET status = 'rejected', decided_at = now(), decided_by = %s, "
        "decided_via = %s WHERE path = ANY(%s) AND status = 'pending'",
        (by, via, paths),
    )
    _notify(conn, "tag.rejected", path=path)
    return {
        "result": "rejected",
        "path": path,
        "also": [p for p in paths if p != path],
        "untriaged": [ref_of(row["id"]) for row in touched],
    }


# ------------------------------------------------------------------ reading items

_secrets: dict[str, bytes] = {}


def seen_token(conn: psycopg.Connection, item_id: int, version: int) -> str:
    """A receipt for having been shown this version of this item. A client with
    no session sends it back on a version-checked write (migrations/0002)."""
    database = conn.info.dbname + "@" + str(conn.info.host)
    if database not in _secrets:
        row = conn.execute("SELECT value FROM setting WHERE key = 'seen_secret'").fetchone()
        _secrets[database] = row["value"].encode()
    mac = hmac.new(_secrets[database], f"{item_id}:{version}".encode(), hashlib.sha256)
    return f"{version}.{mac.hexdigest()[:8]}"


_ROW = """
    SELECT s.id, s.name, s.kind, s.day, s.triaged, s.version, s.outcome, s.blocked,
           s.blocker_dropped,
           COALESCE((SELECT array_agg(t.path ORDER BY t.path)
                       FROM item_tag it JOIN tag t ON t.id = it.tag_id
                      WHERE it.item_id = s.id), '{}') AS tags
      FROM item_state s
"""


def _compact(conn: psycopg.Connection, row: dict) -> dict:
    """A search row: enough to pick an item, not its note."""
    out = {
        "ref": ref_of(row["id"]),
        "name": row["name"],
        "kind": row["kind"],
        "tags": row["tags"],
        "day": _iso(row["day"]),
        "blocked": row["blocked"],
        "seen": seen_token(conn, row["id"], row["version"]),
    }
    if row["blocker_dropped"]:
        out["blocker_dropped"] = True  # needs a decision: see view_item
    if not row["triaged"]:
        out["triaged"] = False
    if row["outcome"]:
        out["outcome"] = row["outcome"]
    return out


def _rows(conn: psycopg.Connection, ids: list[int]) -> list[dict]:
    if not ids:
        return []
    rows = conn.execute(_ROW + " WHERE s.id = ANY(%s) ORDER BY s.id", (ids,)).fetchall()
    return [_compact(conn, r) for r in rows]


def _record_reads(conn: psycopg.Connection, actor: Actor, seen: list[tuple[int, int]]) -> None:
    key = actor.read_key
    if not key or not seen:
        return
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO session_read (session_id, item_id, version) VALUES (%s, %s, %s) "
            "ON CONFLICT (session_id, item_id) DO UPDATE "
            "SET version = EXCLUDED.version, read_at = now()",
            [(key, item_id, version) for item_id, version in seen],
        )


def _full(conn: psycopg.Connection, item_id: int, comments: bool = False) -> dict | None:
    row = conn.execute("SELECT * FROM item_state WHERE id = %s", (item_id,)).fetchone()
    if row is None:
        return None
    tags = conn.execute(
        "SELECT t.path, t.status FROM item_tag it JOIN tag t ON t.id = it.tag_id "
        "WHERE it.item_id = %s ORDER BY t.path",
        (item_id,),
    ).fetchall()
    waits_on = conn.execute(
        "SELECT x.id, x.name, x.outcome FROM item_blocker b JOIN item x ON x.id = b.blocker_id "
        "WHERE b.item_id = %s ORDER BY x.id",
        (item_id,),
    ).fetchall()
    waited_on_by = conn.execute(
        "SELECT x.id, x.name FROM item_blocker b JOIN item x ON x.id = b.item_id "
        "WHERE b.blocker_id = %s AND x.outcome IS NULL ORDER BY x.id",
        (item_id,),
    ).fetchall()
    out: dict = {
        "ref": ref_of(row["id"]),
        "name": row["name"],
        "kind": row["kind"],
        "note": row["note"],
        "doc": row["doc"],
        "tags": [t["path"] for t in tags],
        "day": _iso(row["day"]),
        "triaged": row["triaged"],
        "blocked": row["blocked"],
        "blocked_by": [
            {"ref": ref_of(x["id"]), "name": x["name"], "state": x["outcome"] or "open"}
            for x in waits_on
        ],
        # Open items this still holds up. Once it is done it holds up nothing.
        "blocking": [
            {"ref": ref_of(x["id"]), "name": x["name"]}
            for x in waited_on_by
            if row["outcome"] != "done"
        ],
        "version": row["version"],
        "seen": seen_token(conn, row["id"], row["version"]),
        "created_by": row["created_by"],
        "created_at": _iso(row["created_at"]),
        "updated_by": row["updated_by"],
        "updated_at": _iso(row["updated_at"]),
    }
    pending = [t["path"] for t in tags if t["status"] == "pending"]
    if pending:
        out["pending_tags"] = pending  # usable now; come off if the owner rejects them
    if row["blocker_dropped"]:
        out["blocker_dropped"] = True
        out["needs_decision"] = (
            "A blocker was dropped, so this did not unblock. Remove that blocker "
            "(remove_blocked_by) if this can go ahead anyway, or replan it."
        )
    if row["kind"] == "external":
        out["watch"] = row["watch"]
    if row["outcome"]:
        out["outcome"] = row["outcome"]
        out["done_at"] = _iso(row["done_at"])
        out["evidence"] = row["evidence"]
    if row["archived_at"]:
        out["archived_at"] = _iso(row["archived_at"])
    docs = _inherited_docs(conn, [t["path"] for t in tags])
    if docs:
        out["tag_docs"] = docs
    if comments:
        latest = conn.execute(
            "SELECT id, body, author, created_at FROM comment WHERE item_id = %s "
            "ORDER BY id DESC LIMIT %s",
            (item_id, COMMENTS_SHOWN + 1),
        ).fetchall()
        out["comments"] = [
            {"by": c["author"], "at": _iso(c["created_at"]), "body": c["body"]}
            for c in reversed(latest[:COMMENTS_SHOWN])
        ]
        if len(latest) > COMMENTS_SHOWN:
            out["has_older_comments"] = True
    return out


def _inherited_docs(conn: psycopg.Connection, paths: list[str]) -> list[dict]:
    """For each of an item's tags, the doc of the nearest tag that has one."""
    found: list[dict] = []
    for path in paths:
        chain = [path, *_ancestors(path)]
        rows = conn.execute("SELECT path, doc FROM tag WHERE path = ANY(%s)", (chain,)).fetchall()
        docs = {r["path"]: r["doc"] for r in rows}
        for candidate in chain:
            if docs.get(candidate):
                entry = {"tag": candidate, "doc": docs[candidate]}
                if entry not in found:
                    found.append(entry)
                break
    return found


def view_item(conn: psycopg.Connection, actor: Actor, ref: object) -> dict:
    item_id = parse_ref(ref)
    item = _full(conn, item_id, comments=True)
    if item is None:
        raise Refusal(errors.NOT_FOUND, f"There is no item {ref_of(item_id)}.")
    _record_reads(conn, actor, [(item_id, item["version"])])
    return item


_HAS_TAG = (
    "EXISTS (SELECT 1 FROM item_tag it JOIN tag t ON t.id = it.tag_id "
    "WHERE it.item_id = s.id AND (t.path = %s OR t.path LIKE %s))"
)


def _tag_filter(conn: psycopg.Connection, names: list, field: str) -> list[tuple[str, list]]:
    clauses = []
    for tag in _resolve_tags(conn, names, field):
        clauses.append(
            (
                _HAS_TAG,
                [tag["path"], tag["path"] + "/%"],
            )
        )
    return clauses


def search_items(
    conn: psycopg.Connection,
    actor: Actor,
    view: str | None = None,
    tags_all: list | None = None,
    tags_any: list | None = None,
    kind: str | None = None,
    day_from: object = None,
    day_to: object = None,
    text: str | None = None,
    include_done: bool = False,
    limit: int | None = None,
    cursor: str | None = None,
) -> dict:
    now = today()
    where, params = ["s.archived_at IS NULL"], []

    if view is not None:
        if view not in VIEWS:
            raise Refusal(errors.INVALID, f"view must be one of: {', '.join(VIEWS)}.")
        where.append("s.outcome IS NULL")
        if view == "today":
            # The owner's own to-dos. External items due for a look are in ask_about.
            where.append("s.kind = 'task' AND NOT s.blocked AND s.day <= %s")
            params.append(now)
        elif view == "ask_about":
            where.append(
                "((s.kind = 'external' AND NOT s.blocked AND s.day <= %s) OR s.blocker_dropped)"
            )
            params.append(now)
        elif view == "anytime":
            where.append("NOT s.blocked AND s.day IS NULL")
        elif view == "upcoming":
            where.append("s.day > %s")
            params.append(now)
        elif view == "blocked":
            where.append("s.blocked")
        elif view == "untriaged":
            where.append("NOT s.triaged")
    elif not include_done:
        where.append("s.outcome IS NULL")

    for clause, values in _tag_filter(conn, _list(tags_all, "tags_all"), "tags_all"):
        where.append(clause)
        params += values
    any_clauses = _tag_filter(conn, _list(tags_any, "tags_any"), "tags_any")
    if any_clauses:
        where.append("(" + " OR ".join(c for c, _ in any_clauses) + ")")
        for _, values in any_clauses:
            params += values
    if kind is not None:
        if kind not in KINDS:
            raise Refusal(errors.INVALID, "kind must be task or external.")
        where.append("s.kind = %s")
        params.append(kind)
    if day_from is not None:
        where.append("s.day >= %s")
        params.append(parse_day(day_from, "day_from"))
    if day_to is not None:
        where.append("s.day <= %s")
        params.append(parse_day(day_to, "day_to"))
    for word in (text or "").split():
        like = "%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where.append("(s.name ILIKE %s OR s.note ILIKE %s)")
        params += [like, like]

    size = PAGE_DEFAULT if limit is None else limit
    if not isinstance(size, int) or isinstance(size, bool) or not 1 <= size <= PAGE_MAX:
        raise Refusal(errors.INVALID, f"limit must be a whole number from 1 to {PAGE_MAX}.")
    # Scheduled items first, earliest day first; then the rest, oldest first.
    if cursor:
        try:
            after_day, after_id = json.loads(base64.urlsafe_b64decode(cursor.encode()))
            after = (date.fromisoformat(after_day) if after_day else None, int(after_id))
        except (ValueError, TypeError):
            raise Refusal(
                errors.INVALID, "Could not read that cursor. Start again without one."
            ) from None
        where.append(
            "(COALESCE(s.day, 'infinity'::date), s.id) > (COALESCE(%s, 'infinity'::date), %s)"
        )
        params += list(after)

    rows = conn.execute(
        _ROW
        + " WHERE "
        + " AND ".join(where)
        + " ORDER BY COALESCE(s.day, 'infinity'::date), s.id LIMIT %s",
        [*params, size + 1],
    ).fetchall()
    page = rows[:size]
    _record_reads(conn, actor, [(r["id"], r["version"]) for r in page])
    result: dict = {"today": now.isoformat(), "items": [_compact(conn, r) for r in page]}
    if len(rows) > size:
        last = page[-1]
        token = json.dumps([_iso(last["day"]), last["id"]])
        result["next_cursor"] = base64.urlsafe_b64encode(token.encode()).decode()
    if view == "blocked" and page:
        result["blockers"] = _blockers_of(conn, [r["id"] for r in page])
    return result


def _blockers_of(conn: psycopg.Connection, ids: list[int]) -> list[dict]:
    """What is holding up the given items, biggest hold-up first."""
    rows = conn.execute(
        "SELECT x.id, x.name, x.outcome, array_agg(b.item_id ORDER BY b.item_id) AS held "
        "FROM item_blocker b JOIN item x ON x.id = b.blocker_id "
        "WHERE b.item_id = ANY(%s) AND x.outcome IS DISTINCT FROM 'done' "
        "GROUP BY x.id ORDER BY count(*) DESC, x.id",
        (ids,),
    ).fetchall()
    return [
        {
            "ref": ref_of(r["id"]),
            "name": r["name"],
            "state": r["outcome"] or "open",
            "holds_up": [ref_of(i) for i in r["held"]],
        }
        for r in rows
    ]


def glance(conn: psycopg.Connection) -> dict:
    """What a wall display or widget needs, in one read: Today, Ask about, and
    what is holding things up. Names only; no notes, and nothing counts as read."""
    nobody = Actor("glance")

    def rows(view: str) -> list[dict]:
        found = search_items(conn, nobody, view=view, limit=PAGE_MAX)["items"]
        return [
            {
                k: row[k]
                for k in ("ref", "name", "kind", "tags", "day", "blocker_dropped")
                if k in row
            }
            for row in found
        ]

    blocked = search_items(conn, nobody, view="blocked", limit=PAGE_MAX)
    names = {row["ref"]: row["name"] for row in blocked["items"]}
    return {
        "today_is": today().isoformat(),
        "today": rows("today"),
        "ask_about": rows("ask_about"),
        "blocked": [
            {**b, "holds_up": [{"ref": r, "name": names.get(r, "")} for r in b["holds_up"]]}
            for b in blocked.get("blockers", [])
        ],
    }


# ------------------------------------------------------------------ writing items

CREATE_KEYS = {"name", "kind", "note", "doc", "day", "tags", "blocked_by", "watch", "triaged"}
SINGLE_KEYS = {"name", "kind", "note", "doc", "day", "watch", "triaged"}
UPDATE_KEYS = SINGLE_KEYS | {
    "ref",
    "add_tags",
    "remove_tags",
    "add_blocked_by",
    "remove_blocked_by",
    "reopen",
    "seen",
    "note_edit",
    "note_append",
}


def _field(args: dict, key: str, current=None):
    """One single-valued field from the arguments, validated. Left out keeps the
    current value; null clears it."""
    if key not in args:
        return current
    value = args[key]
    if key == "name":
        if value is None:
            raise Refusal(errors.INVALID, "name cannot be cleared.")
        return _text(value, "name", NAME_MAX)
    if key == "kind":
        if value not in KINDS:
            raise Refusal(errors.INVALID, "kind must be task or external.")
        return value
    if key == "triaged":
        if not isinstance(value, bool):
            raise Refusal(errors.INVALID, "triaged must be true or false.")
        return value
    if value is None:
        return None
    if key == "day":
        return parse_day(value)
    return _text(value, key, NOTE_MAX if key == "note" else 500)


def _check_watch(kind: str, watch: str | None, item: dict | None = None) -> None:
    if watch is not None and kind != "external":
        raise Refusal(
            errors.WATCH_ON_TASK,
            "watch says how an external item gets checked, so it needs kind external. "
            "Set kind to external, or clear watch with null.",
            item=item,
        )


def _add_blockers(conn: psycopg.Connection, actor: Actor, item_id: int, refs: list) -> list[str]:
    """Add blockers one at a time, refusing a loop. Returns notes for the caller."""
    notes = []
    for ref in refs:
        blocker_id = parse_ref(ref)
        blocker = conn.execute(
            "SELECT id, name, outcome FROM item WHERE id = %s", (blocker_id,)
        ).fetchone()
        if blocker is None:
            raise Refusal(errors.NOT_FOUND, f"There is no item {ref_of(blocker_id)} to wait on.")
        loop = (
            blocker_id == item_id
            or conn.execute(
                """
            WITH RECURSIVE up(id) AS (
                SELECT blocker_id FROM item_blocker WHERE item_id = %(b)s
                UNION
                SELECT ib.blocker_id FROM item_blocker ib JOIN up ON ib.item_id = up.id
            ) SELECT 1 FROM up WHERE id = %(i)s
            """,
                {"b": blocker_id, "i": item_id},
            ).fetchone()
        )
        if loop:
            raise Refusal(
                errors.CYCLE,
                f"{ref_of(item_id)} cannot wait on {ref_of(blocker_id)}: "
                + (
                    "an item cannot wait on itself."
                    if blocker_id == item_id
                    else f"{ref_of(blocker_id)} already waits on {ref_of(item_id)}, directly or "
                    "through other items. Nothing was saved."
                ),
            )
        added = conn.execute(
            "INSERT INTO item_blocker (item_id, blocker_id, added_by) VALUES (%s, %s, %s) "
            "ON CONFLICT DO NOTHING",
            (item_id, blocker_id, actor.client),
        ).rowcount
        if not added:
            notes.append(f"Already waiting on {ref_of(blocker_id)}; nothing to add.")
        elif blocker["outcome"]:
            notes.append(
                f"{ref_of(blocker_id)} is already finished ({blocker['outcome']}), so "
                + (
                    "it does not hold this up."
                    if blocker["outcome"] == "done"
                    else "this is now flagged as needing a decision."
                )
            )
    return notes


def _add_tags(conn: psycopg.Connection, actor: Actor, item_id: int, tags: list[dict]) -> list[str]:
    notes = []
    for tag in tags:
        added = conn.execute(
            "INSERT INTO item_tag (item_id, tag_id, added_by) VALUES (%s, %s, %s) "
            "ON CONFLICT DO NOTHING",
            (item_id, tag["id"], actor.client),
        ).rowcount
        if not added:
            notes.append(f"Already tagged {tag['path']}; nothing to add.")
        elif tag["status"] == "pending":
            notes.append(f"{tag['path']} is waiting for approval; it comes off if rejected.")
    if tags:
        conn.execute(
            "UPDATE tag SET last_used_at = now() WHERE id = ANY(%s)", ([t["id"] for t in tags],)
        )
    return notes


def _saved(conn: psycopg.Connection, actor: Actor, item_id: int, notes: list[str]) -> dict:
    item = _full(conn, item_id)
    _record_reads(conn, actor, [(item_id, item["version"])])
    result: dict = {"item": item}
    if notes:
        result["notes"] = notes
    return result


def _expected_version(conn: psycopg.Connection, actor: Actor, item_id: int, seen) -> int | None:
    """The version the caller last saw: from the `seen` it sent, else from what
    its session is recorded as having read."""
    if seen is not None:
        version, _, _ = str(seen).partition(".")
        if not version.isdigit() or not hmac.compare_digest(
            str(seen), seen_token(conn, item_id, int(version))
        ):
            raise Refusal(
                errors.INVALID,
                f"That seen value was not issued for {ref_of(item_id)}. Copy seen exactly "
                "from your latest read of the item (view_item, or its search_items row).",
            )
        return int(version)
    if not actor.read_key:
        return None
    row = conn.execute(
        "SELECT version FROM session_read WHERE session_id = %s AND item_id = %s",
        (actor.read_key, item_id),
    ).fetchone()
    return row["version"] if row else None


def _check_version(conn: psycopg.Connection, actor: Actor, row: dict, seen) -> None:
    """You can't change what you haven't read, or what changed since you read it."""
    expected = _expected_version(conn, actor, row["id"], seen)
    if expected == row["version"]:
        return
    current = _full(conn, row["id"])
    shown = (row["id"], row["version"])
    ref = ref_of(row["id"])
    # A client with a session has now read it. One without must send the receipt.
    again = (
        "Its current state is attached and now counts as read: check it, then send "
        "the change again."
        if actor.read_key and seen is None
        else "Its current state is attached: check it, then send the change again with "
        f'seen: "{current["seen"]}".'
    )
    if expected is None:
        raise Refusal(
            errors.NOT_READ,
            f"{ref} has not been read here, so nothing was changed. {again}",
            item=current,
            seen=shown,
        )
    raise Refusal(
        errors.STALE_VERSION,
        f"{ref} changed since you read it (version {expected} then, {row['version']} now; "
        f"last changed by {row['updated_by']}). Nothing was changed. {again}",
        item=current,
        seen=shown,
    )


def _patch_note(conn: psycopg.Connection, row: dict, note: str | None, args: dict) -> str | None:
    """Apply note_edit and note_append to the note as it is now (the row is locked).

    Neither is version-checked. An edit names the exact text it replaces, and that
    text being there, once, is the proof the caller has read the part it is
    changing; so two agents ticking different lines of a checklist both succeed.
    An append cannot disturb anything already there.
    """
    edit, append = args.get("note_edit"), args.get("note_append")
    if edit is None and append is None:
        return note
    ref = ref_of(row["id"])
    if "note" in args:
        raise Refusal(
            errors.INVALID,
            "Send note to replace the whole note, or note_edit / note_append to change "
            "part of it, not both.",
        )
    if edit is not None:
        if not isinstance(edit, dict) or set(edit) != {"old", "new"}:
            raise Refusal(errors.INVALID, 'note_edit is {"old": "...", "new": "..."}.')
        old, new = edit["old"], edit["new"]
        if not isinstance(old, str) or not isinstance(new, str) or not old:
            raise Refusal(errors.INVALID, "note_edit needs old (not empty) and new, both text.")
        found = (note or "").count(old)
        seen = (row["id"], row["version"])
        if found == 0:
            raise Refusal(
                errors.STALE_VERSION,
                f"note_edit: that old text is not in {ref}'s note as it is now, so nothing "
                "was changed. The current note is attached; copy the text to replace "
                "from it exactly.",
                item=_full(conn, row["id"]),
                seen=seen,
            )
        if found > 1:
            raise Refusal(
                errors.INVALID,
                f"note_edit: that old text appears {found} times in {ref}'s note, so it is "
                "not clear which to change. Nothing was changed. Include more of the "
                "surrounding text so it matches once.",
                item=_full(conn, row["id"]),
                seen=seen,
            )
        note = note.replace(old, new)
    if append is not None:
        if not isinstance(append, str) or not append.strip():
            raise Refusal(errors.INVALID, "note_append must be text and cannot be blank.")
        note = f"{note.rstrip()}\n{append.strip()}" if note and note.strip() else append.strip()
    note = note.strip()
    if len(note) > NOTE_MAX:
        raise Refusal(
            errors.INVALID,
            f"That would make the note {len(note)} characters; notes hold up to {NOTE_MAX}. "
            "Put the long version in Notion and link it in doc.",
        )
    return note or None


def save_item(conn: psycopg.Connection, actor: Actor, args: dict) -> dict:
    """No ref creates; a ref updates that item. Fields left out are not touched."""
    if args.get("ref") is None:
        return _create(conn, actor, args)
    return _update(conn, actor, args)


def _create(conn: psycopg.Connection, actor: Actor, args: dict) -> dict:
    extra = set(args) - CREATE_KEYS - {"ref"}
    if extra:
        raise Refusal(
            errors.INVALID,
            f"Not used when creating: {', '.join(sorted(extra))}. To change an existing "
            "item, send its ref. On create, tags and blocked_by are plain lists.",
        )
    if "name" not in args:
        raise Refusal(errors.INVALID, "name is required when creating an item (no ref).")
    name = _field(args, "name")
    kind = _field(args, "kind", "task")
    watch = _field(args, "watch")
    _check_watch(kind, watch)
    triaged = _field(args, "triaged", True)
    tags = _resolve_tags(conn, _list(args.get("tags"), "tags"), "tags")
    item_id = conn.execute(
        "INSERT INTO item (name, kind, note, doc, day, watch, triaged, created_by, updated_by) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (
            name,
            kind,
            _field(args, "note"),
            _field(args, "doc"),
            _field(args, "day"),
            watch,
            triaged,
            actor.client,
            actor.client,
        ),
    ).fetchone()["id"]
    notes = _add_tags(conn, actor, item_id, tags)
    notes += _add_blockers(conn, actor, item_id, _list(args.get("blocked_by"), "blocked_by"))
    _notify(conn, "item.created", ref=ref_of(item_id), by=actor.client)
    return _saved(conn, actor, item_id, notes)


def _update(conn: psycopg.Connection, actor: Actor, args: dict) -> dict:
    item_id = parse_ref(args["ref"])
    extra = set(args) - UPDATE_KEYS
    if extra:
        hint = ""
        if extra & {"tags", "blocked_by"}:
            hint = (
                " On an existing item, lists change through add_tags, remove_tags, "
                "add_blocked_by and remove_blocked_by, so two agents' changes both survive."
            )
        raise Refusal(errors.INVALID, f"Not used when updating: {', '.join(sorted(extra))}.{hint}")
    row = conn.execute("SELECT * FROM item WHERE id = %s FOR UPDATE", (item_id,)).fetchone()
    if row is None:
        raise Refusal(errors.NOT_FOUND, f"There is no item {ref_of(item_id)}.")
    if row["archived_at"]:
        raise Refusal(
            errors.ARCHIVED,
            f"{ref_of(item_id)} was finished and has been archived; it can no longer "
            "be changed. Make a new item if the work is live again.",
            item=_full(conn, item_id),
        )
    reopen = args.get("reopen") is True
    if "reopen" in args and not isinstance(args["reopen"], bool):
        raise Refusal(errors.INVALID, "reopen must be true or false.")
    remove_blockers = [
        parse_ref(r) for r in _list(args.get("remove_blocked_by"), "remove_blocked_by")
    ]

    # Validate everything before the version check, so one refusal names the
    # real problem and nothing is half-applied.
    new = {key: _field(args, key, row[key]) for key in SINGLE_KEYS}
    new["note"] = _patch_note(conn, row, new["note"], args)
    _check_watch(new["kind"], new["watch"], _full(conn, item_id))
    add_tags = _resolve_tags(conn, _list(args.get("add_tags"), "add_tags"), "add_tags")
    remove_tags = [norm_tag(t) for t in _list(args.get("remove_tags"), "remove_tags")]

    if SINGLE_KEYS & set(args) or reopen or remove_blockers:
        _check_version(conn, actor, row, args.get("seen"))

    notes: list[str] = []
    changed = any(new[key] != row[key] for key in SINGLE_KEYS)
    outcome, done_at, evidence = row["outcome"], row["done_at"], row["evidence"]
    if reopen:
        if row["outcome"] is None:
            notes.append("Already open; nothing to reopen.")
        else:
            outcome = done_at = evidence = None
            changed = True
    conn.execute(
        "UPDATE item SET name = %s, kind = %s, note = %s, doc = %s, day = %s, watch = %s, "
        "triaged = %s, outcome = %s, done_at = %s, evidence = %s WHERE id = %s",
        (
            new["name"],
            new["kind"],
            new["note"],
            new["doc"],
            new["day"],
            new["watch"],
            new["triaged"],
            outcome,
            done_at,
            evidence,
            item_id,
        ),
    )

    before = conn.execute(
        "SELECT (SELECT count(*) FROM item_tag WHERE item_id = %(i)s) + "
        "(SELECT count(*) FROM item_blocker WHERE item_id = %(i)s) AS links",
        {"i": item_id},
    ).fetchone()["links"]
    notes += _add_tags(conn, actor, item_id, add_tags)
    removed_links = 0
    for path in remove_tags:
        gone = conn.execute(
            "DELETE FROM item_tag WHERE item_id = %s AND tag_id = (SELECT id FROM tag WHERE path = %s)",
            (item_id, path),
        ).rowcount
        removed_links += gone
        if not gone:
            notes.append(f"Was not tagged {path}; nothing to remove.")
    notes += _add_blockers(
        conn, actor, item_id, _list(args.get("add_blocked_by"), "add_blocked_by")
    )
    for blocker_id in remove_blockers:
        gone = conn.execute(
            "DELETE FROM item_blocker WHERE item_id = %s AND blocker_id = %s",
            (item_id, blocker_id),
        ).rowcount
        removed_links += gone
        if not gone:
            notes.append(f"Was not waiting on {ref_of(blocker_id)}; nothing to remove.")
    after = conn.execute(
        "SELECT (SELECT count(*) FROM item_tag WHERE item_id = %(i)s) + "
        "(SELECT count(*) FROM item_blocker WHERE item_id = %(i)s) AS links",
        {"i": item_id},
    ).fetchone()["links"]
    if changed or removed_links or after != before:
        conn.execute(
            "UPDATE item SET version = version + 1, updated_by = %s, updated_at = now() "
            "WHERE id = %s",
            (actor.client, item_id),
        )
        _notify(conn, "item.changed", ref=ref_of(item_id), by=actor.client)
    else:
        notes.append("Nothing changed.")
    return _saved(conn, actor, item_id, notes)


def finish_item(
    conn: psycopg.Connection,
    actor: Actor,
    ref: object,
    outcome: str = "done",
    evidence: object = None,
    seen: object = None,
) -> dict:
    """Finish an item as done or dropped, and say what that did to the items
    waiting on it: done frees them, dropped flags them for a decision."""
    item_id = parse_ref(ref)
    if outcome not in ("done", "dropped"):
        raise Refusal(errors.INVALID, "outcome must be done or dropped.")
    row = conn.execute("SELECT * FROM item WHERE id = %s FOR UPDATE", (item_id,)).fetchone()
    if row is None:
        raise Refusal(errors.NOT_FOUND, f"There is no item {ref_of(item_id)}.")
    name = ref_of(item_id)
    if row["outcome"]:
        raise Refusal(
            errors.ARCHIVED if row["archived_at"] else errors.INVALID,
            f"{name} was already finished as {row['outcome']} by {row['updated_by']}. "
            "To change that, reopen it with save_item (reopen: true), then finish it again.",
            item=_full(conn, item_id),
            seen=(item_id, row["version"]),
        )
    evidence = _text(evidence, "evidence", NOTE_MAX) if evidence is not None else None
    if row["kind"] == "external" and not evidence:
        raise Refusal(
            errors.EVIDENCE_REQUIRED,
            f"{name} is outside the owner's control, so finishing it needs evidence: say "
            'what was seen and where ("reply arrived in Gmail thread ...", "Cyrus said '
            'the wifi is back"). Time passing is not evidence. If it will never happen, '
            "finish it as dropped and say how you know.",
            item=_full(conn, item_id),
            seen=(item_id, row["version"]),
        )
    _check_version(conn, actor, row, seen)

    waiting = [
        r["item_id"]
        for r in conn.execute(
            "SELECT b.item_id FROM item_blocker b JOIN item x ON x.id = b.item_id "
            "WHERE b.blocker_id = %s AND x.outcome IS NULL ORDER BY b.item_id",
            (item_id,),
        )
    ]
    conn.execute(
        "UPDATE item SET outcome = %s, done_at = now(), evidence = %s, version = version + 1, "
        "updated_by = %s, updated_at = now() WHERE id = %s",
        (outcome, evidence, actor.client, item_id),
    )
    conn.execute(
        "UPDATE tag SET last_used_at = now() "
        "WHERE id IN (SELECT tag_id FROM item_tag WHERE item_id = %s)",
        (item_id,),
    )
    result = _saved(conn, actor, item_id, [])
    dependents = _rows(conn, waiting)
    if outcome == "done":
        result["unblocked"] = [r for r in dependents if not r["blocked"]]
        still = [r["ref"] for r in dependents if r["blocked"]]
        if still:
            result["still_blocked"] = still  # they wait on something else as well
    else:
        # Dropping never frees anything: each dependent now needs a decision.
        result["flagged"] = dependents
    _notify(
        conn,
        f"item.{outcome}",
        ref=name,
        by=actor.client,
        freed=[r["ref"] for r in result.get("unblocked", [])],
        flagged=[r["ref"] for r in result.get("flagged", [])],
    )
    return result


def comment_item(conn: psycopg.Connection, actor: Actor, ref: object, body: object) -> dict:
    """Append to an item's log. Never edited, never version-checked."""
    item_id = parse_ref(ref)
    body = _text(body, "body", COMMENT_MAX)
    row = conn.execute("SELECT id, archived_at FROM item WHERE id = %s", (item_id,)).fetchone()
    if row is None:
        raise Refusal(errors.NOT_FOUND, f"There is no item {ref_of(item_id)}.")
    if row["archived_at"]:
        raise Refusal(errors.ARCHIVED, f"{ref_of(item_id)} is archived and takes no comments.")
    comment = conn.execute(
        "INSERT INTO comment (item_id, body, author) VALUES (%s, %s, %s) "
        "RETURNING body, author, created_at",
        (item_id, body, actor.client),
    ).fetchone()
    _notify(conn, "item.commented", ref=ref_of(item_id), by=actor.client)
    return {
        "ref": ref_of(item_id),
        "comment": {
            "by": comment["author"],
            "at": _iso(comment["created_at"]),
            "body": comment["body"],
        },
    }


# ------------------------------------------------------------------ upkeep


def _notify(conn: psycopg.Connection, event: str, **fields) -> None:
    """Tell anyone listening on the `taisks` channel. Delivered on commit; refs and
    names of clients only, never item text."""
    payload = json.dumps({"event": event, **{k: v for k, v in fields.items() if v}})
    conn.execute("SELECT pg_notify('taisks', %s)", (payload,))


def sweep(conn: psycopg.Connection, archive_days: int = 30, read_days: int = 7) -> dict:
    """The background job: archive items finished long ago, forget old read
    records, and count what the gauges report."""
    archived = conn.execute(
        "UPDATE item SET archived_at = now() WHERE outcome IS NOT NULL AND archived_at IS NULL "
        "AND done_at < now() - make_interval(days => %s)",
        (archive_days,),
    ).rowcount
    forgotten = conn.execute(
        "DELETE FROM session_read WHERE read_at < now() - make_interval(days => %s)", (read_days,)
    ).rowcount
    counts = conn.execute(
        "SELECT (SELECT count(*) FROM item WHERE outcome IS NULL) AS open_items, "
        "(SELECT count(*) FROM item WHERE outcome IS NULL AND NOT triaged) AS untriaged_items, "
        "(SELECT count(*) FROM tag WHERE status = 'pending') AS pending_tags"
    ).fetchone()
    return {"archived": archived, "reads_forgotten": forgotten, **counts}
