"""Tests for zero-token Slurm background watcher (`youchat watch-slurm`)."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from youchat import watch_slurm as ws


def _job(jid, state, exit_code="", reason="", elapsed="00:10:00", nodes="n1", name="job"):
    return {"job_id": jid, "state": state, "raw_state": state, "exit_code": exit_code,
            "elapsed": elapsed, "nodes": nodes, "name": name, "reason": reason, "source": "squeue"}


class WatchSlurmHelpers(unittest.TestCase):
    def test_parse_job_ids_and_validation(self):
        self.assertEqual(ws.parse_job_ids(["101, 102", "102", "103_0"]), ["101", "102", "103_0"])
        with self.assertRaises(ValueError):
            ws.parse_job_ids(["123;rm -rf /"])
        with self.assertRaises(ValueError):
            ws.parse_job_ids([""])

    def test_parse_probe_output_prefers_squeue_and_reads_mtime(self):
        raw = "\n".join([
            ws.SQUEUE_MARK,
            "101|RUNNING|(None)|01:02:03|node01|wrf0",
            "102|PENDING|(Resources)|0:00||wrf1",
            ws.SACCT_MARK,
            "101|PENDING|0:0|00:00:00||wrf0",
            "103_0|COMPLETED|0:0|00:15:00|node02|arr0",
            ws.LOG_MARK,
            "1700001234",
        ])
        states, mtime = ws.parse_probe_output(raw, ["101", "102", "103_0"])
        self.assertEqual((states["101"]["state"], states["101"]["source"]), ("RUNNING", "squeue"))
        self.assertEqual(states["102"]["reason"], "Resources")
        self.assertEqual((states["103_0"]["state"], states["103_0"]["exit_code"]), ("COMPLETED", "0:0"))
        self.assertEqual(mtime, 1700001234.0)

    def test_classify_job_variants(self):
        self.assertEqual(ws.classify_job(_job("1", "RUNNING"))[0], "active")
        self.assertEqual(ws.classify_job(_job("1", "PENDING", reason="Priority"))[0], "active")
        self.assertEqual(ws.classify_job(_job("1", "PENDING", reason="DependencyNeverSatisfied"))[0], "anomaly")
        self.assertEqual(ws.classify_job(_job("1", "COMPLETED", exit_code="0:0"))[0], "completed")
        self.assertEqual(ws.classify_job(_job("1", "COMPLETED", exit_code="1:0"))[0], "anomaly")
        self.assertEqual(ws.classify_job(_job("1", "TIMEOUT", exit_code="0:15"))[0], "anomaly")
        self.assertEqual(ws.classify_job(None)[0], "missing")


class SlurmWatcherTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state_file = os.path.join(tmp.name, "watch.json")
        self.now = [1000.0]
        self.sent = []

    def _make(self, jids, probes, **kw):
        it = iter(probes)
        def probe():
            res = next(it)
            if isinstance(res, Exception):
                raise res
            return res
        def send(agent, body, thread_id=None, kind="task"):
            self.sent.append((agent, body, thread_id, kind))
            return {"id": "m-1"}
        return ws.SlurmWatcher(
            "SPN-AGY-RUN", jids, thread_id="t-1", label="batch",
            state_file=self.state_file, probe_fn=probe, send_fn=send,
            clock=lambda: self.now[0], **kw)

    def test_normal_active_sends_zero_and_all_completed_wakes_once(self):
        w = self._make(["10", "11"], [
            ({"10": _job("10", "PENDING", reason="Resources"), "11": _job("11", "RUNNING")}, None),
            ({"10": _job("10", "RUNNING"), "11": _job("11", "COMPLETED", exit_code="0:0")}, None),
            ({"10": _job("10", "COMPLETED", exit_code="0:0"), "11": _job("11", "COMPLETED", exit_code="0:0")}, None),
        ])
        self.assertFalse(w.poll_once())
        self.assertFalse(w.poll_once())
        self.assertEqual(self.sent, [])
        with open(self.state_file) as f:
            self.assertEqual(json.load(f)["status"], "watching")
        self.assertTrue(w.poll_once())
        self.assertEqual(len(self.sent), 1)
        self.assertIn("全部完成", self.sent[0][1])

    def test_anomaly_wakes_once_and_sibling_completion_gives_final_summary(self):
        w = self._make(["10", "11"], [
            ({"10": _job("10", "FAILED", exit_code="1:0"), "11": _job("11", "RUNNING")}, None),
            ({"10": _job("10", "FAILED", exit_code="1:0"), "11": _job("11", "RUNNING")}, None),
            ({"10": _job("10", "FAILED", exit_code="1:0"), "11": _job("11", "COMPLETED", exit_code="0:0")}, None),
        ])
        self.assertFalse(w.poll_once())
        self.assertEqual(len(self.sent), 1)
        self.assertIn("异常", self.sent[0][1])
        self.assertFalse(w.poll_once())  # no duplicate alert
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(w.poll_once())   # sibling done -> final terminal summary
        self.assertEqual(len(self.sent), 2)
        self.assertIn("全部终态", self.sent[1][1])

    def test_max_pending_and_notify_each(self):
        w = self._make(["20", "21"], [
            ({"20": _job("20", "PENDING", reason="Resources"), "21": _job("21", "RUNNING")}, None),
            ({"20": _job("20", "PENDING", reason="Resources"), "21": _job("21", "COMPLETED", exit_code="0:0")}, None),
            ({"20": _job("20", "PENDING", reason="Resources"), "21": _job("21", "COMPLETED", exit_code="0:0")}, None),
        ], max_pending_min=30, notify_each=True)
        self.assertFalse(w.poll_once())
        self.now[0] += 600
        self.assertFalse(w.poll_once())
        self.assertEqual(len(self.sent), 1)
        self.assertIn("单项完成", self.sent[0][1])
        self.now[0] += 1300  # total 31.7 min > 30 min
        self.assertFalse(w.poll_once())
        self.assertEqual(len(self.sent), 2)
        self.assertIn("exceeds 30 min", self.sent[1][1])

    def test_log_stall_resets_after_pending_and_alerts_when_stuck(self):
        w = self._make(["30"], [
            ({"30": _job("30", "PENDING", reason="Resources")}, None),
            ({"30": _job("30", "RUNNING")}, None),
            ({"30": _job("30", "RUNNING")}, 2000.0),
            ({"30": _job("30", "RUNNING")}, 2000.0),
        ], log_file="/tmp/run.log", stall_min=20)
        self.assertFalse(w.poll_once())
        self.now[0] += 3600  # 60 min pending must NOT trigger stall on first RUNNING poll
        self.assertFalse(w.poll_once())
        self.assertEqual(self.sent, [])
        self.now[0] += 300
        self.assertFalse(w.poll_once())
        self.now[0] += 1300  # > 20 min unchanged mtime while RUNNING
        self.assertFalse(w.poll_once())
        self.assertEqual(len(self.sent), 1)
        self.assertIn("unchanged", self.sent[0][1])

    def test_missing_lag_tolerates_one_poll_and_probe_errors_alert_at_three(self):
        w = self._make(["40"], [
            RuntimeError("ssh timeout"),
            RuntimeError("ssh timeout"),
            RuntimeError("ssh timeout"),
            ({}, None),
            ({}, None),
        ])
        self.assertFalse(w.poll_once())
        self.assertFalse(w.poll_once())
        self.assertEqual(self.sent, [])
        self.assertFalse(w.poll_once())
        self.assertEqual(len(self.sent), 1)
        self.assertIn("连续 3 次查询", self.sent[0][1])
        self.assertFalse(w.poll_once())  # 1st missing poll tolerated (sacct lag)
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(w.poll_once())   # 2nd missing poll -> anomaly + terminal
        self.assertEqual(len(self.sent), 2)
        self.assertIn("not found", self.sent[1][1])


if __name__ == "__main__":
    unittest.main()
