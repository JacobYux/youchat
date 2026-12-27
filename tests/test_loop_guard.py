"""Two agents acknowledging each other's acknowledgements must not wake each other forever."""
import asyncio
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from youchat import hub, mcp_server, pty_wrap

A_ACK = "收到，继续等待总控另单，当前不启动模式 A/B 或生产读取。"
B_ACK = "确认，继续等待总控另单，当前不启动模式 A/B 或生产读取。"


class LoopGuard(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "hub.db")
        self.h = hub.Hub(self.path)
        self.addCleanup(lambda: self.h.db.close())
        self.conns = {}
        for name, kind in (("lead", "human"), ("A", "codex"), ("B", "codex")):
            self.conns[name] = hub.Conn(None)
            self.h.op_hello(self.conns[name], kind=kind, name=name, host="Mac")
        self.h.op_team_create(self.conns["lead"], name="T")
        for name in "AB":
            self.h.op_team_add(self.conns["lead"], team="T", agent=name, cli="codex", host="Mac",
                               session_id="id-" + name)

    def send(self, sender, body, kind="result", to=None, thread="t-1"):
        return self.h.op_send(self.conns[sender], to=to or ("B" if sender == "A" else "A"), body=body,
                              thread_id=thread, kind=kind)

    def read(self, name):
        return self.h.op_inbox(self.conns[name], limit=200)["messages"]

    def watch(self, name, pty=True):
        return asyncio.run(self.h.op_watch(hub.Conn(None), name, timeout=0, pty=pty))

    def loop(self, rounds=3):
        for _ in range(rounds):
            self.assertFalse(self.send("A", A_ACK)["held"])
            self.assertFalse(self.send("B", B_ACK)["held"])
        self.read("A"), self.read("B")

    def notices(self):
        return self.h.db.execute("SELECT COUNT(*) FROM messages WHERE recipient='human'").fetchone()[0]

    def test_loop_stops_on_every_wake_path_but_keeps_the_message(self):
        self.loop()
        res = self.send("A", A_ACK)
        self.assertTrue(res["held"])
        self.assertEqual(self.watch("B"), [])
        self.assertEqual(self.watch("B", pty=False), [])
        c = hub.Conn(None)
        c.watching = "B"
        self.assertEqual(self.h.op_pty_claim(c, "B", "id-B", [res["id"]]), [])
        self.h.db.execute("UPDATE messages SET created_at=created_at-300")
        self.h.last_watch.clear()
        self.assertEqual(self.h._candidates("Mac"), [])
        self.assertEqual(self.h._unread_count("B", held=False), 0)
        self.assertEqual([m["id"] for m in self.read("B")], [res["id"]])

    def test_user_is_told_once(self):
        self.loop()
        for _ in range(3):
            self.assertTrue(self.send("A", A_ACK)["held"])
        self.assertTrue(self.send("B", B_ACK)["held"])
        self.assertEqual(self.notices(), 1)

    def test_acks_that_quote_changing_message_ids(self):
        for i in range(6):
            self.send("AB"[i % 2], "收到 m-%010x。继续保持停止状态。" % (i * 7919))
        self.assertTrue(self.send("A", "收到 m-abcdef0123。继续保持停止状态。")["held"])

    def test_real_work_still_gets_through_and_brings_held_mail_along(self):
        self.loop()
        self.assertTrue(self.send("A", A_ACK)["held"])
        for kind in ("task", "question", "review_request", "review"):
            self.assertFalse(self.send("A", A_ACK, kind=kind)["held"], kind)
        self.assertEqual(len(self.watch("B")), 4)
        self.assertEqual(len(self.read("B")), 5)

    def test_new_or_long_content_is_not_held(self):
        self.loop()
        self.assertFalse(self.send("A", "R-450 四路提交已归档，请同步更新 RUNS.md 的复核栏。")["held"])
        self.assertFalse(self.send("A", A_ACK * 10)["held"])

    def test_short_but_varied_exchange_is_not_held(self):
        texts = ["node 3 is free", "submitting job 41 now", "queue shows it running", "stderr is empty so far",
                 "finished in 68 seconds", "copied both logs back", "checksums match, closing R-12",
                 "please start on the Himawari case", "will read the config first"]
        for i, text in enumerate(texts):
            self.assertFalse(self.send("AB"[i % 2], text)["held"], text)

    def test_other_threads_old_exchanges_and_group_messages_are_not_held(self):
        self.loop()
        self.assertFalse(self.send("A", A_ACK, thread="t-2")["held"])
        self.assertFalse(self.send("A", A_ACK, to="team:T")["held"])
        self.h.db.execute("UPDATE messages SET created_at=created_at-?", (hub.LOOP_WINDOW + 1,))
        self.assertFalse(self.send("A", A_ACK)["held"])

    def test_user_may_repeat_a_nudge(self):
        for _ in range(5):
            self.assertFalse(self.send("lead", "继续", to="A")["held"])
            self.send("A", "好的，继续", to="lead")

    def test_existing_database_is_upgraded(self):
        old = os.path.join(os.path.dirname(self.path), "old.db")
        db = sqlite3.connect(old)
        db.execute("CREATE TABLE deliveries (message_id TEXT NOT NULL, recipient TEXT NOT NULL, read_at REAL, "
                   "PRIMARY KEY (message_id, recipient))")
        db.execute("INSERT INTO deliveries VALUES('m-1','A',NULL)")
        db.commit()
        db.close()
        for _ in range(2):  # upgrading twice is harmless
            h = hub.Hub(old)
            self.assertEqual(h._unread_count("A", held=False), 1)
            h.db.close()


class Prompts(unittest.TestCase):
    def test_every_delivery_prompt_says_not_to_answer_acks(self):
        self.assertIn("不要回复", pty_wrap.wake_line("A", 1))
        self.assertNotIn("\n", pty_wrap.wake_line("A", 1))
        self.assertIn("不要回复", hub.Hub._wake_prompt(
            {"agent": "A", "team": "T", "role": "", "session_id": "x", "unread": 1}))
        self.assertIn("Never acknowledge an acknowledgement", mcp_server.INSTRUCTIONS)
        msg = {"id": "m", "thread_id": "t", "sender": "B", "recipient": "A", "created_at": 0, "body": "ok"}
        self.assertIn("Do not reply", mcp_server.fmt_inbox({"messages": [msg]}, ""))

    def test_sender_is_told_the_message_was_held(self):
        server = mcp_server.McpServer()
        res = {"kind": "chat", "id": "m", "thread_id": "t", "recipients": ["B"], "offline": [], "held": True}
        with patch.object(server, "ensure_registered"), patch.object(server.hub, "call", return_value=res):
            self.assertIn("NOT woken", server.tool_send_message("B", "ok"))


if __name__ == "__main__":
    unittest.main()
