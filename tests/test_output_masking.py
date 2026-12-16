import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from bench.compaction.fixture_cases import generate
from wippen.core.context import ContextLimits, ContextPolicy, InputCount, PreparedTurn
from wippen.core.events import EventLog
from wippen.core.loop import ModelSession, run
from wippen.core.attachments import ImageBlock, TextBlock
from wippen.core.messages import (
    FINAL_TURN, AssistantMessage, MediaRejected, ModelReply, NativeContent, ToolCall, ToolMessage, ToolResult,
    message_record, replace_tool_media, result_record,
)
from wippen.core.saved_outputs import SavedOutput
from wippen.core.output_masking import MASK_NOTICE, apply_masks, mask_context, select_masks
from wippen.core.sessions import restore
from wippen.core.tool_registry import ToolRegistry
from wippen.providers.openai_responses import ResponsesSession


class MaskingTests(TestCase):
    def test_old_outputs_are_replaced_in_one_batch_and_replay_skips_summary(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "cache.jsonl"
            data, _ = generate("cache", archive=root / "cache.outputs")
            rows = [json.loads(line) for line in data.splitlines()]
            start = rows[0]["data"]
            cut = max(index for index, row in enumerate(rows) if row["event"] == "turn.finished")
            path.write_bytes(b"\n".join(data.splitlines()[:cut + 1]) + b"\n")
            state = restore(path, start)
            before = state.conversation
            masks = select_masks(before, 0)
            self.assertTrue(masks)
            selected = masks[0].message_index
            messages = list(before.messages)
            for name in ("update_todos", "ask_user", "use_skill"):
                original = before.messages[selected - 1]
                messages[selected - 1] = replace(original, calls=(replace(original.calls[0], name=name),))
                protected = select_masks(replace(before, messages=tuple(messages)), 0)
                self.assertTrue(protected)
                self.assertNotIn(selected, {mask.message_index for mask in protected})
            after = apply_masks(before, masks)
            self.assertIs(after.messages[-1], before.messages[-1])
            self.assertEqual(select_masks(after, 0), ())
            self.assertEqual(sum(isinstance(message, ToolMessage) for message in before.messages),
                             sum(isinstance(message, ToolMessage) for message in after.messages))

            class NoSummary(ModelSession):
                def maskable_suffix(self, conversation):
                    return 0

                def prepare_handoff(self, conversation):
                    raise AssertionError("Masking should bring the window below the summary threshold")

                def prepare(self, conversation, *, allow_tools):
                    return PreparedTurn(512, None, lambda *_: ModelReply(
                        AssistantMessage("Continued"), "end_turn", "end_turn", {}, 1,
                    ))

            with EventLog.reopen(path, state.session_id, state.sequence, state.read_size, version=state.version) as log:
                result = run(NoSummary(), log, root, conversation=before, first_turn=state.last_turn + 1,
                             context_limits=ContextLimits(64_000), on_text=lambda _: None,
                             max_turns=None, token_budget=None, registry=ToolRegistry(()))
            restored = restore(path, start)
            self.assertEqual(restored.conversation, result.conversation)
            self.assertEqual(restored.version, 5)
            self.assertTrue(restored.untrusted)

    def test_a_rejection_after_masking_keeps_the_logged_window(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "cache.jsonl"
            data, _ = generate("cache", archive=root / "cache.outputs")
            rows = [json.loads(line) for line in data.splitlines()]
            start = rows[0]["data"]
            cut = max(index for index, row in enumerate(rows) if row["event"] == "turn.finished")
            path.write_bytes(b"\n".join(data.splitlines()[:cut + 1]) + b"\n")
            state = restore(path, start)

            class Rejecting(ModelSession):
                rejected = False

                def maskable_suffix(self, conversation):
                    return 0

                def prepare(self, conversation, *, allow_tools):
                    def count():
                        if not Rejecting.rejected:
                            # The forced count after the mask refuses an attachment the
                            # loop cannot attribute, so the reply stops with an error.
                            Rejecting.rejected = True
                            raise MediaRejected("Rejected.", message_index=0, block_index=0, call_id=None)
                        return InputCount(1_000)

                    return PreparedTurn(512, count, lambda *_: ModelReply(
                        AssistantMessage("Continued"), "end_turn", "end_turn", {}, 1,
                    ))

            options = dict(context_limits=ContextLimits(64_000), on_text=lambda _: None, max_turns=None,
                           token_budget=None, registry=ToolRegistry(()), context_policy=ContextPolicy(compact_after_turn=0))
            with EventLog.reopen(path, state.session_id, state.sequence, state.read_size, version=state.version) as log:
                stopped = run(Rejecting(), log, root, conversation=state.conversation, first_turn=state.last_turn + 1,
                              **options)
                self.assertEqual(stopped.stop_reason, "error")
                self.assertEqual(restore(path, start).conversation, stopped.conversation)
                retried = run(Rejecting(), log, root, conversation=stopped.conversation,
                              first_turn=stopped.last_turn + 1, **options)
            events = [json.loads(line)["event"] for line in path.read_bytes().splitlines()]
            self.assertEqual(events.count("context.outputs_masked"), 1)
            self.assertEqual(restore(path, start).conversation, retried.conversation)

    def test_a_crash_after_a_mask_keeps_it_after_a_media_replacement(self):
        # A media replacement selects the older one-shot recovery boundary.
        # A later mask must move that boundary too, or a crash drops it.
        started = {"workdir": "/work", "provider": "openai", "preset": None, "model": "m", "system": "s",
                   "tools": [], "final_turn_prompt": FINAL_TURN}
        shot = ToolResult.from_blocks("shot", (TextBlock("screen"), ImageBlock(b"\x89PNG fixture", "image/png")))
        saved = SavedOutput("0" * 32, 4_000, "0" * 64, False)
        with TemporaryDirectory() as directory, EventLog(Path(directory)) as log:
            log.append("session.started", task="Check the build.", **started)
            for turn, call, result in ((1, ToolCall("shot", "screenshot", {}), shot),
                                       (2, ToolCall("build", "run_command", {"command": "make"}),
                                        ToolResult("build", "x" * 4_000, saved_output=saved))):
                log.append("turn.started", turn=turn, allow_tools=True)
                if turn == 2:
                    log.append("tool.result_replaced", turn=2, tool_sequence=log.sequence - 2,
                               result=result_record(replace_tool_media(shot, 1), log.attachments))
                log.append("model.finished", message=message_record(AssistantMessage("", (call,))), tokens=1)
                log.append("tool.started", turn=turn, call_id=call.id, name=call.name, arguments=call.arguments)
                log.append("tool.finished", turn=turn, status="completed", **result_record(result, log.attachments))
                log.append("turn.finished", turn=turn)
            log.append("turn.started", turn=3, allow_tools=True)
            log.append("context.outputs_masked", turn=3, masks=[{
                "message_index": 4, "result_index": 0, "call_id": "build", "text": "[Older tool output from run_command]",
            }], messages_changed=1, input_tokens_before=1_400, input_tokens_after=20)
            restored = restore(log.path, started).conversation
        self.assertEqual(restored.messages[2].results[0].text, replace_tool_media(shot, 1).text)
        self.assertEqual(restored.messages[4].results[0].text, "[Older tool output from run_command]")

    def test_outputs_whose_archive_is_missing_or_changed_are_not_masked(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "cache.jsonl"
            data, _ = generate("cache", archive=root / "cache.outputs")
            rows = [json.loads(line) for line in data.splitlines()]
            cut = max(index for index, row in enumerate(rows) if row["event"] == "turn.finished")
            path.write_bytes(b"\n".join(data.splitlines()[:cut + 1]) + b"\n")
            state = restore(path, rows[0]["data"])
            before = state.conversation
            selected = select_masks(before, 0)
            self.assertGreater(len(selected), 2)
            result = lambda mask: before.messages[mask.message_index].results[mask.result_index]
            missing, changed = (result(mask) for mask in selected[:2])
            (root / "cache.outputs" / missing.saved_output.id).unlink()
            with (root / "cache.outputs" / changed.saved_output.id).open("ab") as archive:
                archive.write(b"appended")
            with EventLog.reopen(path, state.session_id, state.sequence, state.read_size, version=state.version) as log:
                after = mask_context(before, log, start=0, turn=state.last_turn + 1, estimate=lambda _: 0)
            masked = {result.call_id for message in after.messages if isinstance(message, ToolMessage)
                      for result in message.results if result.text.startswith(MASK_NOTICE)}
            self.assertTrue(masked)
            self.assertFalse(masked & {missing.call_id, changed.call_id})
            self.assertEqual(restore(path, rows[0]["data"]).conversation, after)

    def test_responses_keeps_checkpoint_and_reasoning_prefix(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "parser.jsonl"
            data, manifest = generate("parser")
            path.write_bytes(data)
            state = restore(path, json.loads(data.splitlines()[0])["data"],
                            through_sequence=manifest["cuts"][0]["sequence"])
        session = ResponsesSession(object(), "synthetic", "", tools=())
        self.assertIsNone(session.maskable_suffix(state.conversation))
        checkpoint = NativeContent("openai", ({"type": "compaction", "encrypted_content": "opaque"},))
        conversation = replace(state.conversation, checkpoint=checkpoint)
        self.assertEqual(session.maskable_suffix(conversation), 0)
        thought = AssistantMessage("", native=NativeContent(
            "openai", ({"type": "reasoning", "encrypted_content": "opaque thought"},),
        ))
        self.assertEqual(session.maskable_suffix(conversation.append(thought)), len(conversation.messages) + 1)
        self.assertIs(conversation.checkpoint, checkpoint)
