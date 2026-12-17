"""Render durable tasks as plain lines and reconcile one effect at a time."""

from time import time
from uuid import uuid4

from prompt_toolkit.utils import get_cwidth

from ..core.ownership import TaskError


def resolve(log, value):
    parts = value.split(maxsplit=4)
    tasks = log.inbox.receipts.tasks
    if (len(parts) != 5 or parts[0] not in tasks.records
            or not all(s.isdecimal() and len(s) < 16 for s in parts[1:3])
            or parts[3] not in ("applied", "not-applied") or not parts[4].strip()):
        raise TaskError("Use /tasks resolve ID REV NUMBER applied|not-applied EVIDENCE")
    key, revision, number, decision, proof = parts
    task = tasks.records[key]
    if not 1 <= int(number) <= len(task.effects):
        raise TaskError("No such pending effect. Check /tasks.")
    tasks.apply(log, key, "human/" + uuid4().hex, "resolve", int(revision),
                effect=task.effects[int(number) - 1], decision=decision, proof=proof)


def lines(log, columns, clock=time):
    width = max(8, columns - 4)
    for key, task in tuple(log.inbox.receipts.tasks.records.items()):
        claim = task.claim
        if task.effects:
            state = "waiting for a person"
        elif task.outcome:
            state = ("dropped" if task.dropped else
                     "settled (stale after correction)" if task.stale else "settled")
        elif task.waiting_slot:
            state = 'waiting for an execution slot (explicit assignment required)'
        elif claim:
            state = log.agents.wait_state(claim.owner)
        else:
            state = "awaiting explicit assignment"
        yield from wrap(f"{key} rev {task.revision} / {state}", width)
        if claim:
            left = max(0, claim.expires - int(clock()))
            yield from wrap(f"Owner {claim.owner} / generation {claim.generation} / {left}s left", width)
        for i, effect in enumerate(task.effects, 1):
            yield from wrap(f"Hold {i} / {effect}", width)
        if task.effects:
            yield from wrap("/tasks resolve ID REV NUMBER applied|not-applied EVIDENCE", width)
        for gap in task.gaps:
            yield from wrap(f"Gap / {gap}", width)


def wrap(text, width):
    line, used = "", 0
    for char in text:
        if not char.isprintable():
            char = " "
        size = get_cwidth(char)
        if used + size > width:
            yield line
            line, used = "", 0
        line += char
        used += size
    if line:
        yield line
