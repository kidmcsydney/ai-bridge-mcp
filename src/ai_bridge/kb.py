"""Index markdown knowledge bases into the shared store.

Each project in config.toml names one or more root folders. Files matching the
include globs are split into chunks at headings and indexed for full-text search.
Indexing only reads files. It never writes to the source folders.
"""

from __future__ import annotations

import fcntl
import fnmatch
import hashlib
import os
import stat as stat_module
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .config import CONFIDENTIAL, NORMAL, ProjectSpec, Settings
from .store import Store

MAX_FILE_BYTES = 8 * 1024 * 1024
TARGET_CHUNK_CHARS = 2400
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
SENSITIVITY_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:\*\*|__)?sensitivity(?:\*\*|__)?\s*:\s*(?:\*\*|__)?\s*([a-z]+)",
    re.IGNORECASE,
)
SENSITIVITY_WORDS = {
    "confidential": CONFIDENTIAL,
    "internal": CONFIDENTIAL,
    "private": CONFIDENTIAL,
    "restricted": CONFIDENTIAL,
    "normal": NORMAL,
    "public": NORMAL,
    "shareable": NORMAL,
}
SKIP_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".idea",
    "dist",
    "build",
}


@dataclass
class IndexReport:
    project: str
    scanned: int = 0
    added: int = 0
    updated: int = 0
    unchanged: int = 0
    removed: int = 0
    skipped: list[str] = field(default_factory=list)
    missing_roots: list[str] = field(default_factory=list)


def detect_sensitivity(text: str, rel_path: str, spec: ProjectSpec) -> str:
    """confidential_globs win, then a "Sensitivity:" line near the top, then the project default."""
    for pattern in spec.confidential_globs:
        if fnmatch.fnmatch(rel_path, pattern):
            return CONFIDENTIAL
    for line in text.splitlines()[:60]:
        match = SENSITIVITY_RE.match(line)
        if match:
            word = match.group(1).lower()
            if word in SENSITIVITY_WORDS:
                return SENSITIVITY_WORDS[word]
    return spec.default_sensitivity


def title_of(text: str, fallback: str) -> str:
    for line in text.splitlines()[:80]:
        match = HEADING_RE.match(line)
        if match and len(match.group(1)) == 1:
            return match.group(2).strip()
    return fallback


def chunk_markdown(text: str) -> list[tuple[str, int, str]]:
    """Split text into (heading path, start offset, chunk text) pieces of roughly TARGET_CHUNK_CHARS."""
    sections: list[tuple[str, int, str]] = []
    stack: list[tuple[int, str]] = []
    current_heading = ""
    current_start = 0
    buffer: list[str] = []
    offset = 0

    def flush(end_offset: int) -> None:
        body = "".join(buffer)
        if body.strip():
            sections.append((current_heading, current_start, body))

    in_fence = False
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
        match = None if in_fence else HEADING_RE.match(line.rstrip("\n"))
        if match:
            flush(offset)
            level = len(match.group(1))
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, match.group(2).strip()))
            current_heading = " > ".join(name for _, name in stack)
            current_start = offset
            buffer = [line]
        else:
            buffer.append(line)
        offset += len(line)
    flush(offset)

    chunks: list[tuple[str, int, str]] = []
    for heading, start, body in sections:
        if len(body) <= TARGET_CHUNK_CHARS * 1.5:
            chunks.append((heading, start, body))
            continue
        piece_start = start
        piece: list[str] = []
        size = 0
        for para in re.split(r"(\n\s*\n)", body):
            if size + len(para) > TARGET_CHUNK_CHARS and size > 0:
                chunks.append((heading, piece_start, "".join(piece)))
                piece_start += size
                piece, size = [], 0
            while len(para) > TARGET_CHUNK_CHARS * 2:
                head, para = para[:TARGET_CHUNK_CHARS], para[TARGET_CHUNK_CHARS:]
                chunks.append((heading, piece_start, head))
                piece_start += len(head)
            piece.append(para)
            size += len(para)
        if piece and "".join(piece).strip():
            chunks.append((heading, piece_start, "".join(piece)))
    return chunks


