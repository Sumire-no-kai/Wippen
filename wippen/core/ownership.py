"""Lead-owned task records. The clock is sampled once, before journalling."""

from dataclasses import dataclass, field, replace
import json
import re
from time import time

from .session_visibility import SESSION_ID


class TaskError(ValueError):
    """A proposal that cannot be committed against the current task."""


@dataclass(frozen=True)
class Claim:
    owner: str
    generation: int
    expires: int
    input_revision: int
    writable: bool = False
    # The user corrected the request after this owner received it.
    corrected: bool = False


@dataclass(frozen=True)
class Task:
    request: str
    scope: str = ""
    gaps: tuple[str, ...] = ()
    accepted_revision: int | None = None
    accepted_input: int | None = None
    stale: bool = False
    waiting_slot: bool = False
    revision: int = 0
    owners: tuple[str, ...] = ()
    claim: Claim | None = None
    delivery: dict | None = None
    handoffs: tuple[dict, ...] = ()
    late: tuple[dict, ...] = ()
    effects: tuple[str, ...] = ()
    resolutions: tuple[dict, ...] = ()
    outcome: str | None = None
    dropped: bool = False

    def transition(self, action: str, now: int, data: dict) -> "Task":
        claim = self.claim
        generation = data.get("generation")
        if action == "deliver":
            if (type(generation) is not int or not 1 <= generation <= len(self.owners)
                    or self.owners[generation - 1] != data.get("owner")
                    or not isinstance(data.get("evidence"), dict) or not data["evidence"]):
                raise TaskError("Expected evidence from a recorded owner.")
            effects = data["evidence"].get("effects", [])
            if not isinstance(effects, list) or not all(_text(item) for item in effects):
                raise TaskError("Invalid outstanding effects.")
            held = tuple(dict.fromkeys((*self.effects, *effects)))
            if not claim or generation != claim.generation:
                return replace(self, late=(*self.late, data), effects=held)
            # The lead cannot renew while it waits for a foreground owner, so
            # an expired claim keeps the report. Accepting it needs a renewal.
            return replace(self, delivery=data["evidence"], effects=held, gaps=())

        if action == "hold":
            effects = data.get("effects")
            if (not claim or claim.generation != generation or not isinstance(effects, list)
                    or not effects or not all(_text(item) for item in effects)):
                raise TaskError("Expected uncertain operations from the current owner.")
            return replace(self, effects=tuple(dict.fromkeys((*self.effects, *effects))))
        if action == "resolve":
            if data.get("effect") not in self.effects or not _text(data.get("decision")) or not _text(data.get("proof")):
                raise TaskError("Expected an outstanding effect, decision and supporting evidence.")
            return replace(self, effects=tuple(item for item in self.effects if item != data["effect"]),
                           resolutions=(*self.resolutions, data))

        if self.outcome or self.effects:
            raise TaskError("Task already settled or waiting for human reconciliation.")
        if action == "claim":
            owner = data.get("owner")
            if not isinstance(owner, str) or not SESSION_ID.fullmatch(owner) or owner in self.owners:
                raise TaskError("Expected a fresh owner session.")
            if self.owners and not _text(data.get("reason")):
                raise TaskError("A successor requires a lead decision with a reason.")
            if claim:
                raise TaskError("Retire the current claim first.")
            if type(data.get("input_revision")) is not int or data["input_revision"] < 0:
                raise TaskError("Missing input revision.")
            claim = Claim(owner, len(self.owners) + 1, _expiry(now, data), data["input_revision"],
                          data.get("writable", False))
            return replace(self, claim=claim, waiting_slot=False, owners=(*self.owners, owner))

        if action == "drop":
            if not _text(data.get("reason")):
                raise TaskError("Record why this task is no longer needed.")
            return replace(self, claim=None, waiting_slot=False, outcome=data["reason"], dropped=True)

        if not claim or type(generation) is not int or generation != claim.generation:
            raise TaskError("No matching current claim.")
        if action == "release":
            if not _text(data.get("reason")):
                raise TaskError("Record why the owner did not start.")
            return replace(self, claim=None, waiting_slot=data.get("slot") is True,
                           gaps=(f"Not started: {data['reason']}",))
        gaps = data.get("gaps", [])
        if not isinstance(gaps, list) or not all(_text(item) for item in gaps):
            raise TaskError("Invalid evidence gaps.")
        if action == "retire":
            if not _text(data.get("reason")):
                raise TaskError("Check the stopped owner's work and record a reason.")
            evidence = {"stopped": data["reason"], "last": self.delivery, "unknown": "Later work is unknown."}
        else:
            if action == "renew":
                # No successor can exist while this claim is current, so the
                # lead may also extend it after it expired.
                expires = _expiry(now, data)
                if expires <= claim.expires:
                    raise TaskError("Renewal must extend the claim.")
                return replace(self, claim=replace(claim, expires=expires))
            if now >= claim.expires:
                raise TaskError("Claim expired. Check the owner, then renew or retire the claim.")
            if not self.delivery:
                raise TaskError("The owner has not delivered evidence.")
            evidence = self.delivery
            if action == "settle":
                if not _text(data.get("outcome")):
                    raise TaskError("Missing terminal decision.")
                if gaps:
                    return replace(self, gaps=tuple(gaps))
                return replace(self, claim=None, outcome=data["outcome"], gaps=(),
                               accepted_revision=self.revision, accepted_input=claim.input_revision)
            if action != "handoff":
                raise TaskError("Unknown task action.")
        handoff = {"generation": generation, "evidence": evidence, "gaps": gaps,
                   "verified": data.get("verified", [])}
        return replace(self, claim=None, delivery=None, gaps=tuple(gaps), handoffs=(*self.handoffs, handoff))


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _expiry(now, data):
    seconds = data.get("seconds")
    if type(seconds) is not int or seconds <= 0:
        raise TaskError("Expected a positive duration in seconds.")
    return now + seconds


