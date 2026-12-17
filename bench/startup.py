"""Paired offline CLI measurements. Run from a checkout with its test dependencies."""

import argparse
import hashlib
import json
import math
import os
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from unittest.mock import patch

CASES = {
    # Completed exchanges, unrelated sessions, additional tools.
    "empty": (0, 0, 0), "short": (3, 0, 0), "long": (500, 0, 0),
    "exact": (3, 300, 0), "catalog": (0, 0, 250),
}
TARGET = "a" * 32


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def worker(root, scenario):
    """Run in a fresh process so RSS and import caches cannot carry over."""
    import resource

    sys.path[:0] = [str(Path.cwd()), str(Path.cwd() / "tests")]
    import anthropic
    import httpx2
    from catalog_fixture import cli_main
    from test_repl import sse
    from wippen import cli
    from wippen.core import sessions
    from wippen.core.tool_registry import Tool, ToolDefinition, ToolRegistry

    exchanges, others, count = CASES[scenario]
    logs = root / "logs"
    logs.mkdir()
    work = root / "work"
    work.mkdir(exist_ok=True)
    args = ["--provider", "anthropic", "--workdir", str(work), "--log-dir", str(logs)]
    extra = [Tool(ToolDefinition(f"extra_{i}", "Offline tool", {
        "type": "object", "properties": {"text": {"type": "string"}},
    }), str) for i in range(count)]
    registry = cli.builtin_registry

    def build(*positional, **options):
        options["extra_tools"] = (*options["extra_tools"], *extra)
        return registry(*positional, **options)

    requests = []

    def respond(request):
        if request.url.path.endswith("/count_tokens"):
            return httpx2.Response(200, json={"input_tokens": 100})
        requests.append(request.content)
        return sse("end_turn", text="Done")

    client = anthropic.Anthropic
    stats = Counter()
    sizes = []
    length = 1

    def timed(fn, key):
        def measure(*args, **kwargs):
            start = time.perf_counter_ns()
            result = fn(*args, **kwargs)
            stats[key] += (time.perf_counter_ns() - start) / 1e6
            return result
        return measure

    records = sessions._records
    init = ToolRegistry.__init__

    def counted(*args, **kwargs):
        total = 0
        for record in records(*args, **kwargs):
            total += 1
            stats["records"] += 1
            yield record
        if total >= length:
            stats["passes"] += 1

    def construct(self, *args, **kwargs):
        before = stats["registry_ms"]
        timed(init, "registry_ms")(self, *args, **kwargs)
        if len(sizes) == 2:
            stats["third_build_ms"] = stats["registry_ms"] - before
        sizes.append(len(self._tools))

    def prompt(*args, **kwargs):
        if requests:
            return "/exit"
        stats["elapsed_ms"] = (time.perf_counter_ns() - start) / 1e6
        stats["cpu_ms"] = (time.process_time_ns() - cpu) / 1e6
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        stats["rss_mib"] = rss / (1048576 if sys.platform == "darwin" else 1024)
        stats["registries"] = len(sizes)
        snapshot.update(stats)
        return "Probe"

    snapshot = {}
    with (
        patch.dict(os.environ, {"ANTHROPIC_API_KEY": "fixture", "XDG_CONFIG_HOME": str(root)}, clear=True),
        patch.object(cli, "load_dotenv"), patch.object(cli, "builtin_registry", build),
        patch.object(anthropic, "Anthropic", side_effect=lambda **opts: client(
            **opts, http_client=httpx2.Client(transport=httpx2.MockTransport(respond)))),
        patch("wippen.repl.session.TerminalDisplay"), patch("wippen.repl.session.PromptSession") as terminal,
    ):
        if exchanges:
            terminal.return_value.prompt.side_effect = ["Seed", "/rename Named fixture", "/exit"]
            if cli_main(args):
                raise RuntimeError("Fixture generation failed")
            source, = logs.glob("*.jsonl")
            rows = [json.loads(line) for line in source.read_text().splitlines()]
            source.unlink()
            begin = next(i for i, r in enumerate(rows) if r["event"] == "user.message")
            end = next(i for i, r in enumerate(rows) if r["event"] == "reply.finished") + 1
            history = rows[:begin] + rows[begin:end] * exchanges + rows[end:]
            length = len(history)
            raw = "".join(json.dumps(dict(r, session_id=TARGET, sequence=i)) + "\n"
                          for i, r in enumerate(history, 1))
            (logs / f"{TARGET}.jsonl").write_text(raw)
            for i in range(others):
                identifier = f"{i:032x}"
                (logs / f"{identifier}.jsonl").write_text(raw.replace(TARGET, identifier))
            args += ["--resume", TARGET]
        requests.clear()
        terminal.return_value.prompt.side_effect = prompt
        with (
            patch.object(sessions, "_records", counted), patch.object(ToolRegistry, "__init__", construct),
            patch.object(sessions, "_session_summary", timed(sessions._session_summary, "summary_ms")),
            patch.object(sessions, "_rewind_targets", timed(sessions._rewind_targets, "targets_ms")),
        ):
            cpu = time.process_time_ns()
            start = time.perf_counter_ns()
            if cli_main(args) or len(requests) != 1:
                raise RuntimeError("Probe failed")
    body = json.loads(requests[0])
    if len(body["messages"]) != exchanges * 2 + 1 or len(body["tools"]) < count:
        raise RuntimeError("Unexpected restored state or catalog")
    snapshot.update(request_bytes=len(requests[0]), state=digest(body), sizes=sizes)
    print(json.dumps(snapshot))


