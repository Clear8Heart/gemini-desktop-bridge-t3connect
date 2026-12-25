"""Unit tests for bridge/api_formats.py (API Bridge 0.3 compatibility layer)."""

from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path

import acp_context
import api_formats

# Minimal valid 1x1 PNG bytes encoded as base64.
PNG_1X1_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
PNG_DATA_URL = f"data:image/png;base64,{PNG_1X1_B64}"
JPG_DATA_URL = f"data:image/jpg;base64,{PNG_1X1_B64}"


def _parse_sse(frames: list[bytes]) -> list[dict[str, object]]:
    parsed: list[dict[str, object]] = []
    for frame in frames:
        assert isinstance(frame, bytes)
        text = frame.decode("utf-8")
        assert text.endswith("\n\n"), f"SSE frame missing trailing blank line: {text!r}"
        event_name = None
        event_id = None
        data_lines: list[str] = []
        for line in text[:-2].split("\n"):
            if line.startswith("event: "):
                event_name = line[len("event: "):]
            elif line.startswith("id: "):
                event_id = line[len("id: "):]
            elif line.startswith("data: "):
                data_lines.append(line[len("data: "):])
        raw_data = "\n".join(data_lines)
        data = raw_data if raw_data == "[DONE]" else json.loads(raw_data)
        parsed.append({"id": event_id, "event": event_name, "data": data})
    return parsed


