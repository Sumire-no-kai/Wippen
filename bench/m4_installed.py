"""Black-box qualification. Run with a wheel-installed wippen on PATH."""

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import sleep
import unittest
from uuid import uuid4


def chat(text=None, *, tool=None, arguments=None, cut=False):
    delta = {"content": text}
    if tool:
        raw = arguments if isinstance(arguments, str) else json.dumps(arguments)
        delta = {"tool_calls": [{"index": 0, "id": "call-" + tool, "type": "function",
                                 "function": {"name": tool, "arguments": raw}}]}
    row = dict(id="fixture", object="chat.completion.chunk", model="fixture", created=0)
    rows = [dict(row, choices=[dict(index=0, delta=delta, finish_reason=None)])]
    if not cut:
        rows.extend([dict(row, choices=[dict(index=0, delta={}, finish_reason="tool_calls" if tool else "stop")]),
                     dict(row, choices=[], usage=dict(prompt_tokens=40, completion_tokens=5, total_tokens=45))])
    return "".join(f"data: {json.dumps(r)}\n\n" for r in rows) + ("" if cut else "data: [DONE]\n\n")


def other_stream(protocol):
    """A completed text response on the other three generation transports."""
    if protocol == "anthropic":
        rows = [
            dict(type="message_start", message=dict(id="msg", type="message", role="assistant", model="fixture",
                 content=[], stop_reason=None, stop_sequence=None, usage=dict(input_tokens=40, output_tokens=0))),
            dict(type="content_block_start", index=0, content_block=dict(type="text", text="")),
            dict(type="content_block_delta", index=0, delta=dict(type="text_delta", text="done")),
            dict(type="content_block_stop", index=0),
            dict(type="message_delta", delta=dict(stop_reason="end_turn", stop_sequence=None),
                 usage=dict(output_tokens=5)),
            dict(type="message_stop"),
        ]
    elif protocol == "openai":
        answer = dict(type="message", id="msg", role="assistant", status="completed",
                      content=[dict(type="output_text", text="done", annotations=[])])
        rows = [dict(type="response.completed", sequence_number=1, response=dict(
            id="resp", object="response", created_at=0, model="fixture", status="completed", output=[answer],
            usage=dict(input_tokens=40, output_tokens=5, total_tokens=45),
        ))]
    else:
        rows = [
            dict(event_type="interaction.created", interaction=dict(id="id", status="in_progress")),
            dict(event_type="step.start", index=0, step=dict(type="model_output")),
            dict(event_type="step.delta", index=0, delta=dict(type="text", text="done")),
            dict(event_type="step.stop", index=0),
            dict(event_type="interaction.completed", interaction=dict(
                id="id", object="interaction", model="fixture", status="completed", service_tier="standard",
                usage=dict(total_input_tokens=40, total_output_tokens=5, total_tokens=45))),
        ]
    key = "event_type" if protocol == "gemini" else "type"
    return "".join(f"event: {row[key]}\ndata: {json.dumps(row)}\n\n" for row in rows)


def assignment(key="member", revision=0, proposal="start", **reason):
    return chat(tool="run_subagent", arguments=dict(task="inspect fixture", access="read", assignment=dict(
        id=key, revision=revision, seconds=300, proposal=proposal, **reason)))


def decision(action, key, revision, generation, **details):
    return chat(tool="wait_agents", arguments=dict(targets=[], timeout=0, decision=dict(
        id=key, action=action, revision=revision, generation=generation, proposal=f"{action}-{key}", **details)))


def report(body, effects, artifacts=(), key="member", generation=1):
    parent = re.search(r"Send evidence to ([0-9a-f]{32})", json.dumps(body))[1]
    evidence = dict(covered="fixture", observations="record present", artifacts=list(artifacts), next="review",
                    effects=effects, checks=[dict(criterion="exists", status="passed",
                                                  conditions="fixture", reason="present")])
    message = dict(id=key, generation=generation, proposal="check", evidence=evidence)
    return chat(tool="send_message", arguments=dict(target=parent, text="task-report " + json.dumps(message)))


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path.endswith(("/count_tokens", "/input_tokens")):
            self.respond(200, "application/json", '{"input_tokens":40}')
            return
        self.server.received.append((self.path, body))
        index = len(self.server.received) - 1
        if index >= len(self.server.steps):
            self.respond(400, "application/json", '{"error":{"message":"unexpected request"}}')
            return
        step = self.server.steps[index]
        if step == "block":
            self.server.blocked.set()
            self.server.release.wait(30)
            return
        if isinstance(step, int):
            self.respond(step, "application/json", '{"error":{"message":"injected"}}')
            return
        if callable(step):
            step = step(body)
        self.respond(200, "text/event-stream", step)

    def respond(self, status, mime, text):
        data = text.encode()
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def records(path):
    return [json.loads(line) for line in path.read_bytes().splitlines(keepends=True) if line.endswith(b"\n")]


