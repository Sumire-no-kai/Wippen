"""Connect the stage 2 features to an interactive session through its extension points.

`@` completion, `/add-dir`, custom slash commands and the todo list are built
elsewhere; this module only plugs them into `wippen.repl.session`.
"""

from collections.abc import Callable, Iterable
from pathlib import Path

from ..tools.builtins import SessionTodos
from ..tools.extensions import CommandCatalog, ExtensionError
from .interaction import Command, Suggestion, TodoItem
from ..tools.references import reference_candidates
from .session import Repl
from ..core.sessions import RestoredSession
from ..core.messages import ModelError
from ..tools.workspace import ReadError, Workspace, WorkspaceRoot
from .attachments import screenshot
from .audit import audit
from .checkpoint_commands import connect_checkpoints
from .workspace_commands import add_directory


class ReferenceSource:
    """Completes `@path` with the workspace's visible paths."""

    def __init__(self, workspace: Workspace):
        self._workspace = workspace

    def suggest(self, before_cursor: str) -> Iterable[Suggestion]:
        """Offer paths for the `@word` the cursor is in, if any."""
        start = before_cursor.rfind("@")
        if start < 0 or (start > 0 and not before_cursor[start - 1].isspace()):
            return ()
        query = before_cursor[start + 1:]
        if query.startswith('"') or any(char.isspace() for char in query):
            return ()
        return [
            Suggestion(f'@"{label}"' if any(char.isspace() for char in label) else f"@{label}", len(query) + 1,
                       display=label)
            for label in reference_candidates(self._workspace, query)
        ]


def connect_features(repl: Repl, *, workspace: Workspace, todos: SessionTodos, commands: CommandCatalog) -> None:
    """Register features and restore file access whenever the session changes."""
    fixed = workspace.roots[1:]
    writable = {root.path for root in fixed if not root.read_only}
    repl.attachment_workspace = workspace
    connect_checkpoints(repl, workspace)

    repl.todos = lambda: [TodoItem(item["text"], item["status"]) for item in todos.items]
    repl.completion_sources.append(ReferenceSource(workspace))

    def add_dir(session: Repl, args: str) -> None:
        if not args:
            session.display.error("Give a directory: /add-dir PATH")
            return
        path = Path(args).expanduser()
        try:
            root = WorkspaceRoot.from_path(path if path.is_absolute() else workspace.primary / path)
            session.add_message(add_directory(workspace, session.log, root))
            session.forget_tool_approvals()
        except ReadError as exc:
            session.display.error(str(exc))
            return
        session.display.notice(f"added {root.path} for read-only file access")
        session.display.line()

    repl.add_command(Command("add-dir", "give the model file access to another directory", add_dir))

    def capture(session: Repl, args: str) -> None:
        if args:
            session.display.error("Use /screenshot without arguments.")
            return
        try:
            session.stage_attachments((screenshot(),))
        except ModelError as exc:
            session.display.error(str(exc))
            return
        session.display.notice("Screenshot attached to the next message.")

    repl.add_command(Command("screenshot", "attach a macOS screenshot", capture))
    repl.add_command(Command("audit", "show security decisions from this session and its child sessions", audit))

    for name in commands.names:
        if repl.command(name) is not None:
            repl.display.error(f"The custom command /{name} has the name of a built-in command and is not available.")
            continue

        def run_custom(session: Repl, args: str, name: str = name) -> None:
            typed = f"/{name} {args}".strip()
            try:
                expanded = commands.expand(typed)
            except ExtensionError as exc:
                session.display.error(str(exc))
                return
            session.send(typed, expanded=expanded)

        repl.add_command(Command(name, "custom command", run_custom))

    def prepare_session_state(restored: RestoredSession | None) -> Callable[[], None]:
        """Apply the roots before discovery and report them after the session opens."""
        notices: list[tuple[Callable[[str], None], str]] = []
        if restored is None:
            workspace.reset_additional_roots(fixed)
        else:
            records = restored.started.get("workspace_roots")
            roots = {root.path: root for root in fixed} if records is None else {}
            for record in (*(records or ()), *restored.added_roots):
                path = Path(record["path"])
                if path == workspace.primary or path in roots:
                    continue
                try:
                    root = WorkspaceRoot.from_path(
                        path, load_config=record["load_config"], read_only=record["read_only"] or path not in writable,
                    )
                    if root.path != path:
                        raise ReadError("The saved directory now resolves elsewhere.")
                except ReadError:
                    notices.append((
                        repl.display.error, f"{path} from the earlier session is no longer available; it was not added.",
                    ))
                    continue
                roots[path] = root
                access = "read-only" if root.read_only else "writable"
                notices.append((repl.display.notice, f"restored workspace directory {path} ({access})"))
            workspace.reset_additional_roots(roots.values())

        def opened() -> None:
            todos.restore(list(restored.todos) if restored else [])
            for display, message in notices:
                display(message)

        return opened

    repl.prepare_session_state = prepare_session_state
