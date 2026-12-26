# taisks

A self-hosted to-do server with an MCP front door, so several agents can read and write the same to-dos. Items are tagged from a controlled vocabulary that only its owner can extend, every write is attributed to the client that made it, and a write based on a stale read is refused.

The design lives in Notion under Homelab, "Task server: design spec", with the starting vocabulary on its subpage "Seed tags for taisks". Where those are silent, [Taskaid's docs](https://taskaid.ai/docs) are the reference; where they disagree, the spec wins. This README covers what the code does and where it had to pick an answer the pages leave open.

## Status

A prototype that runs locally and in a container. It has not run on the cluster.

| | State |
| --- | --- |
| Schema, the seven tools, version tracking, blocking, tag rules | Written, with tests against a real Postgres (`uv run pytest`) |
| Claude Code as a client | Driven headless against a local server: filing, tagging from the vocabulary, changing and finishing all worked |
| MCP over streamable HTTP | Tested end to end with the MCP SDK's own client, including from the built image |
| Tag approvals through [rtfc](../rtfc) | Caller side written and tested against a stand-in bot. The card validates against rtfc's contract models and renders with rtfc's code. Not run against a live bot: rtfc needs a `[callers.taisks]` entry first |
| Telemetry | Spans and metrics confirmed with the console exporter in the container. Nothing has reached Alloy, Tempo or Prometheus |
| Deployment | Dev manifests and a Skaffold config exist and are unrun. They expect the `taisks-db` CloudNativePG Cluster, which does not exist yet |
| OAuth sign-in | Written and tested locally, including with the MCP SDK's own OAuth client (discovery, registration, PKCE, refresh). Not tried with claude.ai: that needs the public route |
| Glance view | `GET /glance.json` serves the data; nothing renders it yet |
| Not built | The public route itself, Discord quick capture and notifications, a page or widget for the glance view, connecting Duet |

## What it does

**Items** are one thing to do each, with a `kind`: `task` (the owner's) or `external` (the world's: a reply arrives, the wifi comes back). An item has an optional note, doc link, scheduled `day`, tags, and a list of items it waits on.

**Tags** are slash-separated paths (`research/lab/paper-a`). A query for a tag includes everything under it. Tags come in two kinds. Topic tags nest. Activity tags (`email`, `write`) are flat: nothing nests under them, and an item carries an activity tag and a topic tag together. An item can only carry a tag that is in the vocabulary, and only the owner adds to the vocabulary.

**The tools:**

| Tool | Does |
| --- | --- |
| `search_items` | Compact rows by view (`today`, `ask_about`, `anytime`, `upcoming`, `blocked`, `untriaged`), `tags_all`, `tags_any`, kind, day range and text. Paginated |
| `view_item` | One item in full, with both directions of blocking, the docs its tags point at, and its latest comments |
| `list_tags` | The vocabulary with scope notes, most recently used first; dormant tags hidden unless asked for |
| `save_item` | Create (no `ref`) or change (with `ref`). Left out keeps a field; `null` clears it. Lists change through `add_*` and `remove_*`; part of a note through `note_edit` and `note_append` |
| `finish_item` | Finish as `done` or `dropped`, and report what that freed or flagged |
| `comment_item` | Append to an item's log. Never edited |
| `propose_tag` | Ask the owner for a new tag. It is usable at once and comes off its items if rejected |

Nothing deletes. The spec says "eight tools" and lists these seven.

**Refusals** all have one shape, returned as a tool error:

```json
{"error": {"code": "stale_version", "message": "…", "item": {…}, "suggestions": […]}}
```

`item` is the item's current state, where there is one. Codes from the spec: `unknown_tag`, `stale_version`, `not_read`, `cycle`, `evidence_required`, `watch_on_task`, `not_found`, `tag_exists`. Added while building: `invalid` (a missing or malformed argument), `archived`, `missing_parent`, `flat_parent`, `forbidden` (a read-only client called a writing tool).

### Versions

Every item has a version that goes up on each change. Changing a field, removing a blocker and finishing are checked: the caller must show it has seen the current version. Adding tags or blockers, commenting and creating are never checked.

There are two ways to show it, because clients differ:

- **A read receipt.** Every item a tool returns carries `seen`, such as `3.590f5d4c`: the version and a keyed hash of it. The caller sends it back as `seen` on a checked write. A receipt can only come from a real read, so a model cannot invent one, and one for an older version is refused as stale.
- **Session memory.** When the client has an MCP session (an `Mcp-Session-Id` header), the server also records every item that session was shown, and a checked write with no `seen` uses that record. Records older than a week are forgotten.

The spec designed only the second. It does not work for Claude Code, which speaks MCP protocol 2026-07-28: that version is stateless and sends no session id, so there is nothing to key a memory on (tested 2026-12-22 with Claude Code 2.1.357). The receipt works for every client. It replaces the spec's `if_version`.

A caller that has not seen the item gets `not_read`; one that saw an older version gets `stale_version`. Both carry the current state and its `seen`, so one more call succeeds if the agent still means it. In practice an agent in a long conversation sends the `seen` from its earlier read, which is exactly the check wanted: tested with a resumed Claude Code conversation (no refusal) and a fresh one (refused once, then through).

### Changing part of a note

Sub-steps live in the note as a Markdown checklist, so the commonest note change is ticking one line. Two arguments do that without resending the note:

- `note_edit: {"old": "- [ ] book the room", "new": "- [x] book the room"}` replaces one piece of text. `old` must appear exactly once in the note as it is now.
- `note_append` adds a line at the end.

Neither needs `seen`. The `old` text being there, once, shows the caller has read the part it is changing, so two agents ticking different lines both succeed. If `old` is gone the call is refused as `stale_version` with the current note attached; if it appears more than once, as `invalid`. Sending `note` replaces the whole note and is version-checked like any field.

### Blocking

Blocking is always between items. An item is blocked while anything it waits on is not `done`. When a blocker is finished as `done`, `finish_item` returns the items that are now free. When it is finished as `dropped`, its dependents stay out of Today and are flagged `blocker_dropped`: they appear in `ask_about` until someone removes the dropped blocker or replans. A save that would make a loop is refused.

Finishing an `external` item needs `evidence`: what was seen, and where.

### Choices the spec leaves open

- **`today` holds tasks only.** External items whose check-back day has come are in `ask_about`, not in both.
- **`triaged` defaults to true** on `save_item`: an agent filing an item deliberately has looked at it. Quick capture, when it exists, sets it false. An item that loses a rejected tag goes back to false.
- **Tag paths are lowercase.** Any case is accepted on input and stored lowercase, so `Email` and `email` are one tag.
- **A tag counts as used when anything under it is**, so a parent does not go dormant ahead of its children.
- **A parent must exist before a child is proposed**, and must be approved before the child is. Rejecting a pending tag rejects the pending tags under it.
- **`day` takes relative values** (`today`, `tomorrow`, `P3D`, `P2W`) as well as dates, because an agent often does not know the owner's date. Search results include today's date in the owner's time zone.
- **Notes hold 2,000 characters.** The spec says to keep them short; the refusal says to put the long version in Notion.
- **Results are ordered** scheduled first, earliest day first, then unscheduled, oldest first.
- **Archived items** (finished more than 30 days ago) drop out of every search, can still be read by ref, and cannot be reopened.
- **Changes are announced** with `pg_notify` on the channel `taisks` (event name, refs and client names; never item text), for the Discord side to listen to later.

## Clients and attribution

Every request to `/mcp` needs a bearer token, and the name stamped on what the call writes (`created_by`, `updated_by`, comment authors) comes from that credential. Nothing a model says about itself is used. There are two kinds of credential.

### Signing in over OAuth

For clients that reach taisks over the public endpoint (claude.ai, the phone app, Duet). There is no password and no login page: you approve each connection on a card from the approval bot.

1. The client finds the sign-in endpoints from the `401` it gets, and registers itself. Registering gives access to nothing.
2. It opens your browser at `/authorize`. taisks posts a card and shows the browser a waiting page with a four-digit code.
3. The card shows the same code, the name the connection will write as, and where the browser will be sent back to. If the codes match and you started this sign-in, tap **Approve**, **Read only** or **Deny**.
4. The waiting page returns the browser to the client, which swaps a one-time code for tokens.

The check code is what ties the card to the browser in front of you. A sign-in someone else started produces a card too, but its code will not match anything you are looking at.

- **Name.** A connection writes as the client's registered name, lowercased with hyphens: "Claude Code" becomes `claude-code`. The name is the client's own claim, which is why the card shows it as *client says*; approving the card is what accepts it.
- **Scopes.** `read` and `write`. Read only grants `read` whatever the client asked for.
- **Lifetimes.** A card can be answered for 10 minutes. Access tokens last an hour, refresh tokens 90 days, and each refresh replaces both.
- **Limits.** At most three sign-ins wait at once, because each one pings you.
- **`TAISKS_PUBLIC_URL`** must be the address clients use (`https://…`, no trailing slash); the sign-in metadata is built from it.

```sh
uv run python -m taisks.clients connections                 # waiting and live
uv run python -m taisks.clients disconnect conn-1a2b…       # tokens stop within 30 seconds
uv run python -m taisks.clients allow conn-1a2b… [--read-only]   # answer without the bot
uv run python -m taisks.clients deny conn-1a2b…
```

### Client tokens

For anything inside the cluster or on your own machine, where a browser sign-in is more trouble than it is worth.

```sh
uv run python -m taisks.clients add claude-code --write   # prints the token once
uv run python -m taisks.clients add glance                # read-only
uv run python -m taisks.clients list
uv run python -m taisks.clients revoke claude-code        # takes effect within 30 seconds
```

### The glance view

`GET /glance.json` with any valid token returns Today, Ask about and what is holding things up, in one read, for a dashboard or widget. Names, tags and days only; never notes. Give the display a read-only client token.

## The vocabulary (owner only)

No tool reaches any of this.

```sh
uv run python -m taisks.tags load seed.toml     # add a file of tags as approved
uv run python -m taisks.tags list [--all]
uv run python -m taisks.tags pending            # proposals waiting for you
uv run python -m taisks.tags approve dev/newthing
uv run python -m taisks.tags reject dev/newthing
uv run python -m taisks.tags add fun/chess --note "Games and study." [--doc URL] [--flat]
```

`seed.toml` is git-ignored, because a real vocabulary says a lot about its owner. `seed.example.toml` shows the format.

### Approvals through rtfc

With `TAISKS_BOT_URL` and `TAISKS_BOT_TOKEN` set, `propose_tag` posts a card through the approval bot, and the bot delivers your tap to `POST /approvals/taps`. The card shows the proposal exactly as it will be stored, its parent, any close matches, an example item, and the agent's reason last, labelled as agent-written. Approve and Reject are the only buttons.

- If the bot is down, the tag is still created as pending, and the sweep posts the card within a minute of the bot coming back.
- A tap on a card for an older version, or a second tap, changes nothing.
- A decision made from the command line, or one that follows from rejecting a parent, is written onto the card by the sweep.

rtfc's side, in its config and secrets:

```toml
[callers.taisks]
channel = 0                                   # or omit to use the fallback channel
tap_url = "http://taisks.taisks.svc:8000/approvals/taps"
token_env = "RTFC_TOKEN_TAISKS"               # = TAISKS_BOT_TOKEN here
tap_token_env = "RTFC_TAP_TOKEN_TAISKS"       # = TAISKS_TAP_TOKEN here
```

## Development

```sh
docker compose up -d             # Postgres 19 on localhost:54330
uv sync
uv run pytest                    # makes and uses its own taisks_test database
uv run ruff check . && uv run ruff format --check .

uv run python -m taisks.tags load seed.toml
uv run python -m taisks.clients add claude-code --write
uv run --env-file .env uvicorn taisks.app:create_app --factory --port 8000
```

The server applies migrations when it starts. To use it from Claude Code, copy `.mcp.json.example` to `.mcp.json` (git-ignored) and export `TAISKS_TOKEN`.

Settings are environment variables; `.env.example` lists them all.

### Layout

```
migrations/         plain SQL, applied in name order
src/taisks/
  store.py          everything the tools do, as functions over a connection
  tools.py          tool names, descriptions and schemas; dispatch to the store
  app.py            the service: /mcp, client auth, /approvals/taps, probes, the sweep
  approvals.py      the tag-approval card, taps, and keeping cards current
  oauth.py          sign-in by approval card: attempts, codes, tokens
  bot.py            HTTP client for rtfc
  clients.py        client tokens (CLI)
  tags.py           the owner's vocabulary commands (CLI)
  telemetry.py      every OpenTelemetry call: spans, metrics, JSON logs
  errors.py         refusal codes and their one shape
  db.py             connection, pool, migrations
k8s/                dev manifests for taisks-dev, and the alert rules
```

### On the cluster

`skaffold dev` works as in belt and rtfc (same builder and registry; belt's README has the one-time setup). It needs, in `taisks-dev`:

1. The `taisks-db` CloudNativePG Cluster, which generates the `taisks-db-app` Secret the Deployment reads its connection string from.
2. Optionally the `taisks-secrets` Secret (`k8s/secret.example.yaml`) for the approval bot.

Run one replica only: MCP sessions are held in memory. The Service has no Ingress. When a public route is added it must expose `/mcp`, `/authorize`, `/token`, `/register`, `/revoke`, `/oauth/wait/` and `/.well-known/`, and must not expose `/approvals/taps`, which is for the bot alone.

Commands that need the database run in the pod: `kubectl -n taisks-dev exec deploy/taisks -- python -m taisks.tags pending`.

## Telemetry

The image starts under `opentelemetry-instrument`. Traces and metrics go to `OTEL_EXPORTER_OTLP_ENDPOINT`; logs stay on stdout as JSON with `level`, `trace_id` and `span_id`.

A tool call is one trace: `POST /mcp`, the SDK's `tools/call <name>`, then `taisks.tool <name>` with the client, the item's ref and how the call ended, then one span per query. Item text (names, notes, comments, evidence) never goes on a span, a metric or a log line.

| Metric in Prometheus | Meaning |
| --- | --- |
| `taisks_tool_calls_total{tool,client,outcome}` | Tool calls; `outcome` is `ok` or a refusal code |
| `taisks_tool_duration_seconds` | Time handling a call |
| `taisks_sweep_last_success_seconds` | When the once-a-minute sweep last finished; the liveness signal |
| `taisks_items_open`, `taisks_items_untriaged`, `taisks_tags_pending` | Counts taken by the sweep |
| `taisks_taps_total{result}` | Taps from the approval bot |
| `taisks_auth_rejected_total` | Requests with no valid token |

`k8s/prometheusrule.yaml` has the alerts: the sweep stopped, nothing reporting, a tag waiting a day, repeated bad tokens.
