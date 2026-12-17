"""Derive Harbor usage and audit from complete records in Wippen's native logs."""

import json
import os
import re
import tempfile
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

from wippen.core.cost import CostLedger, SessionCost
from wippen.core.sessions import ResumeError
from wippen.repl.audit import audit_rows
from wippen.tools.subagents import SPAWN_TOOL_NAMES

IDENTIFIER = re.compile(r"[a-f0-9]{32}")


def job_spend(agent_results: Iterable[dict | None]) -> dict:
    """Aggregate one native ledger per trial, including interrupted trials."""
    total = SessionCost()
    complete = SessionCost()
    invalid = 0
    attributed = True
    for result in agent_results:
        metadata = result.get("metadata") if isinstance(result, dict) else None
        record = metadata.get("wippen_cost") if isinstance(metadata, dict) else None
        cost = SessionCost.from_record(record)
        if not isinstance(record, dict) or any(k not in record or record[k] != v for k, v in cost.record().items()):
            invalid += 1
            continue
        cost = SessionCost.with_breakdown(record)
        if not cost.parts and (cost.priced_calls or cost.unpriced_calls):
            attributed = False  # A legacy trial cannot be split reliably.
        total = total.plus(cost)
        if not cost.unpriced_calls:
            complete = complete.plus(cost)
        amount = result.get("cost_usd")
        if "cost_usd" not in result or (cost.unpriced_calls and amount is not None) or (
            not cost.unpriced_calls and (type(amount) not in (int, float) or amount != float(cost.known_usd))
        ):
            invalid += 1
    return {
        "known_usd": format(total.known_usd, "f"),
        "complete_usd": format(complete.known_usd, "f"),
        "total_usd": None if invalid or total.unpriced_calls else format(total.known_usd, "f"),
        "unpriced_calls": total.unpriced_calls,
        "invalid_trials": invalid,
        **({"breakdown": total.record()["breakdown"]} if attributed and total.parts and not invalid else {}),
    }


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
    compactions = {"primary": 0, "children": 0}
    for path, start in _linked_logs(directory):
        root = root or path
        ledger = CostLedger()
        for row in records(path):
            event, data = row["event"], row["data"]
            if event == "context.compacted" and data.get("status") == "ok":
                compactions["primary" if path == root else "children"] += 1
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
    tokens = {"n_input_tokens": inputs, "n_cache_tokens": cache, "n_output_tokens": outputs}
    metadata = {"wippen_cost": cost.record(), "wippen_event_log": f"wippen/{root.name}",
                "wippen_compactions": compactions}
    if unknown:
        metadata["wippen_known_tokens"] = tokens
    return root, {
        **(dict.fromkeys(tokens) if unknown else tokens),
        "cost_usd": None if cost.unpriced_calls else float(cost.known_usd),
        "metadata": metadata,
    }


def post_run_fields(logs: Path) -> dict:
    """Return Harbor's context fields and write the audit view beside the logs.

    Harbor v0.28.0 calls `populate_context_post_run` in a `finally` block and
    starts the verifier only after it returns, so an exception here would
    leave the trial without a reward. A log this host cannot read, such as one
    written by another Wippen version, loses its metrics or audit view, and
    `metadata` says why; the trial is still verified.
    """
    try:
        root, fields = trial_metrics(logs / "wippen")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"metadata": {"wippen_metrics_error": f"{type(exc).__name__}: {exc}"}}
    if root is None:
        return fields
    try:
        text = "".join(line + "\n" for line in audit_rows(root, limit=None, allow_partial=True))
        # Publish the derived view beside the downloaded source log. The log
        # remains the durable audit record if a runtime ends before sync.
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=logs, delete=False) as stream:
            path = Path(stream.name)
            try:
                stream.write(text)
                stream.close()
                os.replace(path, logs / "wippen.audit.txt")
            finally:
                path.unlink(missing_ok=True)
    except (OSError, ResumeError) as exc:
        fields["metadata"]["wippen_audit_error"] = f"{type(exc).__name__}: {exc}"
    return fields
