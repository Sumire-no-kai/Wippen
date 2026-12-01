"""Non-interactive command-line entry point."""

import argparse
import json
import os
import sys
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path

from dotenv import load_dotenv

from . import _fake_adapter
from .builtins import builtin_registry, workspace_read_tools
from .context import DEFAULT_OUTPUT_TOKENS, MODEL_LIMITS, ContextLimits, ContextPolicy
from .events import EventLog
from .loop import run
from .messages import FINAL_TURN
from .presets import CHAT_PRESETS, CUSTOM_CHAT_KEY
from .subagents import SubagentTool
from .tools import ToolApproval
from .workspace import ReadError, Workspace, read_instructions

DEFAULT_MODEL = "claude-haiku-5-5"
DEFAULT_MODELS = {"anthropic": DEFAULT_MODEL, "openai": "gpt-6.2-sol"}
PROVIDERS = (*DEFAULT_MODELS, "chat-completions")
SYSTEM = "Work inside the selected directory. Use read_file when needed and answer concisely."


def main(argv: Sequence[str] | None = None) -> int:
    """Parse one task, load local configuration and choose its execution mode."""
    parser = argparse.ArgumentParser(prog="wippen", description=__doc__, allow_abbrev=False)
    parser.add_argument("task", help="Task for the agent")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--fake", action="store_true", help="Run the offline smoke test")
    mode.add_argument("--provider", choices=PROVIDERS, help="Model protocol to use")
    mode.add_argument("--preset", choices=CHAT_PRESETS, help="Chat Completions platform preset")
    parser.add_argument("--model", help="Model ID. Defaults to the selected provider's learning model.")
    parser.add_argument("--base-url", help="Model API base URL, including a local proxy if selected")
    parser.add_argument("--workdir", type=Path, default=Path.cwd())
    parser.add_argument("--add-dir", type=Path, action="append", default=[], help="Add a workspace directory")
    parser.add_argument("--load-dir-config", action="store_true", help="Allow configuration from added directories")
    parser.add_argument("--log-dir", type=Path, help="Directory for session JSONL files")
    parser.add_argument("--yes", action="store_true", help="Allow tools with side effects for this run")
    parser.add_argument("--max-turns", type=int, default=10)
    parser.add_argument("--token-budget", type=int, default=100_000, help="Stop before another call after this many tokens")
    parser.add_argument("--max-output-tokens", type=int, default=DEFAULT_OUTPUT_TOKENS,
                        help="Reserve this many tokens for each response")
    parser.add_argument("--context-window", type=int, help="Set a lower context window or declare one for a custom model")
    parser.add_argument("--compact-after-turn", type=int, help="Compact after this completed tool turn")
    parser.add_argument("--compact-at", type=int, help="Automatically compact at this many input tokens")
    parser.add_argument("--clear-old-at", type=int, help="Clear old Anthropic tool results above this input count")
    parser.add_argument("--anthropic-prompt-cache", action="store_true", help="Enable Anthropic automatic prompt caching")
    args = parser.parse_args(argv)
    if args.preset:
        args.provider = "chat-completions"
    if not args.fake and args.provider is None:
        parser.error("Select --provider or --preset. Use --fake for an offline smoke test.")
    if args.max_turns < 0 or args.token_budget < 0:
        parser.error("--max-turns and --token-budget must be nonnegative.")
    if args.max_output_tokens < 1 or (args.context_window is not None and args.context_window < 1):
        parser.error("--max-output-tokens and --context-window must be positive.")
    for field in ("compact_after_turn", "compact_at", "clear_old_at"):
        value = getattr(args, field)
        if value is not None and value < 1:
            parser.error(f"--{field.replace('_', '-')} must be positive.")
    if args.compact_after_turn is not None and args.compact_after_turn >= args.max_turns:
        parser.error("--compact-after-turn must leave a subsequent generation turn.")
    if args.provider != "anthropic" and (args.clear_old_at is not None or args.anthropic_prompt_cache):
        parser.error("--clear-old-at and --anthropic-prompt-cache require --provider anthropic.")
    if args.provider == "chat-completions":
        if args.compact_at is not None or args.compact_after_turn is not None:
            parser.error("Native compaction requires --provider anthropic or --provider openai.")
        if not args.model or args.context_window is None:
            parser.error("Chat Completions requires --model and --context-window.")
        if not args.preset and not args.base_url:
            parser.error("Use --base-url with --provider chat-completions, or select a --preset.")

    # A wheel install uses the process environment. An editable install can load the checkout's .env.
    project_root = Path(__file__).resolve().parents[1]
    if (project_root / "pyproject.toml").is_file():
        load_dotenv(project_root / ".env", override=False)

    if args.fake:
        print(json.dumps({"answer": _fake_adapter.complete(args.task)}))
        return 0
    return _run_provider(args, parser)


