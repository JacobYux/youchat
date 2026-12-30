"""Tests for silent cc, quiet sends, member wake policies, and inbox CC folding."""
import asyncio
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from youchat import hub, mcp_server


class CcAndWakePolicy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "hub.db")
        self.h = hub.Hub(self.path)
        self.addCleanup(lambda: self.h.db.close())
        self.conns = {}
        for name, kind in (("human", "human"), ("MAIN", "codex"), ("RUN", "antigravity"),
                           ("REV", "codex"), ("SCI", "antigravity"), ("GHOST", "claude")):
            self.conns[name] = hub.Conn(None)
            self.h.op_hello(self.conns[name], kind=kind, name=name, host="Mac")
        self.h.op_team_create(self.conns["human"], name="SPN")
        for name, cli in (("MAIN", "codex"), ("RUN", "antigravity"), ("REV", "codex"), ("SCI", "antigravity")):
            self.h.op_team_add(self.conns["human"], team="SPN", agent=name, cli=cli, host="Mac", session_id="id-" + name)
        self.h._set_offline(self.conns["GHOST"])

    def watch(self, name, pty=True):
        return asyncio.run(self.h.op_watch(hub.Conn(None), name, timeout=0, pty=pty))

    def candidates(self):
        self.h.db.execute("UPDATE messages SET created_at=created_at-300")
        self.h.last_watch.clear()
        return [m["agent"] for m in self.h._candidates("Mac")]

    def test_cc_stores_without_waking_and_to_wins_overlap(self):
        res = self.h.op_send(self.conns["RUN"], to="MAIN", cc="MAIN,REV,SCI", body="patrol 120h", kind="result")
        self.assertEqual(res["recipients"], ["MAIN"])
        self.assertEqual(res["cc"], ["REV", "SCI"])
        self.assertEqual(res["woken"], ["MAIN"])
        self.assertFalse(res["held"])
        self.assertEqual(len(self.watch("MAIN")), 1)
        self.assertEqual(self.watch("REV"), [])
        self.assertEqual(self.watch("SCI", pty=False), [])
        c = hub.Conn(None)
        c.watching = "REV"
        self.assertEqual(self.h.op_pty_claim(c, "REV", "id-REV", [res["id"]]), [])
        self.assertEqual(self.candidates(), ["MAIN"])
        agents = {a["name"]: a for a in self.h.op_agents(self.conns["human"])}
        self.assertEqual((agents["MAIN"]["unread"], agents["MAIN"]["unread_cc"]), (1, 0))
        self.assertEqual((agents["REV"]["unread"], agents["REV"]["unread_cc"]), (0, 1))

    def test_cc_only_and_quiet_one_to_one(self):
        r1 = self.h.op_send(self.conns["RUN"], to="", cc="REV", body="fyi only", kind="result")
        self.assertEqual((r1["recipients"], r1["cc"], r1["woken"]), ([], ["REV"], []))
        r2 = self.h.op_send(self.conns["RUN"], to="MAIN", body="node released", kind="handoff", quiet=True)
        self.assertEqual((r2["recipients"], r2["woken"], r2["quiet"]), (["MAIN"], [], True))
        self.assertEqual(self.watch("REV"), [])
        self.assertEqual(self.watch("MAIN"), [])
        self.assertEqual(self.candidates(), [])
        with self.assertRaises(ValueError):
            self.h.op_send(self.conns["RUN"], to="", cc="", body="nobody")

    def test_inbox_prioritizes_direct_and_folds_cc_digests(self):
        for i in range(12):
            self.h.op_send(self.conns["RUN"], to="MAIN", cc="REV", body="patrol #%d\nsecond line" % i, kind="result")
        rr = self.h.op_send(self.conns["MAIN"], to="REV", body="please review R-400", kind="review_request")
        res = self.h.op_inbox(self.conns["REV"], limit=5)
        self.assertEqual([m["id"] for m in res["messages"]], [rr["id"]])
        self.assertEqual(len(res["cc_messages"]), 10)
        self.assertEqual(res["cc_omitted"], 2)
        self.assertEqual(res["cc_messages"][-1]["preview"], "patrol #11")
        # Both direct and cc rows were marked read
        self.assertEqual(self.h.op_inbox(self.conns["REV"])["messages"], [])
        self.assertNotIn("cc_messages", self.h.op_inbox(self.conns["REV"]))
        # include_cc=True returns full CC bodies
        self.h.op_send(self.conns["RUN"], to="", cc="REV", body="full body line1\nline2", kind="result")
        full = self.h.op_inbox(self.conns["REV"], include_cc=True)
        self.assertEqual(len(full["messages"]), 1)
        self.assertEqual(full["messages"][0]["delivery_cc"], 1)
        self.assertIn("line2", full["messages"][0]["body"])
        self.assertIn("[CC/FYI]", mcp_server.fmt_msg(full["messages"][0]))

    def test_wake_kinds_and_mute_kinds_and_human_bypass(self):
        self.h.op_team_add(self.conns["human"], team="SPN", agent="REV",
                           options={"wake_kinds": ["review_request", "question", "task"]})
        self.h.op_team_add(self.conns["human"], team="SPN", agent="SCI",
                           options={"mute_kinds": ["review", "chat"]})
        with self.assertRaises(ValueError):
            self.h.op_team_add(self.conns["human"], team="SPN", agent="REV", options={"wake_kinds": ["bogus"]})
        r1 = self.h.op_send(self.conns["RUN"], to="MAIN,REV", body="hourly snapshot", kind="result")
        self.assertEqual((r1["woken"], r1["muted"]), (["MAIN"], ["REV"]))
        self.assertEqual(self.watch("REV"), [])
        r2 = self.h.op_send(self.conns["REV"], to="MAIN,SCI", body="review m-1 approve", kind="review")
        self.assertEqual((r2["woken"], r2["muted"]), (["MAIN"], ["SCI"]))
        self.assertEqual(self.watch("SCI"), [])
        # Human and review_request always wake
        r3 = self.h.op_send(self.conns["human"], to="REV", body="check this", kind="chat")
        self.assertEqual((r3["woken"], r3["muted"]), (["REV"], []))
        r4 = self.h.op_send(self.conns["MAIN"], to="REV", body="audit R-1", kind="review_request")
        self.assertEqual(r4["woken"], ["REV"])
        # Clearing wake_kinds restores normal waking
        self.h.op_team_add(self.conns["human"], team="SPN", agent="REV", options={"wake_kinds": []})
        r5 = self.h.op_send(self.conns["RUN"], to="REV", body="normal result", kind="result")
        self.assertEqual((r5["woken"], r5["muted"]), (["REV"], []))

    def test_non_member_warning_migration_and_mcp_compat(self):
        r = self.h.op_send(self.conns["RUN"], to="GHOST", body="ping", kind="chat")
        self.assertEqual(r["non_members"], ["GHOST"])
        old = os.path.join(os.path.dirname(self.path), "old_047.db")
        db = sqlite3.connect(old)
        db.executescript(
            "CREATE TABLE messages(seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL,"
            " thread_id TEXT NOT NULL, sender TEXT NOT NULL, recipient TEXT NOT NULL, body TEXT NOT NULL,"
            " hop INTEGER NOT NULL, created_at REAL NOT NULL, kind TEXT NOT NULL DEFAULT 'chat');"
            "CREATE TABLE deliveries(message_id TEXT NOT NULL, recipient TEXT NOT NULL, read_at REAL,"
            " held INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(message_id, recipient));")
        db.commit()
        db.close()
        h2 = hub.Hub(old)
        self.addCleanup(h2.db.close)
        self.assertIn("cc", {c[1] for c in h2.db.execute("PRAGMA table_info(messages)")})
        self.assertIn("cc", {c[1] for c in h2.db.execute("PRAGMA table_info(deliveries)")})
        server = mcp_server.McpServer()
        called = {}
        def fake_call(op, args=None, **kw):
            called[op] = args
            return {"kind": "result", "id": "m-1", "thread_id": "t-1", "recipients": ["MAIN"],
                    "cc": [], "offline": [], "muted": ["REV"], "non_members": ["GHOST"], "held": False}
        with patch.object(server, "ensure_registered"), patch.object(server.hub, "call", side_effect=fake_call):
            out = server.tool_send_message("MAIN", "hello", kind="result")
        self.assertNotIn("cc", called["send"])
        self.assertNotIn("quiet", called["send"])
        self.assertIn("wake policy", out)
        self.assertIn("GHOST", out)

    def test_status_kind_hard_silent_and_mcp_feedback(self):
        r = self.h.op_send(self.conns["RUN"], to="MAIN", body="job 999 submitted", kind="status")
        self.assertEqual((r["recipients"], r["woken"], r["silent_kind"], r["held"]), (["MAIN"], [], True, True))
        self.assertFalse(r["loop_held"])
        self.assertEqual(self.watch("MAIN"), [])
        self.assertEqual(self.watch("MAIN", pty=False), [])
        self.assertEqual(self.candidates(), [])
        c = hub.Conn(None)
        c.watching = "MAIN"
        self.assertEqual(self.h.op_pty_claim(c, "MAIN", "id-MAIN", [r["id"]]), [])
        inbox = self.h.op_inbox(self.conns["MAIN"])
        self.assertEqual(inbox["messages"], [])
        self.assertEqual(len(inbox["cc_messages"]), 1)
        self.assertEqual(inbox["cc_messages"][0]["kind"], "status")
        # Human recipient still receives non-held delivery if addressed directly
        rh = self.h.op_send(self.conns["RUN"], to="human", body="status ping", kind="status")
        self.assertEqual(rh["woken"], ["human"])
        server = mcp_server.McpServer()
        with patch.object(server, "ensure_registered"), patch.object(server.hub, "call", return_value=r):
            out = server.tool_send_message("MAIN", "job 999 submitted", kind="status")
        self.assertIn("never wakes recipients", out)
        self.assertNotIn("near-identical", out)


if __name__ == "__main__":
    unittest.main()
