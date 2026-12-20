"""Regression tests for removal of agent-driven message polling."""
import os
import sys
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from youchat import mcp_server  # noqa: E402
from youchat.mcp_server import McpServer  # noqa: E402


class NoPolling(unittest.TestCase):
    def test_wait_tool_absent_for_every_client(self):
        for client in ("claude-code", "codex-mcp-client", "agy", "unknown"):
            for override in ("0", "1"):
                with self.subTest(client=client, override=override), patch.dict(
                        os.environ, {"YOUCHAT_WAKEABLE": override, "YOUCHAT_CHANNEL": "0"}):
                    server = McpServer()
                    server.client_name = client
                    names = {t["name"] for t in server.tools()}
                    self.assertIn("check_inbox", names)
                    self.assertNotIn("wait_for_message", names)
                    self.assertNotIn("wait_for_message", mcp_server.INSTRUCTIONS)
                    self.assertIn("Do not poll", mcp_server.INSTRUCTIONS)

    def test_stale_clients_cannot_wait_or_consume_mail(self):
        server = McpServer()
        with patch.object(server.hub, "call") as call:
            result = server.call_tool("wait_for_message", {"timeout_seconds": 3600})
            self.assertTrue(result["isError"])
            call.assert_not_called()

    def test_no_polling_after_send_or_empty_inbox(self):
        server = McpServer()
        with patch.object(server, "ensure_registered"), patch.object(
                server.hub, "call", side_effect=[
                    {"kind": "chat", "id": "m", "thread_id": "t", "recipients": ["B"], "offline": []},
                    {"messages": []}, []]) as call:
            self.assertIn("Do not poll", server.tool_send_message("B", "hi"))
            self.assertIn("Do not poll", server.tool_check_inbox())
            self.assertEqual([c.args[0] for c in call.call_args_list], ["send", "inbox", "my_teams"])
