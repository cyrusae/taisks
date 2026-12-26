"""The eight tools as agents see them: names, descriptions and argument schemas,
and the dispatch from a tool call to a store function.

The descriptions are the interface. An agent that has read nothing else should
be able to use the store correctly from them.
"""

from __future__ import annotations

from taisks import errors, store
from taisks.errors import Refusal
from taisks.store import Actor

INSTRUCTIONS = """\
taisks holds Cyrus's to-dos, shared by every agent he connects. Items are \
ephemeral; anything worth keeping lives in Notion and items link to it.

- One item per thing he would actually do ("email Dr. Lee", not "emails"). Capture \
beats completeness: an item with a gap in it is fine.
- Tags come from a controlled vocabulary (list_tags). An item usually carries one \
activity tag (email, write, read, ...) and one topic tag (research/..., homelab/..., \
dev/...). Activity tags are flat; combine, never nest. A tag you need that does not \
exist goes through propose_tag, which Cyrus approves; expect that to be rare.
- Something outside his control that other work waits on (a reply, the wifi) is its \
own item with kind external, and the waiting item lists it in blocked_by.
- Read before you change. Every item you are shown carries a seen value; send it \
back as seen when you change a field, remove a blocker or finish the item. The change \
is refused if the item has changed since, and the refusal carries the current state \
and its seen, so merge and retry.
- Finishing is finish_item, not an edit. Finishing an external item needs evidence \
of what was actually seen.
- Nothing can be deleted. To retire an item, finish it as dropped.
- day is the day he means to do it, not a deadline. Use "today"/"tomorrow"/"P3D" \
if you are unsure of his date; search results include today's date in his time zone.
"""

_REF = {"type": "string", "description": "The item's ref, such as T-45."}
_TAGS = {"type": "array", "items": {"type": "string"}}
_REFS = {"type": "array", "items": {"type": "string"}}
_DAY = "YYYY-MM-DD, or relative to today in Cyrus's time zone: today, tomorrow, P3D, P2W."
_SEEN = {
    "type": "string",
    "description": "The seen value from your latest read of this item (view_item, its "
    "search_items row, or the item returned by your last save). Proves which version "
    "you are changing. Copy it exactly; never write one yourself.",
}


def _nullable(kind: str, description: str) -> dict:
    return {"type": [kind, "null"], "description": description}


