"""Tests for 0.4.10: real wake metrics/alerts, min_wake_interval, AGY schedule hook, protocol, and overlap hints."""
import asyncio
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from youchat import cli, hub, mcp_server, protocol, pty_wrap, watch_slurm as ws


class WakeMetricsAndBatchingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.h = hub.Hub(os.path.join(tmp.name, "hub.db"))
        self.addCleanup(self.h.db.close)
        self.conns = {}
        for name, kind in (("human", "human"), ("MAIN", "codex"), ("REC", "antigravity"), ("watch-slurm", "automation")):
            self.conns[name] = hub.Conn(None)
            self.h.op_hello(self.conns[name], kind=kind, name=name, host="Mac")
        self.h.op_team_create(self.conns["human"], name="SPN")
        for name, cli_k in (("MAIN", "codex"), ("REC", "antigravity")):
            self.h.op_team_add(self.conns["human"], team="SPN", agent=name, cli=cli_k, host="Mac", session_id="id-" + name)

    def test_real_wake_metrics_and_alert_only_with_cooldown(self):
        c_watch = hub.Conn(None)
        c_watch.watching = "REC"
        m1 = self.h.op_send(self.conns["MAIN"], to="REC", body="task 1", kind="task")
        with patch.object(hub, "WAKE_ALERT_AGENT", 3), patch.object(hub, "WAKE_ALERT_TEAM", 4), \
             patch.object(hub, "WAKE_ALERT_COOLDOWN", 3600.0):
            claimed = self.h.op_pty_claim(c_watch, "REC", "id-REC", [m1["id"]])
            self.assertEqual(len(claimed), 1)
            self.h.op_record_wake(self.conns["REC"], agent="REC", source="agy_stop", msg_count=2)
            r3 = self.h.op_record_wake(self.conns["REC"], agent="REC", source="channel", msg_count=1)
            self.assertEqual(len(r3["alerts"]), 1)
            # 4th wake hits team alert, agent alert suppressed by cooldown, team stays active!
            r4 = self.h.op_record_wake(self.conns["REC"], agent="REC", source="pty", msg_count=1)
            self.assertEqual(len(r4["alerts"]), 1)
            self.assertIn("小组 SPN", r4["alerts"][0])
            self.assertEqual(self.h.op_team_get(self.conns["human"], "SPN")["status"], "active")
            s = self.h.op_wake_summary(self.conns["human"], hours=1.0)
            self.assertEqual(s["total_wakes"], 4)
            self.assertEqual(s["by_team"]["SPN"], 4)
            self.assertEqual((s["by_source"]["pty"], s["by_source"]["agy_stop"], s["by_source"]["channel"]), (2, 1, 1))

    def test_min_wake_interval_defers_and_exemptions_wake_immediately(self):
        self.h.op_team_add(self.conns["human"], team="SPN", agent="REC", options={"min_wake_interval": 300})
        self.assertIn("min_wake_interval=300s", mcp_server.fmt_team(self.h.op_team_get(self.conns["human"], "SPN")))
        m1 = self.h.op_send(self.conns["MAIN"], to="REC", body="first", kind="task")
        self.assertEqual((m1["woken"], m1["deferred"]), (["REC"], {}))
        c = hub.Conn(None)
        c.watching = "REC"
        self.assertEqual(len(self.h.op_pty_claim(c, "REC", "id-REC", [m1["id"]])), 1)
        self.h.op_inbox(self.conns["REC"])
        # Second task within 300s is deferred
        m2 = self.h.op_send(self.conns["MAIN"], to="REC", body="second", kind="task")
        self.assertEqual(m2["woken"], [])
        self.assertIn("REC", m2["deferred"])
        self.assertEqual(self.h._unread_count("REC", held=False), 0)
        self.assertEqual(asyncio.run(self.h.op_watch(hub.Conn(None), "REC", timeout=0, pty=True)), [])
        self.assertEqual(self.h.op_pty_claim(c, "REC", "id-REC", [m2["id"]]), [])
        # Exempt messages wake immediately: human, question, watch-slurm
        for sender, kind in (("human", "chat"), ("MAIN", "question"), ("watch-slurm", "task")):
            res = self.h.op_send(self.conns[sender], to="REC", body="urgent " + kind, kind=kind)
            self.assertEqual((res["woken"], res["deferred"]), (["REC"], {}))
        # Once wake_after passes, deferred m2 wakes cleanly
        self.h.db.execute("UPDATE deliveries SET wake_after=? WHERE message_id=?", (time.time() - 1, m2["id"]))
        w = asyncio.run(self.h.op_watch(hub.Conn(None), "REC", timeout=0, pty=True))
        self.assertIn(m2["id"], [x["id"] for x in w])
        # Review burst hint at 3rd review_request in 15 min
        r1 = self.h.op_send(self.conns["MAIN"], to="REC", body="rev 1", kind="review_request")
        tid = r1["thread_id"]
        self.assertEqual(r1["review_burst"], 0)
        self.h.op_send(self.conns["MAIN"], to="REC", body="rev 2", kind="review_request", thread_id=tid)
        r3 = self.h.op_send(self.conns["MAIN"], to="REC", body="rev 3", kind="review_request", thread_id=tid)
        self.assertEqual(r3["review_burst"], 3)