class NormalizeRoutingAndOptionsTest(unittest.TestCase):
    def test_chat_completions_basic_and_model_node(self) -> None:
        out = api_formats.normalize(
            "/v1/chat/completions",
            {
                "model": "gemini-neon@lamac",
                "mode": "task",
                "reasoning_effort": "high",
                "user": "alice",
                "messages": [{"role": "user", "content": "Hello"}],
            },
        )
        self.assertEqual(out["model"], "gemini-neon")
        self.assertEqual(out["environment"], "lamac")
        self.assertEqual(out["effort"], "high")
        # Independent requests must never be merged by OpenAI `user`.
        self.assertIsNone(out["session_id"])
        self.assertEqual(out["parts"], [{"type": "text", "text": "Hello"}])

    def test_environment_conflict_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "Conflicting environment"):
            api_formats.normalize(
                "/v1/turns",
                {
                    "model": "gemini-neon@lamac",
                    "environment": "deemac",
                    "messages": [{"role": "user", "content": "ping"}],
                },
            )
        # Matching model@node and environment is accepted.
        out = api_formats.normalize(
            "/v1/turns",
            {
                "model": "gemini-neon@lamac",
                "environment": "lamac",
                "messages": [{"role": "user", "content": "ping"}],
            },
        )
        self.assertEqual(out["model"], "gemini-neon")
        self.assertEqual(out["environment"], "lamac")

    def test_chat_mode_and_chat_aliases_rejected(self) -> None:
        for body in (
            {"model": "gemini-neon", "mode": "chat", "messages": [{"role": "user", "content": "hi"}]},
            {"model": "gemini-neon-chat", "messages": [{"role": "user", "content": "hi"}]},
            {"model": "gemini-chat@lamac", "messages": [{"role": "user", "content": "hi"}]},
            {"model": "chat", "messages": [{"role": "user", "content": "hi"}]},
        ):
            with self.subTest(body=body):
                with self.assertRaises(ValueError):
                    api_formats.normalize("/v1/chat/completions", body)

    def test_effort_validation_and_conflicts(self) -> None:
        for effort in ("auto", "low", "medium", "high", "max"):
            out = api_formats.normalize(
                "/v1/responses",
                {"model": "gemini-carbon", "reasoning": {"effort": effort}, "input": "test"},
            )
            self.assertEqual(out["effort"], effort)

        with self.assertRaisesRegex(ValueError, "auto, low, medium, high, max"):
            api_formats.normalize(
                "/v1/chat/completions",
                {
                    "model": "gemini-neon",
                    "reasoning_effort": "extreme",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )

        with self.assertRaisesRegex(ValueError, "Conflicting effort"):
            api_formats.normalize(
                "/v1/turns",
                {
                    "model": "gemini-neon",
                    "reasoning_effort": "low",
                    "effort": "high",
                    "input": "hi",
                },
            )

    def test_client_tools_and_unsupported_options_rejected(self) -> None:
        rejected_payloads = [
            {"model": "gemini-neon", "tools": [{"type": "function", "function": {"name": "ls"}}], "messages": [{"role": "user", "content": "hi"}]},
            {"model": "gemini-neon", "functions": [{"name": "ls"}], "messages": [{"role": "user", "content": "hi"}]},
            {"model": "gemini-neon", "tool_choice": "required", "messages": [{"role": "user", "content": "hi"}]},
            {"model": "gemini-neon", "parallel_tool_calls": True, "messages": [{"role": "user", "content": "hi"}]},
            {"model": "gemini-neon", "n": 2, "messages": [{"role": "user", "content": "hi"}]},
            {"model": "gemini-neon", "n": True, "messages": [{"role": "user", "content": "hi"}]},
            {"model": "gemini-neon", "logprobs": True, "messages": [{"role": "user", "content": "hi"}]},
            {"model": "gemini-neon", "response_format": {"type": "json_object"}, "messages": [{"role": "user", "content": "hi"}]},
            {"model": "gemini-neon", "modalities": ["text", "audio"], "messages": [{"role": "user", "content": "hi"}]},
            {"model": "gemini-neon", "messages": [{"role": "tool", "content": "ok", "tool_call_id": "1"}]},
            {"model": "gemini-neon", "messages": [{"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]}]},
        ]
        for body in rejected_payloads:
            with self.subTest(body=body):
                with self.assertRaises(ValueError):
                    api_formats.normalize("/v1/chat/completions", body)

        # Explicitly disabled tools (`tools: []`, `tool_choice: "none"`) are allowed.
        out = api_formats.normalize(
            "/v1/chat/completions",
            {
                "model": "gemini-neon",
                "tools": [],
                "tool_choice": "none",
                "n": 1,
                "messages": [{"role": "user", "content": "ok"}],
            },
        )
        self.assertEqual(out["parts"], [{"type": "text", "text": "ok"}])

    def test_anthropic_and_responses_unsupported_options_rejected(self) -> None:
        with self.assertRaises(ValueError):
            api_formats.normalize(
                "/v1/messages",
                {
                    "model": "gemini-neon",
                    "thinking": {"type": "enabled", "budget_tokens": 1024},
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
        with self.assertRaises(ValueError):
            api_formats.normalize(
                "/v1/messages",
                {
                    "model": "gemini-neon",
                    "messages": [
                        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "1", "content": "x"}]}
                    ],
                },
            )
        with self.assertRaises(ValueError):
            api_formats.normalize(
                "/v1/responses",
                {
                    "model": "gemini-neon",
                    "background": True,
                    "input": "hi",
                },
            )
        with self.assertRaises(ValueError):
            api_formats.normalize(
                "/v1/responses",
                {
                    "model": "gemini-neon",
                    "text": {"format": {"type": "json_schema"}},
                    "input": "hi",
                },
            )

    def test_invalid_path_or_body(self) -> None:
        with self.assertRaises(ValueError):
            api_formats.normalize("/v1/unknown", {"input": "hi"})
        with self.assertRaises(ValueError):
            api_formats.normalize("/v1/turns", "not-a-dict")  # type: ignore[arg-type]


class MultiTurnAndSessionContinuationTest(unittest.TestCase):
    def test_new_session_preserves_multiturn_context_and_system(self) -> None:
        out = api_formats.normalize(
            "/v1/chat/completions",
            {
                "model": "gemini-neon",
                "messages": [
                    {"role": "system", "content": "Answer concisely."},
                    {"role": "user", "content": "First question"},
                    {"role": "assistant", "content": "First answer"},
                    {"role": "user", "content": "Second question"},
                ],
            },
        )
        self.assertIsNone(out["session_id"])
        self.assertEqual(len(out["parts"]), 1)
        text = out["parts"][0]["text"]
        self.assertIn("[System Instructions]\nAnswer concisely.", text)
        self.assertIn("[User]\nFirst question", text)
        self.assertIn("[Assistant]\nFirst answer", text)
        self.assertIn("[User]\nSecond question", text)

    def test_explicit_session_takes_only_new_input(self) -> None:
        out = api_formats.normalize(
            "/v1/chat/completions",
            {
                "model": "gemini-neon",
                "session_id": "sess-001",
                "messages": [
                    {"role": "system", "content": "Old system"},
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "Old question"},
                            {"type": "image_url", "image_url": {"url": PNG_DATA_URL}},
                        ],
                    },
                    {"role": "assistant", "content": "Old answer"},
                    {"role": "user", "content": "Only this new prompt"},
                ],
            },
        )
        self.assertEqual(out["session_id"], "sess-001")
        self.assertEqual(out["parts"], [{"type": "text", "text": "Only this new prompt"}])

    def test_responses_previous_response_id_takes_only_new_input(self) -> None:
        out = api_formats.normalize(
            "/v1/responses",
            {
                "model": "gemini-neon",
                "previous_response_id": "resp_prev",
                "instructions": "Keep it short",
                "input": [
                    {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Old"}]},
                    {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Old reply"}]},
                    {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "Follow-up"},
                            {"type": "input_image", "image_url": PNG_DATA_URL},
                        ],
                    },
                ],
            },
        )
        self.assertEqual(out["session_id"], "resp_prev")
        self.assertEqual(
            out["parts"],
            [
                {"type": "text", "text": "Follow-up"},
                {"type": "image", "mimeType": "image/png", "data": PNG_1X1_B64},
            ],
        )

    def test_session_continuation_without_new_user_turn_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "new user message"):
            api_formats.normalize(
                "/v1/messages",
                {
                    "model": "gemini-neon",
                    "session_id": "sess-002",
                    "messages": [
                        {"role": "user", "content": "hi"},
                        {"role": "assistant", "content": "hello"},
                    ],
                },
            )


