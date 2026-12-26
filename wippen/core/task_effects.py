"""Reconcile completed or interrupted writers without repeating an operation."""

import json
from pathlib import Path

from .events import log_in_use
from .inbox import MAX_BYTES, message_id
from .ownership import REPORT, unreadable
from .session_visibility import SESSION_ID
from .sessions import ResumeError, _complete_lines, _records


def _uncertain(path, lead, owner):
    """Operations of this owner, and of the children it started, whose effect nobody has established."""
    pending = {}
    unknown = []
    timed_out = []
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
                if name in ("run_command", "edit_file", "write_file", "run_subagent") or name.startswith("mcp__"):
                    pending[data.get("turn"), data["call_id"]] = f"{name} at owner record {row['sequence']}"
            elif row["event"] == "tool.finished":
                # A later turn can reuse a tool ID. Its result cannot resolve
                # an earlier operation that is waiting for human evidence.
                key = data.get("turn"), data["call_id"]
                if data.get("outcome") == "unknown":
                    pending.pop(key, None)
                    unknown.append(f"Unknown result at owner record {row['sequence']}")
                elif data["status"] == "completed":
                    pending.pop(key, None)
                if data.get("failure") == "command_timeout":
                    # The process was stopped partway, so part of its work may be
                    # done. Running it again says nothing about the first attempt.
                    timed_out.append(f"run_command timed out at owner record {row['sequence']}")
            elif row["event"] in {"subagent.linked", "subagent.background_started"}:
                child = data.get("child_session_id")
                if not isinstance(child, str) or not SESSION_ID.fullmatch(child):
                    raise ResumeError("Invalid child session ID.")
                children[child] = None
    nested = [f"Child {child[:8]}: {effect}" for child in children
              for effect in _uncertain(path.with_name(child + ".jsonl"), owner, child)]
    return [*unknown, *pending.values(), *timed_out, *nested]


def reported_files(path, owner, message, evidence) -> list[tuple[str | None, str | None]]:
    """For each artifact, the file and digest that its owner knew by this name when it sent this message.

    A name can lead to another file later, and the owner can know that file
    from elsewhere. So only a read or write under the reported name counts, or
    one of the file whose full path is reported. What the owner saw after this
    message, or told anyone else, says nothing about it. A supplied digest
    replaces the observed digest, but not the identity of a known file.
    """
    artifacts = evidence.get("artifacts")
    if not isinstance(artifacts, list):
        return []
    unknown = [(None, None)] * len(artifacts)
    calls, targets, digests = {}, {}, {}
    try:
        with path.open("rb") as stream:
            for row in _records(_complete_lines(stream)):
                data = row["data"]
                if row["event"] == "session.started":
                    root = Path(data["workdir"])
                elif row["event"] == "tool.started":
                    if data["name"] == "send_message" and message_id(owner, row["sequence"]) == message:
                        break
                    calls[data.get("turn"), data["call_id"]] = data["arguments"].get("path")
                elif row["event"] == "tool.finished" and isinstance(version := data.get("file_version"), dict):
                    digests[version["path"]] = version.get("sha256")
                    if isinstance(name := calls.get((data.get("turn"), data["call_id"])), str):
                        targets[str(root / name)] = version["path"]
            else:
                return unknown
    except (OSError, ResumeError, KeyError, TypeError, AttributeError):
        return unknown  # Every artifact without its own digest then becomes a visible gap.
    found = []
    for artifact in artifacts:
        name = artifact.get("path") if isinstance(artifact, dict) else None
        name = str(root / name) if isinstance(name, str) else None
        target = targets.get(name, name)
        if target in digests:
            found.append((target, None if artifact.get("sha256") else digests[target]))
        else:
            found.append((None, None))
    return found


def _report_text(arguments) -> str | None:
    """What a call of `send_message` reports, also in a wrong field or as an object. None for other mail."""
    if not isinstance(arguments, dict):
        return json.dumps(arguments)  # Broken arguments cannot rule out a report.
    values = list(arguments.values())
    for value in values:  # It grows, so this reaches every level.
        if isinstance(value, (dict, list)):
            values.extend(value.values() if isinstance(value, dict) else value)
    said = [value for value in values if isinstance(value, str) and not SESSION_ID.fullmatch(value)]
    if fields := {key: value for key, value in arguments.items() if not isinstance(value, str)}:
        said.append(json.dumps(fields))
    # A field next to the report can name effects too.
    return "\n".join(said) if any(map(REPORT.search, said)) else None


