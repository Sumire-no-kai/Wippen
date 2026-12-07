"""Manage personal rules from the interactive command dispatcher."""

import os
import shlex
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from ..core.events import _lock_writer
from ..core.messages import UserMessage
from ..core.tool_registry import MCP_TOOL_PREFIX
from ..core.rule_items import (
    FILE_SCOPES, ITEM_LIMIT, SCOPE_NAMES, FileRules, Item, RuleError, RuleFile, SessionRules, check_caps,
)
from ..safety.policy import PATH_ACTIONS
from .interaction import Command


def connect_rules(repl, state: SessionRules) -> None:
    def command(session, args: str) -> None:
        verb, _, arguments = args.partition(" ")
        if not verb:
            for scope, items in state.by_scope():
                for item in items:
                    text = item.text or _describe_rule(item)
                    session.display.notice(f"{SCOPE_NAMES[scope]} · {item.id} · {len(item.text):,} chars · {text}")
            session.display.notice(f"{state.totals()} · {ITEM_LIMIT:,} characters per instruction")
            return
        try:
            message, warning = _change(state, verb, arguments.strip(), session.tool_names)
        except (RuleError, OSError, ValueError, RuntimeError) as exc:
            session.display.error(f"{exc} Current size: {state.totals()}.")
            return
        # A failure to append after a file update ends the session. Resume
        # compares digests and appends the actual file change before sending.
        session.log.append("rules.changed", **state.files.change_fields(), message=message,
                           chat_rules=[item.record for item in state.chat])
        session.add_message(UserMessage(message))
        session.forget_tool_approvals()
        session.display.notice(message)
        if warning is not None:
            session.display.notice(warning)

    repl.add_command(Command("rules", "list, add or remove personal rules", command))


def _describe_rule(item: Item) -> str:
    rule = item.record["rule"]
    path = " " + rule["resource"] if "resource" in rule else ""
    return f"{rule['effect']} {rule['action']}{path}"


def _requested_item(verb: str, arguments: str) -> tuple[str, Item]:
    fields = {"id": uuid4().hex[:12], "added_at": datetime.now(timezone.utc).isoformat()}
    scope = "chat"
    if verb == "add":
        first, _, remainder = arguments.partition(" ")
        if first in SCOPE_NAMES:
            scope, arguments = first, remainder.lstrip()
        fields.update(kind="instruction", text=arguments)
    else:
        # Keep Windows backslashes. Users can quote paths containing spaces.
        parts = shlex.split(arguments, posix=False)
        if len(parts) > 1 and parts[-1] in SCOPE_NAMES:
            scope = parts.pop()
        if not 1 <= len(parts) <= 2:
            raise RuleError(f"Use /rules {verb} ACTION [PATH] [all|project|chat].")
        rule = {"action": parts[0], "effect": verb}
        if len(parts) == 2:
            rule["resource"] = parts[1][1:-1] if parts[1][:1] in ("'", '"') else parts[1]
        fields.update(kind="restriction", rule=rule)
    return scope, Item.parse(fields)


def _change(state: SessionRules, verb: str, arguments: str, tools: frozenset[str]) -> tuple[str, str | None]:
    """Apply one change and return its message and an optional warning for the user only."""
    if verb == "remove":
        for scope, active in state.by_scope():
            if any(item.id == arguments for item in active):
                return _update(state, scope, remove=arguments), None
        raise RuleError(f"No active rule has ID {arguments}.")
    if verb not in {"add", "deny", "ask"}:
        raise RuleError("Use /rules, /rules add, /rules deny, /rules ask or /rules remove.")
    scope, item = _requested_item(verb, arguments)
    warning = _check_action(item, tools)
    return _update(state, scope, add=item), warning


def _check_action(item: Item, tools: frozenset[str]) -> str | None:
    """Refuse a restriction that no tool could match, so a typo is not mistaken for protection.

    Built-in tool names are known to every session of this process, so an
    unknown one is refused. MCP tools differ by project and appear only when
    their server connects, and a file rule also applies in other projects,
    so an unknown MCP name is kept with a warning.
    """
    if item.record["kind"] != "restriction":
        return None
    action = item.record["rule"]["action"]
    known = tools | PATH_ACTIONS
    if action in known:
        return None
    if action.startswith(MCP_TOOL_PREFIX):
        return f"No loaded tool is named {action} yet. The rule applies once such a tool is loaded."
    raise RuleError(f"No tool is named {action}. Use one of: {', '.join(sorted(known))}, "
                    f"or an MCP tool name starting with {MCP_TOOL_PREFIX}.")


def _update(state: SessionRules, scope: str, *, add: Item | None = None, remove: str | None = None) -> str:
    if scope == "chat":
        return _apply(state, scope, state.files, add, remove)
    state.config.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(state.config / "rules.lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            _lock_writer(fd)
        except BlockingIOError as exc:
            raise RuleError("Another Wippen process is editing rules. Try again.") from exc
        return _apply(state, scope, FileRules.load(state.config, state.workdir), add, remove)
    finally:
        os.close(fd)


def _apply(state, scope, files, add, remove) -> str:
    current = state.chat if scope == "chat" else getattr(files, scope).items
    if add is not None:
        items = (*current, add)
        detail = add.text or _describe_rule(add)
        message = f"Added rule {add.id} ({SCOPE_NAMES[scope]}): {detail}"
    else:
        removed = next((item for item in current if item.id == remove), None)
        if removed is None:
            raise RuleError(f"No active rule has ID {remove}.")
        items = tuple(item for item in current if item.id != remove)
        message = f"Removed rule {remove} ({SCOPE_NAMES[scope]})."
        if removed.text:
            message += " Ignore that instruction going forward. Its earlier text stays in this session's history until a new session."
    if scope == "chat":
        state.set_items(files, items)
    else:
        file = getattr(files, scope)
        updated = replace(files, **{scope: replace(file, items=items)})
        policy = state.validated_policy(updated, state.chat)
        if scope == "all" and add is not None:
            _check_stored_projects(state, items, files.project.path)
        if not file.path.resolve().is_relative_to(state.config.resolve()):
            raise RuleError(f"Rules must stay inside the user configuration directory: {file.path}.")
        written = file.write(items, project=state.workdir if scope == "project" else None)
        new_files = replace(files, **{scope: written})
        if any(getattr(state.files, other).digest != getattr(new_files, other).digest for other in FILE_SCOPES
               if other != scope) or getattr(state.files, scope).digest != file.digest:
            message += "\n\n" + (new_files.prompt().strip() or "There are no active personal instructions in the files.")
        state.files, state.policy = new_files, policy
    return message


def _check_stored_projects(state: SessionRules, items: tuple[Item, ...], current: Path) -> None:
    """Refuse an all-projects set that would put another project over the cap.

    Every project loads the all-projects items, and a set over the cap stops
    Wippen from starting there, so checking only this project's file would
    let an add made here lock the user out of another project.
    """
    for path in sorted((state.config / "projects").glob("*/rules.json")):
        if path == current:
            continue
        stored = RuleFile.load(path)
        try:
            check_caps(items + stored.items)
        except RuleError as exc:
            project = stored.data.get("project", path)
            raise RuleError(f"With the personal rules of {project}: {exc}") from exc
