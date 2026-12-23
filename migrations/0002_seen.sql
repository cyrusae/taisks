-- Read receipts for clients that have no session.
--
-- MCP protocol 2026-07-28 is stateless: a client such as Claude Code sends no
-- session id, so the server cannot remember what a conversation has read. Every
-- item a tool returns therefore carries a `seen` value, '<version>.<mac>', and a
-- version-checked write from a session-less client sends it back. The mac is
-- keyed with the secret below, so a `seen` can only come from a real read: an
-- agent cannot make one up, and an old one is recognisably old.
--
-- This is not a security boundary (clients are already authenticated); it keeps
-- a model from inventing a version.
CREATE TABLE setting (
    key    text PRIMARY KEY,
    value  text NOT NULL
);
INSERT INTO setting (key, value)
VALUES ('seen_secret', replace(gen_random_uuid()::text || gen_random_uuid()::text, '-', ''));
