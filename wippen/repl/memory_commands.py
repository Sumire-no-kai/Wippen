"""Manage pending and approved memory from the terminal."""

import sqlite3

from ..core.memory_items import MemoryItemError, MemoryStore
from ..core.memory_privacy import redact_memory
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


def connect_memory(repl, store: MemoryStore) -> None:
    def command(session, arguments: str) -> None:
        if session.memory_temporary:
            session.display.error("Memory is disabled for this temporary session.")
            return
        verb, _, rest = arguments.strip().partition(" ")
        try:
            if verb in ("", "list") and not rest:
                for table in ("pending", "approved"):
                    items = store.items(table)
                    session.display.notice(f"{table.capitalize()} memory · {len(items)}")
                    for item in items:
                        source = f"dream {item.dream_id}" if item.dream_id else f"record {item.sequence}"
                        # Stored text keeps line breaks. Show them escaped so a
                        # candidate cannot draw rows that look like other items.
                        text = redact_memory(item.text, store.secrets).replace("\n", "\\n")
                        session.display.notice(f"{item.id} · {item.scope} · {item.session_id} · {source} · {text}")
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
