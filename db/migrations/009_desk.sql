-- migrate:up
-- Desk x CoveDB (docs/desk.md): the notifier's send ledger and the single-use ledger for phone action links.
-- Nothing here points into another schema. No note content is stored: only keys, rule names and hashes.
-- The read-only SQL role gets no access.

CREATE SCHEMA desk;

-- One row per notification the notifier decided to send. The row is written BEFORE sending (at most once):
-- if the send then fails for good, the key stays so nothing repeats; `status` says what happened.
CREATE TABLE desk.sent (
    key          text PRIMARY KEY,                 -- stable dedupe key, e.g. digest:2026-12-01, due:<hash>:T-3
    rule         text NOT NULL,
    sent_at      timestamptz NOT NULL DEFAULT now(),
    status       text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent', 'failed', 'dropped')),
    attempts     integer NOT NULL DEFAULT 0,
    payload_hash text,                              -- sha256 of the message, never the message
    detail       text                               -- short reason on failure, no note text
);
CREATE INDEX desk_sent_rule_time ON desk.sent (rule, sent_at DESC);

-- Phone action links (ntfy buttons) are single use: the nonce is recorded when the action is applied.
CREATE TABLE desk.action_tokens_used (
    nonce   text PRIMARY KEY,
    used_at timestamptz NOT NULL DEFAULT now(),
    op      text NOT NULL
);

-- Notifier heartbeat and last run info, one row per name.
CREATE TABLE desk.notifier_state (
    name       text PRIMARY KEY,
    value      jsonb NOT NULL DEFAULT '{}',
    updated_at timestamptz NOT NULL DEFAULT now()
);

GRANT USAGE ON SCHEMA desk TO cove_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA desk TO cove_app;
REVOKE ALL ON SCHEMA desk FROM cove_readonly;
REVOKE ALL ON ALL TABLES IN SCHEMA desk FROM cove_readonly;

INSERT INTO meta.changelog (migration, summary)
SELECT '009_desk', 'Created desk schema: notification send ledger, single-use action tokens, notifier state. No read-only SQL access.'
 WHERE NOT EXISTS (SELECT 1 FROM meta.changelog WHERE migration = '009_desk');

-- migrate:down
DROP SCHEMA desk CASCADE;
DELETE FROM meta.changelog WHERE migration = '009_desk';
