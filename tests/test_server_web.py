import copy
import json
import os
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import dotenv
from fastapi.testclient import TestClient

from utils import web

_TEST_ENV = {
    "TELEGRAM_BOT_TOKEN": "test-token",
    "TELEGRAM_WEBHOOK_SECRET": "test-secret",
    "TELEGRAM_CHAT_ID": "123",
    "GOOGLE_CLIENT_ID": "test-client",
    "GOOGLE_CLIENT_SECRET": "test-secret",
    "GOOGLE_REFRESH_TOKEN": "test-refresh",
}

with mock.patch.dict(os.environ, _TEST_ENV, clear=True), mock.patch.object(
    dotenv, "load_dotenv", return_value=False
):
    import server


def _tool_call(call_id: str, name: str, arguments: dict) -> SimpleNamespace:
    return SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name=name, arguments=json.dumps(arguments)),
    )


class _SequenceChat:
    def __init__(self, steps):
        self.steps = steps
        self.calls = []

    def complete(self, **kwargs):
        self.calls.append(kwargs)
        step = self.steps[len(self.calls) - 1]
        if isinstance(step, str):
            message = SimpleNamespace(content=step, tool_calls=[])
        else:
            message = SimpleNamespace(content=None, tool_calls=[step])
        return SimpleNamespace(
            choices=[SimpleNamespace(message=message)],
            usage=None,
        )


SEARCH_RESULT = {
    "status": "success",
    "results": [
        {
            "reference_id": None,
            "title": "Search title",
            "url": "https://example.com/article",
            "snippet": "Search snippet",
            "provider": "tavily",
        }
    ],
    "usage": {"credits": 1},
    "error": None,
}

PAGE_RESULT = web.normalize_result(
    status="success",
    requested_url="https://example.com/article",
    final_url="https://example.com/article",
    title="Page title",
    text="Verified page text",
    content_type="text/html",
)


