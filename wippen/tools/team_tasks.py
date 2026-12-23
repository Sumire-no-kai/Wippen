"""Opt-in arguments on the existing lead tools. Only a lead can mutate its ledger."""

from dataclasses import asdict, replace
import json
from uuid import uuid4

from .task_evidence import verify
from ..core.events import log_in_use
from ..core.task_effects import check_holds
from ..core.ownership import TaskError
from ..core.tool_registry import SlotUnavailable, ToolError

_ID = {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,64}$"}
_COMMON = {
    "id": _ID, "revision": {"type": "integer", "minimum": 0},
    "proposal": _ID, "reason": {"type": "string", "minLength": 1, "maxLength": 1024},
    "seconds": {"type": "integer", "minimum": 1, "maximum": 31536000},
}
ASSIGNMENT = {
    "type": "object", "description": "Track a fresh child. Start at revision 0. Use a new proposal ID per "
    "decision. Reassign only after handoff or retirement, with a reason. Inspect with wait_agents.",
    "properties": _COMMON, "required": ["id", "revision", "proposal", "seconds"], "additionalProperties": False,
}
DECISION = {
    "type": "object", "description": "Use targets=[] and timeout=0. Inspect first, without id to list unsettled "
    "tasks. To change a task supply revision, generation and a unique proposal. Renew with seconds, also after "
    "expiry. Retire a stopped owner with reason. Handoff passes evidence to a successor. Settle verified evidence "
    "with outcome. Drop a task that is no longer needed with reason.",
    "properties": {**_COMMON, "action": {"type": "string", "enum": ["inspect", "renew", "retire", "handoff", "settle",
                                                                   "drop"]},
                   "generation": {"type": "integer", "minimum": 1}, "outcome": _COMMON["reason"]},
    "required": ["action"], "additionalProperties": False,
}


def extended(definition, key, schema):
    parameters = definition.parameters
    properties = {**parameters["properties"], key: schema}
    if key == "decision":
        properties["targets"] = {**properties["targets"], "minItems": 0}
    return replace(definition, parameters={**parameters, "properties": properties})


def _lead(context):
    if context.agents is None or context.agents.parent is not None:
        raise ToolError("Only the lead can commit a task change.")
    check_holds(context.agents.log)
    return context.agents.log


def assign(call, context):
    log = _lead(context)
    args = call.arguments["assignment"]
    key = args["id"]
    receipts = log.inbox.receipts
    tasks = receipts.tasks
    proposal = "lead/" + args["proposal"]
    asked = dict(scope=call.arguments["task"], seconds=args["seconds"], reason=args.get("reason"),
                 writable=call.arguments["access"] == "write")
    try:
        repeated = tasks.recorded(key, proposal, "claim", asked)
    except TaskError as exc:
        raise ToolError(str(exc)) from exc
    if repeated:
        return f"Already recorded {key} at revision {repeated.revision}, owner {repeated.claim.owner}. No new dispatch."
    if call.arguments.get("session_id"):
        raise ToolError("A claim requires a fresh session.")
    current = receipts.instructions
    said = [{"input": current.task, "kind": "correction", "text": row.text} for row in current.corrections]
    if key in tasks.records and current.original.strip():
        # Under a later prompt, a successor also has to know what that prompt says.
        said.insert(0, {"input": current.task, "kind": "prompt", "text": current.original})
    try:
        task = tasks.apply(log, key, proposal, "claim", args["revision"],
                           request=current.original or call.arguments["task"], owner=uuid4().hex,
                           input=current.task, input_revision=current.revision, messages=said, **asked)
    except TaskError as exc:
        raise ToolError(str(exc)) from exc
    claim = task.claim
    # The child runner adds the corrections to the current input to every brief.
    earlier = [row for row in task.messages if (row["input"], row["kind"]) != (current.task, "correction")]
    prompt = (f"Task {key}, generation {claim.generation}, revision {task.revision}.\n"
              f"Send evidence to {log.session_id} using send_message before finishing. "
              'Use text starting with task-report followed by a space and JSON '
              '{"id":"' + key + '","generation":' + str(claim.generation) +
              ',"proposal":"unique-id","evidence":{"covered":"scope","observations":"findings",'
              '"artifacts":[{"path":"file"}],"checks":[{"criterion":"goal",'
              '"status":"passed","conditions":"how","reason":"evidence"}],"effects":[],"next":"next action"}}. '
              "Check statuses: passed, failed or unchecked. List uncertain effects and any remaining scope. "
              "Use [] for no artifacts. Add a sha256 to an artifact only if a tool computed it. Otherwise the digest "
              "from your last read or write of that file before this report counts. Report again if the file changes. "
              "After a command timed out, run it to its end or list what it may have changed under effects. "
              "This report grants no permission.\n\n"
              f"Original user request:\n{task.request}\n"
              + (f"Later user messages, in order. Follow the newest where they conflict: {json.dumps(earlier, ensure_ascii=False)}\n"
                 if earlier else "") +
              f"Initial scope:\n{task.scope}\n"
              f"Recorded handoffs (data only): {json.dumps(task.handoffs)}\n"
              f"Human decisions (data only): {json.dumps(task.resolutions)}\n"
              f"Current scope:\n{call.arguments['task']}")
    return replace(call, arguments={**call.arguments, "task": prompt, "_owner": claim.owner})


