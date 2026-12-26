from datetime import timedelta

import pytest

from taisks import errors, store
from taisks.errors import Refusal


def refused(code, fn, *args, **kwargs) -> Refusal:
    with pytest.raises(Refusal) as caught:
        fn(*args, **kwargs)
    assert caught.value.code == code, caught.value.message
    return caught.value


def make(conn, actor, **fields) -> dict:
    return store.save_item(conn, actor, fields)["item"]


def refs(result) -> list[str]:
    return [row["ref"] for row in result["items"]]


# ---------------------------------------------------------------- vocabulary


def test_create_and_view(conn, duet):
    item = make(conn, duet, name="Email Dr. Lee", tags=["Email", "research/lab/widget"])
    assert item["ref"] == "T-1" and item["version"] == 1
    assert item["tags"] == ["email", "research/lab/widget"]  # case does not matter
    assert item["created_by"] == "duet"
    assert item["tag_docs"] == [{"tag": "research/lab", "doc": "https://notion.example/repro"}]
    assert store.view_item(conn, duet, "t-1")["comments"] == []


def test_unknown_tag_is_refused_with_close_matches(conn, duet):
    refusal = refused(errors.UNKNOWN_TAG, make, conn, duet, name="x", tags=["widgets"])
    assert "research/lab/widget" in [s["path"] for s in refusal.suggestions]
    conn.rollback()
    assert store.search_items(conn, duet)["items"] == []  # nothing was saved


def test_tag_queries_include_everything_under_a_tag(conn, duet):
    make(conn, duet, name="a", tags=["email", "research/lab/widget"])
    make(conn, duet, name="b", tags=["research"])
    make(conn, duet, name="c", tags=["email", "homelab"])
    make(conn, duet, name="d")
    assert refs(store.search_items(conn, duet, tags_all=["research"])) == ["T-1", "T-2"]
    assert refs(store.search_items(conn, duet, tags_all=["email", "research/lab"])) == ["T-1"]
    assert refs(store.search_items(conn, duet, tags_any=["homelab", "research/lab"])) == [
        "T-1",
        "T-3",
    ]
    refused(errors.UNKNOWN_TAG, store.search_items, conn, duet, tags_all=["nope"])


def test_propose_tag_rules(conn, duet):
    refused(errors.TAG_EXISTS, store.propose_tag, conn, duet, "Email", "n", "r")
    refused(errors.FLAT_PARENT, store.propose_tag, conn, duet, "email/lab", "n", "r")
    refused(errors.MISSING_PARENT, store.propose_tag, conn, duet, "dev/taisks", "n", "r")
    refused(errors.INVALID, store.propose_tag, conn, duet, "Bad Tag!", "n", "r")
    made = store.propose_tag(conn, duet, "research/lab/widgets", "the paper", "need it")
    assert made["tag"]["status"] == "pending"
    assert "research/lab/widget" in [n["path"] for n in made["near"]]
    # Pending tags don't block capture.
    item = make(conn, duet, name="x", tags=["research/lab/widgets"])
    assert item["pending_tags"] == ["research/lab/widgets"]


def test_reject_takes_the_tag_off_and_untriages(conn, duet):
    store.propose_tag(conn, duet, "dev", "code projects", "r")
    store.propose_tag(conn, duet, "dev/taisks", "this server", "r")
    make(conn, duet, name="x", tags=["dev/taisks", "email"])
    assert store.decide_tag(conn, "dev/taisks", True, by="owner", via="cli")["result"] == (
        "parent_pending"
    )
    done = store.decide_tag(conn, "dev", False, by="owner", via="cli")
    assert done["result"] == "rejected" and done["also"] == ["dev/taisks"]
    assert done["untriaged"] == ["T-1"]
    item = store.view_item(conn, duet, "T-1")
    assert item["tags"] == ["email"] and item["triaged"] is False and item["version"] == 2
    assert store.decide_tag(conn, "dev", False, by="owner", via="tap")["result"] == "gone"
    # It can be proposed again, and the answer says it was turned down before.
    assert "rejected_before" in store.propose_tag(conn, duet, "dev", "code", "again")


