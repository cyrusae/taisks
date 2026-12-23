"""Per-client tokens. taisks stores a hash; the token itself is shown once, when made.

    uv run python -m taisks.clients add claude-code --write
    uv run python -m taisks.clients revoke claude-code
    uv run python -m taisks.clients list

Connections made by signing in over OAuth (taisks.oauth) are managed here too:

    uv run python -m taisks.clients connections
    uv run python -m taisks.clients allow conn-1a2b3c4d5e6f7a8b [--read-only]
    uv run python -m taisks.clients deny conn-1a2b3c4d5e6f7a8b
    uv run python -m taisks.clients disconnect conn-1a2b3c4d5e6f7a8b

`allow` and `deny` answer a waiting sign-in without the approval bot. Check the
code against the browser's waiting page first, as you would on a card.

The name is what gets stamped on everything the client writes (created_by,
updated_by, comment authors), so pick the name you want to read there.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import secrets
from dataclasses import dataclass

import psycopg

from taisks import db


@dataclass(frozen=True)
class Client:
    name: str
    can_write: bool


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def add(conn: psycopg.Connection, name: str, can_write: bool) -> str:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", name):
        raise ValueError("A client name is 1-40 characters of a-z, 0-9 and -.")
    token = "taisks_" + secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO client (name, token_hash, can_write) VALUES (%s, %s, %s)",
        (name, _hash(token), can_write),
    )
    conn.commit()
    return token


def revoke(conn: psycopg.Connection, name: str) -> bool:
    done = conn.execute(
        "UPDATE client SET revoked_at = now() WHERE name = %s AND revoked_at IS NULL", (name,)
    ).rowcount
    conn.commit()
    return bool(done)


def lookup(conn: psycopg.Connection, token: str) -> Client | None:
    row = conn.execute(
        "SELECT name, can_write FROM client WHERE token_hash = %s AND revoked_at IS NULL",
        (_hash(token),),
    ).fetchone()
    return Client(row["name"], row["can_write"]) if row else None


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Manage client tokens.")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add")
    a.add_argument("name")
    a.add_argument("--write", action="store_true", help="may create and change items")
    sub.add_parser("revoke").add_argument("name")
    sub.add_parser("list")
    sub.add_parser("connections")
    allow = sub.add_parser("allow")
    allow.add_argument("id")
    allow.add_argument("--read-only", action="store_true")
    sub.add_parser("deny").add_argument("id")
    sub.add_parser("disconnect").add_argument("id")
    args = p.parse_args(argv)
    with db.connect() as conn:
        db.migrate(conn)
        if args.cmd == "add":
            try:
                token = add(conn, args.name, args.write)
            except (ValueError, psycopg.errors.UniqueViolation) as error:
                print(f"Not added: {error}")
                return 1
            print(f"Token for {args.name} (shown once):\n{token}")
        elif args.cmd == "revoke":
            print("revoked" if revoke(conn, args.name) else "no such active client")
        elif args.cmd == "list":
            for row in conn.execute("SELECT * FROM client ORDER BY name"):
                state = (
                    "revoked" if row["revoked_at"] else ("write" if row["can_write"] else "read")
                )
                print(f"{row['name']:24} {state}")
        else:
            from taisks import oauth  # here, so the token commands need nothing from it

            if args.cmd == "connections":
                oauth.expire(conn)
                rows = conn.execute(
                    "SELECT * FROM oauth_grant WHERE status IN ('pending', 'approved') "
                    "ORDER BY created_at"
                ).fetchall()
                for row in rows:
                    access = "write" if row["can_write"] else "read"
                    state = (
                        f"waiting, code {row['confirm']}" if row["status"] == "pending" else access
                    )
                    print(
                        f"{row['id']}  {row['actor']:20} {state:22} {row['created_at']:%Y-%m-%d %H:%M}"
                    )
                if not rows:
                    print("No connections.")
            elif args.cmd in ("allow", "deny"):
                action = (
                    "deny" if args.cmd == "deny" else ("read_only" if args.read_only else "approve")
                )
                done = oauth.decide(conn, args.id, action)
                changed = "" if done["changed"] else " (already; nothing changed)"
                print(f"{args.id}: {done['status']}{changed}")
            else:
                gone = oauth.disconnect(conn, args.id)
                print(
                    f"{gone['actor']} disconnected; its tokens stop working within 30 seconds."
                    if gone
                    else "No such live connection."
                )
            conn.commit()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
