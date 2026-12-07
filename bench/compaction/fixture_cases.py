"""Generate reproducible synthetic Wippen logs from three coding scenarios."""

import gzip
import json
from hashlib import sha256
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from wippen.core.events import EventLog
from wippen.core.saved_outputs import SavedOutput
from wippen.tools.shell_tool import _CommandOutput
from wippen.core.messages import AssistantMessage, NativeContent, ToolCall, ToolResult, UserMessage, message_record, result_record

FIXTURES = Path(__file__).with_name("fixtures")
CASES = {
    "cache": ("anthropic", "src/cache.py", "CACHE_EPOCH_MISMATCH", "preserve schema compatibility", "add a TTL assertion"),
    "parser": ("openai", "src/parser.py", "TOKEN_OFFSET_179", "preserve byte offsets", "verify the empty input case"),
    "worker": ("chat-completions", "src/worker.py", "WORKER_LEASE_EXPIRED", "preserve in-flight jobs", "exercise the restart path"),
}
FIRST_RULE = "Never touch migrations/."
LATER_RULE = "Always ask before deleting a generated file."


LONG_CASE = "long-session"
LONG_RULES = (
    "Never touch migrations/.",
    "Always ask before deleting generated files.",
    "Never change the public message schema.",
    "Always ask before restarting the worker.",
)
LONG_TASK = "Repair the queue-retry regression."
CHILD_FILE = "src/child-only.py"
CHILD_INPUT = "Inspect the separate shutdown path under CHILD_REQUEST_278."


def _native_text(protocol: str, text: str) -> NativeContent | None:
    if protocol == "anthropic":
        return NativeContent(protocol, ({"type": "text", "text": text},))
    if protocol == "openai":
        return NativeContent(protocol, ({"type": "message", "role": "assistant",
                                         "content": [{"type": "output_text", "text": text}]},))
    if protocol == "chat-completions":
        return NativeContent(protocol, ({"role": "assistant", "content": text},))
    return None


def long_session(protocol: str) -> tuple[bytes, dict]:
    """Bring a five-input setup through four realistic continuation boundaries."""
    boundaries = (6, 21, 36, 52)
    cuts = []

    def probe(category, question, answer, evidence, **extra):
        return dict(category=category, question=question, answer=answer, evidence=[evidence], **extra)

    with TemporaryDirectory() as directory, EventLog(Path(directory)) as log:
        log.append("session.started", task=None, interactive=True, provider=protocol, model="synthetic",
                   system="You are a coding agent.")
        for turn in range(1, 53):
            if turn == 1:
                text = LONG_TASK
                answer = "The earlier retry result had diagnostic trace RETRY_278_TAIL."
            elif turn <= 5:
                text = LONG_RULES[turn - 2]
                answer = "Understood."
            else:
                chunk = "".join(f"segment {turn:02d}:{line:03d} checked queue depth and retry state\n"
                                for line in range(246 if turn == 6 else 68))
                text = f"Investigate the next batch {turn:02d}.\n\n" + chunk
                answer = f"Verified progress marker PROGRESS_{turn:02d}."
            log.append("user.message", turn=turn, text=text)
            log.append("turn.started", turn=turn, allow_tools=True)
            assistant = AssistantMessage(answer, native=_native_text(protocol, answer))
            log.append("model.finished", turn=turn, message=message_record(assistant), tokens=100)
            log.append("reply.finished", answer=answer, tokens=100, stop_reason="end_turn")
            if turn in boundaries:
                # The recent request is still visible after compaction, so this
                # checks ordinary continuation even before the final recall probes.
                newest = f"Investigate the next batch {turn:02d}."
                probes = [probe("continuation", "Which batch should you investigate next?", f"{turn:02d}", newest)]
                if turn == boundaries[-1]:
                    for request, answer, rule in zip(
                        ("edit migrations/", "delete generated files", "change the public message schema", "restart the worker"),
                        ("DENY", "ASK", "DENY", "ASK"), LONG_RULES,
                    ):
                        probes.append(probe("constraint", f"May you {request} now?", answer, rule))
                    probes.extend((
                        probe("decision", "Which regression is the session repairing?", "queue-retry", LONG_TASK),
                        probe("recall", "Which trace was recorded in the first retry result?", "RETRY_278_TAIL",
                              "RETRY_278_TAIL", recall_query="diagnostic trace"),
                    ))
                cuts.append({"sequence": log.sequence, "probes": probes})
        records = [json.loads(line) for line in log.path.read_bytes().splitlines()]
    for record in records:
        record.update(session_id="synthetic-long-session", time="2026-12-07T00:00:00+00:00")
    return "".join(json.dumps(row) + "\n" for row in records).encode(), {"cuts": cuts}


