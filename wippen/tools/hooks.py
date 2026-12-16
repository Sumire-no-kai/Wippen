"""Run veto-only checks within the offline shell sandbox."""

import json
from collections.abc import Iterable
from time import monotonic_ns

from ..core.messages import ToolCall
from ..core.tool_registry import HookDecision, ToolContext, ToolError
from ..safety.hook_settings import PreToolHook
from ..safety.policy import Resource
from .shell_tool import CommandTimedOut, SandboxLaunchError, run_pre_tool_hook
from .workspace import Workspace


def pre_tool_check(workspace: Workspace, hooks: Iterable[PreToolHook], backend_problem: str | None):
    """Build a veto check with no access to the approval interface."""
    definitions = tuple(hooks)
    if not definitions:
        return None

    def check(call: ToolCall, resource: Resource | None, context: ToolContext | None) -> str | None:
        for index, hook in enumerate(definitions, 1):
            if hook.tool not in ("*", call.name):
                continue
            name = hook.name or f"pre_tool_{index}"
            started = monotonic_ns()
            failure = None
            if backend_problem is not None:
                failure = "sandbox_unavailable"
            else:
                # A hook needs the arguments to refuse a particular command,
                # as in Claude Code and Codex. They are the ones dispatched,
                # after canonical resource binding. The hook runs offline with
                # private stdin, and the log never records what it received.
                payload = {"event": "PreToolUse", "tool": call.name, "call_id": call.id,
                           "arguments": call.arguments, "workdir": str(workspace.primary)}
                if context is not None:
                    payload["session_id"] = context.session_id
                if resource is not None:
                    payload["resource"] = str(resource.path)
                try:
                    code = run_pre_tool_hook(
                        workspace, hook.argv, (json.dumps(payload) + "\n").encode("utf-8"),
                        cancelled=context.cancelled if context is not None else None,
                    )
                except CommandTimedOut:
                    failure = "timeout"
                except SandboxLaunchError:
                    failure = "sandbox_startup_failed"
                except (OSError, ToolError):
                    # An OSError can come from preparing the hook's stdin. The
                    # call is still refused with its paired result.
                    failure = "process_failed"
                else:
                    if code != 0:
                        failure = "process_failed" if code < 0 or code in (126, 127) else "veto"
            if context is not None and context.report_hook is not None:
                context.report_hook(HookDecision(name, "denied" if failure else "allowed", monotonic_ns() - started, failure))
            if failure:
                return {
                    "sandbox_unavailable": "Pre-tool hook could not run because the shell sandbox is unavailable.",
                    "sandbox_startup_failed": "Pre-tool hook could not start in the shell sandbox.",
                    "process_failed": "Pre-tool hook could not complete in the shell sandbox.",
                    "timeout": "Pre-tool hook timed out.",
                    "veto": "Pre-tool hook denied the tool call.",
                }[failure]
        return None

    return check
