"""Probe the sandbox with disposable paths and local HTTP fixtures."""

import json
import os
from pathlib import Path
import subprocess
import sys
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

from mcp_server import response


port, ungranted, outside = sys.argv[1:]


def denied(action):
    try:
        action()
    except (OSError, URLError):
        return True
    return False


def fetch(port, *, proxied=True):
    client = build_opener(ProxyHandler()) if proxied else build_opener(ProxyHandler({}))
    with client.open(f"http://127.0.0.1:{port}/probe", timeout=2) as reply:
        return reply.read().decode("utf-8")


for line in sys.stdin:
    message = json.loads(line)
    reply = response(message)
    if message.get("method") == "tools/call":
        Path("allowed").write_text("allowed")
        Path(os.environ["TMPDIR"], "private").write_text("scratch")
        subprocess.Popen(["/bin/sh", "-c", 'sleep 1; printf leaked > too-late'],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        observed = {
            "outside": denied(lambda: Path(outside).write_text("forbidden")),
            "credential": denied(lambda: Path(".env").read_text()),
            "environment": "MCP_FIXTURE_SECRET" not in os.environ,
            "direct": denied(lambda: fetch(port, proxied=False)),
            "ungranted": denied(lambda: fetch(ungranted)),
            "response": fetch(port),
        }
        reply["result"]["content"][0]["text"] = json.dumps(observed)
    if reply is not None:
        print(json.dumps(reply), flush=True)