class InstalledCase(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.logs = root / "logs"
        self.work = root / "work"
        self.work.mkdir()
        config = root / "config" / "wippen"
        config.mkdir(parents=True)
        (config / "config.json").write_text('{"model_catalog_refresh":false}', encoding="utf-8")
        self.env = dict(PATH=os.environ["PATH"], HOME=str(root), XDG_CONFIG_HOME=str(config.parent),
                        XDG_STATE_HOME=str(root / "state"), XDG_CACHE_HOME=str(root / "cache"),
                        TERM="dumb", LANG="en_US.UTF-8", PYTHONUTF8="1")
        if os.name == "nt":
            # Keep the system paths, but never read the runner's settings or credentials.
            for key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "SYSTEMDRIVE",
                        "PROGRAMFILES", "PROGRAMDATA", "PROCESSOR_ARCHITECTURE", "PSMODULEPATH"):
                if key in os.environ:
                    self.env[key] = os.environ[key]
            self.env.update(USERPROFILE=str(root), APPDATA=str(root / "roaming"), LOCALAPPDATA=str(root / "local"))
            for key in ("APPDATA", "LOCALAPPDATA"):
                Path(self.env[key]).mkdir()
            del self.env["TERM"]
        self.server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Fixture))
        self.server.received = []
        self.server.blocked, self.server.release = Event(), Event()
        Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.release.set)
        self.cmd = shutil.which("wippen")
        self.assertIsNotNone(self.cmd)

    def command(self, protocol="chat-completions", teams=False):
        self.env["WIPPEN_CHAT_API_KEY" if protocol == "chat-completions" else protocol.upper() + "_API_KEY"] = uuid4().hex
        endpoint = f"http://127.0.0.1:{self.server.server_port}/v1"
        return [self.cmd, "--provider", protocol, "--model", "fixture", "--base-url", endpoint,
                "--context-window", "64000", "--max-output-tokens", "512", "--log-dir", str(self.logs),
                "--workdir", str(self.work), *(["--teams"] if teams else [])]

    def console(self, command, *, rows=24):
        from windows_console import Console

        terminal = Console(command, self.env, self.work, rows=rows)
        self.addCleanup(terminal.close)
        return terminal