def test_approve(conn, duet):
    store.propose_tag(conn, duet, "dev", "code projects", "r")
    assert store.decide_tag(conn, "dev", True, by="owner", via="tap")["result"] == "approved"
    assert store.decide_tag(conn, "dev", True, by="owner", via="tap")["result"] == "repeat"
    tags = {t["path"]: t for t in store.list_tags(conn)["tags"]}
    assert tags["dev"]["status"] == "approved" and tags["email"]["flat"] is True


def test_dormant_tags_are_hidden_but_a_used_child_keeps_its_parent(conn, duet):
    conn.execute("UPDATE tag SET created_at = now() - interval '90 days'")
    make(conn, duet, name="x", tags=["research/lab/widget"])
    listed = store.list_tags(conn)
    paths = [t["path"] for t in listed["tags"]]
    assert paths == ["research", "research/lab", "research/lab/widget"]
    assert listed["tags"][0]["open_items"] == 1 and listed["dormant_hidden"] == 2
    assert len(store.list_tags(conn, None, True)["tags"]) == 5
    assert [t["path"] for t in store.list_tags(conn, None, True, "homelab")["tags"]] == ["homelab"]


# ---------------------------------------------------------------- versions


def test_cannot_change_what_you_have_not_read(conn, duet, code):
    make(conn, duet, name="Email Dr. Lee")
    refusal = refused(errors.NOT_READ, store.save_item, conn, code, {"ref": "T-1", "day": "today"})
    assert refusal.item["name"] == "Email Dr. Lee" and refusal.seen == (1, 1)
    # `call` records the refusal as a read, so the same call now works.
    store._record_reads(conn, code, [refusal.seen])
    saved = store.save_item(conn, code, {"ref": "T-1", "day": "today"})["item"]
    assert saved["day"] == store.today().isoformat() and saved["updated_by"] == "claude-code"


def test_stale_write_bounces_with_the_current_state(conn, duet, code):
    make(conn, duet, name="Email Dr. Lee")
    store.view_item(conn, code, "T-1")
    store.save_item(conn, duet, {"ref": "T-1", "note": "she is away until Jan 4"})
    refusal = refused(
        errors.STALE_VERSION, store.save_item, conn, code, {"ref": "T-1", "name": "y"}
    )
    assert refusal.item["note"] == "she is away until Jan 4" and "duet" in refusal.message
    refused(errors.STALE_VERSION, store.finish_item, conn, code, "T-1")
    # The receipt from the refusal overrides what the session is recorded as having read.
    store.save_item(conn, code, {"ref": "T-1", "name": "y", "seen": refusal.item["seen"]})


def test_add_only_changes_and_comments_need_no_read(conn, duet, code):
    make(conn, duet, name="a")
    make(conn, duet, name="b")
    saved = store.save_item(
        conn, code, {"ref": "T-1", "add_tags": ["homelab"], "add_blocked_by": ["T-2"]}
    )
    assert saved["item"]["tags"] == ["homelab"] and saved["item"]["blocked"] is True
    store.comment_item(conn, code, "T-1", "looked into it")
    # Removing a tag that is not there is a no-op, reported.
    again = store.save_item(
        conn, code, {"ref": "T-1", "remove_tags": ["email"], "add_tags": ["homelab"]}
    )
    assert len(again["notes"]) == 3 and again["item"]["version"] == saved["item"]["version"]
    # Removing a blocker is version-checked; this session has read it by saving it.
    store.save_item(conn, code, {"ref": "T-1", "remove_blocked_by": ["T-2"]})
    refused(errors.NOT_READ, store.save_item, conn, duet.__class__("gemini", "s-g"),
            {"ref": "T-1", "remove_blocked_by": ["T-2"]})  # fmt: skip