TOOLS: list[dict] = [
    {
        "name": "search_items",
        "read_only": True,
        "description": (
            "Find items. Returns compact rows (ref, name, kind, tags, day, blocked, "
            "seen), never notes: use view_item for one item in full. A bare call "
            "returns every open item. Filters combine with AND. A row's seen value is "
            "what you send back to change that item."
        ),
        "schema": {
            "view": {
                "type": "string",
                "enum": list(store.VIEWS),
                "description": (
                    "A preset over open items. today: his own tasks, unblocked, scheduled "
                    "today or earlier. ask_about: external items whose check-back day has "
                    "come, plus items whose blocker was dropped and need a decision. "
                    "anytime: unblocked with no day. upcoming: scheduled after today. "
                    "blocked: waiting on something, with what is holding each up. "
                    "untriaged: quick captures nobody has sorted yet."
                ),
            },
            "tags_all": {
                **_TAGS,
                "description": "Items carrying every one of these tags. A tag includes "
                'everything under it: ["email", "research/lab"] finds the lab emails.',
            },
            "tags_any": {**_TAGS, "description": "Items carrying at least one of these tags."},
            "kind": {"type": "string", "enum": list(store.KINDS)},
            "day_from": {"type": "string", "description": "Scheduled on or after. " + _DAY},
            "day_to": {
                "type": "string",
                "description": "Scheduled on or before. Items with no day never match a "
                "day filter.",
            },
            "text": {
                "type": "string",
                "description": "Every word must appear in the name or note, in any order.",
            },
            "include_done": {
                "type": "boolean",
                "description": "Also return finished items that are not yet archived. "
                "Default false.",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": store.PAGE_MAX,
                "description": f"Rows per page. Default {store.PAGE_DEFAULT}.",
            },
            "cursor": {
                "type": "string",
                "description": "next_cursor from the previous page, with the same filters.",
            },
        },
    },
    {
        "name": "view_item",
        "read_only": True,
        "description": (
            "Read one item in full: its note, tags, what it waits on and what waits on "
            "it, the docs its tags point at, who last changed it, and its latest "
            "comments (oldest first). Counts as reading the item."
        ),
        "schema": {"ref": _REF},
        "required": ["ref"],
    },
    {
        "name": "list_tags",
        "read_only": True,
        "description": (
            "The tag vocabulary, most recently used first: path, status (approved or "
            "pending), a scope note saying what belongs under it, its doc, and how many "
            "open items carry it. Read the scope notes to choose. Tags with nothing open "
            "for about two months are hidden unless include_dormant is true; they still "
            "exist and using one brings it back."
        ),
        "schema": {
            "include_dormant": {"type": "boolean", "description": "Default false."},
            "under": {
                "type": "string",
                "description": "Only this tag and what is under it, such as research.",
            },
        },
    },
    {
        "name": "save_item",
        "description": (
            "Create an item (no ref) or change one (with ref). Fields you leave out are "
            "not touched; null clears a field. Returns the item as it now is, plus notes "
            "about anything that did nothing.\n"
            "Creating: name is required; tags and blocked_by are plain lists.\n"
            "Changing: lists change through add_tags, remove_tags, add_blocked_by and "
            "remove_blocked_by, so another agent's additions survive yours. Changing a "
            "field or removing a blocker needs seen: the value from your latest read of "
            "the item. Without it, or if the item changed since, the call is refused "
            "with the current state and its seen attached. Adding tags or blockers, "
            "and changing part of the note with note_edit or note_append, need no "
            "seen.\n"
            "Refused, with nothing saved: a tag that is not in the vocabulary (close "
            "matches are listed), a blocking loop, watch on a task.\n"
            "To finish an item use finish_item. To add to its history use comment_item."
        ),
        "schema": {
            "ref": {**_REF, "description": "Leave out to create. With a ref, changes that item."},
            "name": {
                "type": "string",
                "description": "One line naming the thing to do, at the size he would do "
                "it. The day goes in day, the detail in note.",
            },
            "kind": {
                "type": "string",
                "enum": list(store.KINDS),
                "description": "task: his to do (default). external: something the world "
                "does (a reply arrives, the wifi comes back) that other items wait on.",
            },
            "note": _nullable(
                "string",
                f"Short Markdown, up to {store.NOTE_MAX} characters. Sub-steps go here as "
                "a checklist. Anything long belongs in Notion, linked in doc.",
            ),
            "doc": _nullable(
                "string",
                "Link to this item's own docs (a Notion page, a repo), when more specific "
                "than its tags' docs.",
            ),
            "day": _nullable(
                "string",
                "The day he means to do it; for an external item, the day to check back. "
                "Not a deadline. " + _DAY,
            ),
            "watch": _nullable(
                "string",
                "External items only: how the check happens. Something an agent can check "
                '(a Gmail search like "from:lee", a thread link) or "ask Cyrus".',
            ),
            "triaged": {
                "type": "boolean",
                "description": "False marks a quick capture nobody has sorted. Set true "
                "once it has the right name, tags and day. An item may rightly have no tags.",
            },
            "tags": {**_TAGS, "description": "Create only. Paths from list_tags."},
            "blocked_by": {**_REFS, "description": "Create only. Refs of items this waits on."},
            "note_edit": {
                "type": "object",
                "properties": {"old": {"type": "string"}, "new": {"type": "string"}},
                "required": ["old", "new"],
                "additionalProperties": False,
                "description": "Change only. Replace one piece of the note: old is the "
                "exact text there now and must appear once; new replaces it. The way to "
                'tick a checklist line: {"old": "- [ ] book the room", "new": "- [x] book '
                'the room"}. Needs no seen. Not together with note.',
            },
            "note_append": {
                "type": "string",
                "description": "Change only. Add text on a new line at the end of the "
                "note, such as another checklist step. Needs no seen. Not together with "
                "note. For progress and findings, use comment_item instead.",
            },
            "add_tags": {**_TAGS, "description": "Change only."},
            "remove_tags": {**_TAGS, "description": "Change only."},
            "add_blocked_by": {**_REFS, "description": "Change only."},
            "remove_blocked_by": {**_REFS, "description": "Change only. Version-checked."},
            "reopen": {
                "type": "boolean",
                "description": "Change only. True reopens a finished item (not an archived one).",
            },
            "seen": _SEEN,
        },
    },
    {
        "name": "finish_item",
        "description": (
            "Finish an item. done: it happened; items waiting only on it become "
            "unblocked and are returned. dropped: it will not happen; items waiting on "
            "it are NOT freed but flagged as needing a decision, and are returned so you "
            "can bring them to Cyrus or replan. An external item needs evidence: what "
            "was seen, and where. Needs seen: the value from your latest read of the item."
        ),
        "schema": {
            "ref": _REF,
            "outcome": {
                "type": "string",
                "enum": ["done", "dropped"],
                "description": "Default done.",
            },
            "evidence": {
                "type": "string",
                "description": "Required for external items; optional otherwise. What "
                'was observed: "reply arrived in Gmail thread ...", "Cyrus said so in '
                'chat". "It has been a week" is not evidence.',
            },
            "seen": _SEEN,
        },
        "required": ["ref"],
    },
    {
        "name": "comment_item",
        "description": (
            "Add a dated, attributed comment to an item's log. Comments are append-only: "
            "nobody can edit or remove one, so they are the safe place for progress, "
            "findings and hand-offs between agents. The note describes the item; "
            "comments are its history. No read needed first."
        ),
        "schema": {
            "ref": _REF,
            "body": {
                "type": "string",
                "description": f"Markdown, up to {store.COMMENT_MAX} characters.",
            },
        },
        "required": ["ref", "body"],
    },
    {
        "name": "propose_tag",
        "description": (
            "Ask Cyrus to add a tag to the vocabulary. Rare: check list_tags (with "
            "include_dormant) first, and prefer an existing tag. The tag is created as "
            "pending and can be used on items at once; if he rejects it, it comes off "
            "them and they return to untriaged. Refused if the tag exists, if its "
            "parent does not exist yet (propose the parent first), or if it would nest "
            "under an activity tag such as email (put both tags on the item instead). "
            "Machines and people are not tags; they go in item names."
        ),
        "schema": {
            "path": {
                "type": "string",
                "description": "Lowercase, / between levels: research/lab/paper-d.",
            },
            "note": {
                "type": "string",
                "description": "One line saying what belongs under this tag. Other "
                "agents choose tags by reading this.",
            },
            "reason": {
                "type": "string",
                "description": "Why the vocabulary needs it now and no existing tag "
                "fits. Shown to Cyrus as agent-written.",
            },
            "doc": {
                "type": "string",
                "description": "Where this tag's real docs live, if anywhere.",
            },
            "example_ref": {**_REF, "description": "An item that would carry it."},
        },
        "required": ["path", "note", "reason"],
    },
]

