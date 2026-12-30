"""Command-line entry point: one task with a JSON result, or an interactive session."""

import argparse
import json
import os
import sys
from collections.abc import Sequence
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from ssl import PROTOCOL_TLS_CLIENT, SSLContext

from dotenv import load_dotenv

from .providers import _fake_adapter
from .tools.builtins import SessionTodos, builtin_registry
from .tools.ask_user import AskUser
from .config import (
    PROVIDERS, ConfigError, RuntimeConfig, _user_directory, cli_overrides, endpoint_origin, load_config, parse_cost_limit,
)
from .core.attachments import TextBlock
from .core.context import MAX_DEFAULT_OUTPUT, UNKNOWN_MODEL_OUTPUT, DEFAULT_OUTPUT_TOKENS, ContextLimits, ContextPolicy
from .core.events import EventLog
from .paths import quoted_path, user_directory
from .tools.extensions import CommandCatalog, ExtensionError, SkillCatalog
from .core.loop import run
from .core.media_submission import UnreadyAttachmentInput, validate_user_media
from .core.messages import FINAL_TURN, Conversation, ModelError, UserMessage
from .core.rule_items import RuleError, SessionRules, chat_instructions, project_identity
from .core.saved_outputs import redact_text
from .core.session_open import CurrentLog, open_session, startup_fields
from .providers.limits import MODEL_LIMITS
from .providers.pricing import (
    catalog_refresh_error, configure_model_catalog, model_limits, price_call, price_is_known,
)
from .core.sessions import ResumeError, SessionNotFound, find_session, session_start
from .providers.reasoning import (
    OPENROUTER_BENCHMARK_MODELS, OPENROUTER_BENCHMARK_OUTPUT, OPENROUTER_BENCHMARK_WINDOW,
    OPENROUTER_MESSAGES_URL, supports_gemini_effort,
)
from .providers.presets import CHAT_BASE_URL_ENV, CHAT_PRESETS, CUSTOM_CHAT_KEY
from .tools.references import expand_references
from .tools.attachments import read_attachment, resize_new_images
from .tools.child_limits import ChildTree
from .tools.agent_messages import AGENT_TOOLS, lead_tools
from .tools.subagents import SubagentTool
from .core.tool_registry import ToolApproval
from .safety.container_trusted import container_requested, detect_container
from .safety.hook_settings import choose_hooks
from .tools.workspace import ReadError, Workspace, WorkspaceRoot, read_instructions, read_text