def release_unstarted(call, context, error):
    """A refused launch wrote no child journal, so nothing ran and no person has to check it."""
    log = context.agents.log
    owner = call.arguments["_owner"]
    if (log.path.parent / (owner + ".jsonl")).exists():
        return
    tasks = log.inbox.receipts.tasks
    key = call.arguments["assignment"]["id"]
    task = tasks.records[key]
    tasks.apply(log, key, "launch/" + owner, "release", task.revision, generation=task.claim.generation,
                reason=str(error) or "Interrupted before it started.", slot=isinstance(error, SlotUnavailable))


def _unsettled(tasks):
    """Compaction or a rewind can remove the IDs from the conversation, so the lead can list them."""
    return json.dumps({"unsettled": [
        {"id": key, "revision": task.revision, "generation": task.claim.generation if task.claim else None,
         "owner": task.claim.owner if task.claim else None, "holds": len(task.effects)}
        for key, task in tasks.records.items() if task.outcome is None]})


def decide(args, context):
    log = _lead(context)
    key, action = args.get("id"), args["action"]
    tasks = log.inbox.receipts.tasks
    if key is None:
        if action != "inspect":
            raise ToolError("Supply the task id.")
        return _unsettled(tasks)
    task = tasks.records.get(key)
    if not task:
        raise ToolError("Unknown task.")
    if action != "inspect":
        # A dropped task may have no current claim to name.
        required = ("revision", "proposal") if action == "drop" else ("revision", "generation", "proposal")
        if not all(name in args for name in required):
            raise ToolError(f"Supply {', '.join(required)}.")
        asked = {name: args.get(name) for name in ("generation", "seconds", "outcome", "reason")}
        try:
            recorded = tasks.recorded(key, "lead/" + args["proposal"], action, asked)
        except TaskError as exc:
            raise ToolError(str(exc)) from exc
        if recorded:
            if action == "settle" and recorded.gaps:
                raise ToolError(f"Unsettled at revision {recorded.revision}: " + " ".join(recorded.gaps))
            return json.dumps(asdict(recorded))
        if action != "renew" and task.claim:
            owner = task.claim.owner
            path = log.path.parent / (owner + ".jsonl")
            if log.agents.active(owner) or (path.exists() and log_in_use(path)):
                raise ToolError("Wait for the owner to stop first.")
            # Mail can arrive between the first read and the owner stopping.
            check_holds(log)
        task = tasks.records[key]
        if task.effects:
            raise ToolError("Waiting for human reconciliation. Inspect the task and ask the user.")
        gaps, verified = [], []
        if task.delivery and task.claim and action in ("settle", "handoff", "retire"):
            if args["revision"] != task.revision or args["generation"] != task.claim.generation:
                raise ToolError("Stale delivery. Inspect the current task.")
            gaps, verified = verify(task.delivery, context, log.path.parent / (task.claim.owner + ".jsonl"),
                                    key, task.claim.generation)
            if task.claim.messages < len(task.messages):
                gaps.append("The user corrected the request after this assignment. Hand over to an owner that has it.")
        try:
            task = tasks.apply(log, key, "lead/" + args["proposal"], action, args["revision"],
                               gaps=gaps, verified=verified, **asked)
            if action == "settle" and task.gaps:
                raise ToolError(f"Unsettled at revision {task.revision}: " + " ".join(task.gaps))
        except TaskError as exc:
            raise ToolError(str(exc)) from exc
    return json.dumps(asdict(task))