WRITING = {t["name"] for t in TOOLS if not t.get("read_only")}
_BY_NAME = {t["name"]: t for t in TOOLS}


def input_schema(tool: dict) -> dict:
    return {
        "type": "object",
        "properties": tool["schema"],
        "required": tool.get("required", []),
        "additionalProperties": False,
    }


def _check_args(tool: dict, args: dict) -> None:
    unknown = set(args) - set(tool["schema"])
    if unknown:
        raise Refusal(
            errors.INVALID,
            f"{tool['name']} has no argument named {', '.join(sorted(unknown))}. "
            f"It takes: {', '.join(tool['schema'])}.",
        )
    missing = [key for key in tool.get("required", []) if args.get(key) is None]
    if missing:
        raise Refusal(errors.INVALID, f"{tool['name']} needs {', '.join(missing)}.")


def ref_in(args: dict) -> str | None:
    """The ref a call is about, for the span. Never anything else from the call."""
    ref = args.get("ref")
    return str(ref)[:24] if ref is not None else None


def dispatch(conn, actor: Actor, name: str, args: dict) -> dict:
    """Run one tool call inside the caller's transaction."""
    tool = _BY_NAME.get(name)
    if tool is None:
        raise Refusal(errors.INVALID, f"There is no tool named {name!r}.")
    _check_args(tool, args)
    if name in WRITING and not actor.can_write:
        raise Refusal(
            errors.FORBIDDEN,
            f"{actor.client} is connected read-only and cannot use {name}.",
        )
    if name == "search_items":
        return store.search_items(conn, actor, **{k: v for k, v in args.items() if v is not None})
    if name == "view_item":
        return store.view_item(conn, actor, args["ref"])
    if name == "list_tags":
        return store.list_tags(
            conn, actor, bool(args.get("include_dormant")), args.get("under") or None
        )
    if name == "save_item":
        return store.save_item(conn, actor, args)
    if name == "finish_item":
        return store.finish_item(
            conn,
            actor,
            args["ref"],
            args.get("outcome") or "done",
            args.get("evidence"),
            args.get("seen"),
        )
    if name == "comment_item":
        return store.comment_item(conn, actor, args["ref"], args["body"])
    return store.propose_tag(
        conn,
        actor,
        args["path"],
        args["note"],
        args["reason"],
        args.get("doc"),
        args.get("example_ref"),
    )
