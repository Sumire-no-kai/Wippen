"""Count busy edits and the next model turn in the development logs. No excerpts."""

import argparse
from collections import Counter
import json
from pathlib import Path

from .tool_failures import calls, development_logs, edit_error


BUSY = "An agent is already writing to the workspace. Retry after its operation finishes."


def competing_launch(start, parent):
    """A sibling was proposed, not necessarily running when the edit failed."""
    launches = [row["data"] for row in parent if row["event"] == "tool.started"
                and row["data"]["turn"] == start["parent_turn"]
                and row["data"]["name"] == "run_subagent"]
    writers = [c["call_id"] for c in launches if c["arguments"].get("access") == "write"
               and not c["arguments"].get("background")]
    return start["parent_call_id"] in writers and len(writers) > 1


def reaction(edit, next_call):
    if next_call is None:
        return "no tool"
    if next_call.name == "edit_file":
        action = "same edit" if edit.args == next_call.args else "different edit"
    else:
        action = next_call.name if next_call.name in (
            "run_command", "write_file", "read_file", "send_message", "wait", "wait_agents"
        ) else "other"
    if next_call.failed is None:
        return action + " unfinished"
    return action + (" " + edit_error(next_call.text) if next_call.failed else " ok")


def analyse(rows, counts):
    batch = calls(rows, Counter())
    starts = {r["data"]["turn"] for r in rows if r["event"] == "model.started"}
    hits = 0
    for i, call in enumerate(batch):
        if call.failed and call.name in ("run_command", "write_file") and call.text == BUSY:
            counts["busy " + call.name] += 1
        if not (call.name == "edit_file" and call.failed):
            continue
        counts["failed edits"] += 1
        if edit_error(call.text) != "busy":
            continue
        hits += 1
        counts["exact message"] += call.text == BUSY
        # Tools already requested together cannot be reacting to one another.
        turn = min((t for t in starts if t > call.turn), default=None)
        if turn is None:
            counts["no further request"] += 1
            if any(r["event"] == "tool.repeat_failure" and r["data"]["turn"] == call.turn
                   and r["data"]["decision"] == "stop" for r in rows):
                counts["stopped after repetition"] += 1
        else:
            following = next((c for c in batch[i+1:] if c.turn == turn), None)
            counts["next: " + reaction(call, following)] += 1
    return hits


def read(path):
    with path.open(encoding="utf-8") as source:
        return [json.loads(line) for line in source]


def replay(root):
    paths = development_logs(root)
    counts = Counter({"sessions": len(paths), "wait available": 0})
    for path in paths:
        rows = read(path)
        hits = analyse(rows, counts)
        if not hits:
            continue
        start = rows[0]["data"]
        counts["sessions with busy edits"] += 1
        counts["busy edits"] += hits
        # The selector validated the round directory, including round 1 extensions.
        counts[path.parents[3].name] += hits
        if any(t["name"] == "wait" for t in start["tools"]):
            counts["wait available"] += hits
        if "parent_session_id" in start:
            parent = path.with_name(start["parent_session_id"] + ".jsonl")
            if parent not in paths:
                raise ValueError("Parent outside the selected sessions.")
            if competing_launch(start, read(parent)):
                counts["same batch foreground writers"] += hits
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="private root with three-round-review/tasks.csv")
    print(json.dumps(replay(parser.parse_args().root), sort_keys=True, indent=2))
