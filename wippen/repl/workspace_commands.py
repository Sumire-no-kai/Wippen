"""Commands that update workspace state between model turns."""

import json
from pathlib import Path

from ..core.events import EventLog
from ..core.messages import Conversation, UserMessage, message_record
from ..tools.workspace import ReadError, Workspace, WorkspaceRoot


def append_directory(
    workspace: Workspace, conversation: Conversation, log: EventLog, path: Path,
) -> Conversation:
    """Add file access to one directory and append the corresponding model input."""
    return conversation.append(add_directory(workspace, log, WorkspaceRoot.from_path(path)))


def add_directory(workspace: Workspace, log: EventLog, root: WorkspaceRoot) -> UserMessage:
    """Grant file access to a root, log it, and return the message that tells the model."""
    if any(entry.path == root.path for entry in workspace.roots):
        raise ReadError("That directory is already in the workspace.")
    message = directory_message(root)
    log.append("workspace.directory_added", root=root.record(), message=message_record(message))
    workspace.add_root(root)
    return message


def announce_directory(log: EventLog, root: WorkspaceRoot) -> UserMessage:
    """Tell a new or resumed conversation about a root this process already added."""
    message = directory_message(root)
    log.append("workspace.directory_added", root=root.record(), message=message_record(message))
    return message


def directory_message(root: WorkspaceRoot) -> UserMessage:
    """The model input that grants file access to a root."""
    quoted_path = json.dumps(str(root.path), ensure_ascii=False)
    return UserMessage(
        f"Additional workspace directory approved for file access: {quoted_path}. "
        "Write operations still require approval."
    )