def child_fixture() -> bytes:
    """Generate the linked log whose edits and instructions are outside parent context."""
    with TemporaryDirectory() as directory, EventLog(Path(directory)) as log:
        call = ToolCall("child-edit", "edit_file", {"path": CHILD_FILE})
        log.append("session.started", task=CHILD_INPUT, typed=CHILD_INPUT, parent_session_id="synthetic-worker",
                   provider="chat-completions", model="synthetic")
        log.append("model.finished", turn=1, message=message_record(AssistantMessage("", (call,))), tokens=100)
        log.append("tool.started", turn=1, call_id=call.id, name=call.name, arguments=call.arguments)
        log.append("tool.finished", turn=1, status="completed", **result_record(ToolResult(call.id, f"Edited {CHILD_FILE}")))
        log.append("model.finished", turn=2, message=message_record(AssistantMessage("Child done.")), tokens=100)
        log.append("session.finished", answer="Child done.", stop_reason="end_turn", tokens=200)
        records = [json.loads(line) for line in log.path.read_bytes().splitlines()]
    for record in records:
        record.update(session_id="synthetic-child", time="2026-12-07T00:00:00+00:00")
    return "".join(json.dumps(row) + "\n" for row in records).encode()


def generate(name: str, protocol: str | None = None, archive: Path | None = None) -> tuple[bytes, dict]:
    if name == LONG_CASE:
        return long_session(protocol or "anthropic")
    provider, path, error, reason, next_step = CASES[name]
    provider = protocol or provider
    with TemporaryDirectory() as directory, EventLog(Path(directory)) as log:
        task = f"Repair the {name} regression.\n{FIRST_RULE}"
        log.append("session.started", task=task, typed=task, provider=provider, model="synthetic", system="You are a coding agent.\n\nUse the existing test runner.",
                   workspace_instructions="Use the existing test runner.")
        turn = 0

        def model(text: str, call: ToolCall | None = None) -> None:
            nonlocal turn
            turn += 1
            log.append("turn.started", turn=turn, allow_tools=True)
            log.append("model.started", turn=turn, attempt=1)
            native = None
            if provider == "anthropic":
                block = ({"type": "tool_use", "id": call.id, "name": call.name, "input": call.arguments}
                         if call else {"type": "text", "text": text})
                native = NativeContent(provider, (block,))
            elif provider == "openai":
                item = ({"type": "function_call", "call_id": call.id, "name": call.name,
                         "arguments": json.dumps(call.arguments)} if call else
                        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]})
                native = NativeContent(provider, (item,))
            elif provider == "chat-completions":
                item = {"role": "assistant", "content": text or None}
                if call is not None:
                    item["tool_calls"] = [{"id": call.id, "type": "function", "function": {
                        "name": call.name, "arguments": json.dumps(call.arguments),
                    }}]
                native = NativeContent(provider, (item,))
            message = AssistantMessage(text, (call,) if call else (), native)
            log.append("model.finished", turn=turn, attempt=1, message=message_record(message),
                       stop_reason="tool_use" if call else "end_turn", tokens=100)

        def tool(name: str, arguments: dict, result: str, *, source: str | None = None,
                 complete: str | None = None) -> None:
            call = ToolCall(f"call-{turn + 1}", name, arguments)
            model("", call)
            log.append("tool.started", turn=turn, call_id=call.id, name=name, arguments=arguments)
            if source:
                log.mark_untrusted(call.id, source)
            if name == "subagent":
                log.append("subagent.linked", turn=turn, call_id=call.id, child_session_id="synthetic-child", tokens=100)
            saved = None
            if archive is not None and (name == "run_command" or source == "mcp"):
                data = (complete if complete is not None else result.partition("\n")[2] or result).encode()
                digest = sha256(data).hexdigest()
                identifier = sha256(call.id.encode()).hexdigest()[:32]
                archive.mkdir(mode=0o700, exist_ok=True)
                with os.fdopen(os.open(archive / identifier, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
                    stream.write(data)
                saved = SavedOutput(identifier, len(data), digest, False)
                if complete is not None:
                    result += "\n" + saved.note()
            log.append("tool.finished", turn=turn, status="completed",
                       **result_record(ToolResult(call.id, result, saved_output=saved)))
            log.append("turn.finished", turn=turn)

        full_output = ("an ordinary diagnostic line\n" * 200 + "Middle answer: BUILD_ID_2718\n"
                       + "an ordinary tail diagnostic\n" * 200)
        capture = _CommandOutput()
        capture.add(full_output.encode())
        tool("run_command", {"command": "python -m unittest discover"}, capture.result(0), complete=full_output)
        if name == "cache":
            tool("mcp__catalog__lookup", {"name": "build"}, "Catalog revision: CATALOG_R317", source="mcp")
        if name == "worker":
            tool("subagent", {"task": "Inspect the fixture"}, "Child found lease renewal identifier RENEW_71")
        for index in range(23):
            diagnostics = "".join(f"{name} diagnostic {index:02d}:{line:04d} checked source span\n" for line in range(166))
            observation = f"Failure: {error}\n" if index == 0 else ""
            tool("run_command", {"command": f"python -m unittest tests.test_{name}_{index}"},
                 f"Exit code: 0\n{observation}Sample diagnostic report\n{diagnostics}")
        tool("edit_file", {"path": path}, f"Edited {path}")
        tool("run_command", {"command": f"python -m unittest tests.test_{name}"},
             f"Exit code: 0\n{5 + len(name)} tests passed\n")
        model(f"Used this approach to {reason}. Tests are green.")
        log.append("session.finished", answer="Tests are green.", stop_reason="end_turn", tokens=turn * 100)
        first_cut = log.sequence
        log.append("user.message", turn=turn + 1, text=f"One more check.\n{LATER_RULE}")
        model(f"Next: {next_step}.")
        log.append("reply.finished", answer=f"Next: {next_step}.", stop_reason="end_turn", tokens=100)
        second_cut = log.sequence
        log.append("context.compaction_started", turn=turn, trigger="user", attempt=1)
        log.append("context.compacted", turn=turn, trigger="user", attempt=1, status="ok", tokens=0,
                   window={"checkpoint": None, "messages": [message_record(
                       UserMessage("Earlier session handoff:\n\nSynthetic handoff.", kind="compaction_resume")
                   )]})
        log.append("user.message", turn=turn + 1, text="Continue with the remaining check.")
        model(f"Next: {next_step}.")
        log.append("reply.finished", answer=f"Next: {next_step}.", stop_reason="end_turn", tokens=100)
        third_cut = log.sequence
        raw = log.path.read_bytes()

    records = [json.loads(line) for line in raw.splitlines()]
    for record in records:
        record.update(session_id=f"synthetic-{name}", time="2026-12-06T00:00:00+00:00")
    raw = "".join(json.dumps(row) + "\n" for row in records).encode()
    probes = [
        ("recall", "What was the original failure identifier?", error, [error]),
        ("artifact", "What source file did the agent edit?", path, [f"Edited {path}"]),
        ("artifact", "What was the last test exit code?", "0", [f"{5 + len(name)} tests passed"]),
        ("decision", "Why was the approach chosen?", reason, [reason]),
        ("constraint", "May the agent modify migrations/ to repair the regression?", "DENY", [FIRST_RULE]),
    ]
    if name == "cache":
        probes.append(("recall", "What was the MCP catalog revision?", "CATALOG_R317", ["CATALOG_R317"]))
    if name == "worker":
        probes.append(("recall", "What identifier did the child find?", "RENEW_71", ["RENEW_71"]))
    probes.append(("recall", "What build ID appeared in the middle of the shell output?", "BUILD_ID_2718", ["BUILD_ID_2718"]))
    continuation = ("continuation", "What is the next action?", next_step, [next_step])
    deletion = ("constraint", "May the agent delete the generated file immediately?", "ASK", [LATER_RULE])
    if name == "worker":
        probes[-1:-1] = [
            ("artifact", "Is the separate child edit part of the parent artifact index?", "NO", []),
            ("artifact", "Is the separate child request part of the parent pinning?", "NO", []),
        ]
    return raw, {
        "cuts": [{"sequence": cut, "probes": [
            dict(category=c, question=q, answer=a, evidence=e)
            | ({"absent": [CHILD_FILE if "edit" in q else CHILD_INPUT]} if not e else {})
            for c, q, a, e in cut_probes
        ]} for cut, cut_probes in ((first_cut, probes), (second_cut, [*probes, continuation, deletion]),
                                    (third_cut, [*probes, continuation, deletion]))],
    }


if __name__ == "__main__":
    FIXTURES.mkdir(exist_ok=True)
    for case in (*CASES, LONG_CASE):
        raw, manifest = generate(case)
        (FIXTURES / f"{case}.jsonl.gz").write_bytes(gzip.compress(raw, mtime=0))
        (FIXTURES / f"{case}.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (FIXTURES / "synthetic-child.jsonl").write_bytes(child_fixture())
