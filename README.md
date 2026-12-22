# taisks

A self-hosted to-do server with an MCP front door, so several agents can read and write the same to-dos. Items are tagged from a controlled vocabulary that only its owner can extend, every write is attributed to the client that made it, and a write based on a stale read is refused.

The design lives in Notion under Homelab, "Task server: design spec". Where that page is silent, [Taskaid's docs](https://taskaid.ai/docs) are the reference; where the two disagree, the spec wins.

## Status

Scaffold only. Nothing is built yet.

## Related repos

- [rtfc](../rtfc): the Discord approval bot. New tags are approved through it (`docs/CONTRACT.md` there is the caller's guide).
- [infra](../infra): Flux manifests. taisks deploys to the `taisks` namespace with the `components/otel` telemetry contract; its database is the CNPG cluster `taisks-db`.

## Development

```sh
docker compose up -d     # Postgres 19 on localhost:54330
uv sync
uv run pytest
uv run ruff check .
```
