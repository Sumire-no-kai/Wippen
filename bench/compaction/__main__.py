"""Run from the repository root with python -m bench.compaction."""

import argparse
import json
import sys
from contextlib import ExitStack
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import TemporaryDirectory

from wippen.core.messages import ModelError
from wippen.core.sessions import ResumeError

from .fixture_cases import CASES, LONG_CASE
from .live import PROVIDERS, LiveRun
from .runner import STRATEGIES, cases, cuts_from, run_cut, table


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", type=Path, help="Replay a local JSONL without copying it")
    parser.add_argument("--manifest", type=Path, help="Cut and probe definitions for a local log")
    parser.add_argument("--case", choices=(*CASES, LONG_CASE), action="append", help="Run only the named synthetic cases")
    parser.add_argument("--strategy", choices=STRATEGIES, action="append")
    parser.add_argument("--allowed-input", type=int, default=90_000)
    parser.add_argument("--json", type=Path, help="Write measurements as JSON (stdout by default)")
    parser.add_argument("--provider", choices=PROVIDERS, help="Opt into paid requests")
    parser.add_argument("--model")
    parser.add_argument("--max-cost", type=Decimal, help="Stop sending after this measured USD spend")
    args = parser.parse_args()
    if (args.log is None) != (args.manifest is None):
        parser.error("--log and --manifest must be supplied together")
    if args.case and args.log:
        parser.error("--case selects bundled fixtures only.")
    if args.allowed_input < 1:
        parser.error("--allowed-input must be positive")
    if any(value is not None for value in (args.provider, args.model, args.max_cost)) and (
        not args.provider or not args.model or args.max_cost is None
        or not args.max_cost.is_finite() or args.max_cost <= 0
    ):
        parser.error("Live evaluation requires --provider, --model and a positive --max-cost")
    rows = []
    error = None
    info = {"mode": "live" if args.provider else "fake", "results": rows}
    live = None
    try:
        with ExitStack() as resources:
            scratch = Path(resources.enter_context(TemporaryDirectory()))
            live = LiveRun(args.provider, args.model, args.max_cost, resources) if args.provider else None
            for log, manifest in cases(args.log, args.manifest, scratch, live.protocol if live else None,
                                       selected=args.case or ()):
                chains = {} if args.log is None and log.stem == LONG_CASE else None
                for cut in cuts_from(manifest):
                    for strategy in args.strategy or STRATEGIES:
                        chain = chains.setdefault(strategy, []) if chains is not None else None
                        if row := run_cut(log, cut, strategy, scratch, args.allowed_input, live=live, chain=chain):
                            rows.append(row)
    except (OSError, ValueError, ModelError, ResumeError, InvalidOperation, KeyError) as exc:
        error = str(exc)
        print(f"Benchmark stopped: {error}", file=sys.stderr)
        info["status"] = "stopped"
    if live is not None:
        info.update(provider=args.provider, model=args.model, cost_usd=format(live.spent, "f"))
        if live.spent > live.max_cost:
            error = error or "The final call took measured cost above the requested limit."
            info["status"] = "over_limit"
            print(error, file=sys.stderr)
    if not rows and error is None:
        print("No strategies apply to the selected logs.", file=sys.stderr)
        return 1
    rendered = json.dumps(info, indent=2) + "\n"
    if args.json:
        args.json.write_text(rendered, encoding="utf-8")
        print(table(rows))
    else:
        sys.stdout.write(rendered)
        print(table(rows), file=sys.stderr)
    return int(error is not None or any(row["status"] != "ok" for row in rows))


if __name__ == "__main__":
    raise SystemExit(main())
