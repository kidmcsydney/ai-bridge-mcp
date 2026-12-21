"""SQLite state shared by every ai-bridge process.

One database file is opened by several processes at once (one stdio server per
client, plus the HTTP server). WAL mode and a busy timeout make that safe.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .config import CONFIDENTIAL, EVERYONE, NORMAL, SENSITIVITIES

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agents (
    name TEXT PRIMARY KEY,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    last_transport TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id INTEGER,
    reply_to INTEGER REFERENCES messages(id),
    sender TEXT NOT NULL,
    recipient TEXT NOT NULL,
    subject TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL,
    project TEXT NOT NULL DEFAULT '',
    sensitivity TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_recipient ON messages(recipient, id);
CREATE INDEX IF NOT EXISTS messages_thread ON messages(thread_id, id);

CREATE TABLE IF NOT EXISTS receipts (
    message_id INTEGER NOT NULL REFERENCES messages(id),
    agent TEXT NOT NULL,
    read_at TEXT NOT NULL,
    PRIMARY KEY (message_id, agent)
);

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    subject, body, content='messages', content_rowid='id', tokenize='porter unicode61'
);
CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, subject, body) VALUES (new.id, new.subject, new.body);
END;

CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    tags TEXT NOT NULL DEFAULT '',
    sensitivity TEXT NOT NULL,
    author TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
    title, body, tags, content='notes', content_rowid='id', tokenize='porter unicode61'
);
CREATE TRIGGER IF NOT EXISTS notes_ai AFTER INSERT ON notes BEGIN
    INSERT INTO notes_fts(rowid, title, body, tags) VALUES (new.id, new.title, new.body, new.tags);
END;
CREATE TRIGGER IF NOT EXISTS notes_au AFTER UPDATE ON notes BEGIN
    INSERT INTO notes_fts(notes_fts, rowid, title, body, tags) VALUES ('delete', old.id, old.title, old.body, old.tags);
    INSERT INTO notes_fts(rowid, title, body, tags) VALUES (new.id, new.title, new.body, new.tags);
END;

CREATE TABLE IF NOT EXISTS note_history (
    note_id INTEGER NOT NULL REFERENCES notes(id),
    version INTEGER NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    tags TEXT NOT NULL,
    sensitivity TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (note_id, version)
);

CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project TEXT NOT NULL,
    path TEXT NOT NULL UNIQUE,
    rel_path TEXT NOT NULL,
    title TEXT NOT NULL,
    sensitivity TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime REAL NOT NULL,
    indexed_at TEXT NOT NULL,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS documents_project ON documents(project, rel_path);

CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id INTEGER NOT NULL REFERENCES documents(id),
    ordinal INTEGER NOT NULL,
    heading TEXT NOT NULL,
    start_char INTEGER NOT NULL,
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS chunks_document ON chunks(document_id, ordinal);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    heading, text, content='chunks', content_rowid='id', tokenize='porter unicode61'
);
CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
    INSERT INTO chunks_fts(rowid, heading, text) VALUES (new.id, new.heading, new.text);
END;
CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
    INSERT INTO chunks_fts(chunks_fts, rowid, heading, text) VALUES ('delete', old.id, old.heading, old.text);
END;

CREATE TABLE IF NOT EXISTS tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent TEXT NOT NULL,
    token_sha256 TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    revoked_at TEXT
);

CREATE TABLE IF NOT EXISTS asks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    asker TEXT NOT NULL,
    target TEXT NOT NULL,
    question_message_id INTEGER,
    answer_message_id INTEGER,
    status TEXT NOT NULL,
    ended_by TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    started_epoch REAL NOT NULL,
    finished_at TEXT,
    duration_ms INTEGER,
    exit_code INTEGER,
    pid INTEGER
);

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    agent TEXT NOT NULL,
    transport TEXT NOT NULL,
    tool TEXT NOT NULL,
    args TEXT NOT NULL,
    ok INTEGER NOT NULL,
    duration_ms INTEGER NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


_WORD_RE = re.compile(r"[\w][\w'-]*", re.UNICODE)


def fts_query(text: str, mode: str = "and") -> str | None:
    """Turn free text into a safe FTS5 query: every word quoted, joined by AND or OR."""
    words = [w.strip("'-") for w in _WORD_RE.findall(text)]
    words = [w for w in words if w]
    if not words:
        return None
    quoted = ['"' + w.replace('"', '""') + '"' for w in words[:24]]
    joiner = " AND " if mode == "and" else " OR "
    return joiner.join(quoted)


def visible_sensitivities(clearance: str) -> tuple[str, ...]:
    return SENSITIVITIES if clearance == CONFIDENTIAL else (NORMAL,)


class BridgeError(Exception):
    """A user-facing error with a message that tells the caller what to do next."""


@dataclass
class SearchHit:
    kind: str
    id: int
    title: str
    snippet: str
    location: str
    sensitivity: str
    score: float
    extra: dict


class Store:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        parent = self.db_path.parent.stat()
        if parent.st_uid != os.getuid() or parent.st_mode & 0o022:
            raise PermissionError(
                "The database needs a private directory owned by this account."
            )
        fd = os.open(
            self.db_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600
        )
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_uid != os.getuid()
            ):
                raise PermissionError(
                    "Use a regular, unlinked database owned by this account."
                )
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path), timeout=10, check_same_thread=False, isolation_level=None
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=10000")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        with self._lock:
            # executescript commits any open transaction itself, so it runs outside transaction().
            self._conn.executescript(SCHEMA)
        with self.transaction() as c:
            c.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def query(self, sql: str, params: Iterable = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchall()

    # agents -----------------------------------------------------------------

    def touch_agent(self, name: str, transport: str) -> None:
        stamp = now_iso()
        with self.transaction() as c:
            c.execute(
                "INSERT INTO agents(name, first_seen, last_seen, last_transport) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(name) DO UPDATE SET last_seen=excluded.last_seen, last_transport=excluded.last_transport",
                (name, stamp, stamp, transport),
            )

    def list_agents(self) -> list[dict]:
        return [
            dict(r)
            for r in self.query(
                "SELECT name, first_seen, last_seen, last_transport FROM agents ORDER BY name"
            )
        ]

    # messages ---------------------------------------------------------------

    def send_message(
        self,
        sender: str,
        recipient: str,
        body: str,
        subject: str = "",
        project: str = "",
        sensitivity: str = CONFIDENTIAL,
        reply_to: int | None = None,
    ) -> dict:
        if sensitivity not in SENSITIVITIES:
            raise BridgeError(f"sensitivity must be one of {SENSITIVITIES}")
        with self.transaction() as c:
            thread_id = None
            if reply_to is not None:
                vis, params = self._message_visibility_sql(sender, sensitivity)
                row = c.execute(
                    f"SELECT id, thread_id, sender, recipient FROM messages m WHERE id = ? AND {vis}",
                    (reply_to, *params),
                ).fetchone()
                if row is None or (
                    row["recipient"] != EVERYONE
                    and recipient not in (row["sender"], row["recipient"])
                ):
                    raise BridgeError(
                        "reply_to must reference a visible message with the same participants and sufficient sensitivity"
                    )
                thread_id = row["thread_id"] or row["id"]
            cur = c.execute(
                "INSERT INTO messages(thread_id, reply_to, sender, recipient, subject, body, project, sensitivity, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    thread_id,
                    reply_to,
                    sender,
                    recipient,
                    subject,
                    body,
                    project,
                    sensitivity,
                    now_iso(),
                ),
            )
            message_id = cur.lastrowid
            if thread_id is None:
                thread_id = message_id
                c.execute(
                    "UPDATE messages SET thread_id = ? WHERE id = ?",
                    (thread_id, message_id),
                )
            c.execute(
                "INSERT OR IGNORE INTO receipts(message_id, agent, read_at) VALUES (?, ?, ?)",
                (message_id, sender, now_iso()),
            )
        return {"id": message_id, "thread_id": thread_id}

    def _message_visibility_sql(self, agent: str, clearance: str) -> tuple[str, list]:
        sens = visible_sensitivities(clearance)
        marks = ",".join("?" for _ in sens)
        sql = f"(m.recipient = ? OR m.recipient = ? OR m.sender = ?) AND m.sensitivity IN ({marks})"
        return sql, [agent, EVERYONE, agent, *sens]

    def read_inbox(
        self,
        agent: str,
        clearance: str,
        unread_only: bool = True,
        limit: int = 20,
        mark_read: bool = True,
    ) -> dict:
        vis, params = self._message_visibility_sql(agent, clearance)
        unread_sql = "AND r.message_id IS NULL" if unread_only else ""
        sql = (
            "SELECT m.*, r.read_at FROM messages m "
            "LEFT JOIN receipts r ON r.message_id = m.id AND r.agent = ? "
            f"WHERE {vis} AND m.sender != ? {unread_sql} ORDER BY m.id ASC LIMIT ?"
        )
        rows = self.query(sql, [agent, *params, agent, limit + 1])
        has_more = len(rows) > limit
        rows = rows[:limit]
        if mark_read and rows:
            stamp = now_iso()
            with self.transaction() as c:
                c.executemany(
                    "INSERT OR IGNORE INTO receipts(message_id, agent, read_at) VALUES (?, ?, ?)",
                    [(r["id"], agent, stamp) for r in rows],
                )
        return {"messages": [self._message_dict(r) for r in rows], "has_more": has_more}

    def unread_count(self, agent: str, clearance: str) -> int:
        vis, params = self._message_visibility_sql(agent, clearance)
        row = self.query(
            "SELECT count(*) AS n FROM messages m LEFT JOIN receipts r ON r.message_id = m.id AND r.agent = ? "
            f"WHERE {vis} AND m.sender != ? AND r.message_id IS NULL",
            [agent, *params, agent],
        )[0]
        return int(row["n"])

    def read_thread(self, agent: str, clearance: str, thread_id: int) -> list[dict]:
        vis, params = self._message_visibility_sql(agent, clearance)
        rows = self.query(
            f"SELECT m.*, NULL AS read_at FROM messages m WHERE m.thread_id = ? AND {vis} ORDER BY m.id",
            [thread_id, *params],
        )
        return [self._message_dict(r) for r in rows]

    @staticmethod
    def _message_dict(row: sqlite3.Row) -> dict:
        return {
            "id": row["id"],
            "thread_id": row["thread_id"],
            "reply_to": row["reply_to"],
            "from": row["sender"],
            "to": row["recipient"],
            "subject": row["subject"],
            "body": row["body"],
            "project": row["project"],
            "sensitivity": row["sensitivity"],
            "sent_at": row["created_at"],
        }

    # notes ------------------------------------------------------------------

    def save_note(
        self,
        author: str,
        title: str,
        body: str,
        project: str = "",
        tags: str = "",
        sensitivity: str = CONFIDENTIAL,
    ) -> dict:
        if sensitivity not in SENSITIVITIES:
            raise BridgeError(f"sensitivity must be one of {SENSITIVITIES}")
        stamp = now_iso()
        with self.transaction() as c:
            cur = c.execute(
                "INSERT INTO notes(project, title, body, tags, sensitivity, author, updated_by, version, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
                (project, title, body, tags, sensitivity, author, author, stamp, stamp),
            )
            note_id = cur.lastrowid
            c.execute(
                "INSERT INTO note_history(note_id, version, title, body, tags, sensitivity, updated_by, updated_at) "
                "VALUES (?, 1, ?, ?, ?, ?, ?, ?)",
                (note_id, title, body, tags, sensitivity, author, stamp),
            )
        return {"id": note_id, "version": 1}

    def get_note(self, note_id: int, clearance: str) -> dict:
        rows = self.query("SELECT * FROM notes WHERE id = ?", [note_id])
        if not rows or rows[0]["sensitivity"] not in visible_sensitivities(clearance):
            raise BridgeError(
                f"note {note_id} not found; use bridge_list_notes or bridge_search to find notes"
            )
        return dict(rows[0])

    def update_note(
        self,
        editor: str,
        clearance: str,
        note_id: int,
        expected_version: int,
        title: str | None = None,
        body: str | None = None,
        tags: str | None = None,
        sensitivity: str | None = None,
    ) -> dict:
        if sensitivity is not None and sensitivity not in SENSITIVITIES:
            raise BridgeError(f"sensitivity must be one of {SENSITIVITIES}")
        stamp = now_iso()
        with self.transaction() as c:
            row = c.execute("SELECT * FROM notes WHERE id = ?", (note_id,)).fetchone()
            if row is None or row["sensitivity"] not in visible_sensitivities(
                clearance
            ):
                raise BridgeError(f"note {note_id} not found")
            if row["sensitivity"] == CONFIDENTIAL and sensitivity == NORMAL:
                raise BridgeError(
                    "Keep this note confidential. Create a separate reviewed summary for wider sharing."
                )
            if row["version"] != expected_version:
                raise BridgeError(
                    f"note {note_id} is at version {row['version']}, not {expected_version}: someone else changed it. "
                    "Read it again with bridge_read_note, merge your change, and retry with the new version."
                )
            new = {
                "title": row["title"] if title is None else title,
                "body": row["body"] if body is None else body,
                "tags": row["tags"] if tags is None else tags,
                "sensitivity": row["sensitivity"]
                if sensitivity is None
                else sensitivity,
            }
            version = row["version"] + 1
            c.execute(
                "UPDATE notes SET title=?, body=?, tags=?, sensitivity=?, updated_by=?, version=?, updated_at=? WHERE id=?",
                (
                    new["title"],
                    new["body"],
                    new["tags"],
                    new["sensitivity"],
                    editor,
                    version,
                    stamp,
                    note_id,
                ),
            )
            c.execute(
                "INSERT INTO note_history(note_id, version, title, body, tags, sensitivity, updated_by, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    note_id,
                    version,
                    new["title"],
                    new["body"],
                    new["tags"],
                    new["sensitivity"],
                    editor,
                    stamp,
                ),
            )
        return {"id": note_id, "version": version}

    def list_notes(
        self,
        clearance: str,
        project: str | None = None,
        tag: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> dict:
        sens = visible_sensitivities(clearance)
        where = [f"sensitivity IN ({','.join('?' for _ in sens)})"]
        params: list = list(sens)
        if project:
            where.append("project = ?")
            params.append(project)
        if tag:
            where.append("(',' || replace(tags, ' ', '') || ',') LIKE ?")
            params.append(f"%,{tag.replace(' ', '')},%")
        total = self.query(
            f"SELECT count(*) AS n FROM notes WHERE {' AND '.join(where)}", params
        )[0]["n"]
        rows = self.query(
            "SELECT id, project, title, tags, sensitivity, author, updated_by, version, updated_at, "
            f"substr(body, 1, 200) AS preview FROM notes WHERE {' AND '.join(where)} ORDER BY updated_at DESC, id DESC "
            "LIMIT ? OFFSET ?",
            [*params, limit, offset],
        )
        return {
            "total": total,
            "notes": [dict(r) for r in rows],
            "has_more": offset + len(rows) < total,
        }

    # documents --------------------------------------------------------------

    def document_state(
        self, project: str
    ) -> dict[str, tuple[float, int, str, str, str]]:
        rows = self.query(
            "SELECT path, mtime, size, sha256, sensitivity, rel_path FROM documents WHERE project = ?",
            [project],
        )
        return {
            r["path"]: (
                r["mtime"],
                r["size"],
                r["sha256"],
                r["sensitivity"],
                r["rel_path"],
            )
            for r in rows
        }

    def upsert_document(
        self,
        project: str,
        path: str,
        rel_path: str,
        title: str,
        sensitivity: str,
        sha256: str,
        size: int,
        mtime: float,
        body: str,
        chunks: list[tuple[str, int, str]],
    ) -> int:
        stamp = now_iso()
        with self.transaction() as c:
            row = c.execute(
                "SELECT id FROM documents WHERE path = ?", (path,)
            ).fetchone()
            if row is None:
                cur = c.execute(
                    "INSERT INTO documents(project, path, rel_path, title, sensitivity, sha256, size, mtime, indexed_at, body) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        project,
                        path,
                        rel_path,
                        title,
                        sensitivity,
                        sha256,
                        size,
                        mtime,
                        stamp,
                        body,
                    ),
                )
                doc_id = cur.lastrowid
            else:
                doc_id = row["id"]
                c.execute("DELETE FROM chunks WHERE document_id = ?", (doc_id,))
                c.execute(
                    "UPDATE documents SET project=?, rel_path=?, title=?, sensitivity=?, sha256=?, size=?, mtime=?, "
                    "indexed_at=?, body=? WHERE id=?",
                    (
                        project,
                        rel_path,
                        title,
                        sensitivity,
                        sha256,
                        size,
                        mtime,
                        stamp,
                        body,
                        doc_id,
                    ),
                )
            c.executemany(
                "INSERT INTO chunks(document_id, ordinal, heading, start_char, text) VALUES (?, ?, ?, ?, ?)",
                [
                    (doc_id, i, heading, start, text)
                    for i, (heading, start, text) in enumerate(chunks)
                ],
            )
        return doc_id

    def touch_document_mtime(self, path: str, mtime: float) -> None:
        with self.transaction() as c:
            c.execute("UPDATE documents SET mtime = ? WHERE path = ?", (mtime, path))

    def remove_documents(self, paths: Iterable[str]) -> int:
        removed = 0
        with self.transaction() as c:
            for path in paths:
                row = c.execute(
                    "SELECT id FROM documents WHERE path = ?", (path,)
                ).fetchone()
                if row is None:
                    continue
                c.execute("DELETE FROM chunks WHERE document_id = ?", (row["id"],))
                c.execute("DELETE FROM documents WHERE id = ?", (row["id"],))
                removed += 1
        return removed

    def list_documents(
        self,
        clearance: str,
        project: str | None = None,
        path_contains: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict:
        sens = visible_sensitivities(clearance)
        where = [f"sensitivity IN ({','.join('?' for _ in sens)})"]
        params: list = list(sens)
        if project:
            where.append("project = ?")
            params.append(project)
        if path_contains:
            where.append("rel_path LIKE ?")
            params.append(f"%{path_contains}%")
        clause = " AND ".join(where)
        total = self.query(
            f"SELECT count(*) AS n FROM documents WHERE {clause}", params
        )[0]["n"]
        rows = self.query(
            f"SELECT id, project, rel_path, title, sensitivity, size, indexed_at FROM documents WHERE {clause} "
            "ORDER BY project, rel_path LIMIT ? OFFSET ?",
            [*params, limit, offset],
        )
        return {
            "total": total,
            "documents": [dict(r) for r in rows],
            "has_more": offset + len(rows) < total,
        }

    def get_document(
        self, clearance: str, document_id: int | None = None, path: str | None = None
    ) -> dict:
        if document_id is not None:
            rows = self.query("SELECT * FROM documents WHERE id = ?", [document_id])
        elif path:
            rows = self.query(
                "SELECT * FROM documents WHERE path = ? OR rel_path = ?", [path, path]
            )
        else:
            raise BridgeError("give document_id or path")
        if not rows or rows[0]["sensitivity"] not in visible_sensitivities(clearance):
            raise BridgeError(
                "document not found; use bridge_list_documents or bridge_search to find one"
            )
        return dict(rows[0])

    def project_counts(self, clearance: str) -> list[dict]:
        sens = visible_sensitivities(clearance)
        marks = ",".join("?" for _ in sens)
        rows = self.query(
            f"SELECT project, count(*) AS documents, max(indexed_at) AS last_indexed FROM documents "
            f"WHERE sensitivity IN ({marks}) GROUP BY project ORDER BY project",
            sens,
        )
        return [dict(r) for r in rows]

    # search -----------------------------------------------------------------

    def search(
        self,
        agent: str,
        clearance: str,
        text: str,
        kinds: tuple[str, ...] = ("documents", "notes", "messages"),
        project: str | None = None,
        limit: int = 10,
    ) -> dict:
        hits: list[SearchHit] = []
        used_mode = "and"
        for mode in ("and", "or"):
            q = fts_query(text, mode)
            if q is None:
                raise BridgeError("the query has no searchable words")
            hits = []
            if "documents" in kinds:
                hits.extend(self._search_chunks(clearance, q, project, limit))
            if "notes" in kinds:
                hits.extend(self._search_notes(clearance, q, project, limit))
            if "messages" in kinds:
                hits.extend(self._search_messages(agent, clearance, q, project, limit))
            used_mode = mode
            if hits:
                break
        hits.sort(key=lambda h: h.score)
        return {
            "match": "all words" if used_mode == "and" else "any word",
            "results": [h.__dict__ for h in hits[:limit]],
        }

    def _search_chunks(
        self, clearance: str, q: str, project: str | None, limit: int
    ) -> list[SearchHit]:
        sens = visible_sensitivities(clearance)
        marks = ",".join("?" for _ in sens)
        params: list = [q, *sens]
        extra = ""
        if project:
            extra = "AND d.project = ?"
            params.append(project)
        rows = self.query(
            "SELECT c.id AS chunk_id, c.document_id, c.heading, c.start_char, d.title, d.rel_path, d.project, "
            "d.sensitivity, snippet(chunks_fts, 1, '[', ']', ' ... ', 24) AS snip, bm25(chunks_fts) AS score "
            "FROM chunks_fts JOIN chunks c ON c.id = chunks_fts.rowid JOIN documents d ON d.id = c.document_id "
            f"WHERE chunks_fts MATCH ? AND d.sensitivity IN ({marks}) {extra} ORDER BY score LIMIT ?",
            [*params, limit],
        )
        return [
            SearchHit(
                kind="document",
                id=r["document_id"],
                title=r["title"],
                snippet=r["snip"],
                location=f"{r['project']}/{r['rel_path']} > {r['heading']}",
                sensitivity=r["sensitivity"],
                score=r["score"],
                extra={"start_char": r["start_char"], "chunk_id": r["chunk_id"]},
            )
            for r in rows
        ]

    def _search_notes(
        self, clearance: str, q: str, project: str | None, limit: int
    ) -> list[SearchHit]:
        sens = visible_sensitivities(clearance)
        marks = ",".join("?" for _ in sens)
        params: list = [q, *sens]
        extra = ""
        if project:
            extra = "AND n.project = ?"
            params.append(project)
        rows = self.query(
            "SELECT n.id, n.title, n.project, n.sensitivity, n.version, n.updated_by, n.updated_at, "
            "snippet(notes_fts, 1, '[', ']', ' ... ', 24) AS snip, bm25(notes_fts) AS score "
            "FROM notes_fts JOIN notes n ON n.id = notes_fts.rowid "
            f"WHERE notes_fts MATCH ? AND n.sensitivity IN ({marks}) {extra} ORDER BY score LIMIT ?",
            [*params, limit],
        )
        return [
            SearchHit(
                kind="note",
                id=r["id"],
                title=r["title"],
                snippet=r["snip"],
                location=f"note {r['id']} v{r['version']} by {r['updated_by']} at {r['updated_at']}",
                sensitivity=r["sensitivity"],
                score=r["score"],
                extra={"project": r["project"]},
            )
            for r in rows
        ]

    def _search_messages(
        self, agent: str, clearance: str, q: str, project: str | None, limit: int
    ) -> list[SearchHit]:
        vis, vparams = self._message_visibility_sql(agent, clearance)
        params: list = [q, *vparams]
        extra = ""
        if project:
            extra = "AND m.project = ?"
            params.append(project)
        rows = self.query(
            "SELECT m.id, m.thread_id, m.sender, m.recipient, m.subject, m.sensitivity, m.created_at, "
            "snippet(messages_fts, 1, '[', ']', ' ... ', 24) AS snip, bm25(messages_fts) AS score "
            "FROM messages_fts JOIN messages m ON m.id = messages_fts.rowid "
            f"WHERE messages_fts MATCH ? AND {vis} {extra} ORDER BY score LIMIT ?",
            [*params, limit],
        )
        return [
            SearchHit(
                kind="message",
                id=r["id"],
                title=r["subject"] or f"message {r['id']}",
                snippet=r["snip"],
                location=f"thread {r['thread_id']}, {r['sender']} to {r['recipient']} at {r['created_at']}",
                sensitivity=r["sensitivity"],
                score=r["score"],
                extra={"thread_id": r["thread_id"]},
            )
            for r in rows
        ]

    # tokens -----------------------------------------------------------------

    def create_token(self, agent: str, label: str = "") -> tuple[int, str]:
        token = "brg_" + secrets.token_urlsafe(32)
        with self.transaction() as c:
            cur = c.execute(
                "INSERT INTO tokens(agent, token_sha256, label, created_at) VALUES (?, ?, ?, ?)",
                (agent, sha256_text(token), label, now_iso()),
            )
        return cur.lastrowid, token

    def agent_for_token(self, token: str) -> str | None:
        rows = self.query(
            "SELECT agent FROM tokens WHERE token_sha256 = ? AND revoked_at IS NULL",
            [sha256_text(token)],
        )
        return rows[0]["agent"] if rows else None

    def list_tokens(self) -> list[dict]:
        return [
            dict(r)
            for r in self.query(
                "SELECT id, agent, label, created_at, revoked_at FROM tokens ORDER BY id"
            )
        ]

    def revoke_token(self, token_id: int) -> bool:
        with self.transaction() as c:
            cur = c.execute(
                "UPDATE tokens SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                (now_iso(), token_id),
            )
        return cur.rowcount > 0

    # asks -------------------------------------------------------------------

    def begin_ask(
        self, asker: str, target: str, max_per_hour: int, stale_after_seconds: int
    ) -> int:
        """Reserve the single ask slot. Refuses when another ask is running or the hourly budget is spent."""
        now_epoch = time.time()
        with self.transaction() as c:
            c.execute(
                "UPDATE asks SET status='abandoned', ended_by='stale', finished_at=? "
                "WHERE status='running' AND started_epoch < ?",
                (now_iso(), now_epoch - stale_after_seconds),
            )
            running = c.execute(
                "SELECT id, asker, target FROM asks WHERE status='running'"
            ).fetchone()
            if running is not None:
                raise BridgeError(
                    f"another ask is running ({running['asker']} asking {running['target']}, ask {running['id']}). "
                    "Asks run one at a time and cannot be nested. Send a message with bridge_send_message instead."
                )
            used = c.execute(
                "SELECT count(*) AS n FROM asks WHERE started_epoch >= ?",
                (now_epoch - 3600,),
            ).fetchone()["n"]
            if used >= max_per_hour:
                raise BridgeError(
                    f"hourly ask budget spent ({used} of {max_per_hour}). Send a message with bridge_send_message instead."
                )
            cur = c.execute(
                "INSERT INTO asks(asker, target, status, started_at, started_epoch) VALUES (?, ?, 'running', ?, ?)",
                (asker, target, now_iso(), now_epoch),
            )
        return cur.lastrowid

    def finish_ask(self, ask_id: int, status: str, ended_by: str, **fields) -> None:
        allowed = {
            "question_message_id",
            "answer_message_id",
            "duration_ms",
            "exit_code",
            "pid",
        }
        sets = ["status = ?", "ended_by = ?", "finished_at = ?"]
        params: list = [status, ended_by, now_iso()]
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(key)
            sets.append(f"{key} = ?")
            params.append(value)
        with self.transaction() as c:
            c.execute(
                f"UPDATE asks SET {', '.join(sets)} WHERE id = ?", (*params, ask_id)
            )

    def set_ask_pid(self, ask_id: int, pid: int) -> None:
        with self.transaction() as c:
            c.execute("UPDATE asks SET pid = ? WHERE id = ?", (pid, ask_id))

    def list_asks(self, limit: int = 20) -> list[dict]:
        return [
            dict(r)
            for r in self.query("SELECT * FROM asks ORDER BY id DESC LIMIT ?", [limit])
        ]

    # audit ------------------------------------------------------------------

    def audit(
        self,
        agent: str,
        transport: str,
        tool: str,
        args: dict,
        ok: bool,
        duration_ms: int,
        detail: str = "",
    ) -> None:
        with self.transaction() as c:
            c.execute(
                "INSERT INTO audit(at, agent, transport, tool, args, ok, duration_ms, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    now_iso(),
                    agent,
                    transport,
                    tool,
                    json.dumps(args, ensure_ascii=False)[:2000],
                    int(ok),
                    duration_ms,
                    detail[:2000],
                ),
            )

    def list_audit(self, limit: int = 50, agent: str | None = None) -> list[dict]:
        if agent:
            rows = self.query(
                "SELECT * FROM audit WHERE agent = ? ORDER BY id DESC LIMIT ?",
                [agent, limit],
            )
        else:
            rows = self.query("SELECT * FROM audit ORDER BY id DESC LIMIT ?", [limit])
        return [dict(r) for r in rows]
