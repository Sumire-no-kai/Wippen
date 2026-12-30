"""User-approved memory and the separate queue of proposed items."""

import hashlib
import os
import sqlite3
import stat
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from unicodedata import normalize
from uuid import uuid4

from .memory_privacy import redact_memory
from .session_visibility import SESSION_ID, is_hidden

ITEM_LIMIT = 1_000
LOADED_LIMIT = 10_000
LOADED_COUNT = 20
PENDING_LIMIT = 200
MEMORY_CONTEXT_HEADING = "\n\nApproved memory from earlier sessions:\n"
# The version changes only when an older Wippen would misread or damage the
# store. Rows are written by column name, so a later version can add a
# nullable column without changing it. Version 0 is the first release,
# which recorded none; its tables are the same.
SCHEMA_VERSION = 1
_FIELDS = "id, text, scope, project, session_id, sequence, dream_id, added_at"
_INSERT = f"({_FIELDS}, text_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"


class MemoryItemError(ValueError):
    """A candidate or approval could not be recorded."""


def saved_memory_context(started: dict) -> dict:
    """Read an immutable memory snapshot, including the legacy b5 prompt encoding."""
    identifiers = started.get("memory_loaded")
    if not isinstance(identifiers, list) or not identifiers or not all(isinstance(identifier, str) for identifier in identifiers):
        return {}
    context = started.get("memory_context")
    if context is None:
        system = started.get("system", "")
        # b5 stored the generated section in the system prompt alone. Only
        # slice it when there is one unambiguous heading.
        if not isinstance(system, str) or system.count(MEMORY_CONTEXT_HEADING) != 1:
            return {}
        _, heading, body = system.partition(MEMORY_CONTEXT_HEADING)
        context = heading + body
    if not isinstance(context, str) or not context.startswith(MEMORY_CONTEXT_HEADING):
        return {}
    return {"memory_loaded": identifiers, "memory_context": context}


def project_key(identity: str) -> str:
    return hashlib.sha256(os.fsencode(os.path.normcase(identity))).hexdigest()


@dataclass(frozen=True)
class MemoryItem:
    id: str
    text: str
    scope: str
    project: str
    session_id: str
    sequence: int | None
    dream_id: str | None
    added_at: str

    def values(self) -> tuple:
        return (self.id, self.text, self.scope, self.project, self.session_id, self.sequence,
                self.dream_id, self.added_at)


def _has_table(db, name: str) -> bool:
    # A process can stop after creating the file and before its first commit
    # creates the tables. Such a store reads as empty until the next write.
    return db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def _key(text: str) -> str:
    return " ".join(normalize("NFKC", text).casefold().split())


def applies(item: MemoryItem, project: str, scope: str) -> str | None:
    """Return why an approved item does not apply to new sessions in this project, or None."""
    if scope == "off":
        return "memory.read is off"
    if item.scope == "all":
        return None
    if item.scope == "project":
        return None if item.project == project else "another project"
    # Fail closed: a scope this version does not know loads nowhere.
    return "unknown scope"


@dataclass(frozen=True)
class MemoryLoad:
    """The approved items a new session loads, and the applicable ones the caps left out."""

    items: tuple[MemoryItem, ...] = ()
    skipped: tuple[MemoryItem, ...] = ()

    def cap_warning(self) -> str | None:
        """Name what the caps left out, like the warning for personal rules over their caps."""
        if not self.skipped:
            return None
        count = len(self.items) + len(self.skipped)
        return (f"Approved memory is over the load limit. {len(self.skipped)} of {count} items that apply here "
                f"did not load: a new session loads at most {LOADED_COUNT} items and {LOADED_LIMIT:,} characters, "
                "newest approval first. Use /memory delete ID to make room.")


