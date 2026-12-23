import json
import os
import unittest
from types import SimpleNamespace
from unittest import mock

import dotenv

_TEST_ENV = {
    "TELEGRAM_BOT_TOKEN": "test-token",
    "TELEGRAM_WEBHOOK_SECRET": "test-secret",
    "TELEGRAM_CHAT_ID": "123",
    "GOOGLE_CLIENT_ID": "test-client",
    "GOOGLE_CLIENT_SECRET": "test-secret",
    "GOOGLE_REFRESH_TOKEN": "test-refresh",
}

# Voorkom dat imports tijdens de tests het echte .env-bestand lezen.
with mock.patch.dict(os.environ, _TEST_ENV, clear=True), mock.patch.object(
    dotenv, "load_dotenv", return_value=False
):
    import server


def _tool_call(name: str, arguments: dict) -> SimpleNamespace:
    return SimpleNamespace(
        id="call-1",
        function=SimpleNamespace(name=name, arguments=json.dumps(arguments)),
    )


class _FakeChat:
    def __init__(self, call: SimpleNamespace):
        self.call = call
        self.calls = []

    def complete(self, **kwargs):
        self.calls.append(kwargs)
        if len(self.calls) == 1:
            message = SimpleNamespace(content=None, tool_calls=[self.call])
        else:
            message = SimpleNamespace(content="Het antwoord is 60.", tool_calls=[])
        return SimpleNamespace(
            choices=[SimpleNamespace(message=message)],
            usage=None,
        )


class CalculateToolTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(server.usage, "record_tool")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_calculate_schema_is_registered(self):
        tool = next(
            item for item in server.TOOLS
            if item["function"]["name"] == "calculate"
        )
        self.assertEqual(
            tool["function"]["parameters"]["required"],
            ["expression"],
        )

    def test_execute_tool_returns_calculation(self):
        call = _tool_call("calculate", {"expression": "(12 + 8) * 3"})
        self.assertEqual(
            server.execute_tool(call, None),
            "CALCULATION RESULT: 60",
        )

    def test_execute_tool_formats_float(self):
        call = _tool_call("calculate", {"expression": "0.18 * 240"})
        self.assertEqual(
            server.execute_tool(call, None),
            "CALCULATION RESULT: 43.2",
        )

    def test_execute_tool_returns_error_for_unsafe_expression(self):
        call = _tool_call("calculate", {"expression": "__import__('os')"})
        self.assertTrue(server.execute_tool(call, None).startswith("ERROR: "))

    def test_agent_loop_feeds_calculation_back_to_model(self):
        call = _tool_call("calculate", {"expression": "(12 + 8) * 3"})
        chat = _FakeChat(call)
        client = SimpleNamespace(chat=chat)
        messages = [{"role": "user", "content": "Wat is (12 + 8) * 3?"}]

        with mock.patch.object(server, "mistral_client", client):
            reply, cost_alert = server.run_agent(messages, None)

        self.assertEqual(reply, "Het antwoord is 60.")
        self.assertIsNone(cost_alert)
        self.assertEqual(len(chat.calls), 2)
        self.assertIs(chat.calls[0]["tools"], server.TOOLS)
        tool_messages = [
            message for message in chat.calls[1]["messages"]
            if message.get("role") == "tool"
        ]
        self.assertEqual(len(tool_messages), 1)
        self.assertEqual(tool_messages[0]["content"], "CALCULATION RESULT: 60")


if __name__ == "__main__":
    unittest.main()
