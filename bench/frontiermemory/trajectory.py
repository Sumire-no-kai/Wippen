"""Project Wippen's native event log into reviewable ATIF steps."""

from pathlib import Path

from bench.harbor.results import measured_tokens, records


def trajectory(path: Path, version: str, totals: dict) -> dict:
    start, *events = records(path)
    if start["event"] != "session.started":
        raise ValueError("Expected a Wippen session start.")
    fields = start["data"]
    steps = []
    pending = {}

    def add(row, source, message, **extra):
        step = {"step_id": len(steps) + 1, "timestamp": row["time"], "source": source, "message": message,
                "extra": {"native_sequence": row["sequence"]}, **extra}
        steps.append(step)
        return step

    add(start, "system", fields["system"])
    add(start, "user", fields["task"])
    for row in events:
        event, data = row["event"], row["data"]
        if event == "model.finished":
            effort = fields.get("request_options", {}).get("output_config", {}).get("effort")
            message = data.get("message") or {}
            values = {"llm_call_count": 1}
            if effort is not None:
                values["reasoning_effort"] = effort
            if (usage := data.get("usage")) is not None:
                try:
                    inputs, cache, outputs = measured_tokens(fields["provider"], usage)
                except (KeyError, TypeError, ValueError):
                    pass
                else:
                    values["metrics"] = {"prompt_tokens": inputs, "cached_tokens": cache,
                                         "completion_tokens": outputs}
            step = add(row, "agent", message.get("text") or data.get("partial_text") or "", **values)
            for call in message.get("calls", ()):
                step.setdefault("tool_calls", []).append({
                    "tool_call_id": call["id"], "function_name": call["name"], "arguments": call["arguments"],
                })
                pending[call["id"]] = step
        elif event in ("tool.finished", "tool.skipped") and (step := pending.pop(data["call_id"], None)) is not None:
            result = {"source_call_id": data["call_id"], "content": data.get("text") or data.get("reason") or "",
                      "extra": {"native_sequence": row["sequence"], "is_error": bool(data.get("is_error"))}}
            step.setdefault("observation", {"results": []})["results"].append(result)
    return {
        "schema_version": "ATIF-v1.8",
        "session_id": start["session_id"],
        "agent": {"name": "wippen-frontier-memory", "version": version, "model_name": fields["model"]},
        "steps": steps,
        "notes": "A text projection. Read the native JSONL for compactions, retries, approvals, and archived outputs.",
        "final_metrics": {
            "total_prompt_tokens": totals.get("n_input_tokens"),
            "total_cached_tokens": totals.get("n_cache_tokens"),
            "total_completion_tokens": totals.get("n_output_tokens"),
            "total_cost_usd": totals.get("cost_usd"),
            "total_steps": len(steps),
        },
    }
