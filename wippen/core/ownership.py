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
    # How many of the task's later user messages this owner was given.
    messages: int = 0
    # A successor from an older log. Its brief may have held only some of them.
    incomplete: bool = False
    # The message that carried the owner's current report.
    report: str | None = None


@dataclass(frozen=True)
class Task:
    request: str
    scope: str = ""
    gaps: tuple[str, ...] = ()
    accepted_revision: int | None = None
    # The user inputs this task was assigned under. A correction to any of
    # them belongs to the task, whether or not it has an owner at the time.
    inputs: tuple[int, ...] = ()
    # What the user said after the original request: later prompts it was
    # reassigned under and corrections. Every successor receives all of it.
    messages: tuple[dict, ...] = ()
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
            if data.get("repeated"):
                return self
            held = tuple(dict.fromkeys((*self.effects, *effects)))
            if not claim or generation != claim.generation or data.get("superseded"):
                return replace(self, late=(*self.late, data), effects=held)
            if data.get("unordered"):
                known = {"owner": claim.owner, "generation": generation, "evidence": self.delivery, "message": claim.report}
                return replace(self, claim=replace(claim, report=None), delivery=None, effects=held,
                               late=(*self.late, *([known] if self.delivery else []), data),
                               gaps=("An older log does not show which report of this owner was the last one. "
                                     "Retire the claim and assign a successor.",))
            # The lead cannot renew while it waits for a foreground owner, so
            # an expired claim keeps the report. Accepting it needs a renewal.
            return replace(self, claim=replace(claim, report=data.get("message")), delivery=data["evidence"],
                           effects=held, gaps=())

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
            origin, said = data.get("input", 0), data.get("messages", [])
            if type(origin) is not int or origin < 0 or not isinstance(said, list) or not all(map(_is_message, said)):
                raise TaskError("Invalid user messages for this claim.")
            inputs, messages = self.inputs, self.messages
            if origin not in inputs:
                # Later corrections to this input arrive through `correct`.
                inputs, messages = (*inputs, origin), (*messages, *said)
            claim = Claim(owner, len(self.owners) + 1, _expiry(now, data), data["input_revision"],
                          data.get("writable", False), len(messages), data.get("incomplete", False))
            return replace(self, claim=claim, waiting_slot=False, owners=(*self.owners, owner), inputs=inputs,
                           messages=messages)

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
                raise TaskError(" ".join(("The owner has not delivered evidence.", *self.gaps)))
            evidence = self.delivery
            if action == "settle":
                if not _text(data.get("outcome")):
                    raise TaskError("Missing terminal decision.")
                if gaps:
                    return replace(self, gaps=tuple(gaps))
                return replace(self, claim=None, outcome=data["outcome"], gaps=(),
                               accepted_revision=self.revision)
            if action != "handoff":
                raise TaskError("Unknown task action.")
        handoff = {"generation": generation, "evidence": evidence, "gaps": gaps,
                   "verified": data.get("verified", [])}
        return replace(self, claim=None, delivery=None, gaps=tuple(gaps), handoffs=(*self.handoffs, handoff))


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _is_message(value):
    return (isinstance(value, dict) and type(value.get("input")) is int
            and value.get("kind") in ("prompt", "correction") and _text(value.get("text")))


# What the host adds to a proposal. A repeated one is compared without them.
_HOST_FIELDS = frozenset({"request", "owner", "input", "input_revision", "messages", "incomplete", "message", "gaps",
                          "verified"})


def _asked(details: dict) -> dict:
    return {key: value for key, value in details.items() if key not in _HOST_FIELDS and value is not None}


# What makes a worker's message a report, also a badly written one: a line that
# starts with these words, or the field that only a report has, with data after
# it. A model can write the line break before the data as `\n` and escape every
# quote. A file or folder such as `task-report.md` is no report.
REPORT = re.compile(r"""^[^\w\n./\\]*task-report(?![-.]?\w|/|\\(?!([nrt]\\)*[nrt]\W*\{))"""
                    r"""|["']evidence\\*["']\s*:(?=\s*[\[{"'\\])""", re.IGNORECASE | re.MULTILINE)
