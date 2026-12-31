"""An open Claude Code window gets each message through its channel. The PTY wrapper types the wake line only when
the channel left the message unread, so one message does not start two turns."""
import asyncio
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from youchat import hub, pty_wrap  # noqa: E402


class Clock:
    """Stands in for the time module inside pty_wrap, so a 20 s wait takes no real time."""

    def __init__(self):
        self.now = 1000.0

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class ClaudeChannelWake(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.h = hub.Hub(os.path.join(tmp.name, "hub.db"))
        self.addCleanup(lambda: self.h.db.close())
        self.lead, self.me = hub.Conn(None), hub.Conn(None)
        self.h.op_hello(self.lead, kind="human", name="lead", host="Mac")
        self.h.op_team_create(self.lead, name="T")

    def run_window(self, cli, events=(), busy=(0.0, 0.0), until=60.0):
        """Run the wrapper's watcher for `until` simulated seconds. events: [(second, action)]; busy: the session's
        turn. Returns [(second, typed text)]."""
        self.h.op_hello(self.me, kind=cli, name="ME", host="Mac")
        self.h.op_team_add(self.lead, team="T", agent="ME", cli=cli, host="Mac", session_id="sid")
        clock, typed, pending = Clock(), [], sorted(events, key=lambda e: e[0])
        start, conn = clock.now, hub.Conn(None)
        state = {"started_at": 0.0, "last_key": 0.0, "last_out": 0.0, "last_visible": 0.0, "line_dirty": False,
                 "tui_ready": True, "stop": False}

        def elapsed():
            return clock.now - start

        def call(op, args=None, timeout=0):
            while pending and pending[0][0] <= elapsed():
                pending.pop(0)[1]()
            if elapsed() >= until:
                state["stop"] = True
                return []
            if op == "pty_claim":
                return self.h.op_pty_claim(conn, **args)
            msgs = asyncio.run(self.h.op_watch(conn, **dict(args, timeout=0)))
            if not msgs:
                clock.sleep(0.5)
            return msgs

        client, proc = mock.Mock(), mock.Mock(pid=1)
        client.call.side_effect = call
        proc.poll.return_value = None
        with mock.patch.object(pty_wrap, "HubClient", return_value=client), \
                mock.patch.object(pty_wrap, "time", clock), \
                mock.patch.object(pty_wrap, "_resolve_identity", return_value=("ME", "sid", False)), \
                mock.patch.object(pty_wrap, "is_session_idle",
                                  side_effect=lambda *a, **k: not busy[0] <= elapsed() < busy[1]), \
                mock.patch.object(pty_wrap, "_session_mtime", side_effect=lambda *a: clock.now), \
                mock.patch.object(pty_wrap.os, "write",
                                  side_effect=lambda fd, data: typed.append((elapsed(), data.decode()))):
            pty_wrap._watcher_loop(9, proc, cli, [], state)
        return [(t, text) for t, text in typed if text != "\r"]

    def send(self):
        self.h.op_send(self.lead, to="ME", body="please act", kind="task")

    def read(self):
        self.h.op_inbox(self.me)

    def pty_wakes(self):
        return self.h.op_wake_summary(self.lead)["by_source"].get("pty", 0)

    def test_message_read_through_the_channel_is_not_typed(self):
        self.assertEqual(self.run_window("claude", [(1, self.send), (5, self.read)]), [])
        self.assertEqual(self.pty_wakes(), 0)

    def test_turn_longer_than_the_wait_is_not_interrupted_or_repeated(self):
        typed = self.run_window("claude", [(1, self.send), (35, self.read)], busy=(1.0, 40.0))
        self.assertEqual(typed, [])
        self.assertEqual(self.pty_wakes(), 0)

    def test_message_the_channel_left_unread_is_typed_once(self):
        typed = self.run_window("claude", [(1, self.send)], until=120.0)
        self.assertEqual(len(typed), 1)
        self.assertGreaterEqual(typed[0][0], 1 + pty_wrap.CHANNEL_GRACE)
        self.assertLess(typed[0][0], 1 + pty_wrap.CHANNEL_GRACE + 3)
        self.assertIn("1 条新消息", typed[0][1])
        self.assertEqual(self.pty_wakes(), 1)

    def test_each_message_gets_its_own_wait(self):
        typed = self.run_window("claude", [(1, self.send), (15, self.send), (25, self.read)])
        self.assertEqual(len(typed), 1)  # the second one was read in time
        self.assertIn("1 条新消息", typed[0][1])

    def test_other_clis_are_typed_at_once(self):
        typed = self.run_window("antigravity", [(1, self.send)])
        self.assertEqual(len(typed), 1)
        self.assertLess(typed[0][0], 3)


if __name__ == "__main__":
    unittest.main()
