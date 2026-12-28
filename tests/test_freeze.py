"""`youchat freeze`: messages are stored, nobody is woken, until the user lifts it."""
import asyncio
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from youchat import hub, mcp_server


class Freeze(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "hub.db")
        self.h = hub.Hub(self.path)
        self.addCleanup(lambda: self.h.db.close())
        self.user, self.a, self.b = hub.Conn(None), hub.Conn(None), hub.Conn(None)
        self.h.op_hello(self.user, kind="human", name="human", host="Mac")
        self.h.op_hello(self.a, kind="codex", name="A", host="Mac")
        self.h.op_hello(self.b, kind="codex", name="B", host="Mac")
        self.h.op_team_create(self.user, name="T")
        for n in "AB":
            self.h.op_team_add(self.user, team="T", agent=n, cli="codex", host="Mac", session_id="id-" + n)

    def watch(self, name="B", pty=True):
        c = hub.Conn(None)
        return c, asyncio.run(self.h.op_watch(c, name, timeout=0, pty=pty))

    def candidates(self):
        self.h.db.execute("UPDATE messages SET created_at=created_at-300")
        self.h.last_watch.clear()
        return [m["agent"] for m in self.h._candidates("Mac")]

    def test_nothing_is_woken_but_everything_is_stored(self):
        self.assertFalse(self.h.op_freeze(self.user, "test")["already"])
        self.assertTrue(self.h.op_freeze(self.user, "again")["already"])
        res = self.h.op_send(self.a, to="B", body="new work", kind="task")
        self.assertEqual(res["frozen"], "test")
        c, msgs = self.watch()
        self.assertEqual(msgs, [])
        self.assertEqual(self.watch(pty=False)[1], [])
        self.assertEqual(self.h.op_pty_claim(c, "B", "id-B", [res["id"]]), [])
        self.assertEqual(self.candidates(), [])
        bodies = [m["body"] for m in self.h.op_inbox(self.b)["messages"]]
        self.assertTrue(bodies[0].startswith("[全体静默] test"))
        self.assertEqual(bodies[1], "new work")

    def test_lifting_delivers_stored_work_but_the_notices_wake_nobody(self):
        self.h.op_freeze(self.user, "test")
        self.h.op_send(self.a, to="B", body="new work", kind="task")
        self.h.op_unfreeze(self.user)
        self.assertEqual([m["body"] for m in self.watch("B")[1]], ["new work"])
        self.assertEqual(self.watch("A")[1], [])
        self.assertEqual(self.candidates(), ["B"])
        self.assertFalse(self.h.op_unfreeze(self.user)["was_frozen"])

    def test_waiting_sessions_get_stored_mail_as_soon_as_it_is_lifted(self):
        self.h.op_freeze(self.user, "test")
        self.h.op_send(self.a, to="B", body="new work", kind="task")

        async def run():
            w = asyncio.ensure_future(self.h.op_watch(hub.Conn(None), "B", timeout=5, pty=True))
            await asyncio.sleep(0.05)
            self.h.op_unfreeze(self.user)
            return await asyncio.wait_for(w, 1)
        self.assertEqual([m["body"] for m in asyncio.run(run())], ["new work"])

    def test_survives_a_hub_restart(self):
        self.h.op_freeze(self.user, "test")
        self.h.db.close()
        self.h = hub.Hub(self.path)
        self.assertEqual(self.h.op_freeze_status(self.user)["reason"], "test")
        self.assertEqual(self.candidates(), [])

    def test_agents_cannot_change_it(self):
        with self.assertRaises(ValueError):
            self.h.op_freeze(self.a, "x")
        self.h.op_freeze(self.user, "test")
        with self.assertRaises(ValueError):
            self.h.op_unfreeze(self.a)
        self.assertTrue(self.h.frozen)

    def test_sender_is_told_to_stop(self):
        server = mcp_server.McpServer()
        res = {"kind": "chat", "id": "m", "thread_id": "t", "recipients": ["B"], "offline": [], "frozen": "test"}
        with patch.object(server, "ensure_registered"), patch.object(server.hub, "call", return_value=res):
            self.assertIn("SILENCED", server.tool_send_message("B", "ok"))


if __name__ == "__main__":
    unittest.main()