EFFECTS = re.compile(r'"effects"\s*:\s*')
RECOVER_EFFECTS = re.compile(r"""(?:"effects"|'effects')\s*:\s*""")
PLAIN_ITEM = re.compile(r"""\s*(['"])([^'"\\]*)\1\s*([,\]])""")


def _once(pairs: list) -> dict:
    """An object in a report. JSON would drop the first of two fields with the same name without a word."""
    if len(fields := dict(pairs)) < len(pairs):
        raise TaskError("Use each field only once.")
    return fields


def read_report(text: str) -> dict:
    """The fields of a `task-report` message, or a TaskError that tells its sender what is wrong."""
    try:
        report = json.loads(REPORT.sub("", text, count=1), object_pairs_hook=_once)
        json.dumps(report, allow_nan=False)
    except TaskError:
        raise
    except (ValueError, RecursionError) as exc:
        raise TaskError("Expected one JSON object after task-report and no other text.") from exc
    if (not isinstance(report, dict) or not _text(report.get("id")) or type(report.get("generation")) is not int
            or not isinstance(report.get("evidence"), dict)):
        raise TaskError("Expected id, generation and evidence as in the assignment.")
    effects = report["evidence"].get("effects")
    # A second list elsewhere in the report could say something else.
    if not isinstance(effects, list) or not all(map(_text, effects)) or len(EFFECTS.findall(text)) > 1:
        raise TaskError("Expected effects once, inside evidence, as a list of texts, or [] for none.")
    return report


def _effect_list(text: str, start: int) -> list | None:
    """Recover only complete lists. Never evaluate a worker's text as code."""
    try:
        value, _ = json.JSONDecoder().raw_decode(text, start)
        return value if isinstance(value, list) else None
    except (ValueError, RecursionError):
        pass
    # A model sometimes writes a list of plain strings with single quotes
    # or a trailing comma. Keep those effects even after a correction.
    if not text.startswith("[", start):
        return None
    items = []
    pos = start + 1
    while item := PLAIN_ITEM.match(text, pos):
        items.append(item[2])
        pos = item.end()
        if item[3] == "]":
            return items
    return items if items and text[pos:].lstrip().startswith("]") else None


def unreadable(text: str, reason: str) -> dict:
    """Evidence for a report that cannot count. It still holds the uncertain effects that the text lists."""
    evidence = {"unreadable": reason, "text": text}
    if not RECOVER_EFFECTS.search(text) and r'\"effects\"' in text:
        try:
            text = json.loads('"' + text.strip().strip('"') + '"', strict=False)  # Escaped once too often.
        except ValueError:
            # Only the payload was encoded, leaving a prefix or a wrapper
            # outside the quoted string. Remove one layer of escaping.
            text = re.sub(r'\\(["\\])', r'\1', text)
    effects, complete = [], []
    # The JSON around a list can be broken, wrapped or repeated, so every list
    # counts on its own, wherever it stands.
    for name in RECOVER_EFFECTS.finditer(text):
        listed = _effect_list(text, name.end())
        if listed is None:
            complete.append(False)
            continue
        try:
            said = [item.strip() if isinstance(item, str) else json.dumps(item) for item in listed if item]
        except RecursionError:
            complete.append(False)
        else:
            complete.append(True)
            effects += filter(None, said)
    # Only complete lists can say that there are none. Without this field, a
    # person has to check what a writer left open.
    if effects or (complete and all(complete)):
        evidence["effects"] = effects
    return evidence


def _expiry(now, data):
    seconds = data.get("seconds")
    if type(seconds) is not int or seconds <= 0:
        raise TaskError("Expected a positive duration in seconds.")
    return now + seconds


@dataclass(frozen=True)
class Report:
    task: str
    generation: int
    evidence: dict
    # Its place in the lead's inbox, which older logs did not record.
    sequence: int | None
    # Whether it became the owner's current report when it was recorded.
    current: bool