@dataclass
class Tasks:
    records: dict[str, Task] = field(default_factory=dict)
    # What each proposal changed: the task, the action and its result.
    proposals: dict[str, tuple[str, str, Task]] = field(default_factory=dict)

    def advance(self, *, task_id, proposal, action, revision, now, details, commit=True) -> Task:
        """Validate before append. Publish only after the writer has synced the event."""
        if (not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", task_id)
                or not _text(proposal) or not isinstance(details, dict)
                or type(revision) is not int or type(now) is not int):
            raise TaskError("Invalid task record.")
        if proposal in self.proposals:
            raise TaskError("Duplicate journal proposal.")
        task = self.records.get(task_id)
        if task is None:
            if action != "claim" or not _text(details.get("request")):
                raise TaskError("Start a task with a request and claim.")
            if sum(t.outcome is None for t in self.records.values()) >= 16:
                raise TaskError("Already at the limit of 16 unsettled tasks.")
            task = Task(details["request"], scope=details.get("scope", ""))
        if revision != task.revision:
            raise TaskError(f"Stale task revision. Current revision is {task.revision}.")
        updated = replace(task.transition(action, now, details), revision=revision + 1)
        if commit:
            self.records[task_id] = updated
            self.proposals[proposal] = task_id, action, updated
        return updated

    def recorded(self, task_id: str, proposal: str, action: str) -> Task | None:
        """The earlier result of a repeated proposal. An ID reused for anything else is an error."""
        if proposal not in self.proposals:
            return None
        name, earlier, task = self.proposals[proposal]
        if (name, earlier) != (task_id, action):
            raise TaskError(f"Proposal already used to {earlier} {name}. Choose a new ID.")
        return task

    def correct(self, revision: int) -> None:
        """A correction to input `revision` reached neither its accepted work nor its current owners."""
        for key, task in self.records.items():
            if task.accepted_input == revision:
                self.records[key] = replace(task, stale=True)
            elif task.claim and task.claim.input_revision == revision:
                self.records[key] = replace(task, claim=replace(task.claim, corrected=True))

    def apply(self, log, task_id: str, proposal: str, action: str, revision: int, *, clock=None, **details) -> Task:
        if recorded := self.recorded(task_id, proposal, action):
            return recorded
        record = dict(task_id=task_id, proposal=proposal, action=action, revision=revision,
                      now=int((clock or time)()), details=details)
        self.advance(**record, commit=False)
        log.append("task.changed", **record)
        return self.records[task_id]

    def receive(self, log, row) -> None:
        """Only authenticated owner mail proposes evidence. Other text remains ordinary mail."""
        if not row.text.startswith("task-report "):
            return
        try:
            report = json.loads(row.text[12:])
            json.dumps(report, allow_nan=False)
        except (ValueError, RecursionError):
            return
        if not isinstance(report, dict) or not isinstance(report.get("id"), str):
            return
        key = report["id"]
        task = self.records.get(key)
        if not task or not _text(report.get("proposal")):
            return
        proposal = f"owner/{row.sender}/{report['proposal']}"
        try:
            self.apply(log, key, proposal, "deliver", task.revision, owner=row.sender,
                       generation=report.get("generation"), evidence=report.get("evidence"), message=row.id)
        except TaskError:
            # Still deliver malformed or misdirected mail without granting it authority.
            return
