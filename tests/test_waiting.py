"""How the MCP server tells agents to wait: sessions that are woken automatically must end their turn
instead of polling wait_for_message (each poll re-sends the agent's whole context), and the others get
one long wait per call instead of many 55 s ones."""
import os
import sys
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from youchat import mcp_server  # noqa: E402
from youchat.mcp_server import McpServer  # noqa: E402


class FakeHub:
    """Stands in for HubClient; each "wait" advances a fake clock by its timeout."""

    def __init__(self, clock, deliver_on_call=None):
        self.clock = clock
        self.waits = []
        self.deliver_on_call = deliver_on_call
        self.name = "ME"
        self.last_unread = 0

    def call(self, op, args=None, timeout=15):
        assert op == "wait", op
        self.waits.append(args["timeout"])
        self.clock[0] += args["timeout"]
        if self.deliver_on_call == len(self.waits):
            return {"messages": [{"id": "m-1", "seq": 1, "sender": "PEER", "recipient": "ME", "kind": "task", "thread_id": "t-1",
                                  "body": "go", "created_at": 0}]}
        return {"messages": []}


def server(kind, wakeable, deliver_on_call=None):
    s = McpServer()
    s.client_name = "claude-code" if kind == "claude" else "codex-mcp-client"
    s._wakeable = wakeable
    clock = [1000.0]
    s.hub = FakeHub(clock, deliver_on_call)
    s.ensure_registered = lambda: "ME"
    s._with_team_reminder = lambda text: text
    return s, clock


def wait_tool(s):
    return next(t for t in s.tools() if t["name"] == "wait_for_message")


class Waiting(unittest.TestCase):
    def run_wait(self, s, clock, seconds):
        with patch.object(mcp_server.time, "time", side_effect=lambda: clock[0]):
            return s.tool_wait_for_message(seconds)

    def test_wakeable_session_is_told_to_end_its_turn(self):
        s, clock = server("claude", wakeable=True)
        text = self.run_wait(s, clock, 3600)
        self.assertEqual(s.hub.waits, [mcp_server.MAX_WAIT])
        self.assertIn("end your turn now", text)
        self.assertNotIn("again to keep waiting", text)
        self.assertIn("end your turn", wait_tool(s)["description"])
        self.assertEqual(wait_tool(s)["inputSchema"]["properties"]["timeout_seconds"]["maximum"], mcp_server.MAX_WAIT)

    def test_unwakeable_claude_waits_long_in_one_call(self):
        s, clock = server("claude", wakeable=False)
        text = self.run_wait(s, clock, 600)
        self.assertEqual(s.hub.waits, [280, 280, 40])  # chained hub waits, one model call
        self.assertEqual(text, "No new messages after 600s.")
        self.assertEqual(wait_tool(s)["inputSchema"]["properties"]["timeout_seconds"]["maximum"],
                         mcp_server.MAX_WAIT_CLAUDE)

    def test_long_wait_returns_as_soon_as_a_message_arrives(self):
        s, clock = server("claude", wakeable=False, deliver_on_call=2)
        text = self.run_wait(s, clock, 1800)
        self.assertEqual(s.hub.waits, [280, 280])
        self.assertIn("go", text)

    def test_codex_keeps_its_cap_and_is_told_so(self):
        s, clock = server("codex", wakeable=False)
        text = self.run_wait(s, clock, 3600)
        self.assertEqual(s.hub.waits, [mcp_server.MAX_WAIT])
        self.assertIn("You asked for 3600s", text)

    def test_send_message_hint_follows_wakeability(self):
        for wakeable, expected in ((True, "end your turn"), (False, "long timeout")):
            s, _ = server("claude", wakeable=wakeable)
            s.hub.call = lambda op, args=None, timeout=15: {"kind": "task", "id": "m-1", "recipients": ["PEER"],
                                                            "thread_id": "t-1", "offline": []}
            self.assertIn(expected, s.tool_send_message("PEER", "hi"))


class PtyDetection(unittest.TestCase):
    def detect(self, rows):
        s = McpServer()
        with patch("youchat.sessions._ps", return_value=rows), patch.object(mcp_server.os, "getppid", return_value=10):
            return s.under_pty_wrapper()

    def test_cli_started_by_youchat_pty(self):
        rows = [["10", "9", "/Users/u/.local/share/claude/versions/2.1.337 --resume abc"],
                ["9", "8", "/opt/homebrew/bin/python3 /Users/u/.local/bin/youchat pty claude --resume abc"],
                ["8", "1", "/bin/sh -c claude --resume abc"]]
        self.assertTrue(self.detect(rows))

    def test_nested_cli_inside_a_wrapped_session_is_not_wakeable(self):
        rows = [["10", "9", "claude -p hello"], ["9", "8", "/bin/zsh -c claude -p hello"],
                ["8", "7", "/Users/u/.local/share/claude/versions/2.1.337"],
                ["7", "1", "python3 /Users/u/.local/bin/youchat pty claude"]]
        self.assertFalse(self.detect(rows))

    def test_desktop_app_is_not_wakeable(self):
        rows = [["10", "9", "/Users/u/Library/Application Support/Claude/claude-code/2.1.337/claude"],
                ["9", "8", "/Applications/Claude.app/Contents/Helpers/disclaimer"],
                ["8", "1", "/Applications/Claude.app/Contents/MacOS/Claude"]]
        self.assertFalse(self.detect(rows))


if __name__ == "__main__":
    unittest.main()
