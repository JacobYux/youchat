"""Read-only research review lookups against a disposable, socket-free hub."""

import contextlib
import io
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "src"))

from youchat.cli import main
from youchat.hub import Conn, Hub
from youchat.mcp_server import McpServer


class ReviewStatusTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.hub = Hub(os.path.join(directory.name, "hub.db"))
        self.addCleanup(self.hub.db.close)
        self.reader = Conn(None)
        for agent in ("writer", "science", "experiment", "other"):
            self.hub.db.execute(
                "INSERT INTO agents(name, kind, host, created_at, last_seen) VALUES (?, 'codex', '', 0, 0)",
                (agent,),
            )
        self.message("m-result", "writer", "result", "paired wind speed comparison")

    def message(self, message_id, sender, kind, body, thread="t-study"):
        self.hub.db.execute(
            "INSERT INTO messages(id, thread_id, sender, recipient, kind, body, hop, created_at)"
            " VALUES (?, ?, ?, 'writer', ?, ?, 0, 0)", (message_id, thread, sender, kind, body),
        )
        self.hub.db.execute(
            "INSERT INTO deliveries(message_id, recipient) VALUES (?, 'writer')", (message_id,)
        )

    def lookup(self, result_id="m-result", thread="t-study", science="science", experiment="experiment"):
        return self.hub.op_review_status(self.reader, thread_id=thread, result_id=result_id,
                                         science=science, experiment=experiment)

    def test_only_reviews_in_scope_count_without_consuming_messages(self):
        self.message("m-sci", "science", "review", "review m-result approve\nChecked paired stations.")
        for message_id, sender, kind, body, thread in [
            ("m-old", "experiment", "review", "review m-other approve\nChecked.", "t-study"),
            ("m-chat", "experiment", "chat", "review m-result approve\nChecked.", "t-study"),
            ("m-other", "other", "review", "review m-result approve\nChecked.", "t-study"),
            ("m-cross", "experiment", "review", "review m-result approve\nChecked.", "t-elsewhere"),
        ]:
            self.message(message_id, sender, kind, body, thread)
        self.hub.db.execute("PRAGMA query_only = ON")
        result = self.lookup()
        self.assertEqual(result["science"]["status"], "approve")
        self.assertEqual(result["experiment"]["status"], "pending")
        self.assertIsNone(self.reader.name)
        self.assertEqual(self.hub.db.execute("SELECT COUNT(read_at) FROM deliveries").fetchone()[0], 0)

    def test_new_result_starts_with_new_reviews(self):
        self.message("m-early", "experiment", "review", "review m-v2 approve\nBefore revised data existed.")
        self.message("m-sci", "science", "review", "review m-result approve\nOriginal sample.")
        self.message("m-v2", "writer", "result", "updated comparison")
        result = self.lookup(result_id="m-v2")
        self.assertEqual(result["science"]["status"], "pending")
        self.assertEqual(result["experiment"]["status"], "pending")

    def test_latest_targeted_review_supersedes_previous_decision(self):
        self.message("m-1", "science", "review", "review m-result approve\nChecked design.")
        self.message("m-2", "experiment", "review", "review m-result approve\nReproduced scores.")
        self.assertEqual(self.lookup()["experiment"]["status"], "approve")
        self.message("m-3", "experiment", "review", "review m-result revise\nFound duplicate stations.")
        self.message("m-4", "experiment", "review", "review m-else approve\nAnother comparison.")
        self.assertEqual(self.lookup()["experiment"]["status"], "revise")
        self.message("m-5", "experiment", "review", "review m-result approve\n   ")
        self.assertEqual(self.lookup()["experiment"]["status"], "invalid")
        self.message("m-6", "science", "review", "review m-result maybe\nLimited sample.")
        self.assertEqual(self.lookup()["science"]["status"], "invalid")

    def test_rejects_self_review_shared_reviewer_and_wrong_target(self):
        self.message("m-task", "writer", "task", "generate scores")
        for args in ({"science": "experiment"}, {"science": "writer"}, {"experiment": "writer"},
                     {"thread": "t-elsewhere"}, {"result_id": "m-task"}, {"result_id": "m-missing"}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.lookup(**args)

    def test_cli_and_mcp_show_same_review_and_its_evidence(self):
        self.message("m-sci", "science", "review", "review m-result revise\nSee sample-pairs.csv\nSecond line.")
        args = dict(thread_id="t-study", result_id="m-result", science="science", experiment="experiment")
        server = McpServer()
        with patch.object(server.hub, "call", return_value=self.lookup()) as call:
            rendered = server.tool_get_review_status(**args)
            call.assert_called_once_with("review_status", args)
            call.reset_mock()
            with patch("youchat.cli.HubClient", return_value=server.hub), contextlib.redirect_stdout(io.StringIO()) as out:
                main(["review-status", "t-study", "m-result", "--science", "science", "--experiment", "experiment"])
            call.assert_called_once_with("review_status", args)
        self.assertEqual(out.getvalue().strip(), rendered)
        self.assertIn("\n    See sample-pairs.csv\n    Second line.\nexperiment", rendered)
        for text in ("m-result", "m-sci", "revise", "sample-pairs.csv", "pending"):
            self.assertIn(text, rendered)
