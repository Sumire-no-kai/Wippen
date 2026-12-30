"""Manage pending and approved memory from the terminal."""

import sqlite3
from pathlib import Path

from ..core.memory_items import LOADED_COUNT, LOADED_LIMIT, MemoryItem, MemoryItemError, MemoryStore, applies, project_key
from ..core.memory_privacy import redact_memory
from ..core.sessions import ResumeError, session_start
from ..tools.recall_past import _project
from .interaction import Command


def memory_notice(session, store: MemoryStore, opening: tuple[str, ...] = ()) -> None:
    """Show what loading reported for a new session, then the approval list's size."""
    if session.memory_temporary:
        return
    for message in opening:
        session.display.error(message)
    try:
        pending = store.items("pending")
    except MemoryItemError as exc:
        # Loading may already have named the same problem with the store.
        if not any(str(exc) in message for message in opening):
            session.display.error(str(exc))
        return
    except (OSError, sqlite3.Error):
        session.display.error("Could not read the memory approval list.")
        return
    if pending:
        session.display.notice(f"{len(pending)} memory candidates await approval. Open /memory to review them.")


def _project_path(item: MemoryItem, project: str, identity: str, log_dir: Path) -> str:
    """Name a project-scoped item's project from the session that proposed it.

    The store keeps only a key for the project. The source session's log
    records the identity the key was made from; a deleted or moved log leaves
    the project unnamed.
    """
    if item.project == project:
        return identity
    if item.session_id.isalnum():
        try:
            path = _project(session_start(log_dir / f"{item.session_id}.jsonl"))
        except (OSError, ValueError, ResumeError):
            path = None
        if path is not None and project_key(path) == item.project:
            return path
    return "in another project"


def connect_memory(repl, store: MemoryStore, *, project: str, identity: str, read: str) -> None:
    """Review candidates and approved items, with what new sessions in this project load."""

    def show(session) -> None:
        load = store.load(project, read)
        loads = {item.id for item in load.items}
        skipped = {item.id for item in load.skipped}
        for table in ("pending", "approved"):
            unavailable = []
            items = store.items(table, unavailable=unavailable)
            session.display.notice(f"{table.capitalize()} memory · {len(items)}")
            for identifier in unavailable:
                session.display.notice(f"{identifier} · source session archived or missing · /memory reject {identifier}")
            for item in items:
                # Stored text keeps line breaks. Show them escaped so a
                # candidate cannot draw rows that look like other items.
                text = redact_memory(item.text, store.secrets).replace("\n", "\\n")
                scope = item.scope
                if scope == "project":
                    scope += " " + _project_path(item, project, identity, session.settings.log_dir)
                status = ""
                if table == "approved":
                    status = ("loads here" if item.id in loads else "over the load caps" if item.id in skipped
                              else f"not loaded: {applies(item, project, read)}")
                    status = f"{status} · "
                source = f"dream {item.dream_id}" if item.dream_id else f"record {item.sequence}"
                session.display.notice(f"{item.id} · {scope} · {len(text):,} chars · {status}"
                                       f"{item.session_id} · {source} · {text}")
        size = sum(len(item.text) for item in load.items)
        session.display.notice(f"New sessions here load {len(load.items)}/{LOADED_COUNT} items · "
                               f"{size:,}/{LOADED_LIMIT:,} characters")
        if (warning := load.cap_warning()) is not None:
            session.display.error(warning)

    def command(session, arguments: str) -> None:
        if session.memory_temporary:
            session.display.error("Memory is disabled for this temporary session.")
            return
        verb, _, rest = arguments.strip().partition(" ")
        try:
            if verb in ("", "list") and not rest:
                show(session)
                return
            identifier, _, value = rest.strip().partition(" ")
            if (verb not in ("approve", "edit", "reject", "delete") or not identifier
                    or verb in ("reject", "delete") and value):
                raise MemoryItemError("Use /memory, /memory approve ID [all|project], /memory edit ID TEXT, "
                                      "/memory reject ID or /memory delete ID.")
            store.change(verb, identifier, value.strip())
            session.display.notice("Memory updated. Changes to loaded instructions apply at the next new session.")
        except MemoryItemError as exc:
            session.display.error(str(exc))
        except (OSError, sqlite3.Error):
            session.display.error("Could not read or update the memory store.")

    repl.add_command(Command("memory", "review candidates and manage saved memory", command))