def _reports(path, lead, owner) -> list[tuple[str, str, bool]]:
    """The message ID and text of each report that this owner wanted to send, and whether the tool sent it.

    A call can be refused, cancelled or skipped at the turn limit. Then only
    the model's reply shows what the owner had to say.
    """
    def told_another(target):
        # Sending to oneself fails even though the owner's journal exists.
        return (isinstance(target, str) and target not in (lead, owner) and SESSION_ID.fullmatch(target)
                and path.with_name(target + ".jsonl").exists())

    found = {}
    with path.open("rb") as stream:
        for row in _records(_complete_lines(stream)):
            data = row["data"]
            if row["event"] == "model.finished":
                for call in (data.get("message") or {}).get("calls", ()):
                    if call["name"] != "send_message":
                        continue
                    arguments = call["arguments"]
                    if isinstance(arguments, dict) and told_another(arguments.get("target")):
                        continue
                    text = _report_text(arguments)
                    if text is None:
                        continue
                    found[data["turn"], call["id"]] = [f"{owner}/{data['turn']}/{call['id']}", text, False]
            elif row["event"] in ("tool.started", "tool.finished"):
                if entry := found.get((data.get("turn"), data["call_id"])):
                    if row["event"] == "tool.started":
                        entry[0] = message_id(owner, row["sequence"])
                    else:
                        entry[2] = not data["is_error"]
    return [tuple(entry) for entry in found.values()]


def _record_unsent(log, key, reports):
    """A report that never arrived is no success. The lead must not rely on an earlier one."""
    tasks = log.inbox.receipts.tasks
    if not all(sent for *_, sent in reports):
        # More mail can have arrived before the owner stopped. It comes first.
        log.inbox.record_reports()
    for index, (identifier, text, sent) in enumerate(reports):
        if sent or identifier in tasks.reports:
            continue
        evidence = unreadable(text, "It never reached the lead.")
        # It can be longer than any message. The lead reads the ledger, so keep only what a message could say.
        evidence["text"] = text.encode(errors="replace")[:MAX_BYTES].decode(errors="ignore")
        if len("".join(evidence.get("effects", ())).encode(errors="replace")) > MAX_BYTES:
            evidence["effects"] = ["The report lists more uncertain effects than a message holds. Read the owner's journal"]
        later = index + 1 < len(reports)
        if later and not evidence.get("effects"):
            continue  # The next report took its place.
        task = tasks.records[key]
        tasks.apply(log, key, "owner/" + identifier, "deliver", task.revision, owner=task.claim.owner,
                    generation=task.claim.generation, evidence=evidence, message=identifier,
                    **({"superseded": True} if later else {}))


def check_holds(log):
    """Only the idle lead or its serial tool path may write these records."""
    log.inbox.record_reports()
    tasks = log.inbox.receipts.tasks
    for key, task in tuple(tasks.records.items()):
        claim = task.claim
        if not claim or log.agents.active(claim.owner):
            continue
        path = log.path.parent / (claim.owner + ".jsonl")
        try:
            if log_in_use(path):
                continue
            reports = _reports(path, log.session_id, claim.owner)
            effects = _uncertain(path, log.session_id, claim.owner) if claim.writable else []
        except (OSError, ResumeError, KeyError, TypeError):
            reports = []
            effects = ["Unable to establish the writer's outcome from its journal"] if claim.writable else []
        _record_unsent(log, key, reports)
        task = tasks.records[key]
        if claim.writable and task.delivery and "effects" not in task.delivery:
            effects.append("The owner's last report did not give a readable list of uncertain effects")
        proposal = "audit/" + claim.owner
        if effects and proposal not in tasks.proposals:
            tasks.apply(log, key, proposal, "hold", task.revision, generation=claim.generation, effects=effects)
