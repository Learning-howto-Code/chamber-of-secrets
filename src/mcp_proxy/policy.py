"""Which backend may see a server, and which tools the worker may call."""

from __future__ import annotations

import re
from fnmatch import fnmatchcase
from typing import Any, Literal

from .config import ALWAYS_LOCAL

Privacy = Literal["private", "public"]

# Words in a tool name that mean it only looks things up / changes something. Used for read-only runs
# (requests queued while the Mac was offline). A write word always wins, so unknown tools stay blocked.
READ_WORDS = {
    "get", "list", "search", "find", "read", "check", "fetch", "query", "inspect", "status", "info",
    "describe", "lookup", "show", "count", "preview", "state", "position", "volume", "shuffle", "repeat",
}
WRITE_WORDS = {
    "set", "send", "play", "pause", "playpause", "next", "previous", "delete", "create", "update", "start",
    "stop", "cancel", "upload", "save", "remove", "trash", "move", "print", "skip", "clear", "edit", "run",
    "call", "import", "rotate", "scale", "lay", "merge", "center", "extend", "slice", "make", "record",
    "assess", "reread", "resume", "forward", "reply", "label", "unlabel", "mark", "unmark", "share", "copy",
    "write", "add", "approve", "generate", "snapshot", "frame", "stream", "setup", "connect", "apply",
    "draft", "untrash", "bridge", "drying", "download", "attachment",
}


def _words(name: str) -> set[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)
    return {w for w in re.split(r"[^a-zA-Z0-9]+", spaced.lower()) if w}


def _match(name: str, patterns: list[str]) -> bool:
    lowered = name.lower()
    return any(fnmatchcase(lowered, p.lower()) for p in patterns or [])


class Policy:
    def __init__(self, cfg: dict[str, Any]):
        routing = cfg.get("routing", {})
        self.private = list(routing.get("private") or [])
        self.public = list(routing.get("public") or [])
        default = routing.get("default", "private")
        self.default: Privacy = "public" if default == "public" else "private"
        tools = cfg.get("tools", {})
        self.deny = list(tools.get("deny") or [])
        self.allow = list(tools.get("allow") or [])
        self.deny_destructive = bool(tools.get("deny_destructive", True))
        self.redact = list((cfg.get("redact") or {}).get("servers") or []) + ALWAYS_LOCAL

    def always_local(self, server: str) -> bool:
        return _match(server, ALWAYS_LOCAL)

    def privacy(self, server: str) -> Privacy:
        # ALWAYS_LOCAL beats config; then private wins if a server matches both lists.
        if self.always_local(server) or _match(server, self.private):
            return "private"
        if _match(server, self.public):
            return "public"
        return self.default

    def redacts(self, server: str) -> bool:
        return _match(server, self.redact)

    @staticmethod
    def tool_read_only(name: str, read_only_hint: bool | None = None, destructive_hint: bool | None = None) -> bool:
        """True only for tools that clearly just read. Unknown or mixed names count as writes."""
        words = _words(name)
        if destructive_hint or words & WRITE_WORDS:
            return False
        return bool(read_only_hint) or bool(words & READ_WORDS)

    def tool_allowed(self, server: str, tool: str, destructive_hint: bool | None = None) -> bool:
        """`allow` wins; then `deny`; then tools the server itself marks destructive are off (unless
        `tools.deny_destructive: false`), so a new or renamed tool that deletes things is not on by default."""
        qualified = f"{server}__{tool}"
        if _match(qualified, self.allow):
            return True
        if _match(qualified, self.deny):
            return False
        return not (self.deny_destructive and destructive_hint)