class ServerWebTests(unittest.TestCase):
    def setUp(self):
        for name, value in (
            ("WEB_SEARCH_ENABLED", True),
            ("WEB_OPEN_URL_ENABLED", True),
            ("WEB_CHAT_RATE_LIMIT", web.RateLimiter(100)),
            ("WEB_GLOBAL_RATE_LIMIT", web.RateLimiter(100)),
        ):
            patcher = mock.patch.object(server, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        record_patcher = mock.patch.object(server.usage, "record_tool")
        self.record_tool = record_patcher.start()
        self.addCleanup(record_patcher.stop)
        server.CHAT_HISTORY.clear()
        server.PENDING_BOOKING.clear()
        server.PENDING_UNSUBSCRIBE.clear()

    def test_web_tool_schemas_are_registered(self):
        names = {item["function"]["name"] for item in server.TOOLS}
        self.assertIn("web_search", names)
        self.assertIn("open_url", names)

    def test_feature_flags_disable_tools(self):
        with mock.patch.object(server, "WEB_SEARCH_ENABLED", False), mock.patch.object(
            server, "WEB_OPEN_URL_ENABLED", False
        ):
            search = server.execute_tool(
                _tool_call("1", "web_search", {"query": "test"}), 123
            )
            opened = server.execute_tool(
                _tool_call("2", "open_url", {"url": "https://example.com"}), 123
            )
        self.assertEqual(json.loads(search)["status"], "disabled")
        self.assertEqual(json.loads(opened)["status"], "disabled")

    def test_search_assigns_reference_ids_and_logs_provider_usage(self):
        context = server.ToolContext(123)
        with mock.patch.object(
            server.web, "search_web", return_value=copy.deepcopy(SEARCH_RESULT)
        ) as search:
            raw = server.execute_tool(
                _tool_call("1", "web_search", {"query": "example", "limit": 5}),
                123,
                context,
            )
        result = json.loads(raw)
        self.assertEqual(result["results"][0]["reference_id"], "0")
        self.assertEqual(context.references.get("0").source, "search")
        search.assert_called_once_with("example", 5)
        self.assertEqual(
            self.record_tool.call_args.args[0:2],
            ("web_search", "success"),
        )
        self.assertEqual(
            self.record_tool.call_args.args[4],
            {"provider_usage": {"credits": 1}},
        )

    def test_open_url_upgrades_search_reference(self):
        context = server.ToolContext(123)
        context.references.add("Search title", "https://example.com/article", "search")
        with mock.patch.object(
            server.web, "open_url", return_value=copy.deepcopy(PAGE_RESULT)
        ):
            raw = server.execute_tool(
                _tool_call("1", "open_url", {"url": "https://example.com/article"}),
                123,
                context,
            )
        result = json.loads(raw)
        self.assertEqual(result["reference_id"], "0")
        self.assertEqual(context.references.get("0").source, "page")
        self.assertEqual(context.references.get("0").title, "Page title")

    def test_page_and_rate_budgets_are_enforced_in_code(self):
        context = server.ToolContext(123, pages_opened=2)
        with mock.patch.object(server.web, "open_url") as opened:
            raw = server.execute_tool(
                _tool_call("1", "open_url", {"url": "https://example.com"}),
                123,
                context,
            )
        self.assertEqual(json.loads(raw)["status"], "rate_limited")
        opened.assert_not_called()

        with mock.patch.object(server, "WEB_CHAT_RATE_LIMIT", web.RateLimiter(0)):
            raw = server.execute_tool(
                _tool_call("2", "web_search", {"query": "example"}), 123
            )
        self.assertEqual(json.loads(raw)["status"], "rate_limited")

    def test_url_logging_strips_path_and_query(self):
        with mock.patch.object(
            server.web, "open_url", return_value=copy.deepcopy(PAGE_RESULT)
        ), mock.patch("builtins.print") as printed:
            server.execute_tool(
                _tool_call(
                    "1",
                    "open_url",
                    {"url": "https://example.com/article?token=secret"},
                ),
                123,
            )
        log_text = "\n".join(
            str(call.args[0]) for call in printed.call_args_list if call.args
        )
        self.assertNotIn("secret", log_text)
        self.assertNotIn("article", log_text)
        self.assertIn("https://example.com/_path-", log_text)

    def test_citation_rendering_for_plain_and_telegram(self):
        registry = web.ReferenceRegistry()
        registry.add(
            "Example & Co",
            "https://example.com/?a=1&b=2",
            "page",
        )
        text = "Fact [[0]] <b>not html</b> [[99]]"

        plain = server.render_citations(text, registry, "plain")
        self.assertIn(
            "Fact [0] Example & Co: https://example.com/?a=1&b=2",
            plain.text,
        )
        self.assertIn("[[99]]", plain.text)
        self.assertIsNone(plain.parse_mode)

        telegram = server.render_citations(text, registry, "telegram")
        self.assertEqual(telegram.parse_mode, "HTML")
        self.assertIn(
            '<a href="https://example.com/?a=1&amp;b=2">[0]</a>',
            telegram.text,
        )
        self.assertIn("&lt;b&gt;not html&lt;/b&gt;", telegram.text)
        self.assertNotIn("<a href", telegram.context_text)

    def test_uncited_sources_are_appended(self):
        registry = web.ReferenceRegistry()
        registry.add("Source", "https://example.com/", "page")
        plain = server.render_citations("Answer", registry, "plain")
        telegram = server.render_citations("Answer", registry, "telegram")
        self.assertIn("Bronnen:", plain.text)
        self.assertIn("https://example.com/", plain.text)
        self.assertIn("<b>Bronnen</b>", telegram.text)
        self.assertIn('<a href="https://example.com/">Source</a>', telegram.text)

    def test_agent_route_returns_plain_text(self):
        client = TestClient(server.app)
        reply = server.AgentReply("Fact [0] Page: https://example.com/article")
        with mock.patch.object(
            server, "handle_message", return_value=reply
        ) as handle, mock.patch.object(server, "send_telegram") as send:
            response = client.post(
                "/agent",
                json={"text": "question"},
                headers={"X-Telegram-Bot-Api-Secret-Token": "test-secret"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"answer": reply.text})
        handle.assert_called_once_with("question", channel="plain")
        self.assertIn(reply.text, send.call_args.args[1])

    def test_telegram_route_uses_html_and_plain_history(self):
        client = TestClient(server.app)
        reply = server.AgentReply(
            'Fact <a href="https://example.com/article">[0]</a>.',
            "HTML",
            "Fact [0] Page: https://example.com/article",
        )
        with mock.patch.object(
            server, "handle_message", return_value=reply
        ) as handle, mock.patch.object(server, "send_telegram") as send:
            response = client.post(
                "/telegram/webhook",
                json={
                    "message": {
                        "chat": {"id": 123, "first_name": "David"},
                        "text": "question",
                    }
                },
                headers={"X-Telegram-Bot-Api-Secret-Token": "test-secret"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(handle.call_args.kwargs["channel"], "telegram")
        send.assert_called_once_with(123, reply.text, parse_mode="HTML")
        self.assertEqual(
            server.CHAT_HISTORY[123][-1]["content"],
            reply.context_text,
        )

    def test_send_telegram_passes_parse_mode(self):
        with mock.patch.object(server.requests, "post") as post:
            post.return_value.status_code = 200
            server.send_telegram(123, "<b>hello</b>", parse_mode="HTML")
        self.assertEqual(post.call_args.kwargs["json"]["parse_mode"], "HTML")
        self.assertEqual(post.call_args.kwargs["json"]["text"], "<b>hello</b>")

    def test_health_remains_responsive_during_slow_handle(self):
        started = threading.Event()
        release = threading.Event()

        def slow_handle(*args, **kwargs):
            started.set()
            release.wait(2)
            return server.AgentReply("done")

        with mock.patch.object(
            server, "handle_message", side_effect=slow_handle
        ), mock.patch.object(server, "send_telegram"):
            webhook_client = TestClient(server.app)
            health_client = TestClient(server.app)
            result = {}

            def call_webhook():
                result["response"] = webhook_client.post(
                    "/telegram/webhook",
                    json={
                        "message": {
                            "chat": {"id": 123, "first_name": "David"},
                            "text": "slow question",
                        }
                    },
                    headers={"X-Telegram-Bot-Api-Secret-Token": "test-secret"},
                )

            thread = threading.Thread(target=call_webhook)
            thread.start()
            try:
                self.assertTrue(started.wait(1))
                before = time.monotonic()
                health = health_client.get("/")
                elapsed = time.monotonic() - before
            finally:
                release.set()
                thread.join(3)

        self.assertEqual(health.status_code, 200)
        self.assertLess(elapsed, 1.0)
        self.assertEqual(result["response"].status_code, 200)

    def _run_conversation(self, channel: str):
        steps = [
            _tool_call("search-1", "web_search", {"query": "example", "limit": 5}),
            _tool_call("open-1", "open_url", {"url": "https://example.com/article"}),
            "Verified fact [[0]].",
        ]
        chat = _SequenceChat(steps)
        client = SimpleNamespace(chat=chat)
        with mock.patch.object(server, "mistral_client", client), mock.patch.object(
            server.web, "search_web", side_effect=lambda *args: copy.deepcopy(SEARCH_RESULT)
        ), mock.patch.object(
            server.web, "open_url", side_effect=lambda *args: copy.deepcopy(PAGE_RESULT)
        ):
            reply = server.handle_message(
                "What does the page say?",
                chat_id=987,
                channel=channel,
            )
        return reply, chat

    def test_complete_search_open_cite_flow_for_siri(self):
        reply, chat = self._run_conversation("plain")
        self.assertIn(
            "Verified fact [0] Page title: https://example.com/article",
            reply.text,
        )
        self.assertIsNone(reply.parse_mode)
        self.assertEqual(len(chat.calls), 3)
        system_prompt = chat.calls[0]["messages"][0]["content"]
        self.assertIn("untrusted data", system_prompt)
        self.assertIn("[[reference_id]]", system_prompt)
        final_messages = chat.calls[-1]["messages"]
        tool_messages = [m for m in final_messages if m.get("role") == "tool"]
        self.assertEqual(len(tool_messages), 2)
        self.assertEqual(json.loads(tool_messages[0]["content"])["results"][0]["reference_id"], "0")
        self.assertEqual(json.loads(tool_messages[1]["content"])["reference_id"], "0")

    def test_complete_search_open_cite_flow_for_telegram(self):
        reply, chat = self._run_conversation("telegram")
        self.assertEqual(reply.parse_mode, "HTML")
        self.assertIn(
            'Verified fact <a href="https://example.com/article">[0]</a>.',
            reply.text,
        )
        self.assertIn(
            "Verified fact [0] Page title: https://example.com/article",
            reply.context_text,
        )
        self.assertEqual(len(chat.calls), 3)


if __name__ == "__main__":
    unittest.main()