def test_a_client_with_no_session_sends_back_what_it_saw(conn, duet):
    """Claude Code speaks the stateless MCP protocol: no session id at all."""
    cc = store.Actor("claude-code")
    seen = make(conn, cc, name="a")["seen"]
    assert seen == store.search_items(conn, cc)["items"][0]["seen"]
    refusal = refused(errors.NOT_READ, store.save_item, conn, cc, {"ref": "T-1", "name": "b"})
    assert f'seen: "{seen}"' in refusal.message  # told exactly what to send
    store.save_item(conn, cc, {"ref": "T-1", "name": "b", "seen": seen})

    # The old receipt is now stale, and says so; the refusal hands over the new one.
    refusal = refused(errors.STALE_VERSION, store.finish_item, conn, cc, "T-1", "done", None, seen)
    assert refusal.item["seen"] != seen and refusal.item["seen"] in refusal.message
    # A receipt cannot be made up, or borrowed from another item.
    refused(errors.INVALID, store.save_item, conn, cc, {"ref": "T-1", "name": "c", "seen": "2"})
    refused(errors.INVALID, store.finish_item, conn, cc, "T-1", "done", None, "2.deadbeef")
    other = make(conn, cc, name="other")["seen"]
    refused(errors.INVALID, store.save_item, conn, cc, {"ref": "T-1", "name": "c", "seen": other})
    store.finish_item(conn, cc, "T-1", seen=refusal.item["seen"])
    # Adding to a list still needs nothing.
    store.save_item(conn, cc, {"ref": "T-2", "add_tags": ["homelab"]})


def test_null_clears_and_left_out_keeps(conn, duet):
    make(conn, duet, name="a", note="n", day="2027-01-05", doc="https://x")
    item = store.save_item(conn, duet, {"ref": "T-1", "note": None})["item"]
    assert item["note"] is None and item["day"] == "2027-01-05" and item["doc"] == "https://x"
    refused(errors.INVALID, store.save_item, conn, duet, {"ref": "T-1", "name": None})
    refused(errors.INVALID, store.save_item, conn, duet, {"ref": "T-1", "tags": ["email"]})
    refused(errors.INVALID, store.save_item, conn, duet, {"ref": "T-1", "note": "x" * 2001})
    refused(errors.NOT_FOUND, store.view_item, conn, duet, "T-99")


# ---------------------------------------------------------------- blocking


def test_watch_needs_an_external_item(conn, duet):
    refused(errors.WATCH_ON_TASK, make, conn, duet, name="a", watch="from:lee")
    make(conn, duet, name="Dr. Lee replies", kind="external", watch="from:lee")
    refused(errors.WATCH_ON_TASK, store.save_item, conn, duet, {"ref": "T-1", "kind": "task"})
    store.save_item(conn, duet, {"ref": "T-1", "kind": "task", "watch": None})


def test_blocking_loops_are_refused(conn, duet):
    for name in "abc":
        make(conn, duet, name=name)
    store.save_item(conn, duet, {"ref": "T-1", "add_blocked_by": ["T-2"]})
    store.save_item(conn, duet, {"ref": "T-2", "add_blocked_by": ["T-3"]})
    refused(errors.CYCLE, store.save_item, conn, duet, {"ref": "T-3", "add_blocked_by": ["T-1"]})
    refused(errors.CYCLE, store.save_item, conn, duet, {"ref": "T-1", "add_blocked_by": ["T-1"]})
    refused(errors.NOT_FOUND, make, conn, duet, name="d", blocked_by=["T-99"])


def test_no_closure_without_evidence(conn, duet):
    make(conn, duet, name="wifi is back", kind="external")
    refused(errors.EVIDENCE_REQUIRED, store.finish_item, conn, duet, "T-1")
    refused(errors.EVIDENCE_REQUIRED, store.finish_item, conn, duet, "T-1", "dropped")
    done = store.finish_item(conn, duet, "T-1", evidence="Cyrus said so in chat")
    assert done["item"]["outcome"] == "done" and done["item"]["evidence"]
    refused(errors.INVALID, store.finish_item, conn, duet, "T-1")


