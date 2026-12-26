"""Run isolated child conversations under the shared execution ceiling."""

from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager, ExitStack, nullcontext
from dataclasses import replace
from decimal import Decimal
import json
from math import isfinite
from pathlib import Path
from time import monotonic

from ..core.background import Job
from ..core.context import ContextLimits
from ..core.cost import PriceCall, SessionCost
from ..core.events import LogUnavailable
from ..core.inbox import Instructions
from ..core.loop import ModelSession, run
from ..core.memory_items import saved_memory_context
from ..core.messages import FINAL_TURN, Conversation, ToolCall, UserMessage
from ..core.rule_items import chat_instructions, chat_items
from ..core.session_open import open_session
from ..core.saved_outputs import begin_capture, complete_capture
from ..core.stopping import stoppable
from ..core.session_visibility import SESSION_ID
from ..core.sessions import ResumeError, restore_child, session_start
from ..core.tool_registry import Capability, ToolContext, ToolDefinition, ToolError, ToolInterrupted, ToolRegistry
from .agent_messages import AGENT_NAMES, REPORT_TASK
from .child_limits import ChildTree
from .team_tasks import ASSIGNMENT, assign, extended, release_unstarted

CHILD_TOOL = ToolDefinition(
    "run_readonly_subagent",
    "Give a read-only investigation to an isolated child session. It can read and search files and returns its answer.",
    {
        "type": "object",
        "properties": {"task": {"type": "string", "minLength": 1, "maxLength": 8000}},
        "required": ["task"], "additionalProperties": False,
    },
    source="subagent",
)
CHILD_TOOL_NAMES = frozenset({"read_file", "search_files"})
WRITE_TOOL_NAMES = frozenset({"edit_file", "write_file"})
CHILD_EXECUTION = ToolDefinition(
    "run_subagent",
    "Delegate distinct work when useful. Include known paths, relevant findings and a specific deliverable. "
    "Give each investigation one owner. Share evidence instead of repeating searches. "
    "For independent review, supply the requirement and artifacts without suggesting a verdict. "
    "Resolve disagreements against the original request. "
    "Use session_id for follow-ups. Request only the access needed. Foreground writers run in sequence.",
    {
        "type": "object",
        "properties": {
            "task": CHILD_TOOL.parameters["properties"]["task"],
            "access": {"type": "string", "enum": ["read", "write"]},
            "review": {"type": "boolean", "description": "Independently check a claim. Requires read access and a fresh session."},
            "background": {"type": "boolean", "description": "Start a fresh task asynchronously. Requires a configured child deadline."},
            "session_id": {"type": "string", "pattern": "^[0-9a-f]{32}$",
                           "description": "Continue a finished child started in this parent session."},
        },
        "required": ["task", "access"], "additionalProperties": False,
    },
    source="subagent",
)
SPAWN_TOOL_NAMES = frozenset({CHILD_TOOL.name, CHILD_EXECUTION.name})


