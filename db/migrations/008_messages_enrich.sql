-- migrate:up
-- Messages › Senders › "Add to their card": when a sender linked to a contact writes from a number or email
-- that isn't on the contact's card yet, Messages suggests adding it (through People's identity.add_identifier
-- capability, never automatically). A suggestion you wave away is remembered here, per contact ref, so it isn't
-- offered again; linking the sender to someone else brings it back. Opaque refs, nothing pointing into People.

ALTER TABLE messages.handles ADD COLUMN IF NOT EXISTS enrich_dismissed text[] NOT NULL DEFAULT '{}';

INSERT INTO meta.changelog (migration, summary)
SELECT '008_messages_enrich', 'messages.handles.enrich_dismissed: "add this number to their card" suggestions you dismissed.'
 WHERE NOT EXISTS (SELECT 1 FROM meta.changelog WHERE migration = '008_messages_enrich');

-- migrate:down
ALTER TABLE messages.handles DROP COLUMN IF EXISTS enrich_dismissed;
DELETE FROM meta.changelog WHERE migration = '008_messages_enrich';