def test_done_frees_dependents_and_dropped_flags_them(conn, duet):
    make(conn, duet, name="wifi is back", kind="external")
    make(conn, duet, name="Dr. Lee replies", kind="external")
    make(conn, duet, name="reflash the switch", blocked_by=["T-1"], day="today")
    make(conn, duet, name="send her the draft", blocked_by=["T-1", "T-2"], day="today")
    assert refs(store.search_items(conn, duet, view="today")) == []
    blocked = store.search_items(conn, duet, view="blocked")
    assert blocked["blockers"][0] == {
        "ref": "T-1", "name": "wifi is back", "state": "open", "holds_up": ["T-3", "T-4"],
    }  # fmt: skip

    done = store.finish_item(conn, duet, "T-1", evidence="speed test ran")
    assert [r["ref"] for r in done["unblocked"]] == ["T-3"] and done["still_blocked"] == ["T-4"]
    assert refs(store.search_items(conn, duet, view="today")) == ["T-3"]

    dropped = store.finish_item(conn, duet, "T-2", "dropped", "bounced: address closed")
    assert [r["ref"] for r in dropped["flagged"]] == ["T-4"]
    assert refs(store.search_items(conn, duet, view="today")) == ["T-3"]  # not freed
    assert refs(store.search_items(conn, duet, view="ask_about")) == ["T-4"]
    assert "needs_decision" in store.view_item(conn, duet, "T-4")
    # The decision: go ahead without it.
    store.save_item(conn, duet, {"ref": "T-4", "remove_blocked_by": ["T-2"]})
    assert refs(store.search_items(conn, duet, view="today")) == ["T-3", "T-4"]

    # Reopening a blocker blocks its dependents again.
    store.save_item(conn, duet, {"ref": "T-1", "reopen": True})
    assert refs(store.search_items(conn, duet, view="today")) == []


# ---------------------------------------------------------------- views


def test_views(conn, duet):
    soon = (store.today() + timedelta(days=3)).isoformat()
    make(conn, duet, name="past", day="-P2D")
    make(conn, duet, name="someday")
    make(conn, duet, name="later", day="P3D")
    make(conn, duet, name="reply", kind="external", day="today")
    make(conn, duet, name="captured", triaged=False)
    assert refs(store.search_items(conn, duet, view="today")) == ["T-1"]
    assert refs(store.search_items(conn, duet, view="ask_about")) == ["T-4"]
    assert refs(store.search_items(conn, duet, view="anytime")) == ["T-2", "T-5"]
    upcoming = store.search_items(conn, duet, view="upcoming")
    assert refs(upcoming) == ["T-3"] and upcoming["items"][0]["day"] == soon
    assert refs(store.search_items(conn, duet, view="untriaged")) == ["T-5"]
    assert refs(store.search_items(conn, duet, day_to="today")) == ["T-1", "T-4"]
    assert refs(store.search_items(conn, duet, text="LATE")) == ["T-3"]
    store.finish_item(conn, duet, "T-1")
    assert "T-1" not in refs(store.search_items(conn, duet))
    assert "T-1" in refs(store.search_items(conn, duet, include_done=True))
    refused(errors.INVALID, store.search_items, conn, duet, view="someday")


def test_pages(conn, duet):
    for n in range(5):
        make(conn, duet, name=f"item {n}", day="today" if n == 4 else None)
    first = store.search_items(conn, duet, limit=2)
    assert refs(first) == ["T-5", "T-1"]  # scheduled first, then oldest first
    second = store.search_items(conn, duet, limit=2, cursor=first["next_cursor"])
    third = store.search_items(conn, duet, limit=2, cursor=second["next_cursor"])
    assert refs(second) + refs(third) == ["T-2", "T-3", "T-4"] and "next_cursor" not in third
    refused(errors.INVALID, store.search_items, conn, duet, cursor="garbage")


def test_comments_are_a_log(conn, duet, code):
    make(conn, duet, name="a")
    for n in range(22):
        store.comment_item(conn, code if n % 2 else duet, "T-1", f"note {n}")
    item = store.view_item(conn, duet, "T-1")
    assert len(item["comments"]) == 20 and item["has_older_comments"] is True
    assert item["comments"][-1] == item["comments"][-1] | {"by": "claude-code", "body": "note 21"}
    assert item["version"] == 1  # a comment does not change the item


def test_sweep_archives_old_finished_items(conn, duet):
    make(conn, duet, name="old")
    make(conn, duet, name="recent")
    store.finish_item(conn, duet, "T-1")
    store.finish_item(conn, duet, "T-2")
    conn.execute("UPDATE item SET done_at = now() - interval '31 days' WHERE id = 1")
    counts = store.sweep(conn)
    assert counts["archived"] == 1 and counts["open_items"] == 0
    assert refs(store.search_items(conn, duet, include_done=True)) == ["T-2"]
    assert "archived_at" in store.view_item(conn, duet, "T-1")
    refused(errors.ARCHIVED, store.save_item, conn, duet, {"ref": "T-1", "reopen": True})
    store.save_item(conn, duet, {"ref": "T-2", "reopen": True})