def _run_provider(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """Configure one provider, run the core, and serialize the final result."""
    preset = CHAT_PRESETS.get(args.preset)
    chat = args.provider == "chat-completions"
    model = args.model or DEFAULT_MODELS[args.provider]
    if chat:
        key_name = preset.key_env if preset else CUSTOM_CHAT_KEY
        limits = ContextLimits(args.context_window)
    else:
        key_name = f"{args.provider.upper()}_API_KEY"
        limits = _resolve_limits(model, args.context_window)
    if not os.getenv(key_name):
        parser.error(f"--provider {args.provider} requires {key_name}.")
    if limits is None:
        parser.error("Use --context-window for a model whose context limit is unknown.")
    if limits.allowed_input(args.max_output_tokens) < 1:
        parser.error("The context window must leave room for input after the output reservation.")
    if limits.max_output_tokens is not None and args.max_output_tokens > limits.max_output_tokens:
        parser.error(f"--max-output-tokens exceeds the model's cap of {limits.max_output_tokens}.")
    if args.provider == "anthropic":
        from anthropic import Anthropic as Client

        from .anthropic_messages import REQUEST_OPTIONS, AnthropicSession as Session

        session_options = {"clear_old_at": args.clear_old_at, "prompt_cache": args.anthropic_prompt_cache}
    elif args.provider == "openai":
        from openai import OpenAI as Client

        from .openai_responses import REQUEST_OPTIONS, ResponsesSession as Session

        session_options = {}
    else:
        from openai import OpenAI as Client

        from .chat_completions import REQUEST_OPTIONS, ChatCompletionsSession as Session

        session_options = {}

    try:
        workspace = Workspace(args.workdir, args.add_dir, load_dir_config=args.load_dir_config)
    except ReadError as exc:
        parser.error(f"Invalid --workdir or --add-dir: {exc}")
    workdir = workspace.primary
    state_home = Path(os.getenv("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    directory = (args.log_dir or state_home / "wippen").resolve()

    system = SYSTEM
    additional = workspace.roots[1:]
    if additional:
        paths = json.dumps([str(root.path) for root in additional], ensure_ascii=False)
        system += f"\n\nAdditional workspace directories for file access: {paths}"
    try:
        for root in workspace.roots:
            if not root.load_config or not (root.path / "AGENTS.md").exists():
                continue
            label = (
                "Workspace instructions (AGENTS.md)" if root.path == workdir
                else f"Instructions from {root.path / 'AGENTS.md'}"
            )
            system += f"\n\n{label}:\n" + read_instructions(root.path)
    except ReadError as exc:
        parser.error(f"Cannot load AGENTS.md: {exc}")

    displayed = False

    def display(text: str) -> None:
        """Stream text to stderr so stdout stays available for the final JSON."""
        nonlocal displayed
        print(text, end="", file=sys.stderr, flush=True)
        displayed = True

    try:
        base_url = args.base_url or (preset.base_url if preset else None)
        client_options = {"api_key": os.environ[key_name]} if chat else {}
        log_configuration = {
            "final_turn_prompt": FINAL_TURN,
            "preset": args.preset,
            "workspace_roots": [root.record() for root in workspace.roots],
            "request_options": {
                **REQUEST_OPTIONS,
                ("max_output_tokens" if args.provider == "openai" else "max_tokens"): args.max_output_tokens,
            },
            "context_window_tokens": limits.window_tokens,
            "max_input_tokens": limits.max_input_tokens,
            **session_options,
        }

        @contextmanager
        def child_session(definitions):
            """Give each child its own client and the same provider settings."""
            with Client(base_url=base_url, max_retries=0, timeout=60, **client_options) as child_client:
                yield Session(
                    child_client, model, system, args.max_output_tokens, tools=definitions, **session_options,
                )

        with Client(base_url=base_url, max_retries=0, timeout=60, **client_options) as client, EventLog(directory) as log:
            child_tool = SubagentTool(
                child_session, lambda: workspace_read_tools(workspace), workdir=workdir, log_dir=directory,
                model=model, provider=args.provider, system=system, context_limits=limits,
                log_configuration=log_configuration,
            )
            registry, todos = builtin_registry(workspace, log, extra_tools=(child_tool,))
            session = Session(client, model, system, args.max_output_tokens, tools=registry.definitions, **session_options)
            log.append(
                "session.started", task=args.task, workdir=str(workdir), provider=args.provider,
                model=model, system=system, tools=list(session.tools),
                max_turns=args.max_turns, token_budget=args.token_budget,
                compact_after_turn=args.compact_after_turn, compact_at=args.compact_at,
                **log_configuration,
            )
            result = run(
                session,
                log, workdir, task=args.task, context_limits=limits, max_turns=args.max_turns,
                token_budget=args.token_budget, on_text=display,
                context_policy=ContextPolicy(args.compact_after_turn, args.compact_at),
                registry=registry, approve_tool=(lambda _: ToolApproval(True, "--yes")) if args.yes else None,
            )
        if displayed:
            print(file=sys.stderr)
    except OSError as exc:
        print(f"wippen: could not write the run output ({type(exc).__name__}).", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130

    print(json.dumps({
        "answer": result.answer, "stop_reason": result.stop_reason, "tokens": result.tokens,
        "session_id": log.session_id, "event_log": str(log.path), "todos": todos.items,
    }))
    if result.stop_reason == "cancelled":
        return 130
    if result.stop_reason == "error":
        print(f"wippen: model call failed. See {log.path} for details.", file=sys.stderr)
        return 1
    if result.stop_reason in {"context_limit", "context_count_error", "compaction_error", "usage_unavailable"}:
        print(f"wippen: {result.stop_reason}. See {log.path} for details.", file=sys.stderr)
        return 1
    return 0


def _resolve_limits(model: str, requested_window: int | None) -> ContextLimits | None:
    """Allow smaller test windows while retaining a known model's input cap."""
    known = MODEL_LIMITS.get(model)
    if requested_window is None:
        return known
    if known is None:
        return ContextLimits(requested_window)
    return ContextLimits(
        min(requested_window, known.window_tokens), known.max_input_tokens, known.max_output_tokens,
        native_window_tokens=known.window_tokens,
    )
