"""Derive Harbor usage and audit from complete records in Wippen's native logs."""

import json
import re
from datetime import datetime
from pathlib import Path

from wippen.core.cost import CostLedger, SessionCost
from wippen.tools.subagents import SPAWN_TOOL_NAMES

IDENTIFIER = re.compile(r"[a-f0-9]{32}")


def records(path: Path):
    """Ignore only a final incomplete write if the runtime killed the agent."""
    with path.open("rb") as stream:
        for line in stream:
            if not line.endswith(b"\n"):
                break
            yield json.loads(line)


def _linked_logs(directory: Path):
    """Visit each real child once and exclude unrelated logs from trial metrics."""
    sessions = {}
    children = {}
    for path in directory.glob("*.jsonl"):
        if path.is_symlink() or not path.is_file() or not IDENTIFIER.fullmatch(path.stem):
            continue
        first = next(records(path), None)
        if first and first.get("event") == "session.started" and first.get("session_id") == path.stem:
            entry = sessions[path.stem] = (path, first)
            fields = first["data"]
            parent, call, turn = (fields.get(key) for key in ("parent_session_id", "parent_call_id", "parent_turn"))
            if isinstance(parent, str) and isinstance(call, str) and type(turn) is int:
                children.setdefault((parent, call, turn), []).append(entry)
    roots = [item for item in sessions.values() if "parent_session_id" not in item[1]["data"]]
    if not roots:
        return
    if len(roots) != 1:
        raise ValueError("Expected one primary Wippen log in a Harbor trial.")
    pending, seen = roots, set()
    while pending:
        path, first = pending.pop()
        if path.stem in seen:
            continue
        seen.add(path.stem)
        yield path, first
        for row in records(path):
            data = row["data"]
            if row["event"] == "subagent.linked":
                child = sessions.get(data.get("child_session_id"))
                if child and child[1]["data"].get("parent_session_id") == path.stem:
                    pending.append(child)
            elif row["event"] == "tool.started" and data.get("name") in SPAWN_TOOL_NAMES:
                # A trial can stop after the child writes usage and before the
                # parent copies linkage and cost back to its own log.
                pending.extend(children.get((path.stem, data.get("call_id"), data.get("turn")), ()))


def measured_tokens(provider: str, usage: dict) -> tuple[int, int, int]:
    """Return input including cache, cached reads, and output including reasoning."""
    def count(key, data, default=None):
        value = data.get(key, default)
        if type(value) is not int or value < 0:
            raise ValueError(f"Missing or invalid usage field {key}.")
        return value

    if provider == "anthropic":
        parts = usage.get("iterations") or [usage]
        inputs = cache = outputs = 0
        for part in parts:
            reads = count("cache_read_input_tokens", part, 0) or 0
            inputs += count("input_tokens", part) + reads + count("cache_creation_input_tokens", part, 0)
            cache += reads
            outputs += count("output_tokens", part)
        return inputs, cache, outputs
    if provider == "openai":
        return (count("input_tokens", usage), count("cached_tokens", usage.get("input_tokens_details") or {}, 0),
                count("output_tokens", usage))
    if provider == "gemini":
        return (count("total_input_tokens", usage), count("total_cached_tokens", usage, 0),
                count("total_output_tokens", usage) + count("total_thought_tokens", usage, 0))
    if provider == "chat-completions":
        cache = usage.get("prompt_cache_hit_tokens")
        reads = count("cached_tokens", usage.get("prompt_tokens_details") or {}, 0) if cache is None else (
            count("prompt_cache_hit_tokens", usage)
        )
        return count("prompt_tokens", usage), reads, count("completion_tokens", usage)
    raise ValueError("This Wippen log has no recognized metering protocol.")


def trial_metrics(directory: Path) -> tuple[Path | None, dict]:
    """Keep known charges and expose missing usage instead of treating it as zero."""
    root = None
    inputs = cache = outputs = 0
    unknown = False
    cost = SessionCost()
    for path, start in _linked_logs(directory):
        root = root or path
        ledger = CostLedger()
        for row in records(path):
            event, data = row["event"], row["data"]
            if event in ("subagent.linked", "session.finished"):
                continue
            ledger, _ = ledger.advance(event, data, datetime.fromisoformat(row["time"]))
            if event not in ("model.finished", "context.compacted") or data.get("billing") == "http_rejected":
                continue
            if event == "context.compacted" and data.get("request_sent") is False:
                continue
            try:
                call_in, call_cache, call_out = measured_tokens(start["data"].get("provider"), data.get("usage") or {})
            except (AttributeError, TypeError, ValueError):
                unknown = True
            else:
                inputs += call_in
                cache += call_cache
                outputs += call_out
        cost = cost.plus(ledger.cost)
        unknown = unknown or ledger.began is not None
    if root is None:
        return None, {}
    return root, {
        "n_input_tokens": None if unknown else inputs,
        "n_cache_tokens": None if unknown else cache,
        "n_output_tokens": None if unknown else outputs,
        "cost_usd": None if cost.unpriced_calls else float(cost.known_usd),
        "metadata": {"wippen_cost": cost.record(), "wippen_event_log": f"wippen/{root.name}"},
    }
