"""The one shape every refusal has: a code, a plain message, the item's current
state where relevant, and suggestions."""

from __future__ import annotations

# From the spec.
UNKNOWN_TAG = "unknown_tag"
STALE_VERSION = "stale_version"
NOT_READ = "not_read"
CYCLE = "cycle"
EVIDENCE_REQUIRED = "evidence_required"
WATCH_ON_TASK = "watch_on_task"
NOT_FOUND = "not_found"
TAG_EXISTS = "tag_exists"
# Added while building: the spec's list has no code for these.
INVALID = "invalid"  # an argument is missing, malformed or contradicts another
ARCHIVED = "archived"  # the item was finished long enough ago to be archived
MISSING_PARENT = "missing_parent"  # a/b proposed before a exists
FLAT_PARENT = "flat_parent"  # a proposal under an activity tag
FORBIDDEN = "forbidden"  # a read-only client called a writing tool


class Refusal(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        item: dict | None = None,
        suggestions: list | None = None,
        seen: tuple[int, int] | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.item = item
        self.suggestions = suggestions
        # (item id, version) the caller has now been shown. Recorded as a read
        # even though the write was refused, so the retry needs no other call.
        self.seen = seen

    def as_dict(self) -> dict:
        body: dict = {"code": self.code, "message": self.message}
        if self.item is not None:
            body["item"] = self.item
        if self.suggestions:
            body["suggestions"] = self.suggestions
        return {"error": body}