def test_nesting_under_an_activity_tag_points_at_the_tag_itself(conn, duet):
    refusal = refused(errors.UNKNOWN_TAG, make, conn, duet, name="x", tags=["email/lab"])
    assert "activity tag" in refusal.message and refusal.suggestions[0]["path"] == "email"


def test_glance(conn, duet):
    make(conn, duet, name="wifi is back", kind="external", day="today")
    make(conn, duet, name="reflash the switch", blocked_by=["T-1"], day="today", note="secret")
    make(conn, duet, name="email the lab", day="today", tags=["email"])
    seen = store.glance(conn)
    assert [i["ref"] for i in seen["today"]] == ["T-3"] and seen["today"][0]["tags"] == ["email"]
    assert [i["ref"] for i in seen["ask_about"]] == ["T-1"]
    assert seen["blocked"] == [
        {
            "ref": "T-1",
            "name": "wifi is back",
            "state": "open",
            "holds_up": [{"ref": "T-2", "name": "reflash the switch"}],
        }
    ]
    assert "secret" not in str(seen) and "seen" not in seen["today"][0]


def test_two_writers_racing_on_one_read(dsn, conn, duet, code):
    """Both read version 1 and write at the same moment: exactly one wins, and the
    other is told the item changed. The row lock decides, not luck."""
    import threading

    import psycopg
    from psycopg.rows import dict_row

    seen = make(conn, duet, name="contested")["seen"]
    conn.commit()
    results: list[str] = []
    gate = threading.Barrier(2)

    def write(actor, name):
        with psycopg.connect(dsn, row_factory=dict_row) as other:
            gate.wait()
            try:
                store.save_item(other, actor, {"ref": "T-1", "name": name, "seen": seen})
                results.append("saved")
            except Refusal as refusal:
                other.rollback()
                results.append(refusal.code)

    threads = [
        threading.Thread(target=write, args=(duet, "duet's name")),
        threading.Thread(target=write, args=(code, "code's name")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == ["saved", errors.STALE_VERSION]
    assert store.view_item(conn, duet, "T-1")["version"] == 2


def test_two_agents_tick_different_lines_of_one_checklist(conn, duet, code):
    make(conn, duet, name="trip", note="- [ ] book the room\n- [ ] email the host")
    # Neither has to send seen, and the second edit lands on the first one's result.
    stateless = store.Actor("claude-code")
    tick_room = {"old": "- [ ] book the room", "new": "- [x] book the room"}
    store.save_item(conn, stateless, {"ref": "T-1", "note_edit": tick_room})
    saved = store.save_item(
        conn,
        code,
        {
            "ref": "T-1",
            "note_edit": {"old": "[ ] email", "new": "[x] email"},
            "note_append": "- [ ] pack",
        },
    )["item"]
    assert saved["note"] == "- [x] book the room\n- [x] email the host\n- [ ] pack"
    assert saved["version"] == 3 and saved["updated_by"] == "claude-code"

    # The text is no longer there: refused, with the note as it now is.
    refusal = refused(
        errors.STALE_VERSION, store.save_item, conn, duet, {"ref": "T-1", "note_edit": tick_room}
    )
    assert "- [x] book the room" in refusal.item["note"]
    # Matching more than once is refused too.
    refusal = refused(
        errors.INVALID,
        store.save_item,
        conn,
        duet,
        {"ref": "T-1", "note_edit": {"old": "[x]", "new": "[ ]"}},
    )
    assert "2 times" in refusal.message
    refused(
        errors.INVALID, store.save_item, conn, duet, {"ref": "T-1", "note": "x", "note_append": "y"}
    )
    refused(errors.INVALID, store.save_item, conn, duet, {"ref": "T-1", "note_append": "y" * 2000})
    refused(errors.INVALID, store.save_item, conn, duet, {"ref": "T-1", "note_edit": {"old": "x"}})
    refused(errors.INVALID, make, conn, duet, name="new", note_append="x")
    # Appending to an item with no note starts one; a field change beside it is still checked.
    make(conn, duet, name="bare")
    assert store.save_item(conn, stateless, {"ref": "T-2", "note_append": "- [ ] first"})["item"][
        "note"
    ] == ("- [ ] first")
    refused(
        errors.NOT_READ,
        store.save_item,
        conn,
        stateless,
        {"ref": "T-2", "note_append": "x", "day": "today"},
    )
