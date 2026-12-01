"""Notes service layer — the ONLY code that writes notes.

The web UI, the MCP server and the sync API (used by the Obsidian plugin) all call these
functions, so versioning, merging, conflict copies, parsing and audit logging are identical
for every writer.

Sync model (see docs/notes-sync.md):
- every file has a stable id (chosen by the client that creates it) and a version;
- writes carry the version the writer started from (``base_version``);
- if the server moved on, text is 3-way merged against that base version; overlapping edits
  produce a "(conflict …)" copy instead of overwriting anything;
- every write takes a value from a global sequence; clients poll the change feed by ``seq``;
- deletes are tombstones, so offline devices learn about them.
"""

from __future__ import annotations

import hashlib
import mimetypes
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import merge3
from psycopg.types.json import Jsonb

from cove import context, db
from cove.crm.service import Invalid, NotFound, _audit, _plain  # shared errors + helpers
from cove.notes import markdown as md

BLOB_DIR = Path(os.environ.get("COVE_BLOB_DIR", "/data/blobs"))
MAX_TEXT = 5 * 1024 * 1024          # 5 MB per note
MAX_BLOB = 200 * 1024 * 1024        # 200 MB per attachment
TEXT_KINDS = ("note", "canvas")


class PathTaken(RuntimeError):
    """Another live file already has this path (case-insensitive)."""

    def __init__(self, path: str, existing: dict):
        super().__init__(f"path {path!r} is already used by another file")
        self.existing = existing


