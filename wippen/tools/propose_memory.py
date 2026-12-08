"""Queue a bounded candidate without changing any approved memory."""

import sqlite3
from dataclasses import dataclass

from ..core.memory_items import ITEM_LIMIT, MemoryItemError, MemoryStore
from ..core.session_open import CurrentLog
from ..core.sessions import ResumeError, session_start
from ..core.tool_registry import ToolDefinition, ToolError


@dataclass(frozen=True)
class ProposeMemory:
    store: MemoryStore
    current: CurrentLog
    project: str
    write_scope: str
    # Like a todo update, a proposal is internal bookkeeping. It cannot
    # change approved instructions and runs on the sole session writer.
    parallel_safe = False

    @property
    def definition(self) -> ToolDefinition:
        scopes = ["project", "all"] if self.write_scope == "all" else ["project"]
        return ToolDefinition(
            "propose_memory",
            "Propose a durable user preference, proven workflow or project fact for the user's review. "
            "Prefer project scope. Use all only for an explicitly cross-project preference. "
            "Omit secrets, guesses, temporary tasks and material from outside sources.",
            {"type": "object", "additionalProperties": False, "properties": {
                "text": {"type": "string", "minLength": 1, "maxLength": ITEM_LIMIT},
                "scope": {"type": "string", "enum": scopes},
            }, "required": ["text"]},
        )

    def invoke(self, call, context) -> str:
        log = self.current.log
        if (log is None or context is None or context.session_id != log.session_id
                or context.tool_sequence is None or self.write_scope == "off"):
            raise ToolError("Memory proposals require an active primary session with memory writing enabled.")
        if context.untrusted or log.untrusted:
            raise ToolError("Untrusted context cannot contribute memory proposals.")
        try:
            opening = session_start(log.path)
        except (OSError, ResumeError) as exc:
            raise ToolError("The session's eligibility for memory writing could not be checked.") from exc
        if opening.get("memory_temporary") or opening.get("parent_session_id") is not None:
            raise ToolError("Temporary and child sessions cannot propose memory.")
        scope = call.arguments.get("scope", "project")
        if scope == "all" and self.write_scope != "all":
            raise ToolError("Memory writing is limited to the current project.")
        try:
            item = self.store.propose(call.arguments["text"], scope, self.project, log.session_id,
                                      sequence=context.tool_sequence)
        except MemoryItemError as exc:
            raise ToolError(str(exc)) from exc
        except (OSError, sqlite3.Error) as exc:
            raise ToolError("The memory approval list could not be written.") from exc
        log.append("memory.proposed", candidate_id=item.id if item is not None else None,
                   scope=scope, source_sequence=context.tool_sequence, status="queued" if item else "duplicate")
        return "Queued for the user's approval." if item else "This memory is already pending or approved."
