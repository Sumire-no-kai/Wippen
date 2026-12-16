"""Archive, restore and explicitly confirm the removal of session data."""

import os
import sqlite3

from ..core.events import log_in_use
from ..core.memory_items import MemoryItemError
from ..core.memory_privacy import redact_memory
from ..core.session_lifecycle import (
    LifecycleError, archive, archived_sessions, artifact_paths, delete, deletion_plan, describe, session_path,
)
from ..core.session_visibility import deletion_marker
from ..core.sessions import ResumeError
from .interaction import Command
from .provider_dialog import confirm


def connect_lifecycle(repl, store) -> None:
    def list_archived(session):
        paths = archived_sessions(session.settings.log_dir)
        if not paths:
            session.display.notice("No archived sessions.")
            return
        session.display.notice("Archived sessions. Use /restore ID to show one again.")
        for path in paths:
            session.display.notice(f"{path.stem[:8]} · {describe(path, store.secrets).line()}")

    def change(session, command, argument):
        try:
            if command == "restore" and not argument.strip():
                list_archived(session)
                return
            path = session_path(session.settings.log_dir, argument.strip())
            if log_in_use(path):
                raise LifecycleError("Close that session before changing it.")
            if command == "delete":
                if session.memory_temporary:
                    raise LifecycleError("Use a regular session to review related memory before deleting a session.")
                reviewed = store.items("approved", source=path.stem)
                plan = deletion_plan(path)
                targets = "\n".join(", ".join(item.name for item in (log, *artifact_paths(log))) for log in plan.logs)
                label = describe(path, store.secrets).line()
                derived = ("\nDreaming logs are derived data and are removed even when they also quote other sessions."
                           if plan.dreams else "")
                if not confirm("Delete this session?",
                               f"{label}\nRemove these logs and their artifacts:\n{targets}\n"
                               f"Pending candidates for this session are removed. Branches are kept.{derived}",
                               "Continue", "Keep session", default_no=True):
                    return
                remove = set()
                for item in reviewed:
                    text = redact_memory(item.text, store.secrets)
                    # Keep raw control characters out of a terminal dialog.
                    description = "".join(char if char.isprintable() else " " for char in text)
                    if confirm("Delete this approved memory?", f"{item.id} · {item.scope} · {description}",
                               "Delete item", "Keep item", default_no=True):
                        remove.add(item.id)
                try:
                    delete(path, store, reviewed, frozenset(remove), plan=plan)
                except KeyboardInterrupt:
                    if not os.path.lexists(deletion_marker(path)):
                        raise
                    session.display.error(f"Deletion was interrupted and session {path.stem} is partly removed. "
                                          f"It stays hidden. Run /delete {path.stem} to finish.")
                    return
                session.display.notice(f"Deleted session {path.stem}.")
            else:
                archive(path, restore=command == "restore")
                action = "Archived" if command == "archive" else "Restored"
                session.display.notice(f"{action} session {path.stem}.")
        except (KeyboardInterrupt, EOFError):
            session.display.notice("Session change cancelled.")
        except (LifecycleError, MemoryItemError, ResumeError) as exc:
            session.display.error(str(exc))
        except (OSError, sqlite3.Error) as exc:
            session.display.error(f"The session change could not finish ({type(exc).__name__}). Check the ID and retry.")

    descriptions = {
        "archive": "hide a closed session by ID",
        "restore": "list archived sessions, or show one again by ID",
        "delete": "permanently delete a closed session by ID",
    }
    for command, summary in descriptions.items():
        repl.add_command(Command(command, summary, lambda session, args, verb=command: change(session, verb, args)))
