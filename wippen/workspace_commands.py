"""Commands that update workspace state between model turns."""

import json
from pathlib import Path

from .events import EventLog
from .messages import Conversation, UserMessage, message_record
from .workspace import ReadError, Workspace, WorkspaceRoot


def append_directory(
    workspace: Workspace, conversation: Conversation, log: EventLog, path: Path,
) -> Conversation:
    """Add file access to one directory and append the corresponding model input."""
    root = WorkspaceRoot.from_path(path)
    if any(entry.path == root.path for entry in workspace.roots):
        raise ReadError("That directory is already in the workspace.")
    quoted_path = json.dumps(str(root.path), ensure_ascii=False)
    message = UserMessage(
        f"Additional workspace directory approved for file access: {quoted_path}. "
        "Write operations still require approval."
    )
    log.append("workspace.directory_added", root=root.record(), message=message_record(message))
    workspace.add_root(root)
    return conversation.append(message)
