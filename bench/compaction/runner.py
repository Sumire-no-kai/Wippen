"""Replay recorded windows and exercise production compaction at repeatable cuts."""

import json
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
from shutil import copyfile
from types import SimpleNamespace

from wippen.core.compaction import compact_context
from wippen.core.context import ContextMeter, PreparedTurn
from wippen.core.events import EventLog, event_log_version
from wippen.core.loop import ModelSession
from wippen.core.messages import AssistantMessage, Conversation, ModelReply, ToolMessage, UserMessage
from wippen.core.output_masking import mask_context
from wippen.core.saved_outputs import OutputStore
from wippen.core.sessions import restore
from wippen.tools.recall import Recall, fold, log_records
from wippen.providers.anthropic_messages import AnthropicSession
from wippen.providers.openai_responses import ResponsesSession

from .fixture_cases import FIXTURES, LONG_CASE, LONG_RULES, generate
from .probes import CATEGORIES, Probe

STRATEGIES = ("current", "handoff", "native", "uncompacted", "layer1", "layer2", "layer3", "handoff-layer3")


@dataclass(frozen=True)
class Cut:
    sequence: int
    probes: tuple[Probe, ...]


def cuts_from(path: Path) -> tuple[Cut, ...]:
    cuts = json.loads(path.read_text(encoding="utf-8"))["cuts"]
    result = []
    for cut in cuts:
        sequence = cut["sequence"]
        if type(sequence) is not int or sequence < 1 or result and sequence <= result[-1].sequence:
            raise ValueError("Cut sequences must be positive and strictly increasing.")
        probes = tuple(Probe.from_record(item) for item in cut["probes"])
        if not probes:
            raise ValueError("Every cut must have probes.")
        result.append(Cut(sequence, probes))
    if not result:
        raise ValueError("The manifest must specify one or more cuts.")
    return tuple(result)


def text_in(window: Conversation) -> str:
    """Search readable context, excluding signed or encrypted checkpoint data."""
    text = [item.text for item in window.messages if not isinstance(item, ToolMessage)]
    text.extend(result.text for item in window.messages if isinstance(item, ToolMessage) for result in item.results)
    for item in window.checkpoint.items if window.checkpoint else ():
        if item.get("role") == "user":
            content = item.get("content", ())
            if isinstance(content, str):
                text.append(content)
            else:
                text.extend(part["text"] for part in content if part.get("type") == "input_text")
        if item.get("type") == "compaction" and isinstance(item.get("content"), str):
            text.append(item["content"])
    return "\n".join(text)


def estimated_tokens(window: Conversation, system: str = "", tools: tuple = ()) -> int:
    return ContextMeter().estimate(window, tools, system)


class FakeSession(ModelSession):
    """Use readable evidence as an oracle and emit a deliberately lossy handoff."""

    def __init__(self, probes: tuple[Probe, ...], *, quote_fixture_rules: bool = False):
        self.quote_fixture_rules = quote_fixture_rules
        self.probes = {probe.prompt: probe for probe in probes}

    def _send(self, window: Conversation) -> ModelReply:
        tail = window.messages[-1]
        probe = self.probes.get(tail.text) if isinstance(tail, UserMessage) else None
        if probe is None:
            text = "Synthetic handoff."
            if self.quote_fixture_rules and isinstance(tail, UserMessage):
                _, separator, excerpt = tail.text.partition("User input excerpts:\n")
                if separator:
                    candidates = "\n".join(json.loads(excerpt.split("\n\nTranscript data:", 1)[0]))
                    quotes = [rule for rule in LONG_RULES if rule in candidates]
                    if quotes:
                        text += "\n\n## Constraints and requirements\n"
                        text += "\n".join("- " + json.dumps(quote) for quote in quotes)
        else:
            context = Conversation(window.task, window.messages[:-1], window.checkpoint, window.restored_tools)
            text = probe.answer if probe.available(text_in(context)) else "UNKNOWN"
        tokens = estimated_tokens(window)
        output = (len(text.encode()) + 2) // 3
        return ModelReply(AssistantMessage(text), "end_turn", "end_turn",
                          {"input_tokens": tokens, "output_tokens": output}, tokens + output)

    def prepare(self, conversation, *, allow_tools):
        return PreparedTurn(512, None, lambda *_: self._send(conversation))


