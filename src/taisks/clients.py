"""Per-client tokens. taisks stores a hash; the token itself is shown once, when made.

    uv run python -m taisks.clients add claude-code --write
    uv run python -m taisks.clients revoke claude-code
    uv run python -m taisks.clients list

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
        else:
            for row in conn.execute("SELECT * FROM client ORDER BY name"):
                state = (
                    "revoked" if row["revoked_at"] else ("write" if row["can_write"] else "read")
                )
                print(f"{row['name']:24} {state}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
