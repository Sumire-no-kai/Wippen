"""Reconcile completed or interrupted writers without repeating an operation."""

import json

from .events import log_in_use
from .ownership import parse_report
from .session_visibility import SESSION_ID
from .sessions import ResumeError, _complete_lines, _records


def _same_command(arguments):
    """Identify a command by everything it was given except how long it may take."""
    if not isinstance(arguments, dict):
        return None
    return json.dumps({key: value for key, value in arguments.items() if key != "timeout_seconds"}, sort_keys=True)


def _uncertain(path, lead, owner):
    """Operations of this owner, and of the children it started, whose effect nobody has established."""
    pending = {}
    unknown = []
    commands = {}
    timed_out = {}
    children = {}
    with path.open("rb") as stream:
        records = _records(_complete_lines(stream))
        first = next(records, None)
        if not first or first["session_id"] != owner or first["data"].get("parent_session_id") != lead:
            raise ResumeError("Missing owner linkage.")
        for row in records:
            data = row["data"]
            if row["event"] == "tool.started":
                name = data["name"]
                if not isinstance(name, str):
                    raise ResumeError("Invalid operation name.")
                key = data.get("turn"), data["call_id"]
                if name in ("run_command", "edit_file", "write_file", "run_subagent") or name.startswith("mcp__"):
                    pending[key] = f"{name} at owner record {row['sequence']}"
                if name == "run_command":
                    commands[key] = _same_command(data.get("arguments"))
            elif row["event"] == "tool.finished":
                # A later turn can reuse a tool ID. Its result cannot resolve
                # an earlier operation that is waiting for human evidence.
                key = data.get("turn"), data["call_id"]
                if data.get("outcome") == "unknown":
                    pending.pop(key, None)
                    unknown.append(f"Unknown result at owner record {row['sequence']}")
                elif data["status"] == "completed":
                    pending.pop(key, None)
                command, failure = commands.pop(key, None), data.get("failure")
                if failure == "command_timeout":
                    # The process was stopped partway, so part of its work may be done.
                    timed_out[command] = f"run_command timed out at owner record {row['sequence']}"
                elif data["status"] == "completed" and failure in (None, "command_failed"):
                    # The same command later ran to its end, so its result is known.
                    timed_out.pop(command, None)
            elif row["event"] in {"subagent.linked", "subagent.background_started"}:
                child = data.get("child_session_id")
                if not isinstance(child, str) or not SESSION_ID.fullmatch(child):
                    raise ResumeError("Invalid child session ID.")
                children[child] = None
    nested = [f"Child {child[:8]}: {effect}" for child in children
              for effect in _uncertain(path.with_name(child + ".jsonl"), owner, child)]
    return [*unknown, *pending.values(), *timed_out.values(), *nested]


def reported_digests(path, task_id, generation, evidence):
    """The digest of each file as its owner had last read or written it when it sent this evidence.

    What the owner saw afterwards says nothing about the report. Sending the
    same report again after another look binds it to the newer versions.
    """
    seen, sending, reported = {}, {}, {}
    with path.open("rb") as stream:
        for row in _records(_complete_lines(stream)):
            event, data = row["event"], row["data"]
            if event == "tool.started" and data.get("name") == "send_message" and isinstance(data.get("arguments"), dict):
                report = parse_report(data["arguments"].get("text"))
                if report and (report["id"], report.get("generation"), report.get("evidence")) == (task_id, generation, evidence):
                    sending[data.get("turn"), data["call_id"]] = dict(seen)
            elif event == "tool.finished":
                snapshot = sending.pop((data.get("turn"), data["call_id"]), None)
                if snapshot is not None and not data.get("is_error"):
                    reported = snapshot
                version = data.get("file_version")
                if isinstance(version, dict):
                    seen[version.get("path")] = version.get("sha256")
    return reported


def check_holds(log):
    """Only the idle lead or its serial tool path may write these records."""
    log.inbox.record_reports()
    tasks = log.inbox.receipts.tasks
    for key, task in tuple(tasks.records.items()):
        claim = task.claim
        if not claim or not claim.writable or log.agents.active(claim.owner):
            continue
        path = log.path.parent / (claim.owner + ".jsonl")
        proposal = "audit/" + claim.owner
        if proposal in tasks.proposals:
            continue
        try:
            if log_in_use(path):
                continue
            effects = _uncertain(path, log.session_id, claim.owner)
        except (OSError, ResumeError, KeyError, TypeError):
            effects = ["Unable to establish the writer's outcome from its journal"]
        if effects:
            tasks.apply(log, key, proposal, "hold", task.revision, generation=claim.generation, effects=effects)
