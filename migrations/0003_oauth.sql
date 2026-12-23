-- OAuth 2.1 sign-in for clients that connect over the public endpoint
-- (claude.ai, the phone app, Duet). The owner approves each connection on a
-- card from the approval bot; there is no password and no login page.

-- A client that registered itself (RFC 7591). Anyone can register; a
-- registration alone gives access to nothing.
CREATE TABLE oauth_client (
    client_id   text PRIMARY KEY,
    name        text,                         -- what the client calls itself
    info        jsonb NOT NULL,               -- the registration, as the client sent it
    created_at  timestamptz NOT NULL DEFAULT now()
);

-- One attempt to connect, and, once approved, the connection itself. Tokens
-- hang off it, so revoking the grant disconnects the client.
CREATE TABLE oauth_grant (
    id             text PRIMARY KEY,          -- travels in the card's buttons
    wait_key       text NOT NULL UNIQUE,      -- in the URL of the browser that asked
    client_id      text NOT NULL REFERENCES oauth_client (client_id),
    -- The name stamped on what this connection writes: the client's own name,
    -- normalised, which the owner saw on the card and approved.
    actor          text NOT NULL,
    -- Shown on the waiting page and on the card. Matching them is how the owner
    -- knows the card is for the sign-in in front of them and not someone else's.
    confirm        text NOT NULL,
    redirect_uri   text NOT NULL,
    redirect_uri_explicit boolean NOT NULL,
    code_challenge text NOT NULL,
    state          text,
    scopes         text[] NOT NULL,
    resource       text,
    status         text NOT NULL DEFAULT 'pending'
                   CHECK (status IN ('pending', 'approved', 'denied', 'expired', 'revoked')),
    can_write      boolean NOT NULL DEFAULT false,
    content_hash   text NOT NULL,
    channel_id     text,
    message_id     text,
    code_hash      text UNIQUE,               -- the authorization code, once handed out
    code_expires_at timestamptz,
    code_used      boolean NOT NULL DEFAULT false,
    created_at     timestamptz NOT NULL DEFAULT now(),
    expires_at     timestamptz NOT NULL,      -- an unanswered attempt ends here
    decided_at     timestamptz
);
CREATE INDEX oauth_grant_pending_idx ON oauth_grant (expires_at) WHERE status = 'pending';

CREATE TABLE oauth_token (
    token_hash  text PRIMARY KEY,
    kind        text NOT NULL CHECK (kind IN ('access', 'refresh')),
    grant_id    text NOT NULL REFERENCES oauth_grant (id),
    expires_at  timestamptz NOT NULL,
    revoked_at  timestamptz,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX oauth_token_grant_idx ON oauth_token (grant_id);
