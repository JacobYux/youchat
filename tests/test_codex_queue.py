import subprocess
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from youchat.runner import Runner, newest_runnable  # noqa: E402


class CodexQueue(unittest.TestCase):
    def setUp(self):
        self.runner = Runner.__new__(Runner)
        self.sid = "11111111-2222-3333-4444-555555555555"
        self.job = {
            "agent": "TEST-CODEX",
            "cli": "codex",
            "options": {"codex_queue": True},
            "prompt": "Read your YouChat inbox",
            "unread": 1,
            "wake_id": 12,
        }

    def test_unwatched_opted_in_session(self):
        with patch("youchat.runner.running_session_ids", return_value={self.sid}), \
             patch("youchat.pty_wrap.is_session_idle", return_value=True), \
             patch("youchat.runner.which", return_value="/test/codex"), \
             patch("youchat.runner.subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as run, \
             patch.object(self.runner, "_wait_for_inbox_read", return_value=True), \
             patch.object(self.runner, "_done") as done:
            self.assertTrue(self.runner._drive_codex_queue(self.job, self.sid))
        self.assertEqual(run.call_args.args[0], ["/test/codex", "queue", "--thread", self.sid,
                                                "--message", self.job["prompt"], "--resume"])
        done.assert_called_once_with(self.job, 0, None, "codex queue")

    def test_existing_delivery_takes_precedence(self):
        with patch("youchat.runner.running_session_ids") as running:
            self.assertFalse(self.runner._drive_codex_queue(dict(self.job, watched=True), self.sid))
            self.assertFalse(self.runner._drive_codex_queue(dict(self.job, options={}), self.sid))
            self.assertFalse(self.runner._drive_codex_queue(dict(self.job, cli="claude"), self.sid))
            running.assert_not_called()

    def test_offline_or_active_session_uses_existing_runner(self):
        with patch("youchat.runner.running_session_ids", return_value=set()):
            self.assertFalse(self.runner._drive_codex_queue(self.job, self.sid))
        with patch("youchat.runner.running_session_ids", return_value={self.sid}), \
             patch("youchat.pty_wrap.is_session_idle", return_value=False):
            self.assertFalse(self.runner._drive_codex_queue(self.job, self.sid))

    def test_rejection_preserves_fallback(self):
        with patch("youchat.runner.running_session_ids", return_value={self.sid}), \
             patch("youchat.pty_wrap.is_session_idle", return_value=True), \
             patch("youchat.runner.which", return_value="/test/codex"), \
             patch("youchat.runner.subprocess.run", return_value=subprocess.CompletedProcess([], 1)), \
             patch.object(self.runner, "_done") as done:
            self.assertFalse(self.runner._drive_codex_queue(self.job, self.sid))
        done.assert_not_called()

    def test_no_receipt_leaves_mail_pending(self):
        with patch("youchat.runner.running_session_ids", return_value={self.sid}), \
             patch("youchat.pty_wrap.is_session_idle", return_value=True), \
             patch("youchat.runner.which", return_value="/test/codex"), \
             patch("youchat.runner.subprocess.run", return_value=subprocess.CompletedProcess([], 0)), \
             patch.object(self.runner, "_wait_for_inbox_read", return_value=False), \
             patch.object(self.runner, "_done") as done:
            self.assertTrue(self.runner._drive_codex_queue(self.job, self.sid))
        done.assert_called_once_with(self.job, None, None, "busy")


class VersionedInstalls(unittest.TestCase):
    def test_newest_runnable_skips_placeholders_and_sorts_numerically(self):
        with tempfile.TemporaryDirectory() as directory:
            for name, data, mode in [
                ("2.1.99", b"old", 0o700),
                ("2.1.345", b"current", 0o700),
                ("2.1.346", b"", 0o700),
                ("2.1.347", b"partial", 0o600),
            ]:
                path = Path(directory, name)
                path.write_bytes(data)
                path.chmod(mode)
            self.assertEqual(newest_runnable(str(Path(directory, "*"))),
                             str(Path(directory, "2.1.345")))