def iter_files(spec: ProjectSpec) -> Iterator[tuple[Path, Path]]:
    seen: set[Path] = set()
    for root in spec.roots:
        if not root.exists() or root.is_symlink() or root.name.startswith("."):
            continue
        base = root.parent if root.is_file() else root
        for pattern in spec.include:
            if Path(pattern).is_absolute() or ".." in Path(pattern).parts:
                raise ValueError("Project globs must stay within their root.")
            for path in [root] if root.is_file() else sorted(root.glob(pattern)):
                rel = path.relative_to(base)
                if path.suffix.lower() not in {".md", ".markdown"}:
                    continue
                if any(part.startswith(".") or part in SKIP_DIRS for part in rel.parts):
                    continue
                resolved = path.resolve()
                if (
                    resolved != base.resolve() / rel
                    or resolved in seen
                    or not path.is_file()
                ):
                    continue
                seen.add(resolved)
                yield path, base


def _read_markdown(root, path):
    # Open each component relative to a held directory descriptor, without following links.
    parts = path.relative_to(root).parts
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    directory = os.open(root, flags | os.O_DIRECTORY)
    try:
        for name in parts[:-1]:
            child = os.open(name, flags | os.O_DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = child
        with os.fdopen(os.open(parts[-1], flags, dir_fd=directory), "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat_module.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return None
            data = handle.read(MAX_FILE_BYTES + 1)
            if len(data) > MAX_FILE_BYTES or b"\x00" in data:
                return None
            return info, data
    finally:
        os.close(directory)


@contextmanager
def index_lock(settings: Settings, wait: bool) -> Iterator[bool]:
    settings.home.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = settings.home / "index.lock"
    with os.fdopen(
        os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+"
    ) as handle:
        try:
            fcntl.flock(
                handle, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB
            )
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def index_project(store: Store, spec: ProjectSpec) -> IndexReport:
    report = IndexReport(project=spec.name)
    report.missing_roots = [str(r) for r in spec.roots if not r.exists()]
    known = store.document_state(spec.name)
    present: set[str] = set()
    for path, root in iter_files(spec):
        report.scanned += 1
        key = str(path.resolve())
        result = _read_markdown(root, path)
        if result is None:
            report.skipped.append(f"{path} (linked, binary or oversized file)")
            continue
        stat, raw = result
        present.add(key)
        previous = known.get(key)
        digest = hashlib.sha256(raw).hexdigest()
        text = raw.decode("utf-8", errors="replace")
        rel_path = str(path.relative_to(root))
        sensitivity = detect_sensitivity(text, rel_path, spec)
        if previous and previous[2:] == (digest, sensitivity, rel_path):
            if previous[0] != stat.st_mtime:
                store.touch_document_mtime(key, stat.st_mtime)
            report.unchanged += 1
            continue
        store.upsert_document(
            project=spec.name,
            path=key,
            rel_path=rel_path,
            title=title_of(text, path.stem),
            sensitivity=sensitivity,
            sha256=digest,
            size=stat.st_size,
            mtime=stat.st_mtime,
            body=text,
            chunks=chunk_markdown(text),
        )
        if previous:
            report.updated += 1
        else:
            report.added += 1
    gone = [p for p in known if p not in present]
    if gone and not report.missing_roots:
        report.removed = store.remove_documents(gone)
    elif gone:
        report.skipped.append(
            f"kept {len(gone)} indexed files because a root folder is missing"
        )
    return report


def index_all(
    store: Store, settings: Settings, project: str | None = None, wait: bool = True
) -> list[IndexReport] | None:
    """Index every configured project, or one. Returns None if another process holds the lock and wait is False."""
    with index_lock(settings, wait) as got:
        if not got:
            return None
        specs = (
            [settings.projects[project]]
            if project
            else list(settings.projects.values())
        )
        return [index_project(store, spec) for spec in specs]