DEFAULT_MODEL = "claude-haiku-5-5"
DEFAULT_MODELS = {"anthropic": DEFAULT_MODEL, "openai": "gpt-6.2-sol", "gemini": "gemini-3.8-flash"}
SYSTEM = (
    "Work inside the selected directory. Use read_file when needed and answer concisely. "
    "Check the requested outcomes directly, including relevant defaults, boundaries and failure cases. "
    "Successful execution alone does not establish correctness. "
    "Match each explicit requirement to evidence under the requested conditions. For numeric targets, "
    "compare the measured value with the threshold. Label proxy checks and test independent inputs where relevant. "
    "Reuse evidence, resolve discrepancies where feasible and report unmet or unverified requirements."
)
DEFAULT_ENDPOINTS = {
    "anthropic": ("ANTHROPIC_BASE_URL", "https://api.anthropic.com"),
    "openai": ("OPENAI_BASE_URL", "https://api.openai.com/v1"),
    "gemini": ("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/"),
}


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI, reloading connection settings between interactive sessions."""
    arguments = tuple(sys.argv[1:] if argv is None else argv)
    session_keys: dict[str, str] = {}
    relaunch = None
    while True:
        result = _main(arguments, session_keys, relaunch)
        if isinstance(result, int):
            return result
        # A settings change starts a fresh model session from the same
        # arguments. Its predecessor stays in the log under the original
        # protocol and model.
        relaunch = result


@dataclass(frozen=True)
class _Relaunch:
    """The connection chosen in settings, applied over the original arguments."""

    option: str
    name: str
    model: str
    # The provider or preset and model the previous run used, if it got that far.
    previous: str | None = None
    previous_model: str | None = None
    workdir: Path | None = None
    new_chat: bool = False
    # A session already ran in this process, so startup offers are not repeated.
    reopened: bool = False


def _apply_relaunch(args: argparse.Namespace, relaunch: _Relaunch) -> None:
    """Use the connection chosen in settings and drop flags tied to a different one."""
    if relaunch.previous is not None and relaunch.previous != relaunch.name:
        args.base_url = None
    if relaunch.name != "anthropic":
        args.clear_old_at = args.anthropic_prompt_cache = None
    if relaunch.previous_model is not None and (relaunch.previous, relaunch.previous_model) != (relaunch.name, relaunch.model):
        args.context_window = args.max_output_tokens = None
    args.provider = args.preset = None
    setattr(args, relaunch.option, relaunch.name)
    args.model = relaunch.model
    if relaunch.workdir is not None:
        args.workdir = relaunch.workdir
    if relaunch.new_chat:
        args.continue_session, args.resume = False, None


def _connection_choices() -> dict[str, tuple[str, str, str, str]]:
    """Setting name, key variable, suggested model and official endpoint for each provider."""
    choices = {
        name: ("provider", f"{name.upper()}_API_KEY", DEFAULT_MODELS[name], endpoint)
        for name, (_variable, endpoint) in DEFAULT_ENDPOINTS.items()
    }
    preset_models = {"deepseek": "deepseek-v4-pro", "kimi": "kimi-k3.1-pro"}
    choices.update({
        name: ("preset", preset.key_env, preset_models[name], preset.base_url) for name, preset in CHAT_PRESETS.items()
    })
    return choices


def _connection_prompt(
    args: argparse.Namespace, parser: argparse.ArgumentParser, message: str, session_keys: dict[str, str],
    *, previous: str | None = None, previous_model: str | None = None,
) -> int | _Relaunch:
    """Let first-time users reach the settings panel before a model can run."""
    if args.task is not None or args.continue_session or args.resume is not None or not sys.stdin.isatty():
        parser.error(message)
    from .credentials import edit_settings

    if previous is not None:
        # The settings screen hides the terminal, so say first why it opened.
        print(f"wippen: {message}", file=sys.stderr)
    change = edit_settings(_connection_choices(), session_keys, preferred=args.preset or args.provider,
                           preferred_model=args.model)
    if change is None:
        # Cancelling the settings is how a first-time user leaves.
        print("No provider connected. Run wippen again when you have an API key.")
        return 0
    return _Relaunch(change.option, change.provider, change.model, previous, previous_model)


def _main(argv: Sequence[str], session_keys: dict[str, str], relaunch: _Relaunch | None = None) -> int | _Relaunch:
    if argv and argv[0] == "update":
        from .release import update

        return update(argv[1:])
    if argv and argv[0] == "setup":
        from .credentials import setup

        return setup(argv[1:], _connection_choices())

    parser = argparse.ArgumentParser(prog="wippen", description=__doc__, allow_abbrev=False,
                                     epilog="Commands: wippen setup, wippen update")
    from .release import installed_version

    parser.add_argument("--version", action="version", version=f"%(prog)s {installed_version()}")
    parser.add_argument("task", nargs="?", help="Task for the agent. Omit it to start an interactive session.")
    earlier = parser.add_mutually_exclusive_group()
    earlier.add_argument("--continue", dest="continue_session", action="store_true",
                         help="Continue the latest session for this directory and model")
    earlier.add_argument("--resume", nargs="?", const="pick", metavar="SESSION",
                         help="Choose an earlier session to continue, or give the start of its ID")
    parser.add_argument("--temporary", action="store_true", help="Start a session without cross-session memory")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--fake", action="store_true", help="Run the offline smoke test")
    mode.add_argument("--provider", choices=PROVIDERS, help="Model protocol to use")
    mode.add_argument("--preset", choices=CHAT_PRESETS, help="Chat Completions platform preset")
    parser.add_argument("--model", help="Model ID. Defaults to the selected provider's learning model.")
    parser.add_argument("--reasoning-effort", choices=("low", "medium", "high", "xhigh", "max"),
                        help="Request a reasoning effort for a supported one-shot model")
    parser.add_argument("--base-url", help="Model API base URL, including a local proxy if selected")
    parser.add_argument("--workdir", type=Path, default=Path.cwd())
    parser.add_argument("--add-dir", type=Path, action="append", default=[], help="Add a read-only workspace directory")
    parser.add_argument("--add-write-dir", type=Path, action="append", default=[], metavar="PATH",
                        help="Explicitly grant write access to an additional directory")
    parser.add_argument("--allow-project-folder", type=Path, action="append", default=[], metavar="PATH",
                        help="Approve a workspace directory declared by project configuration")
    parser.add_argument("--image", type=Path, action="append", default=[], metavar="PATH",
                        help="Attach an image to a one-shot task (repeatable)")
    parser.add_argument("--load-dir-config", action="store_true", help="Allow configuration from added directories")
    parser.add_argument("--log-dir", type=Path, help="Directory for session JSONL files")
    parser.add_argument("--yes", action="store_true", help="Allow tools with side effects for this run")
    parser.add_argument("--container-trusted", action="store_true",
                        help="Grant tool approvals in a detected Linux benchmark container")
    parser.add_argument("--max-turns", type=int, help="Stop each run after this many turns (default: no limit)")
    parser.add_argument("--token-budget", type=int,
                        help="Share this token limit across a task and its automatic replies (default: no limit)")
    parser.add_argument("--max-cost", type=parse_cost_limit, metavar="USD",
                        help="Share this USD limit across a task and its automatic replies (default: no limit)")
    parser.add_argument("--teams", action="store_true", help="Enable lead task ownership and handoff")
    parser.add_argument("--qualify-windows-input", action="store_true",
                        help="Test Enter corrections and Tab queueing during replies on a Windows console")
    parser.add_argument("--child-max-turns", type=int, help="Set a turn limit for child sessions")
    parser.add_argument("--child-token-budget", type=int, help="Set a token budget for a child session")
    parser.add_argument("--child-timeout", type=int, help="Set a child session deadline in seconds")
    parser.add_argument("--child-depth", type=int, help="Set the maximum child depth (default: 1, direct children only)")
    parser.add_argument("--child-concurrency", type=int, help="Set the maximum active descendants (default: 6)")
    parser.add_argument("--max-output-tokens", type=int,
                        help="Cap output tokens for each response")
    parser.add_argument("--context-window", type=int, help="Set a lower context window or declare one for a custom model")
    parser.add_argument("--compact-after-turn", type=int, help="Compact after this completed tool turn")
    parser.add_argument("--compact-at", type=int, help="Automatically compact at this many input tokens")
    parser.add_argument("--compact-reread-files", action="store_true",
                        help="Re-read bounded excerpts of recently changed files after compaction")
    parser.add_argument("--clear-old-at", type=int, help="Clear old Anthropic tool results above this input count")
    parser.add_argument("--anthropic-prompt-cache", action=argparse.BooleanOptionalAction,
                        help="Enable or disable Anthropic automatic prompt caching")
    parser.add_argument("--mcp-server", action="append", default=[], metavar="NAME=JSON",
                        help="Override an MCP server definition")
    parser.add_argument("--allow-project-mcp", action="append", default=[], metavar="NAME",
                        help="Permit the named project MCP server to start for this run")
    parser.add_argument("--allow-remote-mcp", action="append", default=[], metavar="ORIGIN",
                        help="Approve one exact HTTP(S) origin for remote MCP discovery and requests")
    parser.add_argument("--allow-project-base-url", action="store_true",
                        help="Permit a project API endpoint on a different origin")
    parser.add_argument("--skill-dir", dest="skill_dirs", action="append", metavar="PATH",
                        help="Override skill discovery directories; repeat to set several")
    parser.add_argument("--command-dir", dest="command_dirs", action="append", metavar="PATH",
                        help="Override slash command directories; repeat to set several")
    args = parser.parse_args(argv)
    args.reopened = relaunch is not None and relaunch.reopened
    if relaunch is not None:
        _apply_relaunch(args, relaunch)
    if args.temporary and (args.continue_session or args.resume is not None):
        parser.error("--temporary starts a new session. A resumed session keeps its recorded memory mode.")
    args.container_runtime = None
    if container_requested(args.container_trusted, os.getenv("WIPPEN_CONTAINER_TRUSTED")):
        if args.task is None:
            parser.error("Container-trusted mode requires a one-shot task.")
        args.container_runtime = detect_container()
        if args.container_runtime is None:
            parser.error("Container-trusted mode requires a detected Linux container.")
        print(f"wippen: container-trusted mode ({args.container_runtime}). "
              "Commands run without Wippen's shell sandbox or managed network.", file=sys.stderr, flush=True)
    if args.image and (args.task is None or args.fake):
        parser.error("--image requires a one-shot task with a model provider.")
    saved = None
    args.startup_selection = None
    if not args.fake:
        if args.resume not in (None, "pick", "latest") and args.task is None:
            try:
                candidate = find_session(
                    _session_directory(args.log_dir), None, args.resume, preferred_workdir=args.workdir.expanduser().resolve(),
                )
                saved = session_start(candidate.path)
            except SessionNotFound:
                # The REPL retains its normal failed-resume handling in the current directory.
                pass
            except (ResumeError, OSError) as exc:
                parser.error(f"Cannot locate the session: {exc}")
            else:
                original_start = args.workdir
                args.workdir = Path(saved["workdir"])
                if not args.workdir.is_dir():
                    parser.error(f"The saved working directory {quoted_path(args.workdir)} no longer exists or is not a directory.")
                args.resume = candidate.session_id
                args.startup_selection = candidate
        try:
            workspace = Workspace(args.workdir, args.add_dir, load_dir_config=args.load_dir_config,
                                  writable=args.add_write_dir)
            # Check before any configuration is read from a root. A primary
            # root inside the state directory would keep it from being hidden too.
            workspace.state_directory = _session_directory(args.log_dir)
            for root in workspace.roots:
                workspace.check_root(root)
            if saved is not None and workspace.primary != Path(saved["workdir"]):
                raise ReadError("The saved directory now resolves elsewhere.")
            if saved is not None and original_start.resolve() != workspace.primary:
                print(f"wippen: resuming in {quoted_path(workspace.primary)}.", file=sys.stderr)
        except ReadError as exc:
            parser.error(f"Invalid --workdir or --add-dir: {exc}")
        try:
            overrides = cli_overrides(vars(args), args.mcp_server)
            restored_fields = _resume_overrides(overrides, saved) if saved is not None else ()
            config = load_config(
                workspace.primary, overrides,
                additional_roots=tuple(root.path for root in workspace.roots[1:] if root.load_config),
            )
            if restored_fields:
                config = replace(config, sources=config.sources | dict.fromkeys(restored_fields, "session"))
        except ConfigError as exc:
            parser.error(str(exc))
        except (OSError, RuntimeError):
            parser.error("Cannot resolve the configuration paths.")
        for key, value in config.options.items():
            setattr(args, key, value)
        try:
            workspace.private_paths += config.private_paths
            state_directory = workspace.state_directory
            workspace.protected_write = (_user_directory().resolve(), state_directory)
            _add_configured_folders(args, config, workspace)
            if all(not root.path.is_relative_to(state_directory) for root in workspace.roots):
                workspace.private_paths += (state_directory,)
            if args.container_runtime is not None and args.log_dir is not None:
                log_directory = _session_directory(args.log_dir)
                if any(root.path.is_relative_to(log_directory) or log_directory.is_relative_to(root.path)
                       for root in workspace.roots):
                    raise ConfigError("Container-trusted logs must be separate from the workspace.")
                workspace.protected_write += (log_directory,)
                workspace.private_paths += (log_directory,)
        except ConfigError as exc:
            parser.error(str(exc))
        except (ReadError, OSError, RuntimeError) as exc:
            parser.error(f"Cannot add a configured workspace folder: {exc}")
    if args.preset:
        args.provider = "chat-completions"
    if not args.fake and args.provider is None:
        return _connection_prompt(args, parser, "Select --provider or --preset. Use --fake for an offline smoke test.", session_keys)
    # Fake runs do not consume configuration, but retain validation of explicit flags.
    if args.fake:
        args.max_output_tokens = args.max_output_tokens if args.max_output_tokens is not None else DEFAULT_OUTPUT_TOKENS
        if args.task is None:
            parser.error("--fake needs a task.")
    if (args.continue_session or args.resume is not None) and (args.task is not None or args.fake):
        parser.error("--continue and --resume open an interactive session; leave out the task.")
    if any(limit is not None and limit < 0 for limit in (args.max_turns, args.token_budget)):
        parser.error("--max-turns and --token-budget must be nonnegative.")
    if args.child_max_turns is not None and args.child_max_turns < 1:
        parser.error("--child-max-turns must be at least 1.")
    if args.child_token_budget is not None and args.child_token_budget < 0:
        parser.error("--child-token-budget must be nonnegative.")
    if args.child_timeout is not None and args.child_timeout < 1:
        parser.error("--child-timeout must be positive.")
    if any(value is not None and value < 1 for value in (args.max_output_tokens, args.context_window)):
        parser.error("--max-output-tokens and --context-window must be positive.")
    for field in ("compact_after_turn", "compact_at", "clear_old_at"):
        value = getattr(args, field)
        if value is not None and value < 1:
            parser.error(f"--{field.replace('_', '-')} must be positive.")
    if args.compact_after_turn is not None and args.max_turns is not None and args.compact_after_turn >= args.max_turns:
        parser.error("--compact-after-turn must leave a subsequent generation turn.")
    if args.provider != "anthropic" and (args.clear_old_at is not None or args.anthropic_prompt_cache):
        parser.error("--clear-old-at and --anthropic-prompt-cache require --provider anthropic.")
    if args.reasoning_effort:
        if args.task is None:
            parser.error("--reasoning-effort requires a one-shot task.")
        if args.provider == "gemini":
            if not supports_gemini_effort(args.model, args.reasoning_effort):
                parser.error("Gemini reasoning effort supports high for Gemini 4 Carbon, Hydrogen and Argon, "
                             "and xhigh for Gemini 4 Neon.")
        elif args.provider not in ("anthropic", "openai"):
            parser.error("--reasoning-effort requires a supported Messages, Responses or Gemini route.")
    if args.provider == "chat-completions":
        if not args.model:
            parser.error("Chat Completions requires --model.")


    # A wheel install uses the process environment. An editable install can load the checkout's .env.
    project_root = Path(__file__).resolve().parents[1]
    if args.container_runtime is None and (project_root / "pyproject.toml").is_file():
        load_dotenv(project_root / ".env", override=False)

    if args.fake:
        result = {"answer": _fake_adapter.complete(args.task)}
        if args.container_runtime is not None:
            with EventLog(_session_directory(args.log_dir)) as log:
                log.append("session.started", task=args.task, container_trusted=args.container_runtime)
                log.append("session.finished", answer=result["answer"], tokens=0, stop_reason="end_turn")
                result["event_log"] = str(log.path)
        print(json.dumps(result))
        return 0
    original = saved.get("configuration") if saved is not None else None
    saved_origin = original.get("endpoint_origin") if isinstance(original, dict) else None
    return _run_provider(args, parser, config, workspace, session_keys, saved_origin=saved_origin)


def _run_provider(
    args: argparse.Namespace, parser: argparse.ArgumentParser, config: RuntimeConfig, workspace: Workspace,
    session_keys: dict[str, str], *, saved_origin: str | None = None,
) -> int | _Relaunch:
    """Configure one provider, run the core, and serialize the final result."""
    preset = CHAT_PRESETS.get(args.preset)
    chat = args.provider == "chat-completions"
    model = args.model or DEFAULT_MODELS[args.provider]
    if chat:
        key_name = preset.key_env if preset else CUSTOM_CHAT_KEY
    else:
        key_name = f"{args.provider.upper()}_API_KEY"
    try:
        base_url, endpoint = _resolve_endpoint(args, config)
    except ConfigError as exc:
        parser.error(str(exc))
    if saved_origin is not None and saved_origin != endpoint_origin(endpoint):
        parser.error("The saved session uses a different API origin. Configure the original endpoint before resuming.")
    openrouter = args.provider == "anthropic" and endpoint.rstrip("/") == OPENROUTER_MESSAGES_URL
    openrouter_benchmark = openrouter and model in OPENROUTER_BENCHMARK_MODELS
    if openrouter:
        key_name = "OPENROUTER_API_KEY"
        if args.reasoning_effort is not None and (not openrouter_benchmark or args.reasoning_effort != "max"):
            parser.error(f"OpenRouter Messages does not support reasoning effort {args.reasoning_effort!r} "
                         f"for {model!r}. Use max with a verified benchmark model.")
    if openrouter_benchmark and (args.clear_old_at is not None or args.anthropic_prompt_cache):
        parser.error("The OpenRouter benchmark route does not support --clear-old-at or --anthropic-prompt-cache.")
    project_servers = {server.name for server in config.mcp_servers if server.source == "project"}
    if set(args.allow_project_mcp) - project_servers:
        parser.error("--allow-project-mcp must name a server in the effective project configuration.")
    for name in sorted(project_servers - set(args.allow_project_mcp)):
        print(f"wippen: project MCP server '{name}' is disabled until you pass --allow-project-mcp {name}.",
              file=sys.stderr)
    api_key = os.getenv(key_name)
    from_store = False
    official = preset.base_url if preset else DEFAULT_ENDPOINTS.get(args.provider, (None, None))[1]
    official_origin = bool(official) and endpoint_origin(endpoint) == endpoint_origin(official)
    if not api_key and official_origin:
        from .credentials import load_saved_key

        api_key = session_keys.get(key_name) or load_saved_key(key_name)
        from_store = bool(api_key)
    selected = f"--preset {args.preset}" if preset else f"--provider {args.provider}"
    if not api_key and not official_origin:
        # Settings cannot help here: saved keys apply only to the official endpoint.
        parser.error(f"{selected} requires {key_name} in the environment for {endpoint_origin(endpoint)}. "
                     "Saved API keys are used only with the provider's official endpoint.")
    if not api_key:
        return _connection_prompt(
            args, parser, f"{selected} requires {key_name}. Set it in the environment or open /settings.",
            session_keys, previous=args.preset or args.provider, previous_model=model,
        )
    # The price refresh and the update check connect in background threads while
    # this one creates the client. On Windows, creating a TLS context can fail if
    # two threads use OpenSSL for the first time at once (#497). Use it here first.
    SSLContext(PROTOCOL_TLS_CLIENT)
    snapshot = configure_model_catalog(refresh=args.model_catalog_refresh)
    if snapshot:
        print(f"wippen: using the bundled models.dev prices from {snapshot}.", file=sys.stderr)
    refresh_error = catalog_refresh_error()
    if refresh_error:
        print(f"wippen: the last models.dev price refresh failed ({refresh_error}).", file=sys.stderr)
    origin = endpoint_origin(endpoint)
    known = model_limits(args.provider, origin, model) or MODEL_LIMITS.get((args.provider, model))
    if openrouter_benchmark:
        known = ContextLimits(OPENROUTER_BENCHMARK_WINDOW)
    limits = _resolve_limits(known, args.context_window)
    if limits is None:
        parser.error("Use --context-window for a model whose context limit is unknown.")
    if args.max_output_tokens is None:
        args.max_output_tokens = (OPENROUTER_BENCHMARK_OUTPUT if openrouter_benchmark else
                                  min(limits.max_output_tokens or UNKNOWN_MODEL_OUTPUT, MAX_DEFAULT_OUTPUT))
    if limits.window_tokens < 2:
        parser.error("The context window must leave room for input and output.")
    if limits.max_output_tokens is not None and args.max_output_tokens > limits.max_output_tokens:
        parser.error(f"--max-output-tokens exceeds the model's cap of {limits.max_output_tokens}.")
    if args.max_cost is not None and not price_is_known(args.provider, origin, model):
        parser.error("--max-cost requires catalog pricing for the selected official endpoint and model.")
    if args.provider == "anthropic":
        from anthropic import Anthropic as Client, DefaultHttpxClient

        from .providers.anthropic_messages import (
            EFFORT_MODELS, OPENROUTER_REASONING_OPTIONS, REQUEST_OPTIONS, AnthropicSession as Session,
        )

        prompt_cache = args.anthropic_prompt_cache
        if prompt_cache is None:
            prompt_cache = endpoint.rstrip("/") == "https://api.anthropic.com"
        session_options = {"clear_old_at": args.clear_old_at, "prompt_cache": prompt_cache,
                           "protect_clear_tools": args.clear_old_at is not None}
        # Dreaming asks for the lowest documented reasoning effort.
        dream_effort = {"output_config": {"effort": "low"}} if model in EFFORT_MODELS else {}
    elif args.provider == "openai":
        from openai import OpenAI as Client, DefaultHttpxClient

        from .providers.openai_responses import REQUEST_OPTIONS, ResponsesSession as Session

        session_options = {}
        # Supported efforts are model-dependent. `low` is the lowest level the
        # reasoning guide does not list as rejected by a current model
        # (https://developers.openai.com/api/docs/guides/reasoning, checked 2026-12-08).
        dream_effort = {"reasoning": REQUEST_OPTIONS["reasoning"] | {"effort": "low"}}
    elif args.provider == "gemini":
        import httpx2

        from .providers.gemini_interactions import LOWEST_THINKING_LEVELS, REQUEST_OPTIONS, GeminiSession as Session

        session_options = {}
        dream_effort = ({"generation_config": {"thinking_level": LOWEST_THINKING_LEVELS[model]}}
                        if model in LOWEST_THINKING_LEVELS else {})
    else:
        from openai import OpenAI as Client, DefaultHttpxClient

        from .providers.chat_completions import REQUEST_OPTIONS, ChatCompletionsSession as Session

        session_options = {}
        # Chat Completions has no effort field shared by the compatible services.
        dream_effort = {}

    ask_user = AskUser(
        (lambda questions: repl.ask_questions(questions)) if args.task is None and sys.stdin.isatty() else None,
    )
    workdir = workspace.primary
    directory = _session_directory(args.log_dir)

    container_trusted = args.container_runtime is not None
    container_fields = {"container_trusted": args.container_runtime} if container_trusted else {}
    system = SYSTEM
    instructions = "no AGENTS.md in this directory"
    workspace_instructions = ""
    additional = workspace.roots[1:]
    if additional:
        paths = json.dumps([{"path": str(root.path), "read_only": root.read_only} for root in additional], ensure_ascii=False)
        system += f"\n\nAdditional workspace directories for file access: {paths}"
    try:
        for root in workspace.roots:
            if not root.load_config or not (root.path / "AGENTS.md").exists():
                continue
            label = (
                "Workspace instructions (AGENTS.md)" if root.path == workdir
                else f"Instructions from {root.path / 'AGENTS.md'}"
            )
            agents = read_instructions(root.path)
            workspace_instructions += f"\n\n{label}:\n" + agents
            if root.path == workdir:
                instructions = f"AGENTS.md · {len(agents):,} characters"
    except ReadError as exc:
        parser.error(f"Cannot load AGENTS.md: {exc}")

    try:
        rules = SessionRules(_user_directory(), workdir, config.policy)
    except (RuleError, OSError, RuntimeError) as exc:
        parser.error(str(exc))
    if args.task is not None and (warning := rules.cap_warning()) is not None:
        # The REPL shows this warning itself whenever it opens a session.
        print(f"wippen: {warning}", file=sys.stderr)

    identity = str(project_identity(workdir))
    from sqlite3 import Error as DatabaseError

    from .core.memory_items import MEMORY_CONTEXT_HEADING, MemoryItemError, MemoryStore, project_key

    memory = MemoryStore(_user_directory(), (api_key,), log_dir=directory)
    memory_project = project_key(identity)

    request_options = dict(REQUEST_OPTIONS)
    output_key = "max_output_tokens" if args.provider in ("openai", "gemini") else "max_tokens"
    request_options[output_key] = args.max_output_tokens
    if args.reasoning_effort is not None:
        if args.provider == "anthropic":
            request_options["output_config"] = {"effort": args.reasoning_effort}
            if openrouter_benchmark:
                request_options.update(OPENROUTER_REASONING_OPTIONS)
        elif args.provider == "openai":
            request_options["reasoning"] = REQUEST_OPTIONS["reasoning"] | {"effort": args.reasoning_effort}
        else:
            request_options["generation_config"] = {"thinking_level": args.reasoning_effort}

    def rule_fields() -> dict:
        return {"rules": rules.files.record(), "system": system + workspace_instructions + rules.files.prompt()}

    # What loading approved memory reported for the session being opened.
    # The REPL shows it when that session opens; a one-shot run prints it.
    memory_opening: list[str] = []

    def report_memory(message: str) -> None:
        if args.task is not None:
            print(f"wippen: {message}", file=sys.stderr)
        else:
            memory_opening.append(message)

    def opening_notes() -> tuple[str, ...]:
        notes = tuple(memory_opening)
        memory_opening.clear()
        return notes

    def initial_fields() -> dict:
        memory_opening.clear()
        fields = rule_fields()
        if args.temporary:
            fields["memory_temporary"] = True
            return fields
        try:
            load = memory.load(memory_project, config.memory.read)
        except MemoryItemError as exc:
            report_memory(f"{exc} Starting without approved memory.")
            return fields
        except (OSError, DatabaseError):
            report_memory("Could not read approved memory. Starting without it.")
            return fields
        if (warning := load.cap_warning()) is not None:
            report_memory(warning)
        items = load.items
        if items:
            fields["memory_loaded"] = [item.id for item in items]
            notes = "\n".join(f"- {item.text}" for item in items)
            fields["memory_context"] = MEMORY_CONTEXT_HEADING + notes
            fields["system"] += fields["memory_context"]
        return fields

    def active_policy():
        return rules.policy

    started = {
        "workdir": str(workdir), "provider": args.provider, "model": model,
        **(initial_fields() if args.task is not None else rule_fields()),
        "workspace_instructions": workspace_instructions, "compaction_artifacts": True, "project_identity": identity,
        "final_turn_prompt": FINAL_TURN, "preset": args.preset,
        "request_options": request_options,
        "context_window_tokens": limits.window_tokens, "max_input_tokens": limits.max_input_tokens,
        "max_turns": args.max_turns, "token_budget": args.token_budget,
        "child_limits": {"max_depth": args.child_depth, "max_concurrent": args.child_concurrency},
        "max_cost": str(args.max_cost) if args.max_cost is not None else None,
        "compact_after_turn": args.compact_after_turn, "compact_at": args.compact_at,
        "configuration": config.log_data(endpoint, args.allow_project_mcp),
        "workspace_roots": [root.record() for root in workspace.roots],
        **session_options, **container_fields,
    }

    def open_client():
        """Open one independent client for the REPL, a one-shot run or a child."""
        client = new_client()
        make_stoppable(client if args.provider == "gemini" else client._client)
        return client

    def new_client():
        if args.provider == "gemini":
            # An API key header must stay on the selected origin. An HTTP
            # redirect or transparent retry would also bypass per-call logging.
            return httpx2.Client(
                base_url=endpoint, headers={"x-goog-api-key": api_key},
                follow_redirects=False, timeout=60, transport=httpx2.HTTPTransport(retries=0),
            )
        if openrouter:
            return Client(base_url=endpoint, auth_token=api_key, max_retries=0, timeout=60,
                          http_client=DefaultHttpxClient(follow_redirects=False))
        # A saved credential belongs to the official origin. Redirects must
        # not carry it beyond the origin checked above.
        client_options = {}
        if chat or from_store:
            client_options["api_key"] = api_key
        if from_store:
            base_url_for_client = endpoint
            client_options["http_client"] = DefaultHttpxClient(follow_redirects=False)
        else:
            base_url_for_client = base_url
        return Client(base_url=base_url_for_client, max_retries=0, timeout=60, **client_options)

    approve_yes = (lambda _: ToolApproval(True, "--yes")) if args.yes else None
    try:
        commands = CommandCatalog(config.command_dirs)
    except ExtensionError as exc:
        parser.error(str(exc))
    skills = SkillCatalog(config.skill_dirs, check_private=workspace.check_private)
    for diagnostic in skills.diagnostics:
        print(f"wippen: {diagnostic}", file=sys.stderr)

    def reread_for_compaction(path):
        # Opting in does not settle a file-specific approval or run hooks
        # outside the ordinary tool admission path.
        try:
            target = workspace.resolve(path)
            if active_policy().decide("read_file", read_only=True, resource=target).effect == "allow":
                return read_text(workspace, str(target), preserve_newlines=True, expected=target)
        except ReadError:
            return None
        return None

    def model_for(client, definitions, *, primary=False, prompt=None):
        """Apply the resolved CLI configuration to an already owned client."""
        options = session_options.copy()
        if args.provider in ("anthropic", "openai", "gemini"):
            options["request_options"] = started["request_options"]
        session = Session(client, model, started["system"] if prompt is None else prompt, args.max_output_tokens,
                          tools=definitions, **options)
        if primary and args.compact_reread_files and not hooks:
            session.compaction_file_reader = reread_for_compaction
        return session

    def replay_model(client, definitions, restored, *, primary=False):
        """Reuse the saved wire prefix with only the handlers admitted for this run."""
        saved = restored.started
        request_options = started["request_options"] | saved.get("request_options", {})
        output_key = "max_output_tokens" if args.provider in ("openai", "gemini") else "max_tokens"
        options = {key: saved.get(key, False if key == "protect_clear_tools" else default)
                   for key, default in session_options.items()}
        options["request_options"] = request_options
        resumed = Session(client, model, saved["system"], request_options[output_key],
                          final_turn_prompt=saved["final_turn_prompt"], tools=definitions, **options)
        resumed.tools = tuple(saved["tools"])
        if primary and args.compact_reread_files and not hooks:
            resumed.compaction_file_reader = reread_for_compaction
        _, deferred = _recorded_tools(saved["tools"], definitions, restored.deferred_tools)
        resumed.tool_loading.restore_catalog(deferred, inline=saved.get("tool_loading") == "inline")
        return resumed, request_options, options

    def recorded_registry(registry, restored):
        names, deferred = _recorded_tools(restored.started["tools"], registry.definitions, restored.deferred_tools)
        return registry.restrict(names | {tool.name for tool in deferred})

    @contextmanager
    def child_session(definitions, restored=None, *, prompt=None):
        """Give each child an independent client with the parent's provider settings."""
        with open_client() as child_client:
            if (deadline := child_deadline.get()) is not None:
                limit_client(child_client if args.provider == "gemini" else child_client._client, deadline)
            if restored is None:
                yield model_for(child_client, definitions, prompt=prompt)
            else:
                resumed, _, _ = replay_model(child_client, definitions, restored)
                yield resumed

    from .providers.deadline import child_deadline, child_request_scope, limit_client, make_stoppable

    # Keep the tree until cancelled workers finish, even if the REPL has
    # already begun another session in the same workspace.
    tree = ChildTree(max_depth=args.child_depth, max_concurrent=args.child_concurrency)

    def inherited_rules():
        fields = rule_fields()
        chat = chat_instructions(rules.chat)
        if chat:
            fields["system"] += "\n\n" + chat
        fields["chat_rules"] = [item.record for item in rules.chat]
        return fields, rules.files

    def child_capabilities(parent_workspace: Workspace, depth: int, can_write: bool, inherited=None):
        def child_registry(write: bool):
            child_workspace = parent_workspace.snapshot()
            snapshot = inherited or (active_policy(), inherited_rules())
            nested = child_capabilities(child_workspace, depth + 1, write, snapshot) if depth < tree.max_depth else AGENT_TOOLS
            registry, _ = builtin_registry(child_workspace, current_log, extra_tools=nested,
                                           policy=snapshot[0], offline_shell=not container_trusted, tree=tree,
                                           container_trusted=container_trusted,
                                           child_shell=True, backend_problem=backend_problem, hooks=hooks)
            return registry

        def log_configuration():
            keys = ("request_options", "context_window_tokens", "max_input_tokens", "final_turn_prompt",
                    "preset", "child_limits", "compaction_artifacts")
            return {key: started[key] for key in keys} | session_options | container_fields | {
                "configuration": {"endpoint_origin": started["configuration"]["endpoint_origin"]},
                "workspace_roots": [root.record() for root in parent_workspace.roots], "project_identity": identity,
            }

        common = dict(
            workdir=workdir, log_dir=directory, model=model, provider=args.provider,
            system=started["system"], context_limits=limits, price=price_call,
            max_turns=args.child_max_turns, token_budget=args.child_token_budget, timeout=args.child_timeout,
            log_configuration=log_configuration, tree=tree, depth=depth,
            rule_snapshot=(lambda: inherited[1]) if inherited is not None else inherited_rules,
            answer_redactor=lambda text: redact_text(text, (api_key,), "[API credential]"),
            request_scope=child_request_scope,
        )
        current = SubagentTool(child_session, lambda: child_registry(False), select_access=True, teams=args.teams and depth == 1,
                               write_tools=(lambda: child_registry(True)) if can_write else None,
                               allow_commands=can_write and backend_problem is None, resume_registry=recorded_registry,
                               resume_factory=child_session, **common)
        if depth == 1:
            # Historical parent logs can still dispatch their recorded tool.
            return current, SubagentTool(child_session, lambda: child_registry(False), **common), *lead_tools(args.teams)
        return current, *AGENT_TOOLS

    def fresh_registry(registry):
        return registry.restrict({definition.name for definition in registry.definitions
                                  if definition.name != "run_readonly_subagent"})

    servers = config.allowed_mcp_servers(args.allow_project_mcp)
    from .safety.remote_endpoint import RemoteOrigin

    try:
        remote_origins = frozenset(RemoteOrigin.from_url(origin, approval=True) for origin in args.allow_remote_mcp)
    except ValueError as exc:
        parser.error(str(exc))
    stdio_servers = tuple(server for server in servers if server.transport == "stdio")
    remote_servers = tuple(server for server in servers if server.transport == "streamable-http")
    scoped_remote = None

    def open_extensions(record):
        """Start the allowed MCP servers for the length of the run or session."""
        if not stdio_servers:
            return nullcontext(())
        from .tools.mcp_tools import open_mcp_tools

        return open_mcp_tools(stdio_servers, workdir, record)

    def report_mcp(event: dict) -> None:
        if event["status"] in {"failed", "exit_failed"}:
            hint = (" Pass --allow-remote-mcp with its exact HTTP(S) origin."
                    if event["reason"] == "destination_not_approved" else "")
            print(f"wippen: MCP server {event['server']} {event['status']} ({event['reason']}).{hint}", file=sys.stderr)

    current_log = CurrentLog()
    memory_tools = ()
    if config.memory.write != "off" and not args.temporary:
        from .tools.propose_memory import ProposeMemory

        memory_tools = (ProposeMemory(memory, current_log, memory_project, config.memory.write),)
    network = None
    repl = None
    shell_notice = None
    opening_marked = False

    def context_marked():
        return current_log.log.untrusted if current_log.log is not None else opening_marked

    def revoke_prior_connections(event, data):
        # MCP servers keep running. Only relays opened before the marker close.
        if event == "security.context_marked" and network is not None:
            network.close_connections()

    def confirm_project_network(project, destinations):
        from .repl.provider_dialog import confirm
        from .repl.rules_commands import connect_rules

        entries = "\n".join(str(item) for item in destinations)
        try:
            return confirm(
                "Approve project network destinations?", f"{project}\n{entries}",
                "Approve this list", "Deny",
            )
        except (EOFError, KeyboardInterrupt):
            return False

    def confirm_project_hooks(definitions):
        from .repl.provider_dialog import confirm
        from .repl.rules_commands import connect_rules

        entries = "\n".join(f"{hook.tool}: {json.dumps(hook.argv)}" for hook in definitions)
        try:
            return confirm(
                "Trust these project hooks?", f"{quoted_path(workdir)}\n{entries}",
                "Trust for this launch", "Skip hooks", default_no=True,
            )
        except (EOFError, KeyboardInterrupt):
            return False

    hooks = choose_hooks(config.user_hooks, config.project_hooks, confirm_project_hooks if args.task is None else None)
    if config.project_hooks and hooks == config.user_hooks:
        print("wippen: Project pre-tool hooks were skipped. Review and trust them in an interactive launch.", file=sys.stderr)

    def record_network(event):
        current_log.append("network.connection", call_id=event.scope, host=event.destination.host,
                           port=event.destination.port, outcome=event.outcome, by=event.by,
                           **({"scope": event.grant_scope} if event.grant_scope else {}))

    def record_mcp(event: dict) -> None:
        current_log.append("mcp.server", **event)
        report_mcp(event)

    from .safety.offline_shell import sandbox_problem

    # The primary shell can opt out, but a child shell always needs confinement.
    backend_problem = None if container_trusted else sandbox_problem()
    native_windows = sys.platform == "win32"
    primary_shell_offline = config.shell_sandbox and not native_windows and not container_trusted
    if container_trusted:
        started["configuration"]["shell_sandbox"] = False
    if native_windows:
        notice = "wippen: Native Windows runs approved PowerShell commands with your account's permissions. Child agents have no shell tool."
        if config.shell_sandbox:
            notice += ' The "shell_sandbox" setting applies only on macOS, Linux and WSL.'
        print(notice, file=sys.stderr)
    elif backend_problem is not None:
        notice = f"wippen: {backend_problem}. Child agents have no shell tool."
        if config.shell_sandbox:
            notice += ' Set "shell_sandbox": false in user configuration to use the host shell for the primary agent.'
        print(notice, file=sys.stderr)
    if primary_shell_offline and backend_problem is None:
        from .safety.managed_network import NetworkSession
        from .safety.network_consents import approved_destinations

        interactive = args.task is None
        try:
            destinations = approved_destinations(
                config.network_allow, config.project_network_allow, _user_directory(),
                confirm_project_network if interactive else None,
            )
        except OSError:
            print("wippen: could not read or save project network consent. Using user destinations.", file=sys.stderr)
            destinations = frozenset(config.network_allow)
        started["configuration"]["network_allow"] = sorted(str(item) for item in destinations)
        if interactive or destinations:
            network = NetworkSession(
                choose=(lambda request: repl.terminal(lambda: repl.approve_network(request), modal=True)) if interactive else None,
                record=record_network, preapproved=destinations, require_human=context_marked,
            )

    if stdio_servers and not primary_shell_offline:
        print("wippen: Local stdio MCP servers run with your account's permissions.", file=sys.stderr)

    @contextmanager
    def open_parent(resources: ExitStack):
        """Share the parent client, registry and MCP connections across its sessions."""
        nonlocal scoped_remote
        client = resources.enter_context(open_client())
        with ExitStack() as extensions:
            # Host-mode servers retain their prior process lifetime. A
            # confined connection needs a fresh scope after resume or /new.
            tools = () if primary_shell_offline else extensions.enter_context(open_extensions(record_mcp))
            scoped_servers = (*remote_servers, *stdio_servers) if primary_shell_offline else remote_servers
            if scoped_servers:
                from .tools.mcp_tools import ScopedRemoteMCP

                scoped_remote = ScopedRemoteMCP(
                    scoped_servers, workdir, record_mcp, remote_origins, lambda: workspace.roots,
                    workspace=workspace if primary_shell_offline else None, network=network, require_human=context_marked,
                    backend_problem=backend_problem, notice=lambda message: (
                        shell_notice(message) if shell_notice is not None else print(f"wippen: {message}", file=sys.stderr)
                    ),
                )
                extensions.callback(scoped_remote.close)
                if args.task is not None:
                    tools = (*tools, *scoped_remote.tools())
            registry, todos = builtin_registry(
                workspace, current_log, extra_tools=(ask_user, *memory_tools, *child_capabilities(workspace, 1, True), *tools),
                wrap_read_tool=skills.wrap_tools,
                resolve_skill=skills.bind_resource, policy=active_policy, offline_shell=primary_shell_offline,
                recall_scope="off" if args.temporary else config.memory.read, memory_secrets=(api_key,),
                container_trusted=container_trusted,
                network=network, tree=tree, backend_problem=backend_problem, hooks=hooks,
                shell_notice=lambda message: shell_notice(message) if shell_notice is not None
                else print(f"wippen: {message}", file=sys.stderr, flush=True),
            )
            yield client, fresh_registry(registry) if args.task is not None else registry, todos, extensions.close

    if args.task is None:
        from .repl.session import Repl, ReplSettings
        from .update_notice import newer_version
        from .credentials import edit_settings
        from .repl.features import connect_features
        from .repl.interaction import Command
        from .repl.provider_dialog import confirm
        from .repl.rules_commands import connect_rules
        from .repl.memory_commands import connect_memory, memory_notice
        from .repl.lifecycle_commands import connect_lifecycle
        from .core.dreaming import (
            DreamRun, MAX_PROPOSALS, OUTPUT_TOKENS, age, offer_key, plan_dream, remember_declined, select_sources,
            was_declined,
        )
        from .core.memory_items import PENDING_LIMIT
        from .providers.pricing import estimate_request_cost
        from time import time as current_time

        relaunch = None
        suggested = newer_version() if config.update_check and sys.stdin.isatty() else None

        @contextmanager
        def dream_model(prompt, output):
            with open_client() as dream_client:
                yield Session(dream_client, model, prompt, output, tools=(), request_options=REQUEST_OPTIONS | dream_effort)

        def offer_dream(session):
            # A settings relaunch keeps the process, so Wippen has not just opened.
            if session.memory_temporary or config.memory.write == "off" or args.reopened:
                return
            declined_offer = memory.path.parent / "dreaming-declined"
            try:
                sources = select_sources(directory, memory, config.memory.write, memory_project)
                # A full approval list refuses the candidates only after the
                # request has been paid for, so leave room for a whole reply.
                unavailable = []
                pending = memory.items("pending", unavailable=unavailable) if sources else ()
                full = len(pending) + len(unavailable) + MAX_PROPOSALS > PENDING_LIMIT
                # After a decline, ask again only once the eligible sessions change.
                declined = bool(sources) and was_declined(declined_offer, offer_key(sources))
            except (OSError, DatabaseError, MemoryItemError):
                session.display.error("Could not check sessions for dreaming.")
                return
            if not sources or declined:
                return
            if full:
                session.display.notice("Dreaming was skipped because the approval list is nearly full. "
                                       "Review it with /memory.")
                return
            output = min(OUTPUT_TOKENS, limits.max_output_tokens or OUTPUT_TOKENS)
            plan = plan_dream(
                sources, lambda inputs, outputs: estimate_request_cost(args.provider, origin, model, inputs, outputs),
                max_cost=args.max_cost, token_budget=args.token_budget, input_limit=limits.allowed_input(output),
                output_tokens=output,
            )
            if plan is None:
                session.display.notice("Dreaming was skipped because known pricing and sufficient budget are required.")
                return
            now = current_time()
            listed = "\n".join(f"- {source.title} · {source.location} · {age(now - source.updated)}"
                               for source in plan.sources)
            question = (f"Send excerpts of {len(plan.sources)} closed sessions to {model}?\n{listed}\n"
                        f"Estimated input {plan.input_tokens:,} tokens, output cap {plan.output_tokens:,} tokens. "
                        f"Estimated cost ${plan.cost:.6f}, an upper bound. Candidates will wait for approval.")
            try:
                accepted = confirm("Run memory consolidation?", question, "Start dreaming", "Skip", default_no=True)
            except (KeyboardInterrupt, EOFError):
                accepted = False
            if not accepted:
                try:
                    remember_declined(declined_offer, offer_key(sources))
                except OSError:
                    session.display.error("Could not record the declined dreaming offer. It will be asked again.")
                return
            fields = {name: started[name] for name in ("workdir", "provider", "model", "preset", "configuration")}
            dream = DreamRun(plan, memory, directory, fields, dream_model, price_call, config.memory.write)
            session.dream_run = dream
            resources.callback(dream.close)
            dream.start()
            session.display.notice("Dreaming started in the background. Use /usage to see its status.")

        def connection_settings(session: Repl, command_args: str) -> None:
            nonlocal relaunch
            if command_args:
                session.display.error("Use /settings without arguments.")
                return
            change = edit_settings(_connection_choices(), session_keys, preferred=args.preset or args.provider,
                                   preferred_model=model, ask_new_chat=True)
            if change is None:
                return
            if change.start_new:
                relaunch = _Relaunch(change.option, change.provider, change.model, args.preset or args.provider, model,
                                     workdir=workdir, new_chat=True, reopened=True)
                session.quit()

        try:
            with ExitStack() as resources, open_parent(resources) as (client, registry, todos, close_extensions):
                initial_registry = fresh_registry(registry)

                def new_session():
                    return model_for(client, initial_registry.definitions, primary=True)

                def resume_session(restored, current_registry=registry):
                    saved = restored.started
                    available = recorded_registry(current_registry, restored)
                    names = {definition.name for definition in available.definitions}
                    if args.temporary and "recall" in names:
                        # A session resumed in a temporary run keeps the recall
                        # schema it was given, which can offer the past scope.
                        # Accept that scope so the refusal names the temporary run.
                        from .tools.recall import Recall

                        available = available.restrict(names - {"recall"}).with_tools(
                            (Recall("project", (api_key,), temporary=True),))
                    resumed, request_options, options = replay_model(client, available.definitions, restored, primary=True)
                    fields = {
                        **started, **{key: saved[key] for key in (
                            "system", "workspace_instructions", "final_turn_prompt", "tools", "tool_loading", "deferred_tools",
                            "memory_temporary", "memory_loaded", "memory_context",
                        ) if key in saved},
                        "request_options": request_options,
                        **{key: options[key] for key in session_options},
                    }
                    return resumed, available, fields

                def approve_remote(server, origin):
                    try:
                        marked = context_marked()
                        details = f"{server.name} ({server.source} configuration)\n{origin}"
                        if marked:
                            details += "\nUntrusted context requires approval for this connection."
                        return confirm(
                            "Allow remote MCP discovery?", details,
                            "Allow once" if marked else "Allow for this session", "Deny",
                        )
                    except (EOFError, KeyboardInterrupt):
                        return False

                def prepare_session(restored):
                    nonlocal opening_marked
                    rules.reload(restored.chat_rules if restored is not None else ())
                    opening_marked = restored is not None and restored.untrusted
                    updated = registry
                    if scoped_remote is not None:
                        scoped_remote.new_session()
                        updated = registry.with_tools(scoped_remote.tools())
                    if restored is not None:
                        return resume_session(restored, updated)
                    # Only session-scoped discovery changes the process tool set.
                    updated = initial_registry if scoped_remote is None else fresh_registry(updated)
                    fields = started | initial_fields()
                    session_model = model_for(client, updated.definitions, primary=True, prompt=fields["system"])
                    return session_model, updated, startup_fields(session_model, fields)

                if scoped_remote is not None:
                    scoped_remote.approve_remote = approve_remote
                repl = Repl(ReplSettings(
                    new_session=new_session, log_dir=directory, workdir=workdir,
                    started=startup_fields(new_session(), started), limits=limits,
                    max_turns=args.max_turns, token_budget=args.token_budget,
                    policy=ContextPolicy(args.compact_after_turn, args.compact_at), model=model,
                    protocol=args.preset or args.provider, instructions=instructions,
                    registry=initial_registry, approve_all=approve_yes, current_log=current_log,
                    close_extensions=close_extensions, offline_shell=primary_shell_offline, network=network,
                    prepare_input=lambda text: expand_references(workspace, text),
                    resume_session=resume_session, price=price_call, max_cost=args.max_cost,
                    prepare_session=prepare_session, rules=rules, startup_selection=args.startup_selection,
                    qualify_windows_input=args.qualify_windows_input,
                    newer_version=suggested,
                    on_session_open=(lambda session: memory_notice(session, memory, opening_notes()))
                    if config.memory.read != "off" or config.memory.write != "off" else None,
                    on_start=offer_dream,
                    close_session_extensions=scoped_remote.close if scoped_remote is not None else None,
                ))
                shell_notice = lambda message: repl.terminal(lambda: repl.display.step_notice(message))
                repl.add_command(Command("settings", "connect a provider, choose a model or change its API key",
                                         connection_settings))
                connect_rules(repl, rules)
                connect_memory(repl, memory, project=memory_project, identity=identity, read=config.memory.read)
                connect_lifecycle(repl, memory)
                connect_features(repl, workspace=workspace, todos=todos, commands=commands)
                result = repl.run(resume="latest" if args.continue_session else args.resume)
                return relaunch if relaunch is not None else result
        except RuleError as exc:
            print(f"wippen: {exc}", file=sys.stderr)
            return 1
        except OSError as exc:
            print(f"wippen: could not write the session log ({type(exc).__name__}).", file=sys.stderr)
            return 1
        finally:
            if network is not None:
                network.close()

    try:
        expanded = commands.expand(args.task)
    except ExtensionError as exc:
        parser.error(str(exc))
    task = expand_references(workspace, args.task if expanded is None else expanded)

    message = task if isinstance(task, UserMessage) else UserMessage(task)
    if args.image and not isinstance(message, UnreadyAttachmentInput):
        try:
            images = []
            for path in args.image:
                image = read_attachment(workspace.resolve(str(path.expanduser())), images_only=True)
                images.append(image)
        except (ModelError, ReadError) as exc:
            message = UnreadyAttachmentInput(message.text, attachment_error=f"Cannot attach --image: {exc}")
        else:
            blocks = message.content_blocks or (TextBlock(message.text),)
            message = UserMessage.from_blocks((*blocks, *images))
    if isinstance(message, UnreadyAttachmentInput):
        print(f"wippen: {message.attachment_error}", file=sys.stderr)
        log = EventLog(directory)
        print(_one_shot_json(log, SessionTodos(log), "", "input_refused", 0, teams=args.teams))
        return 1
    displayed = False

    def display(text: str) -> None:
        """Stream text to stderr so stdout stays available for the final JSON."""
        nonlocal displayed
        print(text, end="", file=sys.stderr, flush=True)
        displayed = True

    try:
        with ExitStack() as resources:
            if network is not None:
                resources.callback(network.close)
            with open_parent(resources) as (client, registry, todos, _):
                # The writer remains open until the extensions have emitted
                # their shutdown events and the CLI writes session.finished.
                opening = resources.enter_context(open_session(
                    directory, registry, lambda definitions: nullcontext(model_for(client, definitions, primary=True)),
                    price=price_call, listeners=(revoke_prior_connections,),
                ))
                log = opening.log
                try:
                    message = resize_new_images(message, None, opening.model)
                    conversation = Conversation.start(message)
                    validate_user_media(message, opening.model, conversation)
                except ModelError as exc:
                    print(f"wippen: {exc}", file=sys.stderr)
                    print(_one_shot_json(log, todos, "", "input_refused", 0, teams=args.teams))
                    return 1
                draft_fields = {"typed": args.task, "draft_attachment_count": len(args.image)}
                opening.start({**started, **draft_fields}, message=message)
                current_log.attach(log)
                result = run(
                    opening.model, log, workdir, conversation=conversation, first_turn=1, input_sequence=1,
                    context_limits=limits, max_turns=args.max_turns, token_budget=args.token_budget,
                    on_text=display, context_policy=ContextPolicy(args.compact_after_turn, args.compact_at),
                    registry=opening.registry, approve_tool=approve_yes, context_prefix=started["system"], max_cost=args.max_cost,
                )
            if args.teams:
                from .core.task_effects import check_holds
                check_holds(log)
            log.append(
                "session.finished", answer=result.answer, stop_reason=result.stop_reason, tokens=result.tokens,
                **({"input_disposition": "withdrawn", "input_sequence": 1} if result.input_withdrawn else {}),
            )
        if displayed:
            print(file=sys.stderr)
    except OSError as exc:
        print(f"wippen: could not write the run output ({type(exc).__name__}).", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130

    print(_one_shot_json(log, todos, result.answer, result.stop_reason, result.tokens, teams=args.teams))
    if result.stop_reason == "cancelled":
        return 130
    if result.input_withdrawn:
        advice = "Remove the attachment and retry." if result.stop_reason == "input_refused" else "Shorten the input and retry."
        print(f"wippen: {result.input_error} {advice}", file=sys.stderr)
        return 1
    if result.stop_reason == "error":
        reason = result.model_error or "Model call failed"
        print(f"wippen: {reason.rstrip('.')}. See {log.path} for details.", file=sys.stderr)
        return 1
    if result.stop_reason in {"context_limit", "context_count_error", "compaction_error",
                              "usage_unavailable", "repeated_tool_failure"}:
        print(f"wippen: {result.stop_reason}. See {log.path} for details.", file=sys.stderr)
        return 1
    return 0


def _recorded_tools(native, current, deferred):
    """Resolve advertised names without re-encoding saved wire declarations."""
    declared = set()
    catalog_names = set()
    for tool in native:
        if not isinstance(tool, dict):
            continue
        definition = tool.get("function", tool)
        if not isinstance(definition, dict) or not isinstance(definition.get("name"), str):
            continue
        declared.add(definition["name"])
        if deferred is None and definition["name"] == "load_tool":
            # Before deferred_tools was recorded, only the names and summaries
            # were durable. The live registry supplies those tools' schemas.
            description = definition.get("description", "")
            if isinstance(description, str) and " Catalog: " in description:
                try:
                    catalog = json.loads(description.split(" Catalog: ", 1)[1])
                except ValueError:
                    continue
                if isinstance(catalog, dict):
                    catalog_names.update(catalog)
    if deferred is None:
        deferred = tuple(tool for tool in current if tool.name in catalog_names)
    return declared, deferred


def _session_directory(override: Path | None) -> Path:
    return (override or user_directory("state")).resolve()


def _resume_overrides(overrides: dict, saved: dict) -> tuple[str, ...]:
    """Freeze the saved route before resolving URL trust and model defaults."""
    for field in ("provider", "preset", "model"):
        if field in overrides and overrides[field] != saved.get(field):
            raise ConfigError(f"The {field} differs from the saved session. Restore it or start a new session.")
    provided = set(overrides)
    # A preset sets the provider itself. Load the configuration layer in its
    # ordinary form so it can apply URL trust to the effective route.
    if saved.get("preset"):
        overrides.pop("provider", None)
        overrides["preset"] = saved["preset"]
    else:
        overrides["provider"] = saved["provider"]
    overrides.setdefault("model", saved["model"])
    return tuple(field for field in ("provider", "preset", "model") if field not in provided)


def _add_configured_folders(args: argparse.Namespace, config: RuntimeConfig, workspace: Workspace) -> None:
    """Apply user folders directly and ask before granting each project folder."""
    approved = {path.expanduser().resolve() for path in args.allow_project_folder}
    configured = [(path.resolve(), source) for path, source in config.workspace_dirs]
    declared = {path for path, source in configured if source == "project"}
    if missing := approved - declared:
        names = ", ".join(quoted_path(path) for path in sorted(missing))
        raise ConfigError(f"--allow-project-folder must name a folder declared by the project: {names}.")
    for canonical, source in configured:
        if not canonical.exists():
            print(f"wippen: configured workspace folder {quoted_path(canonical)} no longer exists; skipped.", file=sys.stderr)
            continue
        if any(root.path == canonical for root in workspace.roots):
            continue
        if source == "project" and canonical not in approved:
            accepted = False
            if args.task is None and sys.stdin.isatty():
                try:
                    answer = input(f"Allow file access to project folder {quoted_path(canonical)}? [y/N] ")
                    accepted = answer.strip().lower() in {"y", "yes"}
                except (EOFError, KeyboardInterrupt):
                    pass
            if not accepted:
                print(f"wippen: project folder {quoted_path(canonical)} requires --allow-project-folder; skipped.", file=sys.stderr)
                continue
        root = WorkspaceRoot.from_path(canonical)
        if root.path != canonical:
            raise ReadError("The approved directory now resolves elsewhere.")
        workspace.add_root(root)


def _one_shot_json(log: EventLog, todos: SessionTodos, answer: str, stop_reason: str, tokens: int, *, teams=False) -> str:
    """Serialize the same public fields whether or not the first input was admitted."""
    return json.dumps({
        "answer": answer, "stop_reason": stop_reason, "tokens": tokens,
        "session_id": log.session_id if log.sequence else None,
        "event_log": str(log.path) if log.sequence else None, "todos": todos.items, "cost": log.cost.record(),
        **({"waiting_tasks": {key: task.effects for key, task in log.inbox.receipts.tasks.records.items()
                              if task.effects}} if teams else {}),
    })


def _resolve_endpoint(args: argparse.Namespace, config: RuntimeConfig) -> tuple[str | None, str]:
    """Keep SDK defaults and check project-supplied origins before creating a client."""
    preset = CHAT_PRESETS.get(args.preset)
    if preset:
        default = os.getenv(CHAT_BASE_URL_ENV[args.preset]) or preset.base_url
    elif args.provider in DEFAULT_ENDPOINTS:
        env_name, default = DEFAULT_ENDPOINTS[args.provider]
        default = os.getenv(env_name) or default
    else:
        default = os.getenv(CHAT_BASE_URL_ENV[None])

    endpoint = args.base_url or default
    if endpoint is None:
        raise ConfigError("Use --base-url or WIPPEN_CHAT_BASE_URL with --provider chat-completions.")
    origin = endpoint_origin(endpoint)
    if config.sources["base_url"] == "project":
        print(f"wippen: project configuration sets the API base URL to {origin} (origin shown).",
              file=sys.stderr)
        trusted = config.user_base_url or default
        if (trusted is None or origin != endpoint_origin(trusted)) and not args.allow_project_base_url:
            raise ConfigError("Pass --allow-project-base-url to use this project endpoint or override it with --base-url.")
    return args.base_url or (default if args.provider == "chat-completions" else None), endpoint


def _resolve_limits(known: ContextLimits | None, requested_window: int | None) -> ContextLimits | None:
    """Allow smaller test windows while retaining a known model's input cap."""
    if requested_window is None:
        return known
    if known is None:
        return ContextLimits(requested_window)
    return ContextLimits(
        min(requested_window, known.window_tokens), known.max_input_tokens, known.max_output_tokens,
        native_window_tokens=known.window_tokens,
    )
