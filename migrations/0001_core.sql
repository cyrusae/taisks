-- taisks core schema (Notion: Homelab > "Task server: design spec").
--
-- Tags are the durable part: a controlled vocabulary only the owner extends.
-- Items come and go. Nothing an agent can call deletes a row.

-- The vocabulary. A path is lowercase and slash-separated; a query for a tag
-- includes everything under it.
CREATE TABLE tag (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    path          text NOT NULL UNIQUE
                  CHECK (path ~ '^[a-z0-9][a-z0-9-]*(/[a-z0-9][a-z0-9-]*)*$'),
    note          text,                       -- one-line scope note: what belongs here
    doc           text,                       -- where the real docs are (a Notion page, a repo)
    status        text NOT NULL DEFAULT 'pending' CHECK (status IN ('approved', 'pending')),
    -- An activity tag (email, write): nothing nests under it. Topics nest; activities
    -- are combined with a topic tag instead.
    flat          boolean NOT NULL DEFAULT false,
    created_by    text NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    -- Bumped when the tag is put on an item and when an item carrying it is finished.
    -- Dormancy is computed from this; it is never stored as a state.
    last_used_at  timestamptz
);
CREATE INDEX tag_path_prefix_idx ON tag (path text_pattern_ops);

CREATE TABLE item (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,   -- the ref is 'T-' || id
    name         text NOT NULL CHECK (length(name) BETWEEN 1 AND 500),
    kind         text NOT NULL DEFAULT 'task' CHECK (kind IN ('task', 'external')),
    note         text,
    doc          text,
    -- False for quick-captured items, and for items that lost a rejected tag.
    triaged      boolean NOT NULL DEFAULT true,
    -- The day the owner means to do it (for an external item, the check-back day).
    -- Not a deadline: a past day changes nothing.
    day          date,
    watch        text,                        -- external items only: how the check happens
    outcome      text CHECK (outcome IN ('done', 'dropped')),
    done_at      timestamptz,
    evidence     text,                        -- what was seen; required for external items
    archived_at  timestamptz,                 -- set by the sweep, 30 days after finishing
    version      integer NOT NULL DEFAULT 1,  -- increments on every change
    created_by   text NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_by   text NOT NULL,
    updated_at   timestamptz NOT NULL DEFAULT now(),
    CHECK ((outcome IS NULL) = (done_at IS NULL)),
    CHECK (watch IS NULL OR kind = 'external'),
    CHECK (archived_at IS NULL OR outcome IS NOT NULL)
);
CREATE INDEX item_open_day_idx ON item (day, id) WHERE outcome IS NULL;
CREATE INDEX item_done_idx ON item (done_at) WHERE outcome IS NOT NULL AND archived_at IS NULL;

CREATE TABLE item_tag (
    item_id   bigint NOT NULL REFERENCES item (id),
    tag_id    bigint NOT NULL REFERENCES tag (id),
    added_by  text NOT NULL,
    added_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (item_id, tag_id)
);
CREATE INDEX item_tag_tag_idx ON item_tag (tag_id);

-- item waits on blocker. Blocking is always between items.
CREATE TABLE item_blocker (
    item_id     bigint NOT NULL REFERENCES item (id),
    blocker_id  bigint NOT NULL REFERENCES item (id),
    added_by    text NOT NULL,
    added_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (item_id, blocker_id),
    CHECK (item_id <> blocker_id)
);
CREATE INDEX item_blocker_blocker_idx ON item_blocker (blocker_id);

-- Append-only: no route edits or deletes one.
CREATE TABLE comment (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    item_id     bigint NOT NULL REFERENCES item (id),
    body        text NOT NULL CHECK (length(body) BETWEEN 1 AND 5000),
    author      text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX comment_item_idx ON comment (item_id, id);

-- The version of each item a session last saw. A version-checked write uses it
-- as the implicit if_version, so agents never type a version.
CREATE TABLE session_read (
    session_id  text NOT NULL,                -- '<client>:<MCP session id>'
    item_id     bigint NOT NULL REFERENCES item (id),
    version     integer NOT NULL,
    read_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (session_id, item_id)
);
CREATE INDEX session_read_age_idx ON session_read (read_at);

-- One row per ask to the owner about a new tag. The tag itself sits in `tag` as
-- pending meanwhile; a rejected tag's row is deleted and this is what remains.
CREATE TABLE tag_proposal (
    id            text PRIMARY KEY,           -- travels in the card's buttons
    path          text NOT NULL,
    note          text,
    doc           text,
    reason        text NOT NULL,              -- agent-written; shown as such
    example_item  bigint REFERENCES item (id),
    proposed_by   text NOT NULL,
    content_hash  text NOT NULL,              -- what the owner was looking at
    status        text NOT NULL DEFAULT 'pending'
                  CHECK (status IN ('pending', 'approved', 'rejected')),
    created_at    timestamptz NOT NULL DEFAULT now(),
    decided_at    timestamptz,
    decided_by    text,
    decided_via   text,                       -- 'tap' or 'cli'
    channel_id    text,                       -- where the approval bot posted it
    message_id    text,
    thread_id     text,
    -- The status the card last showed. When it differs from `status` (a decision
    -- made from the CLI, or one that followed from another tag's), the sweep
    -- brings the card up to date.
    card_status   text
);
CREATE INDEX tag_proposal_path_idx ON tag_proposal (path);

-- Agents and tools that may connect. Each has its own token; only its hash is
-- stored. The name is what gets stamped on everything the client writes.
CREATE TABLE client (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name        text NOT NULL UNIQUE,
    token_hash  text NOT NULL UNIQUE,
    can_write   boolean NOT NULL DEFAULT false,
    created_at  timestamptz NOT NULL DEFAULT now(),
    revoked_at  timestamptz
);

-- Blocking, derived. A blocker finished as done stops blocking. One finished as
-- dropped keeps its dependents out of the way and flags them: someone has to
-- decide, by removing the blocker or replanning.
CREATE VIEW item_state AS
SELECT i.*,
       EXISTS (SELECT 1 FROM item_blocker b JOIN item x ON x.id = b.blocker_id
               WHERE b.item_id = i.id AND x.outcome IS DISTINCT FROM 'done') AS blocked,
       EXISTS (SELECT 1 FROM item_blocker b JOIN item x ON x.id = b.blocker_id
               WHERE b.item_id = i.id AND x.outcome = 'dropped') AS blocker_dropped
FROM item i;
