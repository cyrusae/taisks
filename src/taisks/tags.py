"""The owner's side of the vocabulary. No tool reaches any of this.

    uv run python -m taisks.tags list [--all]
    uv run python -m taisks.tags pending
    uv run python -m taisks.tags add research/lab/paper-d --note "..." [--doc URL] [--flat]
    uv run python -m taisks.tags approve research/lab/paper-d
    uv run python -m taisks.tags reject research/lab/paper-d
    uv run python -m taisks.tags load seed.toml

`load` reads a TOML file of [[tag]] tables (path, note, doc, flat) and adds each
as approved, in file order, so parents must come before children. Tags already
there are left alone. See seed.example.toml.
"""

from __future__ import annotations

import argparse
import tomllib
from pathlib import Path

import psycopg

from taisks import db, store
from taisks.errors import Refusal


def load(conn: psycopg.Connection, path: Path) -> tuple[list[str], list[str]]:
    """Returns (added, skipped). One transaction: a bad entry adds nothing."""
    entries = tomllib.loads(path.read_text(encoding="utf-8")).get("tag", [])
    added, skipped = [], []
    for entry in entries:
        tag = store.norm_tag(entry["path"])
        if conn.execute("SELECT 1 FROM tag WHERE path = %s", (tag,)).fetchone():
            skipped.append(tag)
            continue
        store.add_tag(
            conn,
            tag,
            note=entry.get("note"),
            doc=entry.get("doc"),
            flat=bool(entry.get("flat", False)),
        )
        added.append(tag)
    return added, skipped


def _decide(conn: psycopg.Connection, path: str, approve: bool) -> str:
    done = store.decide_tag(conn, path, approve, by="owner", via="cli")
    result = done["result"]
    if result == "approved":
        return f"{done['path']} is in the vocabulary."
    if result == "rejected":
        text = f"{done['path']} rejected."
        if done["also"]:
            text += f" Pending tags under it went too: {', '.join(done['also'])}."
        if done["untriaged"]:
            text += f" Back in untriaged: {', '.join(done['untriaged'])}."
        return text
    return {
        "gone": f"There is no tag {done['path']}.",
        "repeat": f"{done['path']} was already approved.",
        "already_approved": f"{done['path']} is approved; an approved tag cannot be rejected.",
        "parent_pending": f"Approve its parent {done.get('parent')} first.",
        "has_approved_children": "Not rejected: approved tags sit under it: "
        + ", ".join(done.get("children", [])),
    }[result]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Manage the tag vocabulary (owner only).")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list").add_argument("--all", action="store_true", help="include dormant")
    sub.add_parser("pending")
    a = sub.add_parser("add")
    a.add_argument("path")
    a.add_argument("--note")
    a.add_argument("--doc")
    a.add_argument("--flat", action="store_true", help="an activity tag: nothing nests under it")
    sub.add_parser("approve").add_argument("path")
    sub.add_parser("reject").add_argument("path")
    sub.add_parser("load").add_argument("file", type=Path)
    args = p.parse_args(argv)

    with db.connect() as conn:
        db.migrate(conn)
        try:
            if args.cmd == "list":
                for tag in store.list_tags(conn, None, args.all)["tags"]:
                    marks = "".join(
                        [
                            " (pending)" if tag["status"] == "pending" else "",
                            " (flat)" if tag.get("flat") else "",
                            " (dormant)" if tag.get("dormant") else "",
                        ]
                    )
                    print(
                        f"{tag['path']:36} {tag['open_items']:>3} open{marks}  {tag['note'] or ''}"
                    )
            elif args.cmd == "pending":
                rows = conn.execute(
                    "SELECT * FROM tag_proposal WHERE status = 'pending' ORDER BY created_at"
                ).fetchall()
                for row in rows:
                    sent = "card posted" if row["message_id"] else "no card"
                    print(f"{row['path']}  (from {row['proposed_by']}, {sent})")
                    print(f"    scope: {row['note']}\n    why:   {row['reason']}")
                if not rows:
                    print("Nothing waiting.")
            elif args.cmd == "add":
                tag = store.add_tag(conn, args.path, note=args.note, doc=args.doc, flat=args.flat)
                print(f"{tag['path']} added.")
            elif args.cmd in ("approve", "reject"):
                print(_decide(conn, args.path, args.cmd == "approve"))
            else:
                added, skipped = load(conn, args.file)
                print(f"Added {len(added)}; left {len(skipped)} that were already there.")
        except Refusal as refusal:
            conn.rollback()
            print(f"Not done: {refusal.message}")
            return 1
        conn.commit()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
