import asyncio
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from youchat import hub, pty_wrap, runner


class NoticeSafety(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "hub.db")
        self.h = hub.Hub(self.path)
        self.addCleanup(lambda: self.h.db.close())
        self.lead = hub.Conn(None)
        self.h.op_hello(self.lead, kind="human", name="lead", host="Mac")
        self.h.op_team_create(self.lead, name="sandbox")
        self.h.op_hello(hub.Conn(None), kind="codex", name="A", host="Mac")
        for agent in ["A", "B"]:
            self.h.op_team_add(
                self.lead,
                team="sandbox",
                agent=agent,
                cli="codex",
                host="Mac",
                session_id="id-" + agent,
            )

    def watch(self, conn, agent="A"):
        return asyncio.run(self.h.op_watch(conn, agent, timeout=0, pty=True))

    def test_no_duplicate_after_reconnect_restart_or_empty_inbox(self):
        h = self.h
        mid = h.op_send(self.lead, to="team:sandbox", body="one")["id"]
        c, other = hub.Conn(None), hub.Conn(None)
        self.assertEqual(len(self.watch(c)), 1)
        self.assertEqual(len(self.watch(other)), 1)
        self.assertEqual(h.op_pty_claim(c, "A", "id-B", [mid]), [])
        self.assertEqual(len(h.op_pty_claim(c, "A", "id-A", [mid])), 1)
        self.assertEqual(h.op_pty_claim(other, "A", "id-A", [mid]), [])
        self.assertEqual(self.watch(other), [])
        self.assertEqual(h._unread_count("A"), 1)
        h.db.close()
        self.h = h = hub.Hub(self.path)
        self.assertEqual(self.watch(hub.Conn(None)), [])
        self.assertEqual(len(self.watch(hub.Conn(None), "B")), 1)
        h.db.execute("UPDATE messages SET created_at=0")
        self.assertNotIn("A", [m["agent"] for m in h._candidates("Mac")])
        h.op_send(self.lead, to="A", body="two")
        self.assertEqual([m["body"] for m in self.watch(c)], ["two"])
        self.assertEqual(h._unread_count("A"), 2)

    def test_temporary_mcp_identity_cannot_trigger_a_turn(self):
        m = self.h.op_send(self.lead, to="B", body="x")
        c = hub.Conn(None)
        self.watch(c, "B")
        self.h.op_hello(hub.Conn(None), kind="codex", host="Mac")
        with self.assertRaises(ValueError):
            self.h.op_pty_claim(c, "B", "id-B", [m["id"]])
        self.h.op_hello(hub.Conn(None), kind="codex", name="B", host="Mac")
        self.assertEqual(len(self.h.op_pty_claim(c, "B", "id-B", [m["id"]])), 1)

    def test_ambiguous_owner_or_already_read(self):
        mid = self.h.op_send(self.lead, to="A", body="x")["id"]
        c = hub.Conn(None)
        self.watch(c)
        self.h.op_team_add(self.lead, team="sandbox", agent="B", session_id="id-A")
        self.assertFalse(self.h.op_pty_claim(c, "A", "id-A", [mid]))
        self.h.op_team_remove(self.lead, team="sandbox", agent="B")
        self.h._fetch_unread("A", 20, True)
        self.assertFalse(self.h.op_pty_claim(c, "A", "id-A", [mid]))


class CodexStartup(unittest.TestCase):
    @patch.object(sys, "platform", "darwin")
    @patch.object(pty_wrap, "HubClient")
    def test_bind_resume_before_start(self, client):
        args = ["resume", "019f0000-0000-7000-8000-000000000001"]
        client.return_value.call.return_value = {"team": "T", "agent": "A"}
        env = {}
        self.assertEqual(pty_wrap.codex_member_args(args, env), ["--no-daemon"] + args)
        self.assertEqual(env["YOUCHAT_NAME"], "A")
        with self.assertRaises(SystemExit):
            pty_wrap.codex_member_args(args, {"YOUCHAT_NAME": "B"})
        self.assertEqual(pty_wrap.codex_member_args([], {}), [])
        self.assertEqual(
            pty_wrap.codex_member_args(["--remote", "unix://"] + args, env),
            ["--remote", "unix://"] + args,
        )

    @patch.object(sys, "platform", "darwin")
    @patch.object(runner.subprocess, "run")
    def test_matched_pair_only(self, verify):
        verify.return_value.returncode = 0
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, HOME=""):
            os.environ["HOME"] = d
            brew = d + "/Caskroom/codex/0.179.0/bin/codex"
            base = Path(d) / ".codex/packages/app-server-daemon"
            folder = base / "releases/0.179.0-test/bin"
            folder.mkdir(parents=True)
            (base / "current").symlink_to(folder.parent)
            for name in ["codex", "codex-code-mode-host"]:
                self.assertEqual(runner.codex_install(brew), brew)
                f = folder / name
                f.write_bytes(b"hello")
                f.chmod(0o700)
            self.assertEqual(
                runner.codex_install(brew), str((folder / "codex").resolve())
            )
            verify.return_value.returncode = 1
            self.assertEqual(runner.codex_install(brew), brew)
            self.assertEqual(
                runner.codex_install("/custom/bin/codex"), "/custom/bin/codex"
            )
            newer = brew.replace("0.179", "0.180")
            self.assertEqual(runner.codex_install(newer), newer)
