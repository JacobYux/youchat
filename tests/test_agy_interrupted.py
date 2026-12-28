"""An interrupted Antigravity turn must not block message delivery forever, and a retrying one must not be disturbed."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from youchat import pty_wrap

SID = "01234567-89ab-cdef-0123-456789abcdef"


class InterruptedTurn(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for p in (patch.dict(os.environ, {"HOME": tmp.name}), patch.object(pty_wrap, "HOME", tmp.name)):
            p.start()
            self.addCleanup(p.stop)
        self.log = Path(tmp.name, ".gemini", "antigravity-cli", "brain", SID, ".system_generated", "logs",
                        "transcript.jsonl")
        self.log.parent.mkdir(parents=True)

    def idle(self, still, age=60.0, **step):
        self.log.write_text(json.dumps({"type": "USER_INPUT", "status": "DONE"}) + "\n" + json.dumps(step) + "\n")
        os.utime(self.log, (time.time() - age,) * 2)
        return pty_wrap.is_session_idle("antigravity", SID, still=still)

    def test_stopped_turns_become_idle_once_the_window_is_still(self):
        for step in ({"type": "ERROR_MESSAGE", "status": "DONE"}, {"type": "GENERIC", "status": "CANCELED"},
                     {"type": "GENERIC", "status": "ERROR"}, {"type": "PLANNER_RESPONSE", "status": "ERROR"}):
            self.assertTrue(self.idle(20, **step), step)

    def test_a_turn_that_is_being_retried_stays_busy(self):
        step = {"type": "ERROR_MESSAGE", "status": "DONE"}
        self.assertFalse(self.idle(0.3, **step))        # spinner moving
        self.assertFalse(self.idle(20, age=5, **step))  # error only just logged
        self.assertFalse(pty_wrap.is_session_idle("antigravity", SID))  # caller cannot see the window

    def test_running_or_unanswered_tool_calls_stay_busy_however_still(self):
        self.assertFalse(self.idle(900, type="GENERIC", status="RUNNING"))
        self.assertFalse(self.idle(900, type="PLANNER_RESPONSE", status="DONE", tool_calls=[{"name": "run_command"}]))

    def test_finished_turn_needs_no_waiting(self):
        self.assertTrue(self.idle(0, type="PLANNER_RESPONSE", status="DONE"))

    def test_only_readable_output_counts_as_a_change(self):
        for out in (b"\x1b[?25l\x1b[?2004h\x1b[12;3H", b"\x1b]0;SPN-AGY-DEV\x07", b"\x1b[>4;1m\x1b[=0;1u \r\n", b"\x1b(B\x1b7\x1b8"):
            self.assertFalse(pty_wrap.has_visible_text(out), out)
        for out in ("\x1b[5;1H⣷", "\x1b[2K\x1b[36mWorking...\x1b[0m", "x"):
            self.assertTrue(pty_wrap.has_visible_text(out.encode()), out)


if __name__ == "__main__":
    unittest.main()
