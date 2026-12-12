"""The library on disk: Markdown files of facts, an inbox of unfiled posts, an intake log and INDEX.md.

Layout (under `memory.path`, default ~/memory-library):

    INDEX.md                    generated list of every file
    README.md                   what the library is
    personal/traits.md          one topic per file; facts are bullets
    people/sam.md
    _inbox/<stamp>-<id>.md      posts waiting for the librarian
    _inbox/failed/              posts the librarian could not file
    _log/2026-12.md             every intake: raw text plus what was filed

A topic file looks like:

    ---
    title: Physical traits
    summary: Height, build and other physical facts.
    updated: 2026-12-09T14:03:00
    ---

    # Physical traits

    - Height is 5'8". <!-- id=k3f9a2 added=2026-12-09 source=claude-code -->

Bullets without the trailing comment (hand-written ones) are still facts; they get an id the next time the file
is saved. Other lines are kept as they are.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import os
import re
import secrets
import tempfile
import time
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

INDEX = "INDEX.md"
README = "README.md"
INBOX = "_inbox"
FAILED = "_inbox/failed"
LOG = "_log"
LOCK = ".library.lock"
RESERVED = {INDEX, README}

# Folders the librarian starts with. It may create others.
SEED_FOLDERS = {
    "personal": "About the user: traits, preferences, health, history, routines.",
    "people": "One file per person the user knows (family, friends, coworkers).",
    "projects": "One file per project: goals, decisions, status.",
    "work": "Job, employer, career.",
    "places": "Home, places the user goes, travel.",
    "tech": "Devices, setup, tools, accounts (never passwords or keys).",
    "agents": "Notes agents leave for each other about ongoing tasks.",
    "misc": "Anything that fits nowhere else.",
}

LIBRARY_README = """# Memory library

Shared memory for the user's AI agents. Agents post through the mcp-proxy `memory_post` tool and a librarian model
files each fact into the right topic file. Agents read it back with `memory_recall` and `memory_read`.

- `INDEX.md` lists every topic file (generated; do not edit).
- Each topic file is a list of facts. Edit them by hand if you like: keep one fact per `- ` bullet.
- `_inbox/` holds posts not yet filed; `_inbox/failed/` holds posts the librarian could not file.
- `_log/` records every post and what was filed from it.

