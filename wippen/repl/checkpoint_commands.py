"""Interactive checkpoint selection and confirmation."""

from pathlib import Path

from prompt_toolkit import PromptSession

from ..core.rewind import RestorePoint, restore_points
from ..core.sessions import ResumeError
from ..core.tool_registry import ToolError
from ..tools.rewind_files import restore_files
from .interaction import Command


def checkpoint_prompt(session, question: str) -> str:
    try:
        return PromptSession(input=session._input, output=session._output).prompt(question).strip()
    except (KeyboardInterrupt, EOFError):
        return ""


def choose_point(session, *, include_undo: bool = True) -> RestorePoint | None:
    points = [point for point in restore_points(session.log.path) if include_undo or not point.undo]
    if not points:
        session.display.notice("No inputs are available to restore.")
        return None
    for number, point in enumerate(points, 1):
        preview = next(iter(point.preview.splitlines()), "").strip()[:72]
        preview = "".join(char for char in preview if char.isprintable())
        label = (preview or "(attachment or empty input)") + (" (abandoned)" if point.abandoned else "")
        session.display.notice(f"{number:>3}  {label}")
    choice = checkpoint_prompt(session, "Input number (Enter cancels): ")
    if not choice:
        return None
    if not choice.isascii() or not choice.isdecimal() or len(choice) > 9 or not 1 <= int(choice) <= len(points):
        raise ResumeError("No input has that number.")
    return points[int(choice) - 1]


def approve_preview(session) -> bool:
    return checkpoint_prompt(session, "Apply these changes? [y/N] ").lower() in {"y", "yes"}


def run_file_restore(session, workspace, point: RestorePoint, *, source: Path | None = None,
                     with_conversation: bool = False) -> bool:
    def confirm(message: str) -> bool:
        session.display.notice(message)
        return checkpoint_prompt(session, "Overwrite this file? [y/N] ").lower() in {"y", "yes"}

    return restore_files(session.log, workspace, point, archive_allowed=session.private_archive_allowed,
                         # With nothing to apply there is nothing to ask.
                         approve=lambda changes: not (changes or with_conversation) or approve_preview(session),
                         confirm=confirm,
                         notice=session.display.notice, source=source)


def connect_checkpoints(repl, workspace) -> None:
    def rewind(session, args: str) -> None:
        if args:
            session.display.error("Use /rewind without arguments.")
            return
        try:
            point = choose_point(session)
            if point is None:
                return
            if point.undo:
                mode = "3"
            else:
                mode = checkpoint_prompt(session, "1 Files and conversation · 2 Conversation · 3 Files (Enter cancels): ")
                if not mode:
                    return
                if mode not in {"1", "2", "3"}:
                    raise ResumeError("Choose 1, 2 or 3.")
            boundary = session.rewind_boundary(point.sequence) if mode in {"1", "2"} else None
            if boundary is None:
                session.display.notice("Conversation unchanged.")
            else:
                session.display.notice(f"Conversation · before the input at record {point.sequence} · {point.preview[:72]!r}")
            if mode == "2" and not approve_preview(session):
                return
            if mode in {"1", "3"}:
                started = session.log.sequence
                try:
                    if not run_file_restore(session, workspace, point, with_conversation=boundary is not None):
                        return
                except (ResumeError, OSError, ValueError, ToolError) as exc:
                    # A restore records its start before it changes any file, so
                    # an unchanged log means every file is untouched. Rewinding only
                    # the conversation would split a choice made for both.
                    if boundary is None or session.log.sequence != started:
                        raise
                    session.display.error(f"{exc} Neither the files nor the conversation were restored. "
                                          "Choose 2 to rewind only the conversation.")
                    return
            if boundary is not None:
                session.rewind_conversation(point.sequence, boundary)
        except (ResumeError, OSError, ValueError, ToolError) as exc:
            session.display.error(str(exc))

    def branch(session, args: str) -> None:
        if args:
            session.display.error("Use /branch without arguments.")
            return
        try:
            point = choose_point(session, include_undo=False)
            if point is None:
                return
            source = session.log.path
            if session.branch(point.sequence):
                session.display.notice(f"Branched from {source.stem[:8]}. Review the draft before sending.")
                session.display.notice(f"Conversation branched before the input at record {point.sequence}. File restore is optional.")
                run_file_restore(session, workspace, point, source=source)
        except (ResumeError, OSError, ValueError, ToolError) as exc:
            session.display.error(str(exc))

    repl.add_command(Command("branch", "start a new session from before an input", branch))
    repl.add_command(Command("rewind", "restore files or conversation before an input", rewind))
