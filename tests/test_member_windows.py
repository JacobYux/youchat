"""Member windows that youchat cannot deliver to: a busy session waits instead of leaving a bare shell, a
Codex / Antigravity member started without its session id is warned about, and the runner backs off instead
of retrying an open, undeliverable session every 80 s."""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from youchat import hub as hub_mod  # noqa: E402
from youchat.cli import _remote_member_command, _wait_then_run, tmux_setup_script  # noqa: E402
from youchat.pty_wrap import unidentified_member_hint  # noqa: E402

FREE_SID = "99999999-8888-7777-6666-555555555555"
TEAM = {"name": "T", "members": [{"agent": "T-CDX", "cli": "codex", "session_id": FREE_SID, "cwd": "/tmp"}]}


class WaitingWindow(unittest.TestCase):
    def test_free_session_starts_right_away(self):
        script = _wait_then_run("T-CDX", FREE_SID, "echo STARTED", then_shell=False)
        out = subprocess.run(["/bin/sh", "-c", script], stdout=subprocess.PIPE, timeout=60).stdout.decode()
        self.assertIn("STARTED", out)
        self.assertIn("T-CDX", out)

    def test_busy_member_window_waits_instead_of_a_bare_shell(self):
        script = tmux_setup_script(TEAM, already_open={"T-CDX"})
        self.assertIn("while _yc_ids=", script)
        self.assertNotIn("session in use by another CLI process", script)

    def test_member_without_session_keeps_the_old_message(self):
        team = {"name": "T", "members": [{"agent": "T-NEW", "cli": "codex", "session_id": "", "cwd": "/tmp"}]}
        self.assertIn("session in use by another CLI process", tmux_setup_script(team, already_open={"T-NEW"}))

    def test_remote_member_waits_too(self):
        cmd = _remote_member_command(TEAM["members"][0], "codex resume %s" % FREE_SID)
        self.assertIn("while _yc_ids=", cmd)
        self.assertFalse(cmd.rstrip().endswith("-l"))  # ssh -t ends with the member, not an extra shell


class FakeHub:
    def __init__(self, teams):
        self.teams = teams

    def call(self, op, args=None, timeout=15):
        assert op == "teams"
        return self.teams


class UnidentifiedHint(unittest.TestCase):
    def hint(self, cli, args, name="T-CDX", teams=None):
        with patch.dict(os.environ, {"YOUCHAT_NAME": name}):
            return unidentified_member_hint(cli, args, FakeHub(teams if teams is not None else [TEAM]))

    def test_codex_picker_start_in_member_window_is_warned(self):
        text = self.hint("codex", ["--yolo"])
        self.assertIn("youchat open T", text)
        self.assertIn("codex resume %s" % FREE_SID, text)

    def test_start_with_session_id_is_fine(self):
        self.assertEqual(self.hint("codex", ["resume", FREE_SID, "--yolo"]), "")
        self.assertEqual(self.hint("antigravity", ["--conversation=" + FREE_SID]), "")

    def test_not_a_member_window_or_no_session_yet(self):
        with patch.dict(os.environ, {"YOUCHAT_NAME": ""}):
            self.assertEqual(unidentified_member_hint("codex", ["--yolo"], FakeHub([TEAM])), "")
        fresh = [{"name": "T", "members": [{"agent": "T-CDX", "cli": "codex", "session_id": ""}]}]
        self.assertEqual(self.hint("codex", ["--yolo"], teams=fresh), "")
        self.assertEqual(self.hint("claude", []), "")  # Claude sessions are found through its own registry


class BusyBackoff(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ycb")
        self.hub = hub_mod.Hub(os.path.join(self.tmp, "hub.db"))

    def done(self, note):
        self.hub.op_runner_done(None, "A", 1, note=note)
        return self.hub.last_wake["A"] - time.time()

    def test_busy_retries_back_off_then_reset(self):
        gaps = [round(self.done("busy")) for _ in range(6)]
        self.assertEqual(gaps, [60, 120, 240, 480, 900, 900])
        self.assertLessEqual(self.done(""), 1)  # a real wake resets the back-off
        self.assertEqual(round(self.done("busy")), 60)


if __name__ == "__main__":
    unittest.main()