class ImagesAndAttachmentsTest(unittest.TestCase):
    def test_chat_image_data_url_and_jpg_alias(self) -> None:
        out = api_formats.normalize(
            "/v1/chat/completions",
            {
                "model": "gemini-helium",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "Describe this"},
                            {"type": "image_url", "image_url": {"url": JPG_DATA_URL}},
                        ],
                    }
                ],
            },
        )
        self.assertEqual(
            out["parts"],
            [
                {"type": "text", "text": "Describe this"},
                {"type": "image", "mimeType": "image/jpeg", "data": PNG_1X1_B64},
            ],
        )

    def test_anthropic_base64_image_and_acp_context_staging(self) -> None:
        out = api_formats.normalize(
            "/v1/messages",
            {
                "model": "gemini-carbon",
                "system": [{"type": "text", "text": "Be precise."}],
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": "image/png",
                                    "data": PNG_1X1_B64[:20] + "\n" + PNG_1X1_B64[20:],
                                },
                            },
                            {"type": "text", "text": "What pixel is this?"},
                        ],
                    }
                ],
            },
        )
        self.assertEqual(out["parts"][1], {"type": "image", "mimeType": "image/png", "data": PNG_1X1_B64})

        # Verify compatibility with existing acp_context attachment staging.
        with tempfile.TemporaryDirectory() as tmpdir:
            files, refs = acp_context.prompt_attachments(out["parts"], Path(tmpdir) / "stage")
            self.assertEqual(len(files), 1)
            self.assertEqual(refs, [])
            staged = Path(files[0])
            self.assertTrue(staged.is_file())
            self.assertEqual(staged.read_bytes(), base64.b64decode(PNG_1X1_B64))

    def test_image_only_prompt_allowed(self) -> None:
        out = api_formats.normalize(
            "/v1/turns",
            {
                "model": "gemini-neon",
                "parts": [{"type": "image", "mimeType": "image/png", "data": PNG_1X1_B64}],
            },
        )
        self.assertEqual(out["parts"], [{"type": "image", "mimeType": "image/png", "data": PNG_1X1_B64}])

    def test_never_silently_drop_unsupported_attachments(self) -> None:
        bad_cases = [
            (
                "/v1/chat/completions",
                {
                    "model": "gemini-neon",
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "see image"},
                                {"type": "image_url", "image_url": {"url": "https://example.com/pic.png"}},
                            ],
                        }
                    ],
                },
            ),
            (
                "/v1/chat/completions",
                {
                    "model": "gemini-neon",
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "audio"},
                                {"type": "input_audio", "input_audio": {"data": "AAAA", "format": "wav"}},
                            ],
                        }
                    ],
                },
            ),
            (
                "/v1/responses",
                {
                    "model": "gemini-neon",
                    "input": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "input_text", "text": "check file"},
                                {"type": "input_file", "filename": "a.pdf", "file_data": "AAAA"},
                            ],
                        }
                    ],
                },
            ),
            (
                "/v1/responses",
                {
                    "model": "gemini-neon",
                    "input": [
                        {
                            "role": "user",
                            "content": [{"type": "input_image", "file_id": "file_123"}],
                        }
                    ],
                },
            ),
            (
                "/v1/messages",
                {
                    "model": "gemini-neon",
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "remote image"},
                                {"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}},
                            ],
                        }
                    ],
                },
            ),
            (
                "/v1/messages",
                {
                    "model": "gemini-neon",
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "AAAA"}},
                            ],
                        }
                    ],
                },
            ),
            (
                "/v1/chat/completions",
                {
                    "model": "gemini-neon",
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "image_url", "image_url": {"url": "data:image/png;base64,!!!not-base64!!!"}},
                            ],
                        }
                    ],
                },
            ),
        ]
        for path, body in bad_cases:
            with self.subTest(path=path, body=body):
                with self.assertRaises(ValueError):
                    api_formats.normalize(path, body)


