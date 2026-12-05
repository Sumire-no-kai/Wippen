"""Run veto-only checks within the offline shell sandbox."""

import json
from collections.abc import Iterable

from ..core.messages import ToolCall
from ..core.tool_registry import ToolContext, ToolError
from ..safety.hook_settings import PreToolHook
from ..safety.policy import Resource
from .shell_tool import run_pre_tool_hook
from .workspace import Workspace


def pre_tool_check(workspace: Workspace, hooks: Iterable[PreToolHook], backend_problem: str | None):
    """Build a veto check with no access to the approval interface."""
    definitions = tuple(hooks)
    if not definitions:
        return None

    def check(call: ToolCall, resource: Resource | None, context: ToolContext | None) -> str | None:
        for hook in definitions:
            if hook.tool not in ("*", call.name):
                continue
            if backend_problem is not None:
                return "Pre-tool hook could not run because the shell sandbox is unavailable."
            # Raw arguments can contain file bodies or credentials. Only the
            # admitted path and event metadata cross into the hook process.
            payload = {"event": "PreToolUse", "tool": call.name, "call_id": call.id}
            if resource is not None:
                payload["resource"] = str(resource.path)
            try:
                code = run_pre_tool_hook(
                    workspace, hook.argv, (json.dumps(payload) + "\n").encode("utf-8"),
                    cancelled=context.cancelled if context is not None else None,
                )
            except ToolError:
                return "Pre-tool hook could not complete in the shell sandbox."
            if code != 0:
                return "Pre-tool hook denied the tool call."
        return None

    return check
