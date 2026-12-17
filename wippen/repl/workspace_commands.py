"""Commands that update workspace state between model turns."""

import json

from ..core.events import EventLog
from ..core.messages import UserMessage, message_record
from ..tools.workspace import ReadError, Workspace, WorkspaceRoot


def add_directory(workspace: Workspace, log: EventLog, root: WorkspaceRoot) -> UserMessage:
    """Grant file access to a root, log it, and return the message that tells the model."""
    if any(entry.path == root.path for entry in workspace.roots):
        raise ReadError("That directory is already in the workspace.")
    # Refuse before logging, so the log never grants a root that was not added.
    workspace.check_root(root)
    message = directory_message(root)
    log.append("workspace.directory_added", root=root.record(), message=message_record(message))
    workspace.add_root(root)
    return message


def directory_message(root: WorkspaceRoot) -> UserMessage:
    """The model input that grants file access to a root."""
    quoted_path = json.dumps(str(root.path), ensure_ascii=False)
    access = "File tools have read-only access." if root.read_only else "Writes follow the current permission policy."
    return UserMessage(f"Additional workspace directory approved for file access: {quoted_path}. {access}")
