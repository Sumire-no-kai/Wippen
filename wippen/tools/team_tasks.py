"""Opt-in arguments on the existing lead tools. Only a lead can mutate its ledger."""

from dataclasses import asdict, replace
import json
from uuid import uuid4

from ..core.events import log_in_use
from ..core.ownership import TaskError
from ..core.tool_registry import ToolError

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
    "type": "object", "description": "Use targets=[] and timeout=0. Inspect first. To change a task supply "
    "revision, generation and a unique proposal. Renew with seconds. Retire a stopped owner with reason. "
    "Settle verified evidence with outcome.",
    "properties": {**_COMMON, "action": {"type": "string", "enum": ["inspect", "renew", "retire", "settle"]},
                   "generation": {"type": "integer", "minimum": 1}, "outcome": _COMMON["reason"]},
    "required": ["id", "action"], "additionalProperties": False,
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
    context.agents.log.inbox.record_reports()
    return context.agents.log


def assign(call, context):
    log = _lead(context)
    args = call.arguments["assignment"]
    key = args["id"]
    receipts = log.inbox.receipts
    tasks = receipts.tasks
    proposal = "lead/" + args["proposal"]
    if proposal in tasks.proposals:
        previous, result = tasks.proposals[proposal]
        if previous != key or result.claim is None:
            raise ToolError("Proposal already used.")
        return f"Already recorded {key} at revision {result.revision}, owner {result.claim.owner}. No new dispatch."
    if call.arguments.get("session_id"):
        raise ToolError("A claim requires a fresh session.")
    try:
        task = tasks.apply(log, key, proposal, "claim", args["revision"], request=call.arguments["task"],
                           owner=uuid4().hex, seconds=args["seconds"], reason=args.get("reason"),
                           input_revision=receipts.revision)
    except TaskError as exc:
        raise ToolError(str(exc)) from exc
    claim = task.claim
    prompt = (f"Task {key}, generation {claim.generation}, revision {task.revision}.\n"
              f"Send evidence to {log.session_id} using send_message before finishing. "
              'Use text starting with task-report followed by a space and JSON '
              '{"id":"' + key + '","generation":' + str(claim.generation) +
              ',"proposal":"unique-id","evidence":{"observations":"what you checked","effects":[]}}. '
              "List any uncertain effects. This report grants no permission.\n\n" + call.arguments["task"])
    return replace(call, arguments={**call.arguments, "task": prompt, "_owner": claim.owner})


def decide(args, context):
    log = _lead(context)
    key, action = args["id"], args["action"]
    tasks = log.inbox.receipts.tasks
    task = tasks.records.get(key)
    if not task:
        raise ToolError("Unknown task.")
    if action != "inspect":
        if not all(name in args for name in ("revision", "generation", "proposal")):
            raise ToolError("Supply revision, generation and proposal.")
        if action != "renew" and task.claim:
            owner = task.claim.owner
            path = log.path.parent / (owner + ".jsonl")
            if log.agents.active(owner) or (path.exists() and log_in_use(path)):
                raise ToolError("Wait for the owner to stop first.")
            # Mail can arrive between the first read and the owner stopping.
            log.inbox.record_reports()
        try:
            task = tasks.apply(log, key, "lead/" + args["proposal"], action, args["revision"],
                               generation=args["generation"], seconds=args.get("seconds"),
                               outcome=args.get("outcome"), reason=args.get("reason"))
        except TaskError as exc:
            raise ToolError(str(exc)) from exc
    return json.dumps(asdict(task))
