import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from youchat import processes, pty_wrap


class ChildRollouts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, CODEX_HOME=tmp.name, YOUCHAT_NAME="audit")
        env.start()
        self.addCleanup(env.stop)
        self.dir = Path(tmp.name) / "sessions/2026/12/24"
        self.dir.mkdir(parents=True)
        self.ids = ["019f0000-0000-7000-8000-%012d" % i for i in range(5)]
        self.paths = {}

    def write(self, i, parent=None):
        sid = self.ids[i]
        path = self.dir / ("rollout-2026-12-24T08-21-35-" + sid + ".jsonl")
        source = "vscode" if parent is None else {
            "subagent": {"thread_spawn": {"parent_thread_id": self.ids[parent]}}}
        path.write_text(json.dumps({"type": "session_meta", "payload": {
            "id": sid, "source": source}}) + "\n")
        self.paths[i] = path
        return path

    def resolve(self, arg=0):
        out = "".join("n%s\n" % p for p in self.paths.values()).encode()
        hub = Mock()
        hub.call.side_effect = lambda op, *a, **k: (
            {"agent": "audit", "team": "test"} if op == "whois_session" else
            [{"members": [{"agent": "audit", "session_id": self.ids[0]}]}])
        with patch.object(processes.subprocess, "run", return_value=Mock(stdout=out)):
            self.assertEqual(set(processes.lsof_session_ids([200])),
                             {self.ids[i] for i in self.paths})
            args = ["resume"] if arg is None else ["resume", self.ids[arg]]
            return pty_wrap._resolve_identity(hub, 200, "codex", args)[:2]

    def test_siblings_nested_and_picker(self):
        self.write(2, 1)
        self.write(1, 0)
        self.write(3, 0)
        self.write(0)
        self.assertEqual(self.resolve(), ("audit", self.ids[0]))
        self.assertEqual(self.resolve(None), ("audit", self.ids[0]))
        self.assertEqual(self.resolve(1), ("", ""))
        self.write(4)
        self.assertEqual(self.resolve(), ("", ""))

    def test_cycle_or_missing_parent(self):
        self.write(0)
        self.write(1, 2)
        self.assertEqual(self.resolve(), ("", ""))
        self.write(2, 1)
        self.assertEqual(self.resolve(), ("", ""))

    def test_malformed_missing_or_mismatched_metadata(self):
        self.write(0)
        child = self.write(1, 0)
        child.write_text(child.read_text().replace(self.ids[1], self.ids[2]))
        self.assertEqual(self.resolve(), ("", ""))
        child.write_text("{")
        self.assertEqual(self.resolve(), ("", ""))
        child.unlink()
        self.assertEqual(self.resolve(), ("", ""))

    def test_watcher_delivers_once_with_two_children(self):
        self.write(0)
        self.write(1, 0)
        self.write(2, 0)
        files = "".join("n%s\n" % p for p in self.paths.values()).encode()
        state = dict(stop=False, tui_ready=True, last_key=0, last_out=0, line_dirty=False)
        proc = Mock(pid=200)
        proc.poll.return_value = None
        hub, watcher = Mock(), Mock()
        hub.call.side_effect = lambda op, *a, **k: (
            {"agent": "audit", "team": "test"} if op == "whois_session" else
            [{"members": [{"agent": "audit", "session_id": self.ids[0]}]}])
        msg = dict(seq=7, id="test-id", sender="lead", kind="review_request")

        def call(op, args, **kwargs):
            self.assertEqual(args["agent"], "audit")
            if op == "watch":
                return [msg]
            self.assertEqual(op, "pty_claim")
            self.assertEqual(args["ids"], ["test-id"])
            self.assertEqual(args["session_id"], self.ids[0])
            return [msg]

        watcher.call.side_effect = call
        writes = []

        def write(fd, data):
            writes.append(data)
            if data == b"\r":
                state["stop"] = True

        with patch.object(processes.subprocess, "run", return_value=Mock(stdout=files)), \
                patch.object(pty_wrap, "HubClient", side_effect=[hub, watcher]), \
                patch.object(pty_wrap, "is_session_idle", return_value=True), \
                patch.object(pty_wrap, "_session_mtime", side_effect=[1, 2]), \
                patch.object(pty_wrap.time, "sleep", side_effect=[None, None]), \
                patch.object(pty_wrap.os, "write", side_effect=write):
            pty_wrap._watcher_loop(42, proc, "codex", ["resume", self.ids[0]], state)
        self.assertEqual(writes, [pty_wrap.wake_line("audit", 1, "lead").encode(), b"\r"])
