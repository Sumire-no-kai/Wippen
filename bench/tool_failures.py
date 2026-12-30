"""Aggregate tool behaviour in the three development rounds. Never print log excerpts."""

import argparse
import csv
from collections import Counter
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re

from wippen.core.tool_registry import ToolError
from wippen.tools.file_tools import _edit_text


def development_logs(root: Path) -> list[Path]:
    """Validate the entire selection before reading any logs. No recursive discovery."""
    runbook = Path(__file__).parent / "harbor" / "README.md"
    groups = re.findall(r"^(?:SOFTWARE|OPERATIONS|SECURITY)=\((.*?)\)", runbook.read_text("utf-8"), re.M | re.S)
    allowed = set(" ".join(groups).split())
    root = root.resolve()
    with (root / "three-round-review/tasks.csv").open(encoding="utf-8", newline="") as source:
        trials = list(csv.DictReader(source))
    if len(allowed) != 32 or len(trials) != 32 or {r["task"] for r in trials} != allowed:
        raise ValueError("Expected exactly the development set.")
    logs = []
    for trial in trials:
        for n in (1, 2, 3):
            path = root / trial[f"r{n}_source"]
            group = path.parent.parent
            names = {f"wippen-sol-round-{n}"}
            if n == 1:
                names.add("wippen-sol-round-1-extensions")
            directory = path.parent / "agent/wippen"
            if (path.name != "result.json" or not path.parent.name.startswith(trial["task"] + "__")
                    or group.name not in names or not directory.is_relative_to(root)
                    or directory.resolve() != directory):
                raise ValueError("Unexpected trial path.")
            sessions = sorted(directory.glob("*.jsonl"))
            if not sessions or any(p.resolve() != p or not re.fullmatch("[0-9a-f]{32}", p.stem) for p in sessions):
                raise ValueError("Unexpected session selection.")
            logs.extend(sessions)
    if len(set(logs)) != len(logs):
        raise ValueError("Duplicate session path.")
    return logs


@dataclass
class Call:
    turn: int
    name: str
    args: object
    text: str
    failed: bool | None  # A cancelled, skipped or user-denied call did not complete.

    @property
    def invalid(self):
        if not self.failed:
            return None
        if re.fullmatch(re.escape(self.name) + r" requires an? \w+ \w+\.", self.text):
            return "missing"
        if self.text.startswith("Invalid arguments for ") or self.text == "Tool arguments must be a JSON object.":
            if "Additional properties" in self.text:
                return "extra field"
            if "[] should be non-empty" in self.text:
                return "empty array"
            return "invalid"
        return None


def edit_error(text):
    for marker, reason in (
        ("already writing to the workspace", "busy"),
        ("changed since you last", "stale"),
        ("zero times", "absent"),
        ("more than once", "ambiguous"),
    ):
        if marker in text:
            return reason
    return "other"


def candidates(content, old):
    """An intentionally permissive upper bound. Count overlapping spans too."""
    haystack = "".join(content.split())
    needle = "".join(old.split())
    if not needle:
        return "empty"
    first = haystack.find(needle)
    if first < 0:
        return "none"
    return "multiple" if haystack.find(needle, first + 1) >= 0 else "unique"


def track_file(call, files, digests, counts):
    """Keep a reconstruction only when the original run recorded the same post-write bytes."""
    args = call.args
    if not isinstance(args, dict) or not isinstance(args.get("path"), str):
        return
    path = args["path"]
    previous = files.get(path)
    if call.failed:
        if call.name == "edit_file":
            why = edit_error(call.text)
            counts["edit " + why] += 1
            if why == "absent":
                verified = previous is not None and hashlib.sha256(previous.encode()).hexdigest() == digests.get(path)
                result = candidates(previous, args["old_text"]) if verified else "unknown"
                counts["whitespace " + result] += 1
        return
    try:
        if call.name == "write_file":
            content = args["text"]
        elif previous is not None:
            content = _edit_text(previous, args["old_text"], args["new_text"])
        else:
            return
    except ToolError:
        files.pop(path, None)
        return
    if hashlib.sha256(content.encode()).hexdigest() == digests.get(path):
        files[path] = content
    else:
        files.pop(path, None)


