"""Stop a request while the model sends nothing, over real sockets."""

import _thread
import io
import json
import os
import signal
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
from unittest import TestCase
from unittest.mock import patch

import httpx2

from catalog_fixture import cli_main
from wippen import cli
from wippen.core.stopping import stop_requested, stoppable
from wippen.providers.deadline import STOP_INTERVAL, make_stoppable

SILENCE = 5


class StoppingTests(TestCase):
    def setUp(self):
        # A background job or an SSH session can start Python with Ctrl+C ignored.
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous)
        self.reached, self.release, self.gave_up = Event(), Event(), Event()
        test = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                if self.path.endswith(("/count_tokens", "/input_tokens")):
                    self.answer(b'{"input_tokens":5}')
                    return
                if self.path == "/heartbeats":
                    self.send_response(200)
                    self.end_headers()
                    end = monotonic() + SILENCE
                    while monotonic() < end:
                        self.wfile.write(b": ping\n\n")
                        test.reached.set()
                        sleep(STOP_INTERVAL / 5)
                    test.gave_up.set()
                    return
                if self.path == "/slow":
                    self.send_response(200)
                    self.send_header("Content-Length", "12")
                    self.end_headers()
                    for part in (b"one ", b"two ", b"tri "):
                        sleep(STOP_INTERVAL * 1.5)
                        self.wfile.write(part)
                    return
                test.reached.set()
                if not test.release.wait(SILENCE):
                    test.gave_up.set()

            def answer(self, body):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Handler))
        server.handle_error = lambda *_args: None  # A stopped client closes its connection.
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.addCleanup(self.release.set)
        self.origin = f"http://127.0.0.1:{server.server_port}"

    def client(self, **options):
        client = self.enterContext(httpx2.Client(base_url=self.origin, trust_env=False, **{"timeout": 30, **options}))
        make_stoppable(client)
        return client

    def when_reached(self, action):
        def wait():
            # Loading a provider SDK can take a while on a busy machine.
            if self.reached.wait(60):
                sleep(STOP_INTERVAL)
                action()

        Thread(target=wait, daemon=True).start()

    def test_a_requested_stop_ends_a_silent_wait(self):
        stop = Event()
        self.when_reached(stop.set)
        started = monotonic()
        with stoppable(stop.is_set), self.assertRaises(KeyboardInterrupt):
            self.client().post("/silent", content=b"")
        self.assertLess(monotonic() - started, SILENCE / 2)
        self.assertIsNone(stop_requested.get())

    def test_a_requested_stop_ends_a_stream_of_heartbeats(self):
        stop = Event()
        self.when_reached(stop.set)
        with stoppable(stop.is_set), self.assertRaises(KeyboardInterrupt):
            self.client().post("/heartbeats", content=b"")
        self.assertFalse(self.gave_up.is_set())

    def test_a_pending_interrupt_ends_a_silent_wait(self):
        # On Windows Ctrl+C leaves a blocked read alone. interrupt_main does
        # the same everywhere: it marks the signal without waking the read.
        self.when_reached(_thread.interrupt_main)
        started = monotonic()
        with self.assertRaises(KeyboardInterrupt):
            self.client().post("/silent", content=b"")
        self.assertLess(monotonic() - started, SILENCE / 2)

    def test_pauses_and_timeouts_are_unchanged(self):
        self.assertEqual(self.client().post("/slow", content=b"").content, b"one two tri ")
        started = monotonic()
        with self.assertRaises(httpx2.ReadTimeout):
            self.client(timeout=STOP_INTERVAL * 3).post("/silent", content=b"")
        self.assertGreaterEqual(monotonic() - started, STOP_INTERVAL * 3 - 0.02)

    def test_one_shot_runs_stop_on_every_protocol(self):
        for provider, key in (("anthropic", "ANTHROPIC_API_KEY"), ("openai", "OPENAI_API_KEY"),
                              ("gemini", "GEMINI_API_KEY"), ("chat-completions", "WIPPEN_CHAT_API_KEY")):
            with self.subTest(provider=provider), TemporaryDirectory() as tmp:
                self.reached.clear()
                self.when_reached(_thread.interrupt_main)
                output = io.StringIO()
                env = {key: "fixture-key", "XDG_CONFIG_HOME": str(Path(tmp) / "config")}
                with patch.dict(os.environ, env, clear=True), patch.object(cli, "load_dotenv"), \
                     redirect_stdout(output), redirect_stderr(io.StringIO()):
                    code = cli_main(["--provider", provider, "--base-url", self.origin + "/v1", "--model", "fixture",
                                     "--context-window", "16000", "--max-output-tokens", "512",
                                     "--workdir", tmp, "--log-dir", str(Path(tmp) / "logs"), "Wait."])
                self.assertEqual((code, json.loads(output.getvalue())["stop_reason"]), (130, "cancelled"))
                # The stop ended the request, not the server closing the connection.
                self.assertFalse(self.gave_up.is_set())