Folders:
""" + "\n".join(f"- `{name}/`: {desc}" for name, desc in SEED_FOLDERS.items()) + "\n"

_SEGMENT = r"[a-z0-9][a-z0-9-]{0,47}"
# Topic files always sit in a folder, so they can never collide with INDEX.md or README.md at the root
# (macOS disks are case-insensitive: "index.md" would overwrite INDEX.md).
_TOPIC_PATH = re.compile(rf"^{_SEGMENT}(/{_SEGMENT}){{1,2}}\.md$")
_META = re.compile(r"\s*<!--\s*(.*?)\s*-->\s*$")
_BULLET = re.compile(r"^[-*] (.+)$")
_WORD = re.compile(r"[a-z0-9']+")


class LibraryError(ValueError):
    pass


def now_iso() -> str:
    return datetime.now().replace(microsecond=0).isoformat()


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def new_id() -> str:
    return secrets.token_hex(3)


def normalize_topic_path(raw: str) -> str:
    """Turn a librarian-supplied path into a safe relative topic path, or raise LibraryError."""
    path = (raw or "").strip().strip("/").lower().replace("\\", "/").replace(" ", "-").replace("_", "-")
    if not path.endswith(".md"):
        path += ".md"
    if not _TOPIC_PATH.match(path):
        raise LibraryError(f"bad topic path {raw!r}: use lowercase folder/name.md, at most 3 levels deep")
    return path


def clean_fact(text: str) -> str:
    """One line, no comment markers, so a fact can never break the file format."""
    text = (text or "").replace("<!--", " ").replace("-->", " ")
    return " ".join(text.split())


def fact_key(text: str) -> str:
    return " ".join(_WORD.findall(text.lower()))


@dataclass
class Entry:
    id: str
    text: str
    meta: dict[str, str] = field(default_factory=dict)

    def render(self) -> str:
        meta = {"id": self.id, **{k: v for k, v in self.meta.items() if k != "id"}}
        tail = " ".join(f"{k}={v}" for k, v in meta.items() if v)
        return f"- {self.text} <!-- {tail} -->"


@dataclass
class Doc:
    path: str
    title: str
    summary: str = ""
    updated: str = ""
    # Body is a list of lines, where a fact is an Entry and anything else is kept as a str.
    body: list[Entry | str] = field(default_factory=list)

    @property
    def entries(self) -> list[Entry]:
        return [b for b in self.body if isinstance(b, Entry)]

    def find(self, entry_id: str) -> Entry | None:
        return next((e for e in self.entries if e.id == entry_id), None)

    def render(self) -> str:
        lines = ["---", f"title: {self.title}", f"summary: {self.summary}", f"updated: {self.updated}", "---", ""]
        body = [b.render() if isinstance(b, Entry) else b for b in self.body]
        while body and body[-1] == "":
            body.pop()
        return "\n".join(lines + body) + "\n"


def title_from_path(path: str) -> str:
    return Path(path).stem.replace("-", " ").capitalize()


def parse_doc(path: str, text: str) -> Doc:
    title, summary, updated = "", "", ""
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
        if end is not None:
            for line in lines[1:end]:
                key, _, value = line.partition(":")
                key, value = key.strip().lower(), value.strip()
                if key == "title":
                    title = value
                elif key == "summary":
                    summary = value
                elif key == "updated":
                    updated = value
            lines = lines[end + 1:]
            if lines and lines[0] == "":
                lines = lines[1:]
    body: list[Entry | str] = []
    for line in lines:
        m = _BULLET.match(line)
        if not m:
            body.append(line)
            continue
        content, meta = m.group(1), {}
        mm = _META.search(content)
        if mm:
            content = content[: mm.start()]
            for pair in mm.group(1).split():
                k, _, v = pair.partition("=")
                if k:
                    meta[k] = v
        body.append(Entry(id=meta.get("id") or new_id(), text=content.strip(), meta=meta))
    if not title:
        heading = next((b for b in body if isinstance(b, str) and b.startswith("# ")), None)
        title = heading[2:].strip() if heading else title_from_path(path)
    return Doc(path=path, title=title, summary=summary, updated=updated, body=body)


def new_doc(path: str, title: str | None, summary: str | None) -> Doc:
    title = clean_fact(title or "") or title_from_path(path)
    return Doc(path=path, title=title, summary=clean_fact(summary or ""), body=[f"# {title}", ""])


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


@dataclass
class InboxItem:
    path: Path
    id: str
    source: str
    received: str
    attempts: int
    content: str


class Library:
    def __init__(self, root: Path | str):
        self.root = Path(root).expanduser()

    # ---- setup --------------------------------------------------------

    def ensure(self) -> None:
        """Create the folders and starter files if missing. Safe to call every start."""
        self.root.mkdir(parents=True, exist_ok=True)
        for sub in (INBOX, FAILED, LOG):
            (self.root / sub).mkdir(parents=True, exist_ok=True)
        if not (self.root / README).exists():
            atomic_write(self.root / README, LIBRARY_README)
        gitignore = self.root / ".gitignore"
        if not gitignore.exists():
            atomic_write(gitignore, f"{LOCK}\n.*.tmp\n.DS_Store\n")
        for keep in (INBOX, FAILED, LOG):
            marker = self.root / keep / ".gitkeep"
            if not marker.exists():
                marker.touch()
        if not (self.root / INDEX).exists():
            self.write_index()

    # ---- locking ------------------------------------------------------

    def _try_lock(self, fh: Any, deadline: float) -> bool:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() > deadline:
                raise TimeoutError(f"library at {self.root} is locked by another process") from None
            return False

    @contextlib.contextmanager
    def lock(self, timeout: float = 600) -> Iterator[None]:
        """Exclusive lock across processes (server, CLI, nightly sync). Blocks up to `timeout` seconds."""
        self.root.mkdir(parents=True, exist_ok=True)
        with open(self.root / LOCK, "a") as fh:
            deadline = time.monotonic() + timeout
            while not self._try_lock(fh, deadline):
                time.sleep(0.2)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    @contextlib.asynccontextmanager
    async def alock(self, timeout: float = 600) -> AsyncIterator[None]:
        """Same lock, waited for without blocking the event loop."""
        self.root.mkdir(parents=True, exist_ok=True)
        with open(self.root / LOCK, "a") as fh:
            deadline = time.monotonic() + timeout
            while not self._try_lock(fh, deadline):
                await asyncio.sleep(0.2)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    # ---- topic files --------------------------------------------------

    def topic_paths(self) -> list[str]:
        if not self.root.exists():
            return []
        out = []
        for p in sorted(self.root.rglob("*.md")):
            rel = p.relative_to(self.root).as_posix()
            if rel in RESERVED or rel.startswith(("_", ".")) or "/." in rel or "/_" in rel:
                continue
            out.append(rel)
        return out

    def load(self, path: str) -> Doc | None:
        file = self.root / path
        if not file.is_file():
            return None
        return parse_doc(path, file.read_text(encoding="utf-8"))

    def load_all(self) -> list[Doc]:
        return [d for d in (self.load(p) for p in self.topic_paths()) if d is not None]

    def save(self, doc: Doc) -> None:
        doc.updated = now_iso()
        atomic_write(self.root / doc.path, doc.render())

    def read_text(self, path: str) -> str:
        """Raw text of INDEX.md, README.md or a topic file.

        Only those: the intake log and the inbox hold raw posts, including ones the injection screen blocked, so they
        are never served. Anything outside the library is refused too.
        """
        rel = (path or INDEX).strip().lstrip("/")
        if rel.upper() == INDEX:
            rel = INDEX
        target = (self.root / rel).resolve()
        if self.root.resolve() not in target.parents or target.suffix != ".md":
            raise LibraryError(f"{path!r} is not a file in the library")
        rel = target.relative_to(self.root.resolve()).as_posix()
        if rel not in RESERVED and rel not in self.topic_paths():
            raise LibraryError(f"{path!r} is not a topic file; call memory_read with no path to see the index")
        if not target.is_file():
            raise LibraryError(f"no file {rel!r}; call memory_read with no path to see the index")
        return target.read_text(encoding="utf-8")

    # ---- index --------------------------------------------------------

    def write_index(self, docs: list[Doc] | None = None) -> None:
        docs = self.load_all() if docs is None else docs
        lines = ["# Library index", "", f"_Generated {now_iso()}. {plural(len(docs), 'file')}._", ""]
        folder = None
        for d in sorted(docs, key=lambda d: d.path):
            top = d.path.split("/")[0] if "/" in d.path else "(root)"
            if top != folder:
                folder = top
                lines += [f"## {top}", ""]
            summary = f": {d.summary}" if d.summary else ""
            lines.append(f"- [{d.title}]({d.path}){summary} ({plural(len(d.entries), 'fact')}, "
                         f"updated {d.updated or '?'})")
        atomic_write(self.root / INDEX, "\n".join(lines).rstrip() + "\n")

    # ---- inbox --------------------------------------------------------

    def add_to_inbox(self, content: str, source: str) -> InboxItem:
        item_id = new_id()
        received = now_iso()
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        path = self.root / INBOX / f"{stamp}-{item_id}.md"
        item = InboxItem(path=path, id=item_id, source=clean_fact(source) or "unknown", received=received,
                         attempts=0, content=content)
        self._write_inbox(item)
        return item

    def _write_inbox(self, item: InboxItem) -> None:
        head = f"---\nid: {item.id}\nsource: {item.source}\nreceived: {item.received}\nattempts: {item.attempts}\n---\n"
        atomic_write(item.path, head + item.content.rstrip() + "\n")

    def inbox(self) -> list[InboxItem]:
        folder = self.root / INBOX
        if not folder.exists():
            return []
        items = []
        for p in sorted(folder.glob("*.md")):
            text = p.read_text(encoding="utf-8")
            meta: dict[str, str] = {}
            body = text
            if text.startswith("---\n"):
                head, sep, rest = text[4:].partition("\n---\n")
                if sep:
                    body = rest
                    for line in head.splitlines():
                        k, _, v = line.partition(":")
                        meta[k.strip()] = v.strip()
            items.append(InboxItem(path=p, id=meta.get("id") or p.stem, source=meta.get("source", "unknown"),
                                   received=meta.get("received", ""), attempts=int(meta.get("attempts") or 0),
                                   content=body.strip()))
        return items

    def bump_attempts(self, item: InboxItem) -> None:
        item.attempts += 1
        self._write_inbox(item)

    def fail_item(self, item: InboxItem) -> Path:
        target = self.root / FAILED / item.path.name
        os.replace(item.path, target)
        return target

    # ---- intake log ---------------------------------------------------

    def log_blocked(self, kind: str, source: str, text: str, reason: str) -> None:
        """Record a post or lookup the screen refused (first 500 characters, quoted)."""
        log = self.root / LOG / f"{datetime.now():%Y-%m}.md"
        quoted = "\n".join(f"> {line}" if line else ">" for line in text[:500].splitlines())
        lines = [f"## {now_iso()} · {clean_fact(source)} · BLOCKED {kind}", "", quoted, "", f"- reason: {reason}"]
        existing = log.read_text(encoding="utf-8") if log.exists() else f"# Intake log {datetime.now():%Y-%m}\n"
        atomic_write(log, existing.rstrip() + "\n\n" + "\n".join(lines) + "\n")

    def scrub_files(self, scrubber: Any) -> dict[str, str]:
        """Run `scrubber(text) -> (text, counts)` over every .md file; rewrite the ones that change."""
        changed: dict[str, str] = {}
        for p in sorted(self.root.rglob("*.md")):
            rel = p.relative_to(self.root).as_posix()
            if rel.startswith(".git/"):
                continue
            text = p.read_text(encoding="utf-8")
            cleaned, counts = scrubber(text)
            if counts:
                atomic_write(p, cleaned)
                changed[rel] = ", ".join(f"{n} {k}" for k, n in sorted(counts.items()))
        return changed

    def log_intake(self, item: InboxItem, applied: list[str], note: str = "") -> None:
        log = self.root / LOG / f"{datetime.now():%Y-%m}.md"
        quoted = "\n".join(f"> {line}" if line else ">" for line in item.content.splitlines())
        lines = [f"## {now_iso()} · {item.source} · post {item.id}", "", quoted, ""]
        lines += [f"- {a}" for a in applied] or ["- (nothing filed)"]
        if note:
            lines.append(f"- note: {note}")
        existing = log.read_text(encoding="utf-8") if log.exists() else f"# Intake log {datetime.now():%Y-%m}\n"
        atomic_write(log, existing.rstrip() + "\n\n" + "\n".join(lines) + "\n")