def calls(records, counts):
    """Use tool order rather than wall-clock completion order for parallel batches."""
    started, finished, denied = {}, {}, set()
    files, digests = {}, {}
    for row in records:
        event, data = row["event"], row["data"]
        if event == "tool.started":
            if data["call_id"] in started:
                raise ValueError("Duplicate tool start.")
            started[data["call_id"]] = data
        elif event == "tool.approval" and not data["approved"] and data["by"] == "user":
            denied.add(data["call_id"])
        elif event == "file.written":
            digests[data["path"]] = data["sha256"]
        elif event == "tool.finished":
            key = data["call_id"]
            if key in finished:
                raise ValueError("Duplicate tool finish.")
            request = started[key]
            call = Call(request["turn"], request["name"], request["arguments"], data["text"],
                        data["is_error"] if key not in denied and data["status"] == "completed" else None)
            finished[key] = call
            if call.failed is not None and call.name in ("edit_file", "write_file"):
                track_file(call, files, digests, counts)
            elif call.name in ("run_command", "run_subagent"):
                # A later edit can re-establish the digest after a command.
                # Until then the reconstructed text is only a hypothesis.
                digests.clear()
        elif event == "tool.repeat_failure":
            counts["logged stops"] += data["decision"] == "stop"
    if finished.keys() != started.keys():
        raise ValueError("Incomplete tool pairs.")
    return [finished[key] for key in started]


def invalid_followup(batch, i, counts):
    call = batch[i]
    counts["argument " + call.invalid] += 1
    if i + 1 < len(batch) and batch[i+1].turn == call.turn:
        counts["next call already dispatched"] += 1
    # A sibling in this model response has not seen the error yet.
    following = [other for other in batch[i+1:] if other.turn > call.turn]
    retry = next((other for other in following if other.name == call.name), None)
    if retry is None:
        counts["no later same tool"] += 1
        return
    counts["same tool turns elapsed"] += retry.turn - call.turn
    counts["same tool succeeded"] += retry.failed is False
    counts["next call succeeded on same tool"] += retry is following[0] and retry.failed is False
    # Preserve every shared field as a conservative proxy for unchanged intent.
    if isinstance(call.args, dict) and isinstance(retry.args, dict):
        shared = call.args.keys() & retry.args.keys()
        if shared and all(call.args[k] == retry.args[k] for k in shared):
            counts["same shared arguments"] += 1


def analyse(batch, counts):
    counts["sessions"] += 1
    counts["calls"] += len(batch)
    for i, call in enumerate(batch):
        counts["edit attempts"] += call.name == "edit_file"
        if call.invalid:
            invalid_followup(batch, i, counts)
        if call.failed is None:
            continue
        if not call.failed:
            counts["ordinary nonzero exits"] += bool(call.name == "run_command" and re.match(r"Exit code: -?[1-9]", call.text))
            continue
        if i == 0 or not batch[i-1].failed:
            continue
        a, b = batch[i-1], call
        if a.name == b.name and a.args == b.args:
            kind = "identical"
            if i >= 2 and batch[i-2].failed and (batch[i-2].name, batch[i-2].args) == (a.name, a.args):
                continue
        elif a.name == b.name and a.text == b.text:
            kind = "different arguments"
        else:
            continue
        if i + 1 == len(batch):
            counts[kind + " unresolved"] += 1
        else:
            c = batch[i+1]
            repeat = c.failed is True and c.name == b.name and (b.args == c.args if kind == "identical" else b.text == c.text)
            counts[kind + (" continued" if repeat else " false alarm")] += 1
            if c.turn > b.turn:
                counts[kind + (" actionable continuation" if repeat else " actionable false alarm")] += 1
    for i in range(2, len(batch)):
        a, b, c = batch[i-2:i+1]
        if not (a.failed and b.failed and c.failed):
            continue
        if (a.name, a.args) == (c.name, c.args) != (b.name, b.args):
            if i + 1 == len(batch):
                counts["alternating unresolved"] += 1
            else:
                d = batch[i+1]
                repeat = d.failed is True and (d.name, d.args) == (b.name, b.args)
                counts["alternating " + ("continued" if repeat else "false alarm")] += 1
                if d.turn > c.turn:
                    counts["alternating " + ("actionable continuation" if repeat else "actionable false alarm")] += 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="private root containing three-round-review/tasks.csv")
    counts = Counter()
    for path in development_logs(parser.parse_args().root):
        with path.open(encoding="utf-8") as source:
            analyse(calls(map(json.loads, source), counts), counts)
    print(json.dumps(counts, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
