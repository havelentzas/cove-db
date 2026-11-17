# Messages

An archive of your iMessage/SMS and WhatsApp history (later Signal, Telegram…), so you and your agents can
see what's going on with someone. Service key `messages`, schema `messages`. It's the first service built on
the fabric (`docs/fabric.md`): People is optional for it, and it is optional for People.

## Model (schema `messages`)

| table | what |
|---|---|
| `sources` | One per collector or importer: `key` (chosen by the collector), `platform`, `label`, `collector`, `high_water` (the collector's resume point), `last_ingest_at` |
| `handles` | An address someone writes from: `(platform, value)` unique. `value` is normalised: E.164 for phones, lower-case email, `name:<display name>` for WhatsApp exports. `contact_ref` (a People ref, nullable) with `resolution` `auto \| manual \| suggested \| none`; `is_me` marks your own handles; `enrich_dismissed` (008) lists the contact refs for which you waved away "add this number to their card" |
| `conversations` | `source_id`, `external_id`, `platform`, `kind` (`direct \| group`), `title`, `last_message_at`, `message_count`, `agent_visible`, `archived`. Participants in `conversation_handles` |
| `messages` | `external_id` unique per source, `sender_handle_id` (null when from you), `is_from_me`, `reply_to_id`, `sent_at`, `edited_at`, `retracted`, `body`, `kind` (`text \| attachment \| system \| call \| sticker`), `reactions` (aggregated tapbacks), `platform_meta`, `seq` (change feed), `search` (`'simple'` tsvector), `is_sensitive` |
| `attachments` | Metadata only: `filename`, `mime`, `size`, `sha256`, `stored` (bytes are not stored yet) |

The read-only SQL role gets **no** access to this schema, so `system:sql` can't get around `messages:read`.

## Scopes

| scope | allows |
|---|---|
| `messages:read` | read messages, conversations and handles |
| `messages:write` | curate: link handles to contacts, hide conversations from agents, archive (adding to People also needs `people:write`) |
| `messages:ingest` | write-only bulk ingest for collectors; **cannot read anything back** |

None of them are in the default agent scopes. Viewers don't get `messages:read`.

Collectors use an **ingest token** (`cove_ing_…`, its own token kind, created under Messages › Settings). It
only works on `/api/v1/messages/ingest/*`, only carries `messages:ingest`, and is never accepted by MCP or the
notes sync API.

## Ingest protocol (v1)

Contract: `schemas/contracts/messages-ingest.v1.json`.

- `POST /api/v1/messages/ingest/batch`, `Authorization: Bearer cove_ing_…`. Body: `{format, source, handles,
  conversations, messages, reactions, edits, retractions, high_water?}`. Up to 1,000 messages per batch (8 MB).
- **Idempotent** on `(source, external_id)`: re-sending a batch is a no-op; a changed body/edit/retraction
  updates in place.
- Returns `{accepted, updated, duplicates, rejected: [{external_id, reason}]}`. A batch with any invalid
  envelope is a 422 with the error envelope; individual bad messages are listed in `rejected`.
- `high_water` is stored only after the batch commits. `GET /api/v1/messages/ingest/state?source=<key>`
  returns it so a collector can resume.
- After a batch: new handles are resolved through `fabric.ask("identity.resolve")`. If People is unavailable
  they stay unresolved and are retried when `people.contact.*` events arrive (the worker).
- One audit row per batch (counts only). Logs and errors never include message text.

## People as the address book

People is where names come from, but Messages never depends on it and never writes its data
(`tests/test_messages_people.py` checks the code for `crm.*` writes). Everything goes through the fabric, as
the signed-in user or agent:

| what | capability (provider People) | needs |
|---|---|---|
| sender and participant names, initials avatars, "In People" links | `identity.resolve`, `identity.describe` | `people:read` |
| the contact picker when linking a sender (Messages › Senders, "Who's this?") | `search.query` | `people:read`, `messages:write` |
| **Add to People**: a new contact from an unknown sender, prefilled with the number/email and the name they use | `identity.create` | `people:write`, `messages:write` |
| **Add to their card**: a linked sender writes from a number/email not on the card (e.g. a second phone) | `identity.add_identifier` | `people:write`, `messages:write` |

- Buttons only appear when the capability is there for you right now (`fabric.can`). Linking a sender
  updates every thread at once, because names are looked up at read time and never stored here.
- "Add to their card" is a suggestion list (Messages › Senders › Add to cards, with bulk add/dismiss); nothing is
  added by itself. Dismissing is remembered per contact (`handles.enrich_dismissed`).
- People's contact page shows a Messages panel from `activity.last_contact` and `activity.summary` (last
  messaged each way, how often, channels, whether one is waiting on your reply, links into the threads). It
  disappears when Messages is off or you can't read it.
- JSON: `GET /api/v1/messages/handles/{handle}`, `POST …/handles/{handle}/contact` (`{name?}`: add to People and
  link), `POST …/handles/{handle}/add-to-contact`, `GET /api/v1/messages/contact-suggestions`,
  `DELETE …/contact-suggestions/{handle}`.

## Reading in the web UI

- The conversation list shows who (contact name, or the raw number marked "unknown sender"), platform, the
  last message, relative time, "your turn" (someone else wrote last, in the past 30 days) and group size.
- Threads group consecutive messages from one sender (less than 10 minutes apart), with day separators,
  compact reactions, edited/unsent marks, attachment chips (metadata only), one-time codes collapsed, safe
  links (escaped, then sanitised with nh3; no inline script), jump-to-date, "load earlier/later" (HTMX, and
  plain links without it) and search hits marked, with deep links that scroll to the message.

## Agent-facing rules

- Every message body in MCP tool results is wrapped as `{"untrusted_text": …}`.
- Conversations with `agent_visible = false` and messages flagged `is_sensitive` (one-time codes) are left out
  of every agent path: MCP tools, `context_for`, `search_everything`, fabric capabilities, and `/api/v1` when
  called with a personal token. The web UI (you, signed in) shows them, marked.
- Sender names come from People through the fabric, so they follow the caller's `people:read`.

## Collectors

- **iMessage/SMS on a Mac:** `collectors/imessage/` (one stdlib-only Python file, launchd every 10 minutes,
  token in the Keychain). See `collectors/imessage/README.md`.
- **WhatsApp exports:** upload the `.txt` or `.zip` from "Export chat" at Messages › Settings. Senders are
  display names, so they become `name:` handles; matches to People are suggestions you confirm.

No unofficial WhatsApp clients or bridges (terms of service, account-ban risk).

## Failure modes

| situation | behaviour |
|---|---|
| People off or no `people:read` | senders show as raw handles; `coverage.missing` names People; no link/add buttons; ingest still works and handles stay unresolved |
| no `people:write` | linking still works (it's a Messages write); "Add to People" and "Add to their card" aren't offered, and the API answers 403 |
| Messages off | People's contact page, follow-ups and `context_for` work exactly as before, with Messages listed as missing |
| collector re-sends | duplicates counted, nothing changes |
| reaction for a message not yet ingested | rejected with `target_not_found`; the collector's re-scan window sends it again later |