class SubagentTool:
    """A child capability with the parent registry and shared tree bounds."""

    definition = CHILD_TOOL
    parallel_safe = True

    def __init__(
        self,
        session_factory: Callable[[tuple[ToolDefinition, ...]], AbstractContextManager[ModelSession]],
        read_tools: Callable[[], Iterable[Capability] | ToolRegistry],
        *,
        workdir: Path,
        log_dir: Path,
        model: str,
        provider: str,
        system: str,
        context_limits: ContextLimits,
        log_configuration: Callable[[], dict] | dict | None = None,
        price: PriceCall | None = None,
        max_turns: int | None = None,
        token_budget: int | None = None,
        max_concurrent: int = 2,
        timeout: float | None = None,
        tree: ChildTree | None = None,
        depth: int = 1,
        select_access: bool = False,
        teams: bool = False,
        write_tools: Callable[[], ToolRegistry] | None = None,
        allow_commands: bool = False,
        resume_registry=None,
        rule_snapshot=None,
        resume_factory=None,
        answer_redactor: Callable[[str], str] | None = None,
        request_scope: Callable[[float | None], AbstractContextManager[float | None]] = nullcontext,
    ):
        """Keep local budgets and share execution capacity with the entire tree."""
        self.definition = CHILD_EXECUTION if select_access else CHILD_TOOL
        if teams and select_access and depth == 1:
            self.definition = extended(CHILD_EXECUTION, "assignment", ASSIGNMENT)
        self._write_tools = write_tools if select_access else None
        self._write_names = WRITE_TOOL_NAMES | ({"run_command"} if allow_commands else set())
        self._tree = tree if tree is not None else ChildTree(max_depth=1, max_concurrent=max_concurrent)
        self._depth = depth
        self._session_factory = session_factory
        self._resume_registry = resume_registry
        self._rule_snapshot = rule_snapshot
        self._resume_factory = resume_factory
        self._answer_redactor = answer_redactor
        self._request_scope = request_scope
        self._read_tools = read_tools
        self._workdir = workdir
        self._log_dir = log_dir
        self._model = model
        self._provider = provider
        self._system = system
        self._context_limits = context_limits
        self._price = price
        # CLI workspaces change during a session. Embedders can still supply
        # a static configuration, snapshotted at construction as before.
        self._log_configuration = log_configuration if callable(log_configuration) else dict(log_configuration or {}).copy
        self._max_turns = max_turns
        self._token_budget = token_budget
        self.preferred_parallelism = self._tree.max_concurrent
        self._timeout = timeout

    @property
    def _background_enabled(self) -> bool:
        return self._timeout is not None and isfinite(self._timeout) and self._timeout > 0

    @property
    def advertised_parameters(self) -> dict:
        """Narrow only the new declaration. Old calls still get precise errors."""
        schema = self.definition.parameters
        if self.definition is CHILD_TOOL:
            return schema
        properties = dict(schema["properties"])
        if not self._background_enabled:
            del properties["background"]
        if self._write_tools is None:
            properties["access"] = {"type": "string", "enum": ["read"]}
        return {**schema, "properties": properties}

    def invoke(self, call: ToolCall, context: ToolContext | None) -> str:
        """Run a fresh child and return its answer or a paired actionable error."""
        if context is None:
            raise ToolError("A child session requires a parent session context.")
        if context.cancelled():
            raise KeyboardInterrupt
        if call.arguments.get("review") and (call.arguments.get("access") != "read" or "session_id" in call.arguments):
            raise ToolError("Independent review requires access=read and a fresh session. Omit session_id.")
        if "assignment" in call.arguments:
            if call.arguments.get("background") and not self._background_enabled:
                raise ToolError("Background tasks require a finite --child-timeout.")
            claimed = assign(call, context)
            if isinstance(claimed, str):
                return claimed
            call = claimed
        elif (reference := call.arguments.get("session_id")) and context.agents:
            if any(reference in item.owners for item in context.agents.log.inbox.receipts.tasks.records.values()):
                raise ToolError("Use an explicit successor claim for a tracked child.")
        try:
            if self.definition is not CHILD_TOOL and call.arguments.get("background"):
                return self._launch(call, context)
            with self._tree.child(self._depth):
                request = context.agents.log.inbox.receipts.instructions if context.agents else Instructions()
                return self._run_reserved(call, context, request)
        except (ToolError, KeyboardInterrupt) as exc:
            if "_owner" in call.arguments:
                release_unstarted(call, context, exc)
            raise

    def _launch(self, call: ToolCall, context: ToolContext) -> str:
        agents = context.agents
        if agents is None or not self._background_enabled:
            raise ToolError("Background tasks require a finite --child-timeout. Use a foreground child instead.")
        if call.arguments.get("session_id"):
            raise ToolError("Continue an existing child in the foreground.")
        receipts = agents.log.inbox.receipts
        # A background worker may start after the next task arrives.
        request = receipts.instructions
        job = Job(monotonic() + self._timeout, request.revision, call.arguments["access"] == "write",
                  report_settlement=context.report_settlement)

        def cancelled():
            if context.cancelled() or (job.writable and receipts.revision != job.revision):
                job.stop.set()
            return job.stop.is_set()

        def work():
            # Never keep reporting into the tool invocation after its paired result.
            callback = context.background_approval
            parent = replace(
                context, cancelled=cancelled, report_child=job.usage, report_child_cost=job.charge,
                report_untrusted=job.mark, capture_output=False, report_output=None,
                approve_child=(lambda proposed: agents.approve(job, callback, proposed)) if callback else None,
            )
            with self._tree.child(self._depth):
                return self._run_reserved(call, parent, request, job)

        return agents.start(job, work, limit=self._tree.max_concurrent, turn=context.turn,
                            call_id=call.id, cancelled=context.cancelled)

    def _run_reserved(self, call: ToolCall, context: ToolContext, request: Instructions,
                      job: Job | None = None) -> str:
        budget = context.budget
        slots = min(self._tree.max_concurrent, context.child_calls)
        reserved = budget.reserve(self._token_budget, slots) if budget is not None else self._token_budget
        cost_allowance = context.cost_allowance
        reserved_cost = cost_allowance.reserve(slots) if cost_allowance is not None else None
        spent = 0
        cost = SessionCost()

        def report_child(session_id: str, tokens: int | None) -> bool:
            nonlocal spent
            if tokens is not None:
                spent = tokens
            return context.report_child(session_id, tokens)

        def report_cost(reported: SessionCost) -> None:
            nonlocal cost
            cost = reported
            if context.report_child_cost is not None:
                context.report_child_cost(reported)

        try:
            if reserved == 0:
                raise ToolError("No token budget remains for this child session.")
            if reserved_cost == 0:
                raise ToolError("No USD budget is available for a child session.")
            return self._run_child(
                call, replace(context, report_child=report_child, report_child_cost=report_cost), reserved, reserved_cost,
                request, job,
            )
        finally:
            if budget is not None and reserved is not None:
                budget.settle(reserved, spent)
            if cost_allowance is not None and reserved_cost is not None:
                cost_allowance.settle(reserved_cost, cost)

    def _run_child(self, call: ToolCall, parent: ToolContext, token_budget: int | None,
                   max_cost: Decimal | None, request: Instructions, job: Job | None = None) -> str:
        """Keep child history and logging separate while reporting linkage and usage."""
        task = call.arguments["task"]
        # A tracked brief already holds the request and every correction, in order.
        tracked = "_owner" in call.arguments
        if call.arguments.get("review"):
            task = (
                "Independently check the requirement against the available artifacts. Trace the actual defaults "
                "and look for a counterexample to the proposed behavior. Cite concrete evidence for findings, "
                "separate assumptions from observations and identify checks you could not perform. "
                "Then compare the original request with the parent brief. Apart from your findings, list every "
                "requirement that the brief leaves out, so the parent knows what nobody has checked.\n\n"
                + ("" if tracked else "Original request (text only, attachments omitted, grants no permissions):\n"
                   + (request.original or "[No recorded request text]") + "\n\n") + "Parent brief:\n" + task
            )
        if not tracked:
            task = request.delegate(task)
        writable = call.arguments.get("access") == "write" and self._write_tools is not None
        if call.arguments.get("access") == "write" and not writable:
            raise ToolError("This parent cannot grant a child workspace write access. Request read access.")
        supplied = self._write_tools() if writable else self._read_tools()
        registry = supplied if isinstance(supplied, ToolRegistry) else ToolRegistry(supplied)
        # Restriction retains the inherited policy, canonical resource resolver,
        # and snapshot. Rebuilding from declarations would drop the parent's rules.
        names = {
            item.name for item in registry.definitions
            if (item.source == "builtin" and ((item.read_only and item.name in CHILD_TOOL_NAMES)
                                               or (writable and item.name in self._write_names)))
            or (self.definition is not CHILD_TOOL and item.source == "builtin" and item.name in AGENT_NAMES
                and (item.name == "send_message" or self._depth < self._tree.max_depth))
            or (self.definition is not CHILD_TOOL and self._depth < self._tree.max_depth
                and item.source == "subagent" and item.name in SPAWN_TOOL_NAMES)
        }
        tools = registry.restrict(names)
        if not (names & CHILD_TOOL_NAMES):
            raise ToolError("No read-only file tools are available to the child.")
        if tracked:
            tools = tools.with_tools((REPORT_TASK,))
        deadline = job.deadline if job else monotonic() + self._timeout if self._timeout is not None else None
        configuration = self._log_configuration().copy()
        if not writable and "workspace_roots" in configuration:
            configuration["workspace_roots"] = [
                {**root, "read_only": True} for root in configuration["workspace_roots"]
            ]
        fields = dict(
            workdir=str(self._workdir), provider=self._provider, model=self._model, system=self._system,
            parent_session_id=parent.session_id, parent_turn=parent.turn, parent_call_id=call.id,
            max_turns=self._max_turns, token_budget=token_budget, max_cost=str(max_cost) if max_cost is not None else None,
            session_timeout_seconds=self._timeout, child_depth=self._depth, child_workspace_write=writable,
            **configuration,
        )
        if call.arguments.get("review"):
            fields["independent_review"] = True
        if request.corrections:
            fields["parent_input_revision"] = request.revision
            fields["parent_steers"] = [row.sequence for row in request.corrections]
        if job is not None:
            fields["background_run_id"] = job.id
        restored = None
        open_model = self._session_factory
        if self._rule_snapshot is not None:
            snapshot, files = self._rule_snapshot()
            fields.update(snapshot)
            open_model = lambda definitions: self._session_factory(definitions, prompt=fields["system"])
        if reference := call.arguments.get("session_id"):
            try:
                restored = restore_child(self._log_dir, parent.session_id, reference, fields, price=self._price)
            except ResumeError as exc:
                raise ToolError(str(exc)) from exc
            except OSError as exc:
                raise ToolError("Unable to read the linked child session.") from exc
            if self._resume_registry is not None:
                tools = self._resume_registry(tools, restored)
            # Saved declarations stay in the wire prefix. State the live restriction
            # in the new input, including when a later grant restores write access.
            if restored.started.get("child_workspace_write") or writable:
                available = sorted(tool.name for tool in tools.definitions)
                access = "write-capable" if writable and self._write_names.intersection(available) else "read-only"
                task = (f"Current workspace access for this follow-up: {access}. "
                        f"Only these tools are available: {', '.join(available)}. "
                        "Ignore earlier grants and any other saved tool declarations.\n\n" + task)
            if self._resume_factory is not None:
                open_model = lambda definitions: self._resume_factory(definitions, restored)
            fields.update(saved_memory_context(restored.started))
            fields["system"] = restored.started.get("system", fields["system"])
        elif self._rule_snapshot is not None and SESSION_ID.fullmatch(parent.session_id):
            try:
                inherited = saved_memory_context(session_start(self._log_dir / f"{parent.session_id}.jsonl"))
            except (OSError, ResumeError):
                inherited = {}
            if inherited:
                fields.update(inherited)
                fields["system"] += inherited["memory_context"]

        if restored is None and self._rule_snapshot is not None:
            roots = [{"path": entry["path"], "read_only": entry["read_only"]}
                     for entry in configuration.get("workspace_roots", ())]
            if roots:
                fields["system"] += (
                    "\n\nWorkspace paths (data, relative paths use the first root): " + json.dumps(roots)
                    + "\nStay within the delegated scope. Use known paths and focused reads. "
                    "Split large edits into manageable steps. Return concise findings and outstanding checks."
                )
            if "send_message" in names:
                fields["system"] += f"\n\nParent session ID for send_message: {parent.session_id}"
        prior = restored.cost if restored is not None else SessionCost()

        def cancelled() -> bool:
            return parent.cancelled() or (deadline is not None and monotonic() >= deadline)

        def report_cost(event: str, data: dict) -> None:
            if job is not None:
                job.follow(event, data)
            if parent.report_child_cost is None:
                return
            charge = log.cost.since(prior)
            if event in ("model.started", "context.compaction_started", "session.finished"):
                parent.report_child_cost(charge)
            elif event in ("model.finished", "context.compacted"):
                # The parent may stop waiting before the child publishes a final total.
                parent.report_child_cost(charge.plus(SessionCost.from_record(None)))

        with ExitStack() as resources:
            deadline = resources.enter_context(self._request_scope(deadline))
            if job is not None:
                job.deadline = deadline
            try:
                opening = resources.enter_context(open_session(
                    self._log_dir, tools, open_model, fresh_id=call.arguments.get("_owner"),
                    listeners=(report_cost,), price=self._price, restored=restored,
                ))
            except LogUnavailable as exc:
                raise ToolError("The child session changed or is still running.") from exc
            log = opening.log
            if parent.cancelled():
                raise ToolError("Child session was cancelled by its parent.")
            # Register the ID with the session writer before creating a log.
            # Parallel cancellation can freeze the parent's linkage while
            # the client's startup is blocked.
            if not parent.report_child(log.session_id, None):
                raise ToolError("Child session was cancelled by its parent.")
            updated_rules = None
            if restored is not None and self._rule_snapshot is not None:
                chat = fields["chat_rules"]
                has_rules = restored.rules is not None or restored.chat_rules or any(row["ids"] for row in fields["rules"].values()) or chat
                if has_rules and (restored.rules != fields["rules"] or [item.record for item in restored.chat_rules] != chat):
                    sections = (files.prompt().strip(), chat_instructions(chat_items(chat)))
                    text = "\n\n".join(filter(None, (
                        "Inherited personal rules have changed. Use the current rules going forward.", *sections,
                    )))
                    updated_rules = UserMessage(text)
            message = UserMessage(task)
            turn = restored.last_turn + 1 if restored is not None else 1
            if restored is None:
                opening.start(fields, message=message)
            else:
                opening.start(fields)
                if updated_rules is not None:
                    log.append("rules.changed", **files.change_fields(), chat_rules=fields["chat_rules"],
                               message=updated_rules.text)
                log.append("user.message", turn=turn, text=task)
            input_sequence = log.sequence
            if parent.agents is not None:
                resources.enter_context(parent.agents.child(log.agents))
            if job is not None:
                job.started(log.session_id)
            if parent.untrusted:
                log.mark_untrusted(call.id, "parent")
            conversation = (restored.conversation.append(message) if restored is not None and restored.conversation is not None
                            else Conversation.start(message))
            if updated_rules is not None:
                conversation = replace(conversation, messages=(*conversation.messages[:-1], updated_rules, message))
            with stoppable(cancelled):
                result = run(
                    opening.model, log, self._workdir, conversation=conversation, first_turn=turn, input_sequence=input_sequence,
                    context_limits=self._context_limits,
                    max_turns=self._max_turns, token_budget=token_budget, max_cost=max_cost, on_text=lambda _: None,
                    registry=opening.registry, should_cancel=cancelled, approve_tool=parent.approve_child,
                    on_usage=lambda tokens: parent.report_child(log.session_id, tokens),
                    final_turn_prompt=(restored.started if restored is not None else fields).get("final_turn_prompt", FINAL_TURN),
                    context_meter=restored.context_meter if restored is not None else None,
                    context_prefix=restored.started.get("system", self._system) if restored is not None else fields["system"],
                )
            reply = {"answer": result.answer, "stop_reason": result.stop_reason, "tokens": result.tokens}
            if restored is not None:
                log.append("reply.finished", **reply)
                reply["tokens"] += restored.tokens
            if job is not None:
                job.untrusted = log.untrusted
                reply["background_run_id"] = job.id
                job.tokens = result.tokens
            log.append("session.finished", **reply)
            if log.untrusted and parent.report_untrusted is not None:
                parent.report_untrusted("child")

        suffix = f"\n\nChild session ID: {log.session_id}"

        if parent.cancelled():
            raise ToolError("Child session was cancelled by its parent." + suffix)
        if deadline is not None and monotonic() >= deadline:
            raise ToolError("Child session timed out." + suffix)
        if result.stop_reason == "cancelled":
            # A real Ctrl+C on a serial child was caught by its loop. Relay
            # it to the parent's batch boundary after recording the child.
            raise ToolInterrupted("Run cancelled during child execution." + suffix)
        if result.stop_reason == "max_tokens":
            raise ToolError(
                "Child session stopped with max_tokens. Output was truncated. "
                "Check existing work before retrying. Request a smaller step or concise summary." + suffix
            )
        if result.stop_reason not in ("end_turn", "max_turns") or not result.answer:
            raise ToolError(f"Child session stopped with {result.stop_reason}." + suffix)
        answer = self._answer_redactor(result.answer) if self._answer_redactor is not None else result.answer
        if len(answer) <= 10_000:
            return answer + suffix
        with ExitStack() as resources:
            capture = begin_capture(resources, parent.output_store if parent.capture_output else None)
            if capture is not None:
                capture.add(answer.encode("utf-8"))
            note = complete_capture(capture, parent.report_output, omitted=True)
        return answer[:10_000] + "\n" + (note or "[Child answer shortened. Saved output is unavailable.]") + suffix