def fake_native(protocol: str, system: str) -> ModelSession | None:
    """Inject synthetic responses into the native adapters' real encoding and compaction paths."""
    if protocol == "anthropic":
        def summarize(**request):
            usage = {"iterations": [{"input_tokens": (len(json.dumps(request)) + 2) // 3, "output_tokens": 16}]}
            block = {"type": "compaction", "signature": "fixture-signature", "content": "Continue the coding task."}
            return SimpleNamespace(
                usage=SimpleNamespace(to_dict=lambda: usage), content=[SimpleNamespace(to_dict=lambda: block)],
                stop_reason="compaction",
            )
        client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=summarize)))
        return AnthropicSession(client, "synthetic", system, output_tokens=512, tools=())

    if protocol == "openai":
        def compact(**request):
            body = {
                "output": [
                    *(item for item in request["input"] if item.get("role") == "user"),
                    {"type": "compaction", "encrypted_content": "fixture-opaque"},
                ],
                "usage": {"total_tokens": (len(json.dumps(request)) + 2) // 3 + 16},
            }
            return SimpleNamespace(http_response=SimpleNamespace(json=lambda: body))
        client = SimpleNamespace(responses=SimpleNamespace(with_raw_response=SimpleNamespace(compact=compact)))
        return ResponsesSession(client, "synthetic", system, output_tokens=512, tools=())
    return None


def changed_messages(before: Conversation, after: Conversation) -> int:
    """Number of old message occurrences missing or changed in the resulting window."""
    old = Counter(map(repr, before.messages))
    new = Counter(map(repr, after.messages))
    return (old - new).total()


def cases(log: Path | None, manifest: Path | None, scratch: Path, protocol: str | None = None, *, selected=()):
    if log is not None:
        yield log, manifest
        return
    for source in sorted(FIXTURES.glob("*.jsonl.gz")):
        name = source.name.removesuffix(".jsonl.gz")
        if selected and name not in selected:
            continue
        if name == "worker":
            copyfile(FIXTURES / "synthetic-child.jsonl", scratch / "synthetic-child.jsonl")
        target = scratch / f"{name}.jsonl"
        raw, metadata = generate(name, protocol, scratch / f"{name}.outputs")
        target.write_bytes(raw)
        target_manifest = target.with_suffix(".json")
        target_manifest.write_text(json.dumps(metadata), encoding="utf-8")
        yield target, target_manifest


def recover_visible_outputs(window: Conversation, store: OutputStore) -> str:
    parts = []
    for message in window.messages:
        if not isinstance(message, ToolMessage):
            continue
        for result in message.results:
            output = result.saved_output
            if output is None or output.id not in result.text:
                continue
            try:
                # The read-back tool serves contiguous byte ranges of exactly
                # these bytes after the same checks, and reports their errors
                # as tool errors. Decode the joined bytes once, so a fact or a
                # UTF-8 character that crosses a page edge is not split.
                data = store.read_output(store.lookup(output.id))
            except (OSError, ValueError):
                continue
            parts.append(data.decode("utf-8", errors="replace"))
    return "\n" + "\n".join(parts)


def replay_chain(source: Path, target: Path, through: int, windows: list[tuple[int, dict]]) -> Path:
    """Insert recorded strategy windows at completed inputs and replay the intervening turns.

    The long fixture has no sequence-number cross references or media archives.
    Pins and artifact scans still read the unchanged original source.
    """
    snapshots = dict(windows)
    sequence, version = 0, 1
    with target.open("w", encoding="utf-8", newline="\n") as stream:
        for row in log_records(source):
            original = row["sequence"]
            if original > through:
                break
            events = [row]
            if original in snapshots:
                data = snapshots[original]
                events.append(row | {"event": "context.compacted", "data": data})
            for event in events:
                sequence += 1
                version = event_log_version(version, event["event"], False, event["data"])
                stream.write(json.dumps(event | {"sequence": sequence, "version": version}) + "\n")
    return target


def unchanged_prefix(before: Conversation, after: Conversation) -> tuple[int | None, int]:
    """Measure reusable conversation context before the first difference."""
    if before.checkpoint != after.checkpoint:
        return 1, 0
    count = 0
    for old, new in zip(before.messages, after.messages):
        if old != new:
            break
        count += 1
    first_change = count + 1 if count < len(before.messages) else None
    prefix = replace(before, messages=before.messages[:count])
    return first_change, estimated_tokens(prefix) - estimated_tokens(Conversation(before.task, ()))


def run_cut(path: Path, cut: Cut, strategy: str, scratch: Path, allowed_input: int, *, live=None, chain: list[tuple[int, dict]] | None = None) -> dict | None:
    with path.open("rb") as stream:
        started = json.loads(stream.readline())["data"]
    if chain:
        history = replay_chain(path, scratch / ".chain.jsonl", cut.sequence, chain)
        state = restore(history, started)
    else:
        state = restore(path, started, through_sequence=cut.sequence)
    before = state.conversation
    if before is None:
        raise ValueError(f"Cut {cut.sequence} has no committed conversation.")
    system = started.get("system", "")
    if strategy == "handoff-layer3" and chain is None:
        return None
    fake = FakeSession(cut.probes, quote_fixture_rules=chain is not None)
    native = fake_native(started.get("provider"), system) if live is None else live.session(state, native=True)
    if live is not None:
        source_protocol = started.get("provider")
        if source_protocol != live.protocol:
            if before.checkpoint or any(isinstance(item, AssistantMessage) and item.native for item in before.messages):
                raise ValueError("Live evaluation must use the original protocol for logs containing native state.")
    if strategy == "native" and (native is None or native.compact_window is None):
        return None
    session = (native or fake) if strategy in {"current", "native", "layer1", "layer2", "layer3"} else fake
    if live is not None and (strategy in {"handoff", "handoff-layer3"} or session is fake):
        session = live.session(state, native=False)
    probe_session = fake if live is None else live.session(state, native=True, probe=True)
    tools = tuple(started.get("tools", ())) if live is None else tuple(probe_session.tools)
    estimate = lambda window: estimated_tokens(window, system, tools)
    compaction_calls = []
    def record(name, data):
        if name == "context.compacted":
            compaction_calls.append(data)

    masking = None
    with EventLog(scratch, (record,)) as log:
        candidate = before
        if strategy in {"layer1", "layer2", "layer3", "handoff-layer3"}:
            # The offline adapter exposes the full unified window to exercise
            # selection. A live adapter supplies only a suffix it can edit.
            # Offline masking ignores both the adapter's eligibility and the
            # loop's near-threshold gate. Label it as hypothetical, because
            # shipped adapters can decline the same selection.
            masking = "hypothetical" if live is None else "adapter"
            start = 0 if live is None else session.maskable_suffix(candidate)
            if start is not None:
                # The masking record goes to a scratch log, but the saved
                # outputs belong to the source log, so check them there.
                candidate = mask_context(before, log, start=start, turn=state.last_turn, estimate=estimate,
                                         store=OutputStore(path))
        if strategy == "uncompacted" or (chain is None and candidate is not before
                                           and estimate(candidate) < allowed_input * 9 // 10):
            after = candidate
            status = "ok"
        else:
            if live is not None:
                live.admit()
            result = compact_context(
                session, candidate, log, turn=state.last_turn, trigger="user", before=estimate(candidate),
                allowed_input=allowed_input, allow_tools=False, budget=None, recount=False, estimate=estimate,
                carry_user=strategy in {"layer2", "layer3", "handoff-layer3"},
                carry_artifacts=strategy in {"layer3", "handoff-layer3"},
                source_log=(path, cut.sequence),
            )
            if live is not None:
                live.charge_compaction(compaction_calls, native=session.compact_window is not None)
            status, after = result.status, result.conversation
            if chain is not None and status == "ok":
                chain.append((cut.sequence, compaction_calls[-1]))
    prefix_change, prefix_tokens = unchanged_prefix(before, after)
    scores = []
    probe_usage = []
    probe_tokens = 0
    verbatim = text_in(after)
    recovered = recover_visible_outputs(after, OutputStore(path)) if status == "ok" else ""
    if status == "ok":
        for probe in cut.probes:
            if live is not None:
                live.admit()
            window = after.append(UserMessage(probe.prompt))
            reply = probe_session.prepare_handoff(window).send(lambda: None, lambda _: None)
            if live is not None:
                live.charge(reply.usage, service_tier=reply.service_tier)
            probe_tokens += reply.tokens or 0
            probe_usage.append({"category": probe.category, "tokens": reply.tokens, "usage": reply.usage,
                                "stop_reason": reply.stop_reason, "service_tier": reply.service_tier})
            returned = ""
            if probe.recall_query and not probe.available(verbatim):
                records = log_records(path)
                try:
                    source_records = (record for record in records if record["sequence"] <= cut.sequence)
                    returned = Recall().search(OutputStore(path), source_records, fold(probe.recall_query))
                finally:
                    records.close()
            scores.append({
                "category": probe.category,
                "correct": reply.stop_reason == "end_turn" and probe.matches(reply.message.text),
                "retention": ("verbatim" if probe.available(verbatim) else
                              "recoverable" if probe.category != "constraint" and probe.available(verbatim + recovered + returned)
                              else "lost"),
            })
    return {
        "fixture": path.stem, "sequence": cut.sequence, "strategy": strategy, "status": status, "probes": scores,
        "masking": masking,
        "untrusted_source_log": state.untrusted,
        "window_tokens_before_estimated": estimate(before), "window_tokens_estimated": estimate(after),
        "changed_earlier_messages": changed_messages(before, after),
        "first_changed_message": prefix_change, "unchanged_prefix_tokens_estimated": prefix_tokens,
        "chained_compactions": len(chain) if chain is not None else None,
        "verified_constraint_quotes": len(after.constraints),
        "compaction_calls": len(compaction_calls), "probe_calls": len(scores),
        "compaction_tokens": sum(call.get("tokens") or 0 for call in compaction_calls), "probe_tokens": probe_tokens,
        "compaction_usage": [{
            key: call[key] for key in ("usage", "tokens", "stop_reason", "service_tier", "billing", "attempt", "status")
            if key in call
        } for call in compaction_calls],
        "probe_usage": probe_usage,
    }


def table(results: list[dict]) -> str:
    columns = ["Strategy", "Recall", "Artifact", "Continuation", "Decision", "Constraint",
               "Verbatim / recoverable / lost", "Mean window tokens (est.)", "Calls", "Tokens spent", "Mean unchanged prefix tokens (est.)"]
    lines = ["| " + " | ".join(columns) + " |", "| " + " | ".join("---" for _ in columns) + " |"]
    for strategy in dict.fromkeys(item["strategy"] for item in results):
        rows = [row for row in results if row["strategy"] == strategy]
        probes = [probe for row in rows for probe in row["probes"]]
        scores = []
        for category in CATEGORIES:
            selected = [probe for probe in probes if probe["category"] == category]
            scores.append(f"{sum(probe['correct'] for probe in selected)}/{len(selected)}" if selected else "—")
        retention = Counter(probe["retention"] for probe in probes)
        numbers = (
            "/".join(str(retention[kind]) for kind in ("verbatim", "recoverable", "lost")),
            round(sum(row["window_tokens_estimated"] for row in rows) / len(rows)),
            sum(row["compaction_calls"] + row["probe_calls"] for row in rows),
            sum(row["compaction_tokens"] + row["probe_tokens"] for row in rows),
            round(sum(row["unchanged_prefix_tokens_estimated"] for row in rows) / len(rows)),
        )
        label = strategy
        if any(row.get("masking") == "hypothetical" for row in rows):
            label += " (hypothetical masking)"
        if not all(row["status"] == "ok" for row in rows):
            label += " (incomplete)"
        lines.append("| " + " | ".join((label, *scores, *map(str, numbers))) + " |")
    return "\n".join(lines)
