"""Synthetic Messages demo data, for tests and design work only. NEVER run it against a live workspace.

    from messages_demo import seed; seed()        # inside a test (the `database` fixture), or the dev harness

Everything here is made up: the people are historical figures, phone numbers are in the +31 6 1234… test range
and the UK's +44 7700 900… drama range, emails are @example.org. It covers what the UI has to show well: a long
two-way thread over several days, group chats with known and unknown people, reactions, replies, edits, unsent
messages, one-time codes, links, long and emoji-only messages, attachments, calls, unknown senders, a WhatsApp
export (name handles), SMS short codes, and a contact who also writes from a second number.

`seed()` refuses to run unless the current workspace database is cove_test or a cove_dev_* database.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

ADA, ADA_2 = "+31612340101", "+31612340199"          # Ada writes from two numbers; only the first is on her card
GRACE, ALAN = "+31612340202", "+31612340303"
KATHERINE = "katherine@example.org"
STRANGER, STRANGER_UK = "+31612340909", "+447700900123"
ME = "me@example.org"

CHAT = [
    ("them", "Morning! Are we still on for the lighthouse walk on Saturday?"),
    ("me", "Yes! Weather looks good for once"),
    ("me", "I can pick you up around 9 if that works"),
    ("them", "Perfect. I'll bring the thermos"),
    ("them", "Also, did you read the piece about the Analytical Engine I sent? https://example.org/articles/engine-notes"),
    ("me", "Halfway through. The part about the punched cards for patterns is wonderful"),
    ("them", "Right?! I keep thinking about how a machine could compose music if the rules were written down"),
    ("me", "That would be a very you thing to build"),
    ("them", "🙂"),
    ("me", "How did the meeting with the society go?"),
    ("them", "Long. Very long. But they agreed to print the notes, with my additions, which are now longer than the "
             "original paper. I tried to keep it short but every time I explained one step I realised the next one "
             "needed explaining too, and then there was the table of operations, and before I knew it the appendix "
             "had appendices. Anyway: they're printing it, and I'm proud of it."),
    ("me", "That's huge. Congratulations 🎉"),
    ("them", "Thank you. Celebrate on Saturday?"),
    ("me", "Definitely"),
    ("them", "Can you send me the address of that café near the dunes?"),
    ("me", "Strandweg 1, it's the one with the blue door. www.example.org/cafe"),
    ("them", "👍"),
    ("me", "Running 10 minutes late, sorry!"),
    ("them", "No rush, I'm still finding my shoes"),
    ("them", "That was such a good day. Thank you for driving"),
    ("me", "Same time next month?"),
    ("them", "Yes please"),
]


def _guard() -> None:
    from cove import context
    ws = context.require().workspace
    if ws.db_name != "cove_test" and not ws.db_name.startswith("cove_dev"):
        raise RuntimeError(f"refusing to seed demo messages into {ws.db_name}: dev/test databases only")


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def seed(now: datetime | None = None, rng_seed: int = 7) -> dict:
    """Create the demo contacts and messages. Returns ids the tests and the harness use."""
    _guard()
    from cove.crm import service as people
    from cove.messages import ingest, service as messages

    rnd = random.Random(rng_seed)
    now = (now or datetime.now(timezone.utc)).replace(second=0, microsecond=0)
    actor = "web:demo"
    mk = people.build_card
    ada = people.create_contact(mk(full_name="Ada Lovelace", phones=[ADA], emails=["ada@example.org"],
                                   organization="Analytical Society"), actor)
    grace = people.create_contact(mk(full_name="Grace Hopper", phones=[GRACE]), actor)
    alan = people.create_contact(mk(full_name="Alan Turing", phones=[ALAN]), actor)
    katherine = people.create_contact(mk(full_name="Katherine Johnson", emails=[KATHERINE]), actor)
    people.create_contact(mk(full_name="Hedy Lamarr", emails=["hedy@example.org"]), actor)
    people.create_contact(mk(full_name="Emmy Noether", phones=["+31612340606"]), actor)

    def P(platform, value, name=None):
        return {"platform": platform, "value": value, **({"display_name": name} if name else {})}

    # ---------------------------------------------------------------- iMessage / SMS (one Mac)
    convs = [
        {"external_id": "c-ada", "platform": "imessage", "kind": "direct", "participants": [P("imessage", ADA)]},
        {"external_id": "c-ada2", "platform": "sms", "kind": "direct", "participants": [P("sms", ADA_2)]},
        {"external_id": "c-group", "platform": "imessage", "kind": "group", "title": "Lighthouse walkers",
         "participants": [P("imessage", ADA), P("imessage", GRACE), P("imessage", ALAN), P("imessage", STRANGER_UK)]},
        {"external_id": "c-unnamed", "platform": "imessage", "kind": "group",
         "participants": [P("imessage", GRACE), P("imessage", KATHERINE), P("imessage", STRANGER)]},
        {"external_id": "c-stranger", "platform": "sms", "kind": "direct", "participants": [P("sms", STRANGER)]},
        {"external_id": "c-katherine", "platform": "imessage", "kind": "direct", "participants": [P("imessage", KATHERINE)]},
        {"external_id": "c-bank", "platform": "sms", "kind": "direct", "participants": [P("sms", "BANK")]},
        {"external_id": "c-alan", "platform": "imessage", "kind": "direct", "participants": [P("imessage", ALAN)]},
    ]
    msgs, reactions, edits, retractions = [], [], [], []
    n = 0

    def add(conv, sender, at, body=None, **kw):
        nonlocal n
        n += 1
        mid = f"m{n}"
        msgs.append({"external_id": mid, "conversation": conv, "is_from_me": sender is None,
                     "sender": None if sender is None else P(sender[0], sender[1]), "sent_at": _iso(at),
                     **({"body": body} if body is not None else {}), **kw})
        return mid

    # a long thread with Ada over ten days, ending today; a little back-and-forth every day
    t = now - timedelta(days=10, hours=3)
    ada_ids = []
    for day in range(10):
        t = (now - timedelta(days=10 - day)).replace(hour=8 + rnd.randint(0, 3), minute=rnd.randint(0, 59))
        for _ in range(rnd.randint(4, 9)):
            who, text = rnd.choice(CHAT)
            t += timedelta(minutes=rnd.choice([1, 1, 2, 3, 6, 25, 70]))
            ada_ids.append(add("c-ada", None if who == "me" else ("imessage", ADA), t, text))
    t = now - timedelta(hours=5)
    for who, text in CHAT[:8]:
        t += timedelta(minutes=rnd.choice([1, 2, 4]))
        ada_ids.append(add("c-ada", None if who == "me" else ("imessage", ADA), t, text))
    photo = add("c-ada", ("imessage", ADA), t + timedelta(minutes=3), "Look what washed up on the beach",
                attachments=[{"filename": "IMG_2041.HEIC", "mime": "image/heic", "size": 2_481_220}])
    add("c-ada", ("imessage", ADA), t + timedelta(minutes=3, seconds=20), None, kind="attachment",
        attachments=[{"filename": "beach-notes.pdf", "mime": "application/pdf", "size": 182_400}])
    reply = add("c-ada", None, t + timedelta(minutes=9), "Is that a message in a bottle?!", reply_to=photo)
    oops = add("c-ada", None, t + timedelta(minutes=10), "I'll be there at 8")
    add("c-ada", ("imessage", ADA), t + timedelta(minutes=14), "Ha! Just sea glass. Lots of it, though 💙")
    last_ada = add("c-ada", ("imessage", ADA), t + timedelta(minutes=15), "Bring a bag on Saturday?")
    reactions += [
        {"target": photo, "sender": None, "is_from_me": True, "type": "love", "at": _iso(t + timedelta(minutes=8))},
        {"target": reply, "sender": P("imessage", ADA), "is_from_me": False, "type": "laugh", "at": _iso(t + timedelta(minutes=12))},
        {"target": ada_ids[3], "sender": P("imessage", ADA), "is_from_me": False, "type": "like", "at": _iso(now - timedelta(days=9))},
        {"target": ada_ids[5], "sender": None, "is_from_me": True, "type": "emphasize", "at": _iso(now - timedelta(days=9))},
    ]
    edits.append({"external_id": oops, "body": "I'll be there at 9, not 8!", "edited_at": _iso(t + timedelta(minutes=11))})
    unsent = add("c-ada", None, now - timedelta(days=3, hours=2), "wrong chat, sorry")
    retractions.append({"external_id": unsent})

    # Ada's second number (SMS): linked to her by hand below, not on her card yet -> "add to card" suggestion
    add("c-ada2", ("sms", ADA_2), now - timedelta(days=2, hours=4), "Hi, it's Ada, this is my work phone. Battery died on the other one")
    add("c-ada2", None, now - timedelta(days=2, hours=3), "Got it, saved!")

    # group chat with a known name, two contacts and someone People doesn't know
    g = now - timedelta(days=1, hours=6)
    lines = [(("imessage", GRACE), "Who's in for Saturday? Leaving from the station at 9"),
             (("imessage", ALAN), "In. I'll bring the sandwiches"),
             (("imessage", ALAN), "And the crossword"),
             (None, "Count me in, and Ada too"),
             (("imessage", STRANGER_UK), "Hi all, it's Grace's cousin. Mind if I tag along?"),
             (("imessage", GRACE), "Of course! The more the merrier"),
             (("imessage", ADA), "Welcome! Bring a coat, it's windy up there"),
             (None, "Forecast says 14° and sunny 🌤"),
             (("imessage", ALAN), "Then I'm bringing two crosswords")]
    gids = []
    for i, (s, text) in enumerate(lines):
        g += timedelta(minutes=[0, 3, 3, 15, 40, 2, 5, 30, 1][i])
        gids.append(add("c-group", s, g, text))
    reactions += [{"target": gids[1], "sender": P("imessage", GRACE), "is_from_me": False, "type": "love", "at": _iso(g)},
                  {"target": gids[1], "sender": P("imessage", ADA), "is_from_me": False, "type": "love", "at": _iso(g)},
                  {"target": gids[8], "sender": None, "is_from_me": True, "type": "laugh", "at": _iso(g)},
                  {"target": gids[8], "sender": P("imessage", GRACE), "is_from_me": False, "type": "laugh", "at": _iso(g)},
                  {"target": gids[4], "sender": P("imessage", ADA), "is_from_me": False, "emoji": "👋", "type": "emoji", "at": _iso(g)}]
    add("c-group", None, g + timedelta(minutes=2), "You named the conversation “Lighthouse walkers”", kind="system")

    u = now - timedelta(days=4)
    add("c-unnamed", ("imessage", GRACE), u, "Slides for Thursday are in the shared folder")
    add("c-unnamed", ("imessage", KATHERINE), u + timedelta(minutes=4), "Checked the trajectory numbers twice. They hold.")
    add("c-unnamed", ("imessage", STRANGER), u + timedelta(minutes=9), "Thanks both, see you Thursday")

    add("c-stranger", ("sms", STRANGER), now - timedelta(hours=2), "Hey! Great to meet you at the conference. "
                                                                    "Here's my number, let's get that coffee")

    k = now - timedelta(days=6)
    add("c-katherine", None, k, "Can I call you about the orbit maths later?")
    add("c-katherine", ("imessage", KATHERINE), k + timedelta(minutes=30), None, kind="call")
    add("c-katherine", ("imessage", KATHERINE), k + timedelta(minutes=55), "Good talk. Sending the worksheet tonight")
    add("c-katherine", ("imessage", KATHERINE), k + timedelta(hours=6), None, kind="attachment",
        attachments=[{"filename": "orbit-worksheet.xlsx", "mime": "application/vnd.ms-excel", "size": 48_200}])

    add("c-bank", ("sms", "BANK"), now - timedelta(minutes=40), "Your verification code is 482913. Don't share it with anyone.")
    add("c-bank", ("sms", "BANK"), now - timedelta(days=5), "G-582910 is your verification code.")

    add("c-alan", ("imessage", ALAN), now - timedelta(days=40), "Finished the paper on morphogenesis, want to read a draft?")
    add("c-alan", None, now - timedelta(days=40) + timedelta(hours=1), "Always 🐚")
    add("c-alan", ("imessage", ALAN), now - timedelta(days=39), "🦓🦓")

    batch = {"format": "cove.messages.ingest/v1",
             "source": {"key": "demo-mac", "platform": "imessage", "label": "Demo Mac", "collector": "demo/1"},
             "handles": [{"platform": "imessage", "value": ME, "is_me": True}],
             "conversations": convs, "messages": msgs, "reactions": [], "edits": [], "retractions": []}
    ingest.ingest_batch(batch, actor)
    ingest.ingest_batch({**batch, "conversations": [], "messages": [], "handles": [], "reactions": reactions,
                         "edits": edits, "retractions": retractions}, actor)

    # ---------------------------------------------------------------- a WhatsApp export (name handles)
    w = now - timedelta(days=15)
    wa = [("Hedy Lamarr", "Did you see the frequency-hopping sketch? I think it works for torpedoes too"),
          (None, "I did! The piano-roll trick is genius"),
          ("Hedy Lamarr", "88 frequencies, like the keys. Patent office next week"),
          ("Hedy Lamarr", "Fingers crossed 🤞"),
          ("Emmy N.", "Hello from the other group, wrong chat!")]
    wmsgs = []
    for i, (who, text) in enumerate(wa):
        wmsgs.append({"external_id": f"w{i}", "conversation": "wa-hedy", "is_from_me": who is None,
                      "sender": None if who is None else {"platform": "whatsapp", "value": "name:" + who},
                      "sent_at": _iso(w + timedelta(minutes=7 * i)), "body": text})
    ingest.ingest_batch({"format": "cove.messages.ingest/v1",
                         "source": {"key": "demo-whatsapp", "platform": "whatsapp", "label": "WhatsApp export", "collector": "demo/1"},
                         "conversations": [{"external_id": "wa-hedy", "platform": "whatsapp", "kind": "group", "title": "Inventors",
                                            "participants": [{"platform": "whatsapp", "value": "name:Hedy Lamarr"},
                                                             {"platform": "whatsapp", "value": "name:Emmy N."}]}],
                         "messages": wmsgs}, actor)

    messages._resolve(None)
    from cove import db
    with db.conn() as c:
        ids = {r["value"]: str(r["id"]) for r in c.execute("SELECT id, value FROM messages.handles").fetchall()}
        conv = {r["external_id"]: str(r["id"]) for r in c.execute("SELECT id, external_id FROM messages.conversations")}
    from cove import fabric
    messages.link_handle(ids[ADA_2], fabric.ref("people", "contact", ada["id"]), actor)   # her work phone, by hand
    return {"ada": ada, "grace": grace, "alan": alan, "katherine": katherine, "handles": ids, "conversations": conv,
            "last_ada": last_ada}