class HookAndProtocolTests(unittest.TestCase):
    def _run_hook(self, payload, who_res=None, teams_res=None, raise_err=False):
        class FakeHub:
            def call(self, op, args=None, timeout=None):
                if raise_err:
                    raise cli.HubError("hub down")
                if op == "whois_session":
                    return who_res or {"agent": None}
                return teams_res or []
            def close(self):
                pass
        buf = io.StringIO()
        with patch.object(cli, "HubClient", return_value=FakeHub()), \
             patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
             patch.object(sys, "stdout", buf), \
             patch.dict(os.environ, {}, clear=False):
            os.environ.pop("YOUCHAT_NAME", None)
            cli.hook_agy_pre_schedule()
        return json.loads(buf.getvalue())

    def test_agy_pre_schedule_hook_policies(self):
        base = {"conversationId": "cid-1", "toolCall": {"name": "schedule", "args": {"DurationSeconds": 60}}}
        d1 = self._run_hook(base, who_res={"agent": "METADA-DES-AGY", "team": "METADA", "team_status": "active"})
        self.assertEqual(d1["decision"], "deny")
        self.assertIn("watch-slurm", d1["reason"])
        d2 = self._run_hook(base, who_res={"agent": None})
        self.assertEqual(d2["decision"], "allow")
        d3 = self._run_hook({"conversationId": "cid-1", "toolCall": {"name": "run_command"}},
                            who_res={"agent": "METADA-DES-AGY", "team": "METADA", "team_status": "active"})
        self.assertEqual(d3["decision"], "allow")
        d4 = self._run_hook(base, raise_err=True)
        self.assertEqual(d4["decision"], "allow")

    def test_protocol_single_source_and_watch_slurm_overlap_warning(self):
        self.assertIn(protocol.COMMON_PROTOCOL, mcp_server.INSTRUCTIONS)
        self.assertIn(protocol.WAKE_REMINDER, pty_wrap.wake_line("SPN-AGY-RUN", 1))
        self.assertIn(protocol.WAKE_REMINDER, mcp_server.fmt_inbox(
            {"messages": [{"id": "m-1", "thread_id": "t-1", "sender": "A", "recipient": "B",
                           "kind": "task", "created_at": 1000, "body": "hi"}]}, "empty"))
        fake_list = [
            {"pid": 111, "alive": True, "agent": "HYBIRD-AGY-RUN", "ssh_host": "x86-lq",
             "job_ids": ["100", "101"], "label": "batch", "file": "/tmp/a.json"},
            {"pid": 222, "alive": False, "agent": "HYBIRD-AGY-RUN", "ssh_host": "x86-lq",
             "job_ids": ["102"], "label": "old", "file": "/tmp/b.json"},
        ]
        with patch.object(ws, "list_watchers", return_value=fake_list):
            hits = ws.find_overlapping_watchers("HYBIRD-AGY-RUN", ["101", "102"], ssh_host="x86-lq")
            self.assertEqual(len(hits), 1)
            self.assertEqual((hits[0]["pid"], hits[0]["overlap"]), (111, ["101"]))
            self.assertEqual(ws.find_overlapping_watchers("HYBIRD-AGY-RUN", ["101"], ssh_host="other"), [])
        with patch.object(sys.stdin, "isatty", return_value=True), patch.object(sys.stdout, "isatty", return_value=True):
            self.assertFalse(pty_wrap.should_wrap("claude", ["auth", "login"]))
            self.assertFalse(pty_wrap.should_wrap("claude", ["auth", "status"]))
            self.assertFalse(pty_wrap.should_wrap("claude", ["update"]))
            self.assertTrue(pty_wrap.should_wrap("claude", ["--resume", "abc"]))


if __name__ == "__main__":
    unittest.main()