# ================================================================ helpers
def sha256(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def normalize_path(path: str) -> str:
    p = md.nfc(str(path or "")).replace("\\", "/").strip()
    p = re.sub(r"/+", "/", p).lstrip("/")
    while p.startswith("./"):
        p = p[2:]
    if not p or any(part in ("", ".", "..") for part in p.split("/")):
        raise Invalid(f"invalid vault path {path!r}")
    if p.startswith(".obsidian/") or p == ".obsidian":
        raise Invalid(".obsidian/ holds app settings and is not synced")
    if len(p) > 1024:
        raise Invalid("path too long")
    return p


def kind_for(path: str) -> str:
    low = path.lower()
    if low.endswith(".md"):
        return "note"
    if low.endswith(".canvas"):
        return "canvas"
    return "attachment"


def _uuid(value: Any) -> uuid.UUID:
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except ValueError:
        raise Invalid(f"{value!r} is not a valid file id (UUID)") from None


META_COLS = ("id, kind, path, content_hash, size, version, seq, title, frontmatter, tags, aliases, "
             "blob_sha256, created_at, updated_at, updated_by, deleted_at")


def _meta(row: dict | None) -> dict | None:
    if row is None:
        return None
    out = {k: row[k] for k in ("id", "kind", "path", "content_hash", "size", "version", "seq", "title",
                               "frontmatter", "tags", "aliases", "blob_sha256", "created_at", "updated_at",
                               "updated_by", "deleted_at") if k in row}
    out["deleted"] = row.get("deleted_at") is not None
    return _plain(out)


def _derive(kind: str, path: str, body: str | None) -> md.Parsed:
    if kind == "note":
        return md.parse_note(path, body or "")
    if kind == "canvas":
        return md.parse_canvas(path, body or "")
    return md.Parsed(title=md.title_for(path))


def _ensure_path_free(c, path: str, file_id: uuid.UUID) -> None:
    other = c.execute(f"SELECT {META_COLS} FROM notes.files WHERE lower(path)=lower(%s) AND deleted_at IS NULL "
                      "AND id <> %s", (path, file_id)).fetchone()
    if other:
        raise PathTaken(path, _meta(other))


def _write_links(c, file_id: uuid.UUID, links: list[dict]) -> None:
    c.execute("DELETE FROM notes.links WHERE from_id=%s", (file_id,))
    if links:
        c.cursor().executemany(
            "INSERT INTO notes.links (from_id, target, target_key, kind, anchor, alias) VALUES (%s,%s,%s,%s,%s,%s)",
            [(file_id, l["target"], l["target_key"], l["kind"], l["anchor"], l["alias"]) for l in links])


def _save(c, *, file_id: uuid.UUID, kind: str, path: str, body: str | None, blob: str | None, actor: str,
          action: str, existing: dict | None, deleted: bool = False) -> dict:
    """Insert or update one file row + version row + links + audit. Caller holds the row lock."""
    content = body if kind in TEXT_KINDS else None
    chash = sha256(content) if content is not None else (blob or (existing or {}).get("content_hash", ""))
    size = len(content.encode("utf-8")) if content is not None else (
        c.execute("SELECT size FROM notes.blobs WHERE sha256=%s", (blob,)).fetchone()["size"] if blob else 0)
    parsed = _derive(kind, path, content)
    params = dict(id=file_id, kind=kind, path=path, body=content, blob=blob, hash=chash, size=size,
                  title=parsed.title, fm=Jsonb(parsed.frontmatter), tags=parsed.tags, aliases=parsed.aliases,
                  actor=actor, deleted=deleted)
    if existing is None:
        row = c.execute(
            f"""INSERT INTO notes.files (id, kind, path, body, blob_sha256, content_hash, size, title, frontmatter,
                                         tags, aliases, updated_by)
                VALUES (%(id)s, %(kind)s, %(path)s, %(body)s, %(blob)s, %(hash)s, %(size)s, %(title)s, %(fm)s,
                        %(tags)s, %(aliases)s, %(actor)s) RETURNING {META_COLS}""", params).fetchone()
    else:
        row = c.execute(
            f"""UPDATE notes.files SET kind=%(kind)s, path=%(path)s, body=%(body)s, blob_sha256=%(blob)s,
                       content_hash=%(hash)s, size=%(size)s, title=%(title)s, frontmatter=%(fm)s, tags=%(tags)s,
                       aliases=%(aliases)s, updated_by=%(actor)s, version=version+1,
                       deleted_at = CASE WHEN %(deleted)s THEN coalesce(deleted_at, now()) END
                 WHERE id=%(id)s RETURNING {META_COLS}""", params).fetchone()
    c.execute("INSERT INTO notes.versions (file_id, version, path, body, blob_sha256, content_hash, deleted, actor) "
              "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
              (file_id, row["version"], path, content, blob, chash, deleted, actor))
    _write_links(c, file_id, [] if deleted else parsed.links)
    diff = {"path": path, "version": row["version"]}
    if existing and existing["path"] != path:
        diff["from_path"] = existing["path"]
    _audit(c, actor, "notes.file", file_id, action, diff)
    from cove import fabric
    fabric.publish(c, "notes", "notes.file.changed", fabric.ref("notes", "file", file_id), {"deleted": deleted})
    return _meta(row)


def _lock(c, file_id: uuid.UUID) -> dict | None:
    return c.execute(f"SELECT {META_COLS}, body FROM notes.files WHERE id=%s FOR UPDATE", (file_id,)).fetchone()


def _base(c, file_id: uuid.UUID, version: int | None) -> dict | None:
    if not version:
        return None
    return c.execute("SELECT * FROM notes.versions WHERE file_id=%s AND version=%s", (file_id, version)).fetchone()


def _merge(base: str, server: str, client: str) -> str | None:
    """3-way merge; None on overlapping edits."""
    m = merge3.Merge3(base.splitlines(True), client.splitlines(True), server.splitlines(True))
    if any(r[0] == "conflict" for r in m.merge_regions()):
        return None
    return "".join(m.merge_lines())


def _conflict_path(c, path: str, actor: str) -> str:
    stem, dot, ext = path.rpartition(".")
    if not dot or "/" in ext:
        stem, ext = path, ""
    who = re.sub(r"[^\w-]+", "-", actor.split(":", 1)[-1]).strip("-")[:24] or "unknown"
    base = f"{stem} (conflict {datetime.now(timezone.utc):%Y-%m-%d} {who})"
    for n in range(1, 100):
        cand = f"{base}{'' if n == 1 else f' {n}'}{'.' + ext if ext else ''}"
        if not c.execute("SELECT 1 FROM notes.files WHERE lower(path)=lower(%s) AND deleted_at IS NULL",
                         (cand,)).fetchone():
            return cand
    raise Invalid("too many conflict copies")


# ================================================================ writes
def put_text(file_id: Any, path: str, content: str, base_version: int | None, actor: str) -> dict:
    """Create or update a note/canvas. Returns {"status", "file", "content"?, "conflict_copy"?}.

    status: created | updated | unchanged | merged | conflict | restored
    - merged: your edit and a newer server edit were combined; "content" is the merged text.
    - conflict: overlapping edits; the server copy is kept and yours is saved as "conflict_copy".
    """
    return _put_text(file_id, path, content, base_version, actor)


def _put_text(file_id: Any, path: str, content: str, base_version: int | None, actor: str) -> dict:
    """The write itself, with no scope check: `put_text` (notes:write) and `write_health_log` (health:log) wrap it."""
    fid, path = _uuid(file_id), normalize_path(path)
    kind = kind_for(path)
    if kind not in TEXT_KINDS:
        raise Invalid(f"{path!r} is not a note or canvas; upload it as an attachment")
    if not isinstance(content, str):
        raise Invalid("content must be text")
    if len(content.encode("utf-8")) > MAX_TEXT:
        raise Invalid("note is larger than 5 MB")
    with db.conn() as c:
        row = _lock(c, fid)
        if row is None:
            _ensure_path_free(c, path, fid)
            f = _save(c, file_id=fid, kind=kind, path=path, body=content, blob=None, actor=actor,
                      action="create", existing=None)
            return {"status": "created", "file": f}

        if row["deleted_at"] is not None:   # edit beats delete: bring it back
            _ensure_path_free(c, path, fid)
            f = _save(c, file_id=fid, kind=kind, path=path, body=content, blob=None, actor=actor,
                      action="restore", existing=row)
            return {"status": "restored", "file": f}

        same_content = row["content_hash"] == sha256(content)
        if same_content and row["path"] == path:
            return {"status": "unchanged", "file": _meta(row)}

        if base_version == row["version"] or same_content:
            if path != row["path"]:
                _ensure_path_free(c, path, fid)
            f = _save(c, file_id=fid, kind=kind, path=path, body=content, blob=None, actor=actor,
                      action="update", existing=row)
            return {"status": "updated", "file": f}

        # The server moved on since the writer's base version.
        base = _base(c, fid, base_version)
        new_path = path if (base and base["path"] == row["path"]) else row["path"]   # keep server-side renames
        merged = _merge(base["body"] or "", row["body"] or "", content) if base and kind == "note" else None
        if merged is not None:
            if new_path != row["path"]:
                _ensure_path_free(c, new_path, fid)
            f = _save(c, file_id=fid, kind=kind, path=new_path, body=merged, blob=None, actor=actor,
                      action="merge", existing=row)
            return {"status": "merged", "file": f, "content": merged}

        copy_path = _conflict_path(c, path, actor)
        copy = _save(c, file_id=uuid.uuid4(), kind=kind, path=copy_path, body=content, blob=None, actor=actor,
                     action="conflict_copy", existing=None)
        return {"status": "conflict", "file": _meta(row), "conflict_copy": copy}


def put_attachment(file_id: Any, path: str, blob_sha256: str, base_version: int | None, actor: str) -> dict:
    fid, path = _uuid(file_id), normalize_path(path)
    if kind_for(path) != "attachment":
        raise Invalid(f"{path!r} is a note or canvas; send it as text")
    with db.conn() as c:
        if not c.execute("SELECT 1 FROM notes.blobs WHERE sha256=%s", (blob_sha256,)).fetchone():
            raise Invalid(f"blob {blob_sha256} has not been uploaded; PUT /api/notes/blobs/{{sha256}} first")
        row = _lock(c, fid)
        if row is None:
            _ensure_path_free(c, path, fid)
            return {"status": "created", "file": _save(c, file_id=fid, kind="attachment", path=path, body=None,
                                                         blob=blob_sha256, actor=actor, action="create", existing=None)}
        if row["deleted_at"] is not None:
            _ensure_path_free(c, path, fid)
            return {"status": "restored", "file": _save(c, file_id=fid, kind="attachment", path=path, body=None,
                                                          blob=blob_sha256, actor=actor, action="restore", existing=row)}
        if row["blob_sha256"] == blob_sha256 and row["path"] == path:
            return {"status": "unchanged", "file": _meta(row)}
        if base_version == row["version"] or row["blob_sha256"] == blob_sha256:
            if path != row["path"]:
                _ensure_path_free(c, path, fid)
            return {"status": "updated", "file": _save(c, file_id=fid, kind="attachment", path=path, body=None,
                                                         blob=blob_sha256, actor=actor, action="update", existing=row)}
        copy = _save(c, file_id=uuid.uuid4(), kind="attachment", path=_conflict_path(c, path, actor), body=None,
                     blob=blob_sha256, actor=actor, action="conflict_copy", existing=None)
        return {"status": "conflict", "file": _meta(row), "conflict_copy": copy}


def rename(file_id: Any, new_path: str, base_version: int | None, actor: str) -> dict:
    fid, new_path = _uuid(file_id), normalize_path(new_path)
    with db.conn() as c:
        row = _lock(c, fid)
        if row is None or row["deleted_at"] is not None:
            raise NotFound(f"no live file {fid}")
        if row["path"] == new_path:
            return {"status": "unchanged", "file": _meta(row)}
        if kind_for(new_path) != row["kind"]:
            raise Invalid("renaming can't change a file's type (extension)")
        base = _base(c, fid, base_version)
        if base_version != row["version"] and base and base["path"] != row["path"]:
            return {"status": "conflict", "file": _meta(row)}   # renamed elsewhere too: server path wins
        _ensure_path_free(c, new_path, fid)
        f = _save(c, file_id=fid, kind=row["kind"], path=new_path, body=row["body"], blob=row["blob_sha256"],
                  actor=actor, action="rename", existing=row)
        return {"status": "updated", "file": f}


def delete(file_id: Any, base_version: int | None, actor: str) -> dict:
    fid = _uuid(file_id)
    with db.conn() as c:
        row = _lock(c, fid)
        if row is None:
            raise NotFound(f"no file {fid}")
        if row["deleted_at"] is not None:
            return {"status": "unchanged", "file": _meta(row)}
        if base_version != row["version"]:
            base = _base(c, fid, base_version)
            if not base or base["content_hash"] != row["content_hash"]:
                # someone edited it since you last saw it: keep it (edit beats delete)
                return {"status": "conflict", "file": _meta(row)}
        f = _save(c, file_id=fid, kind=row["kind"], path=row["path"], body=row["body"], blob=row["blob_sha256"],
                  actor=actor, action="delete", existing=row, deleted=True)
        return {"status": "deleted", "file": f}


# ================================================================ blobs
def _blob_root() -> Path:
    """Each workspace has its own blob folder (BLOB_DIR/<workspace short id>), so one workspace can't
    read or probe another's attachments. Tests (no workspace) use BLOB_DIR directly."""
    p = context.current()
    if p is None:
        if db.test_mode():
            return BLOB_DIR
        raise context.NoWorkspace("no workspace selected for this request")
    return BLOB_DIR / p.workspace.id.replace("-", "")[:12]


def _blob_path(sha: str) -> Path:
    return _blob_root() / sha[:2] / sha[2:4] / sha


def has_blob(sha: str) -> bool:
    with db.conn() as c:
        return c.execute("SELECT 1 FROM notes.blobs WHERE sha256=%s", (sha,)).fetchone() is not None


def store_blob(sha: str, data: bytes, mime: str | None = None) -> dict:
    if not re.fullmatch(r"[0-9a-f]{64}", sha or ""):
        raise Invalid("blob id must be a lowercase sha256 hex digest")
    if len(data) > MAX_BLOB:
        raise Invalid("attachment is larger than 200 MB")
    if sha256(data) != sha:
        raise Invalid("uploaded bytes do not match the sha256 in the URL")
    target = _blob_path(sha)
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, target)
    with db.conn() as c:
        c.execute("INSERT INTO notes.blobs (sha256, size, mime) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                  (sha, len(data), mime))
    return {"sha256": sha, "size": len(data)}


def blob_file(sha: str) -> Path:
    p = _blob_path(sha)
    if not p.exists():
        raise NotFound(f"blob {sha} not found")
    return p


# ================================================================ reads
def get(file_id: Any, *, with_content: bool = True) -> dict:
    fid = _uuid(file_id)
    with db.conn() as c:
        row = c.execute(f"SELECT {META_COLS}, body FROM notes.files WHERE id=%s", (fid,)).fetchone()
    if not row:
        raise NotFound(f"no file {fid}")
    out = _meta(row)
    if with_content and row["kind"] in TEXT_KINDS:
        out["content"] = row["body"]
    return out


def get_by_path(path: str, *, with_content: bool = True) -> dict:
    p = normalize_path(path)
    with db.conn() as c:
        row = c.execute("SELECT id FROM notes.files WHERE lower(path)=lower(%s) AND deleted_at IS NULL", (p,)).fetchone()
    if not row:
        raise NotFound(f"no note at {p!r}")
    return get(row["id"], with_content=with_content)


def find(ref: str, *, with_content: bool = True) -> dict:
    """Look a file up by id, exact path, or link-style name ("Meeting notes")."""
    try:
        return get(uuid.UUID(str(ref)), with_content=with_content)
    except (ValueError, NotFound):
        pass
    try:
        return get_by_path(ref, with_content=with_content)
    except (Invalid, NotFound):
        pass
    hit = resolve([ref]).get(md.link_key(ref))
    if not hit:
        raise NotFound(f"no note matching {ref!r}")
    return get(hit["id"], with_content=with_content)


def changes(since: int = 0, limit: int = 500) -> dict:
    limit = max(1, min(int(limit), 2000))
    with db.conn() as c:
        rows = c.execute(f"SELECT {META_COLS} FROM notes.files WHERE seq > %s ORDER BY seq LIMIT %s",
                         (int(since), limit + 1)).fetchall()
        head = c.execute("SELECT coalesce(max(seq), 0) AS s FROM notes.files").fetchone()["s"]
    more = len(rows) > limit
    rows = rows[:limit]
    return {"changes": [_meta(r) for r in rows], "last_seq": rows[-1]["seq"] if rows else int(since),
            "head_seq": head, "more": more}


def manifest() -> dict:
    with db.conn() as c:
        rows = c.execute("SELECT id, kind, path, content_hash, version FROM notes.files WHERE deleted_at IS NULL "
                         "ORDER BY lower(path)").fetchall()
        head = c.execute("SELECT coalesce(max(seq), 0) AS s FROM notes.files").fetchone()["s"]
    return {"files": _plain(rows), "head_seq": head}


def resolve(targets: Iterable[str]) -> dict[str, dict]:
    """Resolve link targets the way Obsidian does: exact path first, then file name (shortest path wins)."""
    keys = sorted({md.link_key(t) for t in targets if t})
    if not keys:
        return {}
    with db.conn() as c:
        rows = c.execute(
            """SELECT id, kind, path,
                      lower(regexp_replace(path, '\\.md$', '', 'i')) AS pkey,
                      lower(regexp_replace(regexp_replace(path, '^.*/', ''), '\\.md$', '', 'i')) AS nkey
                 FROM notes.files
                WHERE deleted_at IS NULL
                  AND (lower(regexp_replace(path, '\\.md$', '', 'i')) = ANY(%(k)s)
                       OR lower(regexp_replace(regexp_replace(path, '^.*/', ''), '\\.md$', '', 'i')) = ANY(%(k)s))
                ORDER BY length(path)""", {"k": keys}).fetchall()
    out: dict[str, dict] = {}
    for r in rows:   # exact path matches take priority over name matches
        if r["pkey"] in keys:
            out.setdefault(r["pkey"], _plain(r))
    for r in rows:
        if r["nkey"] in keys:
            out.setdefault(r["nkey"], _plain(r))
    return out


def backlinks(file_id: Any) -> list[dict]:
    f = get(file_id, with_content=False)
    full, name = md.path_keys(f["path"])
    with db.conn() as c:
        rows = c.execute(
            """SELECT DISTINCT ON (s.id) s.id, s.path, s.title, l.kind
                 FROM notes.links l JOIN notes.files s ON s.id = l.from_id
                WHERE s.deleted_at IS NULL AND s.id <> %s AND l.target_key IN (%s, %s)
                ORDER BY s.id""", (f["id"], full, name)).fetchall()
    return sorted(_plain(rows), key=lambda r: r["path"].lower())


def outgoing(file_id: Any) -> list[dict]:
    with db.conn() as c:
        links = c.execute("SELECT target, kind, anchor, alias FROM notes.links WHERE from_id=%s",
                          (_uuid(file_id),)).fetchall()
    res = resolve([l["target"] for l in links])
    return [{**l, "resolved": res.get(md.link_key(l["target"]))} for l in links]


def search(query: str | None = None, tag: str | None = None, folder: str | None = None,
           limit: int = 50, include_attachments: bool = False) -> list[dict]:
    where, params = ["deleted_at IS NULL"], []
    if not include_attachments:
        where.append("kind <> 'attachment'")
    if folder:
        where.append("path ILIKE %s")
        params.append(folder.strip("/").replace("%", r"\%") + "/%")
    if tag:
        where.append("EXISTS (SELECT 1 FROM unnest(tags) t WHERE lower(t) = lower(%s) OR lower(t) LIKE lower(%s))")
        params += [tag.lstrip("#"), tag.lstrip("#") + "/%"]
    rank, order = "0", "updated_at DESC"
    if query and query.strip():
        q = query.strip()
        where.append("(search @@ websearch_to_tsquery('simple', %s) OR path ILIKE %s OR %s = ANY(aliases))")
        params += [q, f"%{q}%", q]
        rank = "ts_rank(search, websearch_to_tsquery('simple', %s)) + CASE WHEN path ILIKE %s THEN 1 ELSE 0 END"
        order = "rank DESC, updated_at DESC"
    sql = f"""SELECT id, kind, path, title, tags, updated_at, updated_by, size, version,
                     left(regexp_replace(coalesce(body, ''), '^---.*?---\\s*', ''), 240) AS excerpt,
                     {rank} AS rank
                FROM notes.files WHERE {' AND '.join(where)} ORDER BY {order} LIMIT %s"""
    if query and query.strip():
        params = [query.strip(), f"%{query.strip()}%"] + params
    params.append(max(1, min(int(limit), 500)))
    with db.conn() as c:
        rows = c.execute(sql, params).fetchall()
    return _plain([{k: v for k, v in r.items() if k != "rank"} for r in rows])


def folders() -> list[dict]:
    with db.conn() as c:
        rows = c.execute(
            """SELECT CASE WHEN position('/' in path) > 0 THEN split_part(path, '/', 1) ELSE '' END AS folder,
                      count(*) AS files
                 FROM notes.files WHERE deleted_at IS NULL AND kind <> 'attachment'
                GROUP BY 1 ORDER BY 1""").fetchall()
    return _plain(rows)


def tags() -> list[dict]:
    with db.conn() as c:
        rows = c.execute("""SELECT t AS tag, count(*) AS notes FROM notes.files, unnest(tags) t
                             WHERE deleted_at IS NULL GROUP BY t ORDER BY count(*) DESC, lower(t) LIMIT 200""").fetchall()
    return _plain(rows)


def history(file_id: Any, limit: int = 20) -> list[dict]:
    with db.conn() as c:
        rows = c.execute("SELECT version, path, content_hash, deleted, actor, created_at FROM notes.versions "
                         "WHERE file_id=%s ORDER BY version DESC LIMIT %s", (_uuid(file_id), limit)).fetchall()
    return _plain(rows)


def stats() -> dict:
    with db.conn() as c:
        return _plain(c.execute(
            """SELECT count(*) FILTER (WHERE kind='note') AS notes,
                      count(*) FILTER (WHERE kind='attachment') AS attachments,
                      count(*) FILTER (WHERE kind='canvas') AS canvases,
                      (SELECT count(*) FROM meta.api_tokens WHERE revoked_at IS NULL AND 'notes' = ANY(scopes)) AS devices
                 FROM notes.files WHERE deleted_at IS NULL""").fetchone())


# ================================================================ conveniences for agents
def create_note(path: str, content: str, actor: str) -> dict:
    p = normalize_path(path if path.lower().endswith((".md", ".canvas")) else path + ".md")
    res = put_text(uuid.uuid4(), p, content, None, actor)
    return res


def append(ref: str, text: str, actor: str, heading: str | None = None, create: bool = True) -> dict:
    """Append text to a note (optionally at the end of a '## heading' section), creating it if needed."""
    for _ in range(3):   # retry if someone else writes in between
        try:
            f = find(ref)
        except NotFound:
            if not create:
                raise
            body = (f"## {heading}\n\n" if heading else "") + text.rstrip() + "\n"
            return create_note(ref, body, actor)
        body = f.get("content") or ""
        addition = text.rstrip() + "\n"
        if heading:
            m = re.search(rf"^(#+)\s+{re.escape(heading)}\s*$", body, re.M)
            if m:
                level = len(m.group(1))
                nxt = re.search(rf"^#{{1,{level}}}\s", body[m.end():], re.M)
                at = m.end() + (nxt.start() if nxt else len(body) - m.end())
                before = body[:at].rstrip("\n") + "\n"
                after = body[at:]
                body = before + addition + ("\n" + after if after else "")
            else:
                body = body.rstrip("\n") + f"\n\n## {heading}\n\n" + addition
        else:
            body = (body.rstrip("\n") + "\n\n" if body.strip() else "") + addition
        res = put_text(f["id"], f["path"], body, f["version"], actor)
        if res["status"] != "conflict":
            return res
    raise Invalid("note kept changing; try again")


# ================================================================ device tokens (see cove/auth/tokens.py)
from cove.auth import tokens as _tokens  # noqa: E402

TOKEN_PREFIX = _tokens.ANY_PREFIX
create_token = _tokens.create
list_tokens = _tokens.list_all
revoke_token = _tokens.revoke
verify_token = _tokens.verify


def guess_mime(path: str) -> str:
    return mimetypes.guess_type(path)[0] or "application/octet-stream"


# ================================================================ graph & folder tree
_cache: dict[tuple[str, str], tuple[tuple, Any]] = {}   # (workspace, name) -> (feed head, value)


def _head_seq(c) -> tuple:
    """Cache key that changes on any write (seq alone repeats if the schema is ever recreated)."""
    r = c.execute("SELECT coalesce(max(seq), 0) AS s, count(*) AS n, max(updated_at) AS u FROM notes.files").fetchone()
    return (r["s"], r["n"], r["u"])


def _cached(name: str, build):
    """Recompute only when the vault changed (any write bumps the change-feed head)."""
    with db.conn() as c:
        head = _head_seq(c)
    p = context.current()
    key = (p.workspace.id if p else "", name)     # never share between workspaces
    hit = _cache.get(key)
    if hit and hit[0] == head:
        return hit[1]
    value = build()
    _cache[key] = (head, value)
    return value


def _graph_full() -> dict:
    with db.conn() as c:
        files = c.execute("SELECT id, kind, path, title, tags FROM notes.files WHERE deleted_at IS NULL").fetchall()
        links = c.execute("""SELECT l.from_id, l.target, l.target_key, l.kind FROM notes.links l
                               JOIN notes.files f ON f.id = l.from_id AND f.deleted_at IS NULL""").fetchall()
    by_path: dict[str, dict] = {}
    by_name: dict[str, dict] = {}
    for f in sorted(files, key=lambda f: len(f["path"])):          # shortest path wins name matches
        full, name = md.path_keys(f["path"])
        by_path.setdefault(full, f)
        by_name.setdefault(name, f)
    nodes = {str(f["id"]): {"id": str(f["id"]), "kind": f["kind"], "title": f["title"], "path": f["path"],
                            "folder": f["path"].rsplit("/", 1)[0] if "/" in f["path"] else "",
                            "tags": f["tags"] or []} for f in files}
    edges, unresolved = set(), {}
    for l in links:
        src = str(l["from_id"])
        hit = by_path.get(l["target_key"]) or by_name.get(l["target_key"])
        if hit:
            dst = str(hit["id"])
            if dst != src:
                edges.add((src, dst, "embed" if l["kind"] == "embed" else "link"))
        else:
            key = "missing:" + l["target_key"]
            unresolved.setdefault(key, {"id": key, "kind": "unresolved", "title": l["target"], "path": None,
                                        "folder": "", "tags": []})
            edges.add((src, key, "unresolved"))
    return {"nodes": nodes, "edges": edges, "unresolved": unresolved}


def graph(focus: str | None = None, depth: int = 1, attachments: bool = False, tags: bool = False,
          unresolved: bool = False, orphans: bool = True) -> dict:
    """Obsidian-style graph: notes are nodes, resolved [[links]]/embeds are edges.
    `focus` + `depth` gives a local graph (neighbourhood, links followed in both directions)."""
    full = _cached("graph", _graph_full)
    nodes = dict(full["nodes"])
    edges = list(full["edges"])
    if unresolved:
        nodes.update(full["unresolved"])
    if tags:
        for n in list(nodes.values()):
            for t in n["tags"]:
                tid = "tag:" + t.lower()
                nodes.setdefault(tid, {"id": tid, "kind": "tag", "title": "#" + t, "path": None, "folder": "", "tags": []})
                edges.append((n["id"], tid, "tag"))
    keep = {k for k, n in nodes.items() if n["kind"] != "attachment" or attachments}
    edges = [e for e in edges if e[0] in keep and e[1] in keep]
    if focus:
        focus = str(focus)
        adj: dict[str, set[str]] = {}
        for a, b, _ in edges:
            adj.setdefault(a, set()).add(b)
            adj.setdefault(b, set()).add(a)
        seen, frontier = {focus}, {focus}
        for _ in range(max(1, min(int(depth), 4))):
            frontier = {m for n in frontier for m in adj.get(n, ())} - seen
            seen |= frontier
        keep &= seen
        edges = [e for e in edges if e[0] in keep and e[1] in keep]
    degree: dict[str, int] = {}
    for a, b, _ in edges:
        degree[a] = degree.get(a, 0) + 1
        degree[b] = degree.get(b, 0) + 1
    if not orphans and not focus:
        keep = {k for k in keep if degree.get(k)}
    out_nodes = [{**{k: v for k, v in nodes[k].items() if k != "tags"}, "degree": degree.get(k, 0)} for k in keep]
    return {"nodes": out_nodes, "links": [{"source": a, "target": b, "kind": k} for a, b, k in edges
                                          if a in keep and b in keep], "focus": focus}


def _tree_full() -> dict:
    with db.conn() as c:
        rows = c.execute("SELECT id, kind, path, title FROM notes.files WHERE deleted_at IS NULL").fetchall()
    root = {"name": "", "path": "", "folders": {}, "files": [], "count": 0}
    for r in rows:
        parts = r["path"].split("/")
        node = root
        node["count"] += 1
        for i, part in enumerate(parts[:-1]):
            node = node["folders"].setdefault(part, {"name": part, "path": "/".join(parts[:i + 1]),
                                                      "folders": {}, "files": [], "count": 0})
            node["count"] += 1
        node["files"].append({"id": str(r["id"]), "kind": r["kind"], "name": parts[-1], "title": r["title"],
                              "path": r["path"]})

    def finish(n: dict) -> dict:
        return {**n, "folders": [finish(f) for f in sorted(n["folders"].values(), key=lambda f: f["name"].lower())],
                "files": sorted(n["files"], key=lambda f: f["name"].lower())}
    return finish(root)


def tree() -> dict:
    """The vault's folder structure (all live files), sorted like Obsidian's file explorer."""
    return _cached("tree", _tree_full)


def folder(path: str) -> dict | None:
    """One folder of the tree: its direct subfolders and files."""
    node = tree()
    for part in [p for p in (path or "").strip("/").split("/") if p]:
        node = next((f for f in node["folders"] if f["name"] == part), None)
        if node is None:
            return None
    return node


# ================================================================ Health log (fitness tools)
# The fitness tools write only inside <health folder>/Log/ with their own narrow scope (health:log), so a token
# that may log a meal can't touch the rest of the vault. Internal reads below skip the notes:read check for the
# same reason; every public entry point is guarded in the table at the bottom.
DEFAULT_HEALTH_FOLDER = "Areas/Health"
HEALTH_LOG_DIRS = ("Meals", "Workouts", "Weigh-ins", "Water")


def _health_folder() -> str:
    from cove.fabric import services as fab_services   # local: the fabric imports service modules
    raw = (fab_services.settings("notes") or {}).get("health_folder") or DEFAULT_HEALTH_FOLDER
    return normalize_path(str(raw)).strip("/") or DEFAULT_HEALTH_FOLDER


def _in_health_log(path: str) -> bool:
    """True when `path` is inside <health folder>/Log/ (case-insensitive)."""
    try:
        p = normalize_path(path).lower()
    except Invalid:
        return False
    return p.startswith(f"{_health_folder().lower()}/log/")


def _live_files_under(prefix: str, limit: int = 2000, with_content: bool = False) -> list[dict]:
    """Live notes whose path starts with `prefix` (a folder, case-insensitive). Unguarded; callers are guarded."""
    like = prefix.strip("/").replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_") + "/%"
    cols = META_COLS + (", body" if with_content else "")
    with db.conn() as c:
        rows = c.execute(f"SELECT {cols} FROM notes.files WHERE deleted_at IS NULL AND kind='note' AND path ILIKE %s "
                         "ORDER BY path LIMIT %s", (like, max(1, min(int(limit), 5000)))).fetchall()
    out = []
    for r in rows:
        m = _meta(r)
        if with_content:
            m["content"] = r["body"]
        out.append(m)
    return out


def _live_file(path: str, with_content: bool = True) -> dict | None:
    p = normalize_path(path)
    with db.conn() as c:
        row = c.execute(f"SELECT {META_COLS}, body FROM notes.files WHERE lower(path)=lower(%s) AND deleted_at IS NULL",
                        (p,)).fetchone()
    if not row:
        return None
    out = _meta(row)
    if with_content:
        out["content"] = row["body"]
    return out


def _live_by_entry_id(prefix: str, entry_id: str) -> list[dict]:
    """Live notes under `prefix` whose frontmatter `id` equals `entry_id` (with content). Unguarded."""
    like = prefix.strip("/").replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_") + "/%"
    with db.conn() as c:
        rows = c.execute(f"SELECT {META_COLS}, body FROM notes.files WHERE deleted_at IS NULL AND kind='note' "
                         "AND path ILIKE %s AND frontmatter->>'id' = %s ORDER BY path LIMIT 20", (like, entry_id)).fetchall()
    out = []
    for r in rows:
        m = _meta(r)
        m["content"] = r["body"]
        out.append(m)
    return out


def list_under(prefix: str, limit: int = 200, with_content: bool = False) -> list[dict]:
    """Live notes under a folder, for tools that scan a log folder. Metadata only unless `with_content`."""
    return _live_files_under(prefix, limit, with_content=with_content)


def with_open_tasks(limit: int = 3000) -> list[dict]:
    """Live notes that hold an open task (`- [ ]`) or a `due:` field, with their content, for the Desk deadline list.

    Read-only. Skips Private/, any no_ai folder and Templates, matching what Desk itself shows.
    """
    with db.conn() as c:
        rows = c.execute(
            f"SELECT {META_COLS}, body FROM notes.files WHERE deleted_at IS NULL AND kind='note' "
            "AND (body LIKE '%%[ ]%%' OR frontmatter ? 'due') "
            "AND path NOT ILIKE 'Private/%%' AND path !~* '(^|/)(no_ai|templates?)/' "
            "ORDER BY path LIMIT %s", (max(1, min(int(limit), 5000)),)).fetchall()
    out = []
    for r in rows:
        m = _meta(r)
        m["content"] = r["body"]
        out.append(m)
    return out


def write_health_log(path: str, content: str, actor: str, base_version: int | None = None, replace: bool = False) -> dict:
    """Write one note under <health folder>/Log/<Meals|Workouts|Weigh-ins|Water>/YYYY-MM/. Same result as put_text.

    replace=False creates the note and raises PathTaken if the path exists. replace=True rewrites the existing note
    at that path; pass the version you read as base_version so a concurrent edit is merged, not overwritten.
    """
    from cove.notes import fitness_render as fr   # local: keeps the module import order simple
    p = normalize_path(path)
    root = f"{_health_folder()}/Log/"
    parts = p[len(root):].split("/") if p.lower().startswith(root.lower()) else []
    if not (len(parts) == 3 and parts[0] in HEALTH_LOG_DIRS and re.fullmatch(r"\d{4}-\d{2}", parts[1])
            and parts[2].endswith(".md") and parts[2] != ".md"):
        raise Invalid(f"{p!r} is not a Health log path ({root}<Meals|Workouts|Weigh-ins|Water>/YYYY-MM/<name>.md)")
    try:
        fr.assert_no_tasks(content)
    except ValueError as e:
        raise Invalid(str(e)) from None
    existing = _live_file(p, with_content=False)
    if not replace:
        if existing:
            raise PathTaken(p, existing)
        return _put_text(uuid.uuid4(), p, content, None, actor)
    if not existing:
        raise NotFound(f"no note at {p!r}")
    return _put_text(existing["id"], existing["path"], content,
                     base_version if base_version is not None else existing["version"], actor)


DESK_ACTION_LOG = re.compile(r"Desk/actions/cove-\d{4}-\d{2}\.md")


def write_desk_action(path: str, line: str, actor: str) -> dict:
    """Append one line to the website action log `Desk/actions/cove-YYYY-MM.md`, the only note CoveDB writes for Desk.

    Desk reads the log and applies each entry through its own safe writer. The path and the line shape are fixed.
    """
    p = normalize_path(path)
    if not DESK_ACTION_LOG.fullmatch(p):
        raise Invalid(f"{p!r} is not a Desk action log path (Desk/actions/cove-YYYY-MM.md)")
    if "\n" in line or "\r" in line or not line.startswith("- ") or len(line) > 600:
        raise Invalid("an action log entry is one line starting with '- '")
    header = "# CoveDB actions\n\nAppend-only. Written by CoveDB, applied by Desk on each device. Do not edit.\n\n"
    for _ in range(3):
        existing = _live_file(p, with_content=True)
        if not existing:
            res = _put_text(uuid.uuid4(), p, header + line + "\n", None, actor)
        else:
            body = (existing.get("content") or "").rstrip("\n") + "\n" + line + "\n"
            res = _put_text(existing["id"], existing["path"], body, existing["version"], actor)
        if res["status"] != "conflict":
            return res
    raise Invalid("the action log kept changing; try again")


def tick_task(path: str, line: int, raw: str, date: str, actor: str) -> dict:
    """Tick one open task in a note: one line, `[ ]` to `[x]` and a done date, checked before and after (desk/taskedit.py).

    Written against the version just read, so a concurrent edit is merged, never overwritten. Refuses Private/, no_ai and
    templates, recurring tasks, and any task it can't find uniquely.
    """
    from cove.desk import taskedit
    p = normalize_path(path)
    if not p.lower().endswith(".md") or re.search(r"(^|/)(private|no_ai|templates?)(/|$)", p, re.I):
        raise Invalid("that note can't be changed from here")
    note = _live_file(p)
    if not note:
        raise NotFound(f"no note at {p!r}")
    try:
        new = taskedit.ticked(note.get("content") or "", int(line), raw, date)
    except taskedit.TaskError as e:
        raise Invalid(str(e)) from None
    res = _put_text(note["id"], note["path"], new, note["version"], actor)
    if res["status"] == "conflict":
        raise Invalid("the note changed at the same moment; try again")
    return res


# ================================================================== authorization
# Every public function is checked against the caller's scopes (cove.auth.policy); a test fails if one is missing.
from cove.auth import policy as _policy  # noqa: E402

_policy.guard(__name__, {
    _policy.PURE: ["sha256", "normalize_path", "kind_for", "guess_mime"],
    "notes:read": ["has_blob", "blob_file", "get", "get_by_path", "find", "changes", "manifest", "resolve",
                   "backlinks", "outgoing", "search", "folders", "tags", "history", "stats", "graph", "tree",
                   "folder", "list_under", "with_open_tasks"],
    "notes:write": ["put_text", "put_attachment", "rename", "delete", "store_blob", "create_note", "append"],
    "health:log": ["write_health_log"],
    "desk:act": ["write_desk_action", "tick_task"],
})