@dataclass
class Tasks:
    records: dict[str, Task] = field(default_factory=dict)
    # What each proposal changed: the task, the action, its details and the result.
    proposals: dict[str, tuple[str, str, dict, Task]] = field(default_factory=dict)
    # Every report by its message ID, in the order recorded.
    reports: dict[str, Report] = field(default_factory=dict)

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
        updated = task.transition(action, now, details)
        if updated is not task:
            updated = replace(updated, revision=revision + 1)
        if commit:
            if action == "deliver" and isinstance(details.get("message"), str):
                self.reports[details["message"]] = Report(
                    task_id, details["generation"], details["evidence"], details.get("sequence"),
                    not (details.get("superseded") or details.get("unordered")))
            self.records[task_id] = updated
            self.proposals[proposal] = task_id, action, _asked(details), updated
        return updated

    def recorded(self, task_id: str, proposal: str, action: str, details: dict) -> Task | None:
        """The earlier result of a repeated proposal. An ID reused for anything else is an error."""
        if proposal not in self.proposals:
            return None
        name, earlier, asked, task = self.proposals[proposal]
        if (name, earlier) != (task_id, action):
            raise TaskError(f"Proposal already used to {earlier} {name}. Choose a new ID.")
        if asked != _asked(details):
            raise TaskError(f"Proposal already used to {earlier} {name} with other details. Choose a new ID.")
        return task

    def correct(self, origin: int, texts: list[str]) -> None:
        """Keep corrections to input `origin` with its tasks. Accepted work never saw them."""
        said = tuple({"input": origin, "kind": "correction", "text": text} for text in texts)
        for key, task in self.records.items():
            if origin not in task.inputs or task.dropped:
                continue
            self.records[key] = (replace(task, messages=(*task.messages, *said)) if task.outcome is None
                                 else replace(task, stale=True))

    def apply(self, log, task_id: str, proposal: str, action: str, revision: int, *, clock=None, **details) -> Task:
        if recorded := self.recorded(task_id, proposal, action, details):
            return recorded
        record = dict(task_id=task_id, proposal=proposal, action=action, revision=revision,
                      now=int((clock or time)()), details=details)
        self.advance(**record, commit=False)
        log.append("task.changed", **record)
        return self.records[task_id]

    def read(self, sender: str, text: str) -> tuple[str, int, dict] | None:
        """The task, generation and evidence of a report. None if the sender owns no task or says something else."""
        # Each owner is a fresh session with one claim, so the sender alone says
        # whose report this is. A worker also asks from its own thread.
        claim = next(((key, task.owners.index(sender) + 1) for key, task in tuple(self.records.items())
                      if sender in task.owners), None)
        if claim is None or not REPORT.search(text):
            return None
        try:
            report = read_report(text)
            if (report["id"], report["generation"]) != claim:
                raise TaskError(f"It names task {report['id']}, generation {report['generation']}.")
        except TaskError as exc:
            # Still the owner's last word. Ignoring it would leave an earlier success in place.
            return *claim, unreadable(text, str(exc))
        return *claim, report["evidence"]

    def receive(self, log, row) -> None:
        """Only authenticated owner mail proposes evidence. Other text remains ordinary mail."""
        from .task_effects import reported_files

        # Mail stays pending until the model gets it, so each message counts once here.
        if row.id in self.reports or not (report := self.read(row.sender, row.text)):
            return
        key, generation, evidence = report
        task = self.records[key]
        details = dict(owner=row.sender, generation=generation, evidence=evidence, message=row.id, sequence=row.sequence)
        latest = next((item for item, known in reversed(self.reports.items())
                       if known.current and (known.task, known.generation) == (key, generation)), None)
        if latest:
            known = self.reports[latest]
            place = known.sequence or log.inbox.place(latest)
            journal = log.path.with_name(row.sender + ".jsonl")
            # Older versions left out a report that reused a proposal ID. It can
            # still be pending here and be older than what they recorded, so the
            # order comes before the content.
            if place is None:
                details["unordered"] = True
            elif row.sequence < place:
                details["superseded"] = True
            # A report repeats the owner's latest one if it says the same about
            # the same files. Anything else needs a new decision, also when it
            # returns to an earlier statement or names an effect that a person
            # settled since. The worker's own proposal ID decides nothing.
            elif (known.evidence == evidence and set(evidence.get("effects", [])) <= set(task.effects)
                    and reported_files(journal, row.sender, latest, evidence)
                    == reported_files(journal, row.sender, row.id, evidence)):
                details["repeated"] = True
        self.apply(log, key, f"owner/{row.id}", "deliver", task.revision, **details)
