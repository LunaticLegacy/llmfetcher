from __future__ import annotations

import unittest

from llmfetcher.context_handlers import ContextBlock, ContextComposer, ContextPosition, ContextSnapshot
from llmfetcher.context_handlers.linear import ContextHandlerLinear
from llmfetcher.llm_types import (
    AssistantContextItem,
    AssistantTurnInput,
    LLMBackendConfig,
    TokenUsage,
    ToolCallInput,
    ToolResultInput,
)
from llmfetcher.multimodal import UserMessage


class _Compactor:
    @property
    def default_backend_config(self) -> LLMBackendConfig:
        return LLMBackendConfig(name="test", provider="test", model="test")


class _Provider:
    def __init__(
        self,
        provider_id: str = "workspace",
        position: ContextPosition = ContextPosition.PERSISTENT,
        priority: int = 0,
        content: str = "<workspace>stable</workspace>",
    ) -> None:
        self.provider_id = provider_id
        self.position = position
        self.priority = priority
        self.content = content

    @property
    def source_id(self) -> str:
        return self.provider_id

    def build_blocks(self, snapshot: ContextSnapshot):
        return [ContextBlock(
            role="user", content=self.content,
            source=self.provider_id, priority=self.priority, persistent=True,
            position=self.position,
        )]


class ContextComposerTests(unittest.TestCase):
    def test_orders_blocks_and_skips_disabled_or_empty(self) -> None:
        composer = ContextComposer(())

        class Provider:
            provider_id = "test"
            source_id = "test"

            def build_blocks(self, snapshot):
                return [
                    ContextBlock("user", "late", "test", priority=20),
                    ContextBlock("user", "", "test", priority=1),
                    ContextBlock("user", "disabled", "test", enabled=False),
                    ContextBlock("user", "early", "test", priority=1),
                ]

        composer.register(Provider())
        blocks = composer.blocks(ContextSnapshot(handler=None))
        self.assertEqual([block.content for block in blocks], ["early", "late"])

    def test_provider_injection_is_rendered_without_becoming_history(self) -> None:
        handler = ContextHandlerLinear(_Compactor())
        handler.add_user_message("hello")

        messages = ContextComposer((handler, _Provider())).compose(
            snapshot=ContextSnapshot(handler=handler),
            system_prompt="system",
        )

        self.assertEqual(
            [(message.role, message.content) for message in messages],
            [
                ("system", "system"),
                ("user", "<workspace>stable</workspace>"),
                ("user", "hello"),
            ],
        )
        self.assertEqual([item.content for item in handler.messages], ["hello"])

    def test_handler_is_a_source_and_composer_controls_position(self) -> None:
        handler = ContextHandlerLinear(_Compactor())
        handler.add_user_message("hello")
        composer = ContextComposer((handler, _Provider()))
        messages = composer.compose(
            snapshot=ContextSnapshot(handler=handler), system_prompt="system"
        )
        self.assertEqual(
            [message.content for message in messages],
            ["system", "<workspace>stable</workspace>", "hello"],
        )
        self.assertEqual(
            [block.position for block in composer.blocks(ContextSnapshot(handler=handler))],
            [ContextPosition.PERSISTENT, ContextPosition.CURRENT_INPUT],
        )

    def test_tool_result_limit_keeps_newest_results_and_pairs_calls(self) -> None:
        handler = ContextHandlerLinear(_Compactor())
        handler.add_user_message("run tools")
        for index in range(3):
            handler.add_assistant_message(
                AssistantTurnInput(
                    content="",
                    reasoning="",
                    tool_calls=(ToolCallInput(
                        call_id=f"call_{index}",
                        name=f"tool_{index}",
                        arguments={},
                    ),),
                    usage=TokenUsage(),
                    model_duration_ms=None,
                    round_duration_ms=None,
                    created_at=None,
                ),
                (ToolResultInput(
                    call_id=f"call_{index}",
                    tool_name=f"tool_{index}",
                    output=f"complete-{index}",
                    images=(),
                    ok=True,
                    duration_ms=1,
                    created_at=None,
                ),),
            )
        handler.tool_result_context_limit = 1
        messages = ContextComposer((handler,)).compose(
            snapshot=ContextSnapshot(handler=handler),
        )
        results = [message for message in messages if message.role == "tool"]
        self.assertEqual([message.tool_call_id for message in results], ["call_0", "call_1", "call_2"])
        self.assertIn("omitted", results[0].content or "")
        self.assertIn("omitted", results[1].content or "")
        self.assertEqual(results[2].content, "complete-2")
        first_tool_turn = next(
            item for item in handler.messages
            if isinstance(item, AssistantContextItem) and item.tool_calls
        )
        result_id = first_tool_turn.tool_calls[0].result_id
        assert result_id is not None
        self.assertEqual(handler.resolve_tool_result(result_id).output, "complete-0")

    def test_describe_matches_tool_result_limit_projection(self) -> None:
        handler = ContextHandlerLinear(_Compactor())
        handler.add_user_message("run tools")
        for index in range(2):
            handler.add_assistant_message(
                AssistantTurnInput(
                    content="",
                    reasoning="",
                    tool_calls=(ToolCallInput(call_id=f"call_{index}", name="shell", arguments={}),),
                    usage=TokenUsage(),
                    model_duration_ms=None,
                    round_duration_ms=None,
                    created_at=None,
                ),
                (ToolResultInput(
                    call_id=f"call_{index}", tool_name="shell", output=f"complete-{index}",
                    images=(), ok=True, duration_ms=1, created_at=None,
                ),),
            )
        handler.tool_result_context_limit = 1
        rows = ContextComposer((handler,)).describe(
            snapshot=ContextSnapshot(handler=handler),
        )
        tool_rows = [row for row in rows if row["type"] == "tool"]
        self.assertEqual(len(tool_rows), 2)
        self.assertTrue(tool_rows[0]["truncated"])
        self.assertGreater(tool_rows[0]["length"], 0)
        self.assertNotEqual(tool_rows[0]["length"], len("complete-0"))
        self.assertFalse(tool_rows[1].get("truncated", False))

    def test_priority_precedes_position(self) -> None:
        handler = ContextHandlerLinear(_Compactor())
        composer = ContextComposer((
            handler,
            _Provider("late", ContextPosition.CUSTOM, priority=20, content="late"),
            _Provider("early", ContextPosition.CUSTOM, priority=10, content="early"),
            _Provider("worktree", ContextPosition.WORKTREE, priority=0, content="worktree"),
        ))
        messages = composer.compose(snapshot=ContextSnapshot(handler=handler))
        self.assertEqual(
            [message.content for message in messages],
            ["worktree", "early", "late"],
        )

    def test_source_priority_overrides_position_and_missing_sources_are_ignored(self) -> None:
        handler = ContextHandlerLinear(_Compactor())
        composer = ContextComposer(
            (
                handler,
                _Provider("workspace", ContextPosition.PERSISTENT, content="workspace"),
                _Provider("notes", ContextPosition.CUSTOM, content="notes"),
            ),
            priority_overrides={"notes": -5, "uninstalled.plugin": 1},
        )
        messages = composer.compose(
            snapshot=ContextSnapshot(handler=handler),
            system_prompt="system",
        )
        self.assertEqual(
            [message.content for message in messages],
            ["system", "notes", "workspace"],
        )

    def test_unlisted_source_takes_the_slot_after_the_saved_order(self) -> None:
        handler = ContextHandlerLinear(_Compactor())
        composer = ContextComposer(
            (
                handler,
                _Provider("angelus.notes", ContextPosition.CUSTOM, content="notes"),
                _Provider("linear.current_input", ContextPosition.CURRENT_INPUT, content="input"),
            ),
            priority_overrides={"angelus.notes": 10, "angelus.workspace": 20},
        )
        snapshot = ContextSnapshot(handler=handler)
        self.assertEqual(
            [message.content for message in composer.compose(snapshot=snapshot, system_prompt="system")],
            ["system", "notes", "input"],
        )
        row = next(
            row for row in composer.describe(snapshot=snapshot, system_prompt="system")
            if row["source"] == "linear.current_input"
        )
        self.assertEqual(row["priority"], 30)
        self.assertTrue(row["unlisted"])

    def test_empty_table_keeps_slot_order(self) -> None:
        handler = ContextHandlerLinear(_Compactor())
        composer = ContextComposer((
            handler,
            _Provider("custom", ContextPosition.CUSTOM, content="custom"),
            _Provider("persistent", ContextPosition.PERSISTENT, content="persistent"),
        ))
        self.assertEqual(
            [message.content for message in composer.compose(snapshot=ContextSnapshot(handler=handler))],
            ["persistent", "custom"],
        )

    def test_answered_user_turn_stays_ahead_of_its_assistant_reply(self) -> None:
        handler = ContextHandlerLinear(_Compactor())
        handler.add_user_message("start")
        handler.add_assistant_message(
            AssistantTurnInput(
                content="first step",
                reasoning="",
                tool_calls=(ToolCallInput(
                    call_id="call_1",
                    name="file_list",
                    arguments={},
                ),),
                usage=TokenUsage(),
                model_duration_ms=None,
                round_duration_ms=None,
                created_at=None,
            ),
            (ToolResultInput(
                call_id="call_1",
                tool_name="file_list",
                output="done",
                images=(),
                ok=True,
                duration_ms=1,
                created_at=None,
            ),),
        )
        composer = ContextComposer(
            (handler,),
            priority_overrides={
                "linear.previous": 50,
                "linear.last_round": 60,
                "linear.current_input": 70,
            },
        )

        messages = composer.compose(
            snapshot=ContextSnapshot(handler=handler),
            system_prompt="system",
        )

        self.assertEqual(
            [(message.role, message.content) for message in messages],
            [
                ("system", "system"),
                ("user", "start"),
                ("assistant", "first step"),
                ("tool", "done"),
            ],
        )
        rows = composer.describe(
            snapshot=ContextSnapshot(handler=handler),
            system_prompt="system",
        )
        self.assertEqual(
            [row["source"] for row in rows],
            [
                "system_prompt",
                "linear.previous",
                "linear.last_round",
                "linear.last_round",
            ],
        )

    def test_answered_turns_stay_chronological_across_rounds(self) -> None:
        handler = ContextHandlerLinear(_Compactor())
        for index in range(2):
            handler.add_user_message(f"user {index}")
            handler.add_assistant_message(AssistantTurnInput(
                content=f"answer {index}",
                reasoning="",
                tool_calls=(),
                usage=TokenUsage(),
                model_duration_ms=None,
                round_duration_ms=None,
                created_at=None,
            ))
        composer = ContextComposer(
            (handler,),
            priority_overrides={
                "linear.previous": 50,
                "linear.last_round": 60,
                "linear.current_input": 70,
            },
        )

        messages = composer.compose(
            snapshot=ContextSnapshot(handler=handler),
            system_prompt="system",
        )

        self.assertEqual(
            [message.content for message in messages],
            ["system", "user 0", "answer 0", "user 1", "answer 1"],
        )

    def test_new_trailing_user_turn_is_the_current_input(self) -> None:
        handler = ContextHandlerLinear(_Compactor())
        handler.add_user_message("answered")
        handler.add_assistant_message(AssistantTurnInput(
            content="reply",
            reasoning="",
            tool_calls=(),
            usage=TokenUsage(),
            model_duration_ms=None,
            round_duration_ms=None,
            created_at=None,
        ))
        handler.add_user_message("newest turn")
        composer = ContextComposer(
            (handler,),
            priority_overrides={
                "linear.previous": 50,
                "linear.last_round": 60,
                "linear.current_input": 70,
            },
        )

        messages = composer.compose(
            snapshot=ContextSnapshot(handler=handler),
            system_prompt="system",
        )

        self.assertEqual(
            [message.content for message in messages],
            ["system", "answered", "reply", "newest turn"],
        )

    def test_image_only_turn_is_not_filtered(self) -> None:
        ref = {"attachment_id": "a" * 64, "media_type": "image/png", "detail": "auto"}
        handler = ContextHandlerLinear(_Compactor())
        handler.add_user_message(UserMessage("", [ref]))
        composer = ContextComposer((handler,))
        messages = composer.compose(snapshot=ContextSnapshot(handler=handler))
        self.assertEqual([message.images for message in messages], [[ref]])
        self.assertEqual(
            [row["source"] for row in composer.describe(snapshot=ContextSnapshot(handler=handler))],
            ["linear.current_input"],
        )

    def test_tool_image_only_result_is_not_filtered(self) -> None:
        ref = {"attachment_id": "b" * 64, "media_type": "image/png", "detail": "high"}
        handler = ContextHandlerLinear(_Compactor())
        handler.add_user_message("inspect")
        handler.add_assistant_message(
            AssistantTurnInput(
                content="",
                reasoning="",
                tool_calls=(ToolCallInput(call_id="call_image", name="view_image", arguments={}),),
                usage=TokenUsage(),
                model_duration_ms=None,
                round_duration_ms=None,
                created_at=None,
            ),
            (ToolResultInput(
                call_id="call_image",
                tool_name="view_image",
                output="",
                images=(ref,),
                ok=True,
                duration_ms=1,
                created_at=None,
            ),),
        )
        composer = ContextComposer((handler,))
        messages = composer.compose(snapshot=ContextSnapshot(handler=handler))
        tool_message = next(message for message in messages if message.role == "tool")
        self.assertEqual(tool_message.content, "")
        self.assertEqual(tool_message.images, [ref])

    def test_compacted_window_still_declares_current_input(self) -> None:
        handler = ContextHandlerLinear(_Compactor())
        handler.add_assistant_message(AssistantTurnInput(
            content="finished",
            reasoning="",
            tool_calls=(),
            usage=TokenUsage(),
            model_duration_ms=None,
            round_duration_ms=None,
            created_at=None,
        ))
        composer = ContextComposer(
            (handler, _Provider("angelus.workspace", ContextPosition.PERSISTENT, content="workspace")),
            priority_overrides={
                "angelus.workspace": 10,
                "linear.previous": 50,
                "linear.last_round": 60,
                "linear.current_input": 70,
            },
        )
        snapshot = ContextSnapshot(handler=handler)
        self.assertEqual(
            [spec.source for spec in composer.catalog(snapshot)],
            ["linear.previous", "linear.last_round", "linear.current_input"],
        )

        handler.add_user_message("newest turn")
        rows = composer.describe(snapshot=snapshot, system_prompt="system")
        self.assertEqual([row["source"] for row in rows][-1], "linear.current_input")


if __name__ == "__main__":
    unittest.main()