def run(args):
    repos = [Path.cwd(), args.compare.resolve()] if args.compare else [Path.cwd()]
    revisions = [subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=p, text=True).strip() for p in repos]
    print(json.dumps(dict(revisions=revisions, platform=platform.platform(), python=platform.python_version(),
                          fixture=digest([CASES, hashlib.sha256(Path(__file__).read_bytes()).hexdigest()]),
                          samples=args.samples)), flush=True)
    # The warm-up must leave bytecode in both checkouts. Without it, a checkout
    # that was never run compiles every module again inside the timed region.
    environment = {name: value for name, value in os.environ.items() if name != "PYTHONDONTWRITEBYTECODE"}
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        for case in args.cases:
            observations = [[] for _ in repos]
            states = set()
            for iteration in range(args.samples + 1):
                order = list(range(len(repos)))
                if iteration % 2:
                    order.reverse()
                for index in order:
                    result = subprocess.check_output(
                        [sys.executable, str(Path(__file__).resolve()), "--worker", str(root), case],
                        cwd=repos[index], env=environment, text=True)
                    sample = json.loads(result)
                    states.add(sample["state"])
                    if len(states) != 1:
                        raise RuntimeError(f"{case} reconstructed different requests")
                    if iteration:
                        observations[index].append(sample)
                    shutil.rmtree(root / "logs")
            for rev, samples in zip(revisions, observations):
                result = {}
                for key in ("elapsed_ms", "cpu_ms", "rss_mib", "registry_ms", "third_build_ms", "summary_ms", "targets_ms",
                            "records", "passes", "registries", "request_bytes"):
                    values = sorted(s.get(key, 0) for s in samples)
                    result[key] = [round(statistics.median(values), 3), round(values[math.ceil(.95 * len(values)) - 1], 3)]
                print(json.dumps(dict(case=case, revision=rev, sizes=samples[0]["sizes"], **result)), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=7)
    parser.add_argument("--compare", type=Path)
    parser.add_argument("--cases", nargs="+", choices=CASES, default=list(CASES))
    parser.add_argument("--worker", nargs=2, help=argparse.SUPPRESS)
    options = parser.parse_args()
    if options.worker:
        worker(Path(options.worker[0]), options.worker[1])
    elif options.samples < 1:
        parser.error("At least one measured sample is required.")
    else:
        run(options)
