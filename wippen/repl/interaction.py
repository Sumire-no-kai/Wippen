"""Extension points of the interactive session.

Other features plug into the REPL through these types: slash commands,
completion sources, the approval prompt and the todo list. They hold no
prompt_toolkit objects, so a feature can be tested without a terminal.
"""

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from .session import Repl


@dataclass(frozen=True)
class Suggestion:
    """One completion: `text` replaces the last `replace` characters before the cursor."""

    text: str
    replace: int
    display: str | None = None
    meta: str | None = None


class CompletionSource(Protocol):
    """Offers completions for the text before the cursor; most sources return nothing."""

    def suggest(self, before_cursor: str) -> Iterable[Suggestion]:
        """Return the suggestions for this input, or none."""
        ...


@dataclass(frozen=True)
class Command:
    """A slash command. `run` receives the session and the text after the command name.

    Aliases are other names typed to run the same command. Help lists them
    beside the name, and completion offers only the name.
    """

    name: str
    summary: str
    run: Callable[["Repl", str], None]
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class ApprovalRequest:
    """What a tool is about to do, shown to the user before it runs."""

    call_id: str
    tool: str
    title: str
    subject: str
    effect: str
    grant_key: str | None = None


class ApprovalChoice(Enum):
    """The user's answer to an approval request."""

    ALLOW_ONCE = "allow_once"
    ALLOW_SESSION = "allow_session"
    DENY = "deny"


@dataclass(frozen=True)
class Approval:
    """A decision, with the user's reason when they deny the call."""

    choice: ApprovalChoice
    reason: str | None = None
    remembered: bool = False


# An approver returns the user's decision. It raises KeyboardInterrupt when
# the user stops the turn instead of answering.
Approver = Callable[[ApprovalRequest], Approval]


@dataclass(frozen=True)
class TodoItem:
    """One entry of the model's task list."""

    text: str
    status: Literal["pending", "in_progress", "completed"]


TodoSource = Callable[[], Sequence[TodoItem]]