class MemoryStore:
    """One private database with atomic moves between pending and approved."""

    def __init__(self, directory: Path, secrets: tuple[str, ...] = (), *, log_dir: Path | None = None):
        self.path = directory / "memory.sqlite3"
        self.secrets = secrets
        self.log_dir = log_dir

    def _current(self, identifier: str, stamp: str, claim: ExitStack | None = None) -> bool:
        """Check the path again. An open handle can outlive a deleted log."""
        from .events import _lock_writer
        from ..tools.recall_index import revision
        from ..tools.recall_past import _open_history

        if self.log_dir is None or not SESSION_ID.fullmatch(identifier):
            return False
        path = self.log_dir / f"{identifier}.jsonl"
        try:
            if not stat.S_ISREG(path.lstat().st_mode):
                return False
            with ExitStack() as check:
                stream = (claim or check).enter_context(_open_history(path))
                if claim is not None:
                    _lock_writer(stream.fileno())
                return not is_hidden(path) and revision(os.fstat(stream.fileno())) == stamp.partition(" ")[0]
        except (OSError, ValueError):
            return False

    def _available(self, db, item: MemoryItem, claim: ExitStack | None = None) -> bool:
        if item.dream_id is None:
            return True
        row = db.execute("SELECT revision FROM consolidated WHERE session_id = ?", (item.session_id,)).fetchone()
        return row is not None and self._current(item.session_id, row[0], claim)

    @contextmanager
    def _connect(self, *, write=False):
        if write:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            except FileExistsError:
                pass
        info = self.path.lstat()
        if not stat.S_ISREG(info.st_mode) or os.name != "nt" and info.st_mode & 0o077:
            raise MemoryItemError("The memory store must be a private regular file.")
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            if write:
                # Check the version inside the write lock so it cannot change before the write.
                db.execute("BEGIN IMMEDIATE")
            version, = db.execute("PRAGMA user_version").fetchone()
            if version > SCHEMA_VERSION:
                raise MemoryItemError("The memory store was written by a newer version of Wippen. "
                                      "Update Wippen to read or change it.")
            if write:
                for table in ("pending", "approved"):
                    db.execute(f"CREATE TABLE IF NOT EXISTS {table} ("
                               "id TEXT PRIMARY KEY, text TEXT NOT NULL, scope TEXT NOT NULL, project TEXT NOT NULL, "
                               "session_id TEXT NOT NULL, sequence INTEGER, dream_id TEXT, added_at TEXT NOT NULL, "
                               "text_key TEXT NOT NULL)")
                db.execute("CREATE TABLE IF NOT EXISTS consolidated (session_id TEXT PRIMARY KEY, revision TEXT NOT NULL)")
                if version < SCHEMA_VERSION:
                    db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            yield db

    def items(self, table: str, *, source: str | None = None,
              unavailable: list[str] | None = None) -> tuple[MemoryItem, ...]:
        """Return reviewable rows and optionally collect IDs that only allow rejection."""
        if table not in ("pending", "approved"):
            raise ValueError("Unknown memory queue.")
        try:
            with self._connect() as db:
                if not _has_table(db, table):
                    return ()
                query = f"SELECT {_FIELDS} FROM {table}"
                args = ()
                if source is not None:
                    query += " WHERE session_id = ?"
                    args = (source,)
                query += " ORDER BY added_at DESC, id"
                items = []
                for row in db.execute(query, args):
                    item = MemoryItem(*row)
                    if table != "pending" or self._available(db, item):
                        items.append(item)
                    elif unavailable is not None:
                        unavailable.append(item.id)
                return tuple(items)
        except FileNotFoundError:
            return ()

    def load(self, project: str, scope: str) -> "MemoryLoad":
        """Choose what a new session in this project loads: newest approval first, within the caps."""
        if scope == "off":
            return MemoryLoad()
        loaded, skipped = [], []
        size = 0
        for item in self.items("approved"):
            if applies(item, project, scope) is not None:
                continue
            text = redact_memory(item.text, self.secrets)
            if len(loaded) < LOADED_COUNT and size + len(text) <= LOADED_LIMIT:
                loaded.append(replace(item, text=text))
                size += len(text)
            else:
                skipped.append(item)
        return MemoryLoad(tuple(loaded), tuple(skipped))

    def loaded(self, project: str, scope: str) -> tuple[MemoryItem, ...]:
        return self.load(project, scope).items

    def _text(self, text: str) -> str:
        clean = redact_memory(text, self.secrets)
        clean = "".join(char if char.isprintable() or char == "\n" else " " for char in clean).strip()
        if not 0 < len(clean) <= ITEM_LIMIT:
            raise MemoryItemError(f"A memory item must contain 1 to {ITEM_LIMIT:,} characters.")
        return clean

    @staticmethod
    def _duplicate(db, item, *, ignore: str = "") -> bool:
        for table in ("pending", "approved"):
            if db.execute(f"SELECT 1 FROM {table} WHERE id != ? AND text_key = ? AND scope = ? "
                          "AND (scope = 'all' OR project = ?)",
                          (ignore, _key(item.text), item.scope, item.project)).fetchone():
                return True
        return False

    def propose(self, text: str, scope: str, project: str, session_id: str, *,
                sequence: int | None = None, dream_id: str | None = None) -> MemoryItem | None:
        item = MemoryItem(uuid4().hex[:12], self._text(text), scope, project,
                          session_id, sequence, dream_id, datetime.now(UTC).isoformat())
        if scope not in ("all", "project") or (sequence is None) == (dream_id is None):
            raise MemoryItemError("A proposal needs a scope and one source.")
        with self._connect(write=True) as db:
            if self._duplicate(db, item):
                return None
            count, = db.execute("SELECT count(*) FROM pending").fetchone()
            if count >= PENDING_LIMIT:
                raise MemoryItemError(f"The approval list is full ({PENDING_LIMIT} candidates).")
            db.execute(f"INSERT INTO pending {_INSERT}", (*item.values(), _key(item.text)))
        return item

    def change(self, verb: str, identifier: str, value: str = "") -> None:
        """Apply a user command, preserving the item's provenance."""
        # Keep the source claimed until the approval transaction finishes.
        with ExitStack() as claim, self._connect(write=True) as db:
            table = "approved" if verb == "delete" else "pending"
            row = db.execute(f"SELECT {_FIELDS} FROM {table} WHERE id = ?", (identifier,)).fetchone()
            if row is None and verb == "edit":
                table = "approved"
                row = db.execute(f"SELECT {_FIELDS} FROM {table} WHERE id = ?", (identifier,)).fetchone()
            if row is None:
                raise MemoryItemError("No memory item has that ID.")
            item = MemoryItem(*row)
            if table == "pending" and verb in ("approve", "edit") and not self._available(db, item, claim):
                raise MemoryItemError("The source for this proposal changed or is unavailable.")
            if verb == "approve":
                if value and value not in ("all", "project"):
                    raise MemoryItemError("Approval scope must be all or project.")
                item = replace(item, scope=value or item.scope, added_at=datetime.now(UTC).isoformat())
                if self._duplicate(db, item, ignore=identifier):
                    raise MemoryItemError("That memory already exists for the requested scope.")
                db.execute(f"INSERT INTO approved {_INSERT}", (*item.values(), _key(item.text)))
                db.execute("DELETE FROM pending WHERE id = ?", (identifier,))
            elif verb == "edit":
                item = replace(item, text=self._text(value))
                if self._duplicate(db, item, ignore=identifier):
                    raise MemoryItemError("That memory already exists for this scope.")
                db.execute(f"UPDATE {table} SET text = ?, text_key = ? WHERE id = ?", (item.text, _key(item.text), identifier))
            elif verb in ("delete", "reject"):
                db.execute(f"DELETE FROM {table} WHERE id = ?", (identifier,))
            else:
                raise MemoryItemError("Unrecognized memory command.")

    def revisions(self) -> dict[str, str]:
        try:
            with self._connect() as db:
                if not _has_table(db, "consolidated"):
                    return {}
                return dict(db.execute("SELECT session_id, revision FROM consolidated"))
        except FileNotFoundError:
            return {}

    def remove_source(self, source: str, reviewed: tuple[MemoryItem, ...], delete_ids: frozenset[str]) -> None:
        """Remove pending proposals, keeping every approved item the author chose to retain."""
        if not self.path.exists():
            if reviewed:
                raise MemoryItemError("Approved memory changed. Review the deletion again.")
            return
        with self._connect(write=True) as db:
            approved = tuple(MemoryItem(*row) for row in db.execute(
                f"SELECT {_FIELDS} FROM approved WHERE session_id = ? ORDER BY added_at DESC, id", (source,)))
            if approved != reviewed or not delete_ids <= {item.id for item in approved}:
                raise MemoryItemError("Approved memory changed. Review the deletion again.")
            db.execute("DELETE FROM pending WHERE session_id = ?", (source,))
            db.executemany("DELETE FROM approved WHERE id = ?", ((identifier,) for identifier in delete_ids))
            db.execute("DELETE FROM consolidated WHERE session_id = ?", (source,))

    def commit_dream(self, dream_id: str, sources: dict[str, tuple[str, str]],
                     proposals: list[tuple[str, str, str]]) -> tuple[str, ...]:
        """Save the batch's deduplicated candidates and consolidation stamps together."""
        with self._connect(write=True) as db:
            for identifier, (_, stamp) in sources.items():
                if not self._current(identifier, stamp):
                    raise MemoryItemError("A source changed while dreaming.")
                if dream_id:
                    # A new conversation must not give the previous batch's
                    # unapproved items a fresh stamp, even for the same ID.
                    db.execute("DELETE FROM pending WHERE session_id = ? AND dream_id IS NOT NULL", (identifier,))
            count, = db.execute("SELECT count(*) FROM pending").fetchone()
            identifiers = []
            for session_id, scope, text in proposals:
                project, _ = sources[session_id]
                item = MemoryItem(uuid4().hex[:12], self._text(text), scope, project,
                                  session_id, None, dream_id, datetime.now(UTC).isoformat())
                if self._duplicate(db, item):
                    continue
                if count + len(identifiers) >= PENDING_LIMIT:
                    raise MemoryItemError("The approval list is full. The dream can be retried after review.")
                db.execute(f"INSERT INTO pending {_INSERT}", (*item.values(), _key(item.text)))
                identifiers.append(item.id)
            db.executemany("INSERT OR REPLACE INTO consolidated (session_id, revision) VALUES (?, ?)",
                           ((identifier, stamp) for identifier, (_, stamp) in sources.items()))
        return tuple(identifiers)