class CompletionStreamAndErrorEventTest(unittest.TestCase):
    def test_completion_formats(self) -> None:
        chat = api_formats.completion("/v1/chat/completions", "turn_1", "gemini-neon", "Done.")
        self.assertEqual(chat["id"], "turn_1")
        self.assertEqual(chat["object"], "chat.completion")
        self.assertEqual(chat["choices"][0]["message"], {"role": "assistant", "content": "Done."})
        self.assertEqual(chat["choices"][0]["finish_reason"], "stop")

        resp = api_formats.completion("/v1/responses", "turn_2", "gemini-neon", "Done.")
        self.assertEqual(resp["id"], "turn_2")
        self.assertEqual(resp["object"], "response")
        self.assertEqual(resp["status"], "completed")
        self.assertEqual(resp["output_text"], "Done.")
        self.assertEqual(resp["output"][0]["content"][0]["text"], "Done.")

        msg = api_formats.completion("/v1/messages", "turn_3", "gemini-carbon", "Done.")
        self.assertEqual(msg["id"], "turn_3")
        self.assertEqual(msg["type"], "message")
        self.assertEqual(msg["stop_reason"], "end_turn")
        self.assertEqual(msg["content"], [{"type": "text", "text": "Done."}])

        turn = api_formats.completion("/v1/turns", "turn_4", "gemini-helium", "Done.")
        self.assertEqual(turn, {"turn_id": "turn_4", "status": "completed", "model": "gemini-helium", "text": "Done."})

    def test_stream_chat_completions(self) -> None:
        frames = list(api_formats.stream("/v1/chat/completions", "turn_1", "gemini-neon", "Hello world"))
        events = _parse_sse(frames)
        self.assertEqual(events[-1]["data"], "[DONE]")
        content = "".join(
            ev["data"]["choices"][0]["delta"].get("content", "")
            for ev in events[:-1]
            if isinstance(ev["data"], dict)
        )
        self.assertEqual(content, "Hello world")
        self.assertEqual(events[-2]["data"]["choices"][0]["finish_reason"], "stop")

    def test_stream_responses(self) -> None:
        frames = list(api_formats.stream("/v1/responses", "turn_2", "gemini-neon", "Verified reply"))
        events = _parse_sse(frames)
        names = [ev["event"] for ev in events]
        self.assertEqual(names[0], "response.created")
        self.assertIn("response.output_text.delta", names)
        self.assertEqual(names[-1], "response.completed")
        seqs = [ev["data"]["sequence_number"] for ev in events]
        self.assertEqual(seqs, list(range(len(events))))
        self.assertEqual(events[-1]["data"]["response"]["output_text"], "Verified reply")

    def test_stream_anthropic_messages(self) -> None:
        frames = list(api_formats.stream("/v1/messages", "turn_3", "gemini-carbon", "Anthropic reply"))
        events = _parse_sse(frames)
        names = [ev["event"] for ev in events]
        self.assertEqual(
            names,
            [
                "message_start",
                "content_block_start",
                "content_block_delta",
                "content_block_stop",
                "message_delta",
                "message_stop",
            ],
        )
        self.assertEqual(events[2]["data"]["delta"], {"type": "text_delta", "text": "Anthropic reply"})
        self.assertEqual(events[4]["data"]["delta"]["stop_reason"], "end_turn")

    def test_stream_turns(self) -> None:
        frames = list(api_formats.stream("/v1/turns", "turn_4", "gemini-neon", "Turn result"))
        events = _parse_sse(frames)
        self.assertEqual([ev["event"] for ev in events], ["turn.delta", "turn.completed"])
        self.assertEqual([ev["id"] for ev in events], ["1", "2"])
        self.assertEqual([ev["data"]["seq"] for ev in events], [1, 2])
        self.assertEqual(events[1]["data"]["text"], "Turn result")

    def test_error_events_never_masquerade_as_success(self) -> None:
        expected = {
            "/v1/chat/completions": "error",
            "/v1/responses": "response.failed",
            "/v1/messages": "error",
            "/v1/turns": "turn.failed",
        }
        for path, expected_event in expected.items():
            with self.subTest(path=path):
                raw = api_formats.error_event(path, "turn_err", "task_failed", "Execution timed out")
                self.assertIsInstance(raw, bytes)
                decoded = raw.decode("utf-8")
                self.assertNotIn("[DONE]", decoded)
                self.assertNotIn('"finish_reason": "stop"', decoded)
                self.assertNotIn('"status": "completed"', decoded)
                self.assertNotIn("response.completed", decoded)
                self.assertNotIn("message_stop", decoded)

                parsed = _parse_sse([raw])[0]
                self.assertEqual(parsed["event"], expected_event)
                payload = parsed["data"]
                self.assertIn("task_failed", json.dumps(payload))
                self.assertIn("Execution timed out", json.dumps(payload))

    def test_stream_and_error_invalid_path_raises_eagerly(self) -> None:
        with self.assertRaises(ValueError):
            api_formats.stream("/v1/bad", "t1", "gemini-neon", "hi")
        with self.assertRaises(ValueError):
            api_formats.completion("/v1/bad", "t1", "gemini-neon", "hi")
        with self.assertRaises(ValueError):
            api_formats.error_event("/v1/bad", "t1", "err", "boom")


if __name__ == "__main__":
    unittest.main()