class Installed(InstalledCase):
    def run_steps(self, *steps, protocol="chat-completions", teams=False):
        self.server.steps = steps
        run = subprocess.run([*self.command(protocol, teams), "inspect"], env=self.env, cwd=self.work,
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        result = json.loads(run.stdout)
        self.assertEqual(result["stop_reason"], "end_turn")
        self.assertEqual(result["answer"], "done")
        self.assertEqual(len(self.server.received), len(steps))
        rows = [r for path in self.logs.glob("*.jsonl") for r in records(path)]
        for event in ("model.started", "model.finished"):
            self.assertEqual(sum(r["event"] == event for r in rows), len(steps))
        return result, records(Path(result["event_log"]))

    def test_retry_and_delay(self):
        def delayed(_):
            sleep(0.2)
            return chat("done")
        result, rows = self.run_steps(429, 503, delayed)
        self.assertNotIn("waiting_tasks", result)
        self.assertEqual(len([r for r in rows if r["event"] == "model.retry"]), 2)
        self.assertFalse(any(r["event"] == "tool.started" for r in rows))
        self.assertTrue(all(request == self.server.received[0] for request in self.server.received))

    def test_cut_provisional_call(self):
        _, rows = self.run_steps(chat(tool="read_file", arguments="{", cut=True), chat("done"))
        self.assertEqual(self.server.received[0], self.server.received[1])
        self.assertFalse(any(r["event"] == "tool.started" for r in rows))
        self.assertTrue(any(r["data"].get("provisional_output") for r in rows))

    def test_cut_after_http_retry_stops(self):
        self.server.steps = [429, chat(tool="write_file", arguments="{", cut=True)]
        run = subprocess.run([*self.command(), "inspect"], env=self.env, cwd=self.work,
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(run.returncode, 1, run.stderr)
        result = json.loads(run.stdout)
        self.assertEqual(result["stop_reason"], "error")
        rows = records(Path(result["event_log"]))
        self.assertEqual(len(self.server.received), 2)
        self.assertEqual(sum(r["event"] == "model.finished" for r in rows), 2)
        self.assertFalse(any(r["event"] == "tool.started" for r in rows))

    def test_messages(self):
        self.check_transport("anthropic")

    def test_responses(self):
        self.check_transport("openai")

    def test_interactions(self):
        self.check_transport("gemini")

    def check_transport(self, protocol):
        _, rows = self.run_steps(503, other_stream(protocol), protocol=protocol)
        self.assertEqual(self.server.received[0], self.server.received[1])
        self.assertEqual(sum(r["event"] == "model.retry" for r in rows), 1)

    def test_broken_arguments(self):
        _, rows = self.run_steps(chat(tool="write_file", arguments='{"path":"never"'), chat("done"))
        errors = [r["data"] for r in rows if r["event"] == "tool.finished"]
        self.assertTrue(errors[0]["is_error"])
        self.assertFalse((self.work / "never").exists())
        paired = self.server.received[1][1]["messages"][-1]
        self.assertEqual(paired["tool_call_id"], errors[0]["call_id"])
        self.assertEqual(json.loads(paired["content"]), {"is_error": True, "message": errors[0]["text"]})

    def test_team_settlement(self):
        settle = decision("settle", "member", 2, 1, outcome="accepted")
        # The read-only owner names the file it read. It has no way to compute a digest.
        (self.work / "fixture.txt").write_text("record", encoding="utf-8")
        result, rows = self.run_steps(
            assignment(), chat(tool="read_file", arguments={"path": "fixture.txt"}),
            lambda body: report(body, [], [{"path": "fixture.txt"}]), chat("ready"), settle, chat("done"), teams=True)
        self.assertEqual(result["waiting_tasks"], {})
        self.assertEqual([r["data"]["action"] for r in rows if r["event"] == "task.changed"],
                         ["claim", "deliver", "settle"])
        self.assertIn("task-report", json.dumps(self.server.received[4][1]))
        verified, = [r["data"]["details"]["verified"] for r in rows if r["data"].get("action") == "settle"]
        self.assertEqual([row["path"] for row in verified], ["fixture.txt"])

    def test_team_hold(self):
        result, rows = self.run_steps(assignment(), lambda body: report(body, ["receipt-9"]), chat("ready"),
                                      chat("done"), teams=True)
        self.assertEqual(result["waiting_tasks"], {"member": ["receipt-9"]})
        self.assertEqual([r["data"]["action"] for r in rows if r["event"] == "task.changed"], ["claim", "deliver"])

    def test_failed_member_leaves_its_sibling_and_the_task_intact(self):
        result, rows = self.run_steps(
            # The first member's only request is refused, so it stops without a report.
            assignment("one", proposal="one"), 400,
            assignment("two", proposal="two"), lambda body: report(body, [], key="two"), chat("ready"),
            decision("retire", "one", 1, 1, reason="Its request failed before any work"),
            assignment("one", 2, "one-again", reason="The first owner stopped"),
            lambda body: report(body, [], key="one", generation=2), chat("ready"),
            decision("settle", "two", 2, 1, outcome="accepted"),
            decision("settle", "one", 4, 2, outcome="accepted"), chat("done"), teams=True)
        self.assertEqual(result["waiting_tasks"], {})
        changes = [(r["data"]["task_id"], r["data"]["action"]) for r in rows if r["event"] == "task.changed"]
        self.assertEqual(changes, [
            ("one", "claim"), ("two", "claim"), ("two", "deliver"), ("one", "retire"), ("one", "claim"),
            ("one", "deliver"), ("two", "settle"), ("one", "settle")])

    def kill_and_resume(self, *steps):
        self.server.steps = steps
        teams = len(steps) > 1
        command = self.command(teams=teams)
        # On Windows pip's .exe is a launcher. Target the wheel's interpreter
        # directly so Popen.kill (TerminateProcess) kills the journal writer.
        start = [sys.executable, "-I", "-m", "wippen", *command[1:]] if os.name == "nt" else command
        with subprocess.Popen([*start, "inspect"], cwd=self.work, env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
            try:
                self.assertTrue(self.server.blocked.wait(40 if os.name == "nt" else 20))
                self.assertIsNone(proc.poll())
            finally:
                if proc.poll() is None:
                    proc.kill()
                self.server.release.set()
                proc.communicate(timeout=10)
        self.assertNotEqual(proc.returncode, 0)
        files = list(self.logs.glob("*.jsonl"))
        lead, = [p for p in files if "parent_session_id" not in records(p)[0]["data"]]
        before = [r for path in files for r in records(path)]
        self.assertEqual(sum(r["event"] == "model.started" for r in before), len(steps))
        self.assertEqual(sum(r["event"] == "model.finished" for r in before), len(steps) - 1)
        resume = [*command, "--resume", lead.stem]
        if os.name == "nt":
            terminal = self.console(resume)
            terminal.wait("resumed session", "›")
            terminal.send("\x15/tasks\r")
            terminal.wait("Parent " + lead.stem)
            terminal.quit()
        else:
            run = subprocess.run(resume, env=self.env, cwd=self.work, timeout=30,
                                 input="\x15/tasks\n/exit\n", text=True, capture_output=True)
            self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(len(self.server.received), len(steps))
        rows = records(lead)
        self.assertTrue(any(r["event"] == "session.resumed" for r in rows))
        return [r["data"] for r in rows if r["event"] == "task.changed"]

    def test_kill_before_first_answer(self):
        self.assertEqual(self.kill_and_resume("block"), [])

    def test_kill_after_claim(self):
        changes = self.kill_and_resume(assignment(), "block")
        self.assertEqual([r["action"] for r in changes], ["claim"])

    def test_kill_after_report_before_ack(self):
        changes = self.kill_and_resume(assignment(), lambda body: report(body, ["receipt-9"]), "block")
        self.assertEqual([r["action"] for r in changes], ["claim", "deliver"])
        self.assertEqual(changes[-1]["details"]["evidence"]["effects"], ["receipt-9"])


if __name__ == "__main__":
    unittest.main()
