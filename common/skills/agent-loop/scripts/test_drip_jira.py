"""Jira admission reads must use complete TWG responses, not ACLI credentials."""
import dataclasses
import json
import subprocess
import unittest
from unittest.mock import patch

import config
import drip


def issue(key, summary="Card", status="Selected for Work", assignee=None):
    return {"key": key, "summary": summary, "status": {"name": status}, "assignee": assignee}


def page(issues, more=False, cursor=None):
    return {"apiVersion": "v2", "command": "jira.workitem.query", "data": {"issues": issues},
            "pageInfo": {"hasNextPage": more, "nextCursor": cursor}}


class DripJiraTests(unittest.TestCase):
    def setUp(self):
        self.cfg = dataclasses.replace(config.load(config.EXAMPLE_PATH),
                                       jira_base_url="https://example.atlassian.net/browse")
        self.cfg.drip.update(epics=["DEMO-100"], issue_types=["Task"],
                             jql_extra="key in (DEMO-1, DEMO-2)")
        self.calls = []

    def cli(self, payloads):
        responses = iter(payloads)

        def run(argv, **kwargs):
            self.calls.append(argv)
            if argv[0] != "twg":
                return subprocess.CompletedProcess(argv, 1, "", "unauthorized")
            return subprocess.CompletedProcess(argv, 0, json.dumps(next(responses)), "")

        return patch.object(drip.subprocess, "run", side_effect=run)

    def test_board_works_with_twg_when_acli_is_unauthorized(self):
        with self.cli([page([issue("DEMO-1"), issue("DEMO-2", "Row", assignee={"emailAddress": "owner@example.org"})])]):
            try:
                rows = drip.board(self.cfg)
            except RuntimeError as exc:
                self.fail(f"Working TWG must not depend on ACLI authentication: {exc}")
        self.assertEqual(rows, [
            {"key": "DEMO-1", "summary": "Card", "status": "Selected for Work", "assignee": None},
            {"key": "DEMO-2", "summary": "Row", "status": "Selected for Work", "assignee": "owner@example.org"},
        ])
        argv = self.calls[0]
        self.assertEqual(argv[:4], ["twg", "jira", "workitem", "query"])
        self.assertEqual(argv[argv.index("--site") + 1], "https://example.atlassian.net")
        self.assertEqual(argv[argv.index("--jql") + 1],
                         'parent = DEMO-100 AND statusCategory != Done AND issuetype in ("Task") '
                         'AND (key in (DEMO-1, DEMO-2)) ORDER BY Rank ASC')
        self.assertEqual(argv[argv.index("--output-summary") + 1], "none")
        self.assertEqual(argv[argv.index("--output") + 1], "json")

    def test_board_collects_every_page_in_rank_order(self):
        with self.cli([page([issue("DEMO-1")], more=True, cursor="page-two"), page([issue("DEMO-2")])]):
            self.assertEqual([row["key"] for row in drip.board(self.cfg)], ["DEMO-1", "DEMO-2"])
        self.assertNotIn("--after", self.calls[0])
        self.assertEqual(self.calls[1][self.calls[1].index("--after") + 1], "page-two")

    def test_terminal_page_can_omit_page_info_as_twg_does(self):
        for count in (1, 100):
            rows = [issue(f"DEMO-{n}") for n in range(1, count + 1)]
            payload = page(rows)
            del payload["pageInfo"]
            with self.subTest(count=count), self.cli([page([issue("DEMO-0")], True, "last"), payload]):
                self.assertEqual([row["key"] for row in drip.board(self.cfg)],
                                 ["DEMO-0"] + [f"DEMO-{n}" for n in range(1, count + 1)])

    def test_dependency_completion_is_read_through_twg(self):
        with self.cli([page([issue("DEMO-3", status="Closed")])]):
            self.assertEqual(drip.done_in_jira(["DEMO-3", "DEMO-4"], self.cfg), {"DEMO-3"})
        self.assertEqual(self.calls[0][self.calls[0].index("--jql") + 1],
                         "key in (DEMO-3,DEMO-4) AND statusCategory = Done")

    def test_no_dependencies_needs_no_jira_request(self):
        with self.cli([]):
            self.assertEqual(drip.done_in_jira([], self.cfg), set())
        self.assertEqual(self.calls, [])

    def test_error_and_incomplete_responses_fail_closed(self):
        bad = [
            {"errors": [{"message": "denied"}], **page([])},
            {"data": {}, "pageInfo": {"hasNextPage": False}},
            page(None),
            {"apiVersion": "v2", "command": "jira.workitem.query", "data": {"issues": []}, "pageInfo": {}},
            {"apiVersion": "v2", "command": "jira.workitem.query", "data": {"issues": []}, "pageInfo": None},
            page([None]),
            page([{"key": "DEMO-1"}]),
            page([issue("DEMO-1")], more=True),
        ]
        for payload in bad:
            with self.subTest(payload=payload), self.cli([payload]):
                with self.assertRaisesRegex(RuntimeError, "TWG"):
                    drip.board(self.cfg)

    def test_repeated_cursor_fails_instead_of_returning_partial_board(self):
        with self.cli([page([issue("DEMO-1")], True, "same"), page([issue("DEMO-2")], True, "same")]):
            with self.assertRaisesRegex(RuntimeError, "TWG.*pagination"):
                drip.board(self.cfg)

    def test_twg_failure_is_not_treated_as_an_empty_board_or_retried_via_acli(self):
        failed = subprocess.CompletedProcess(["twg"], 1, "", "unauthorized")
        with patch.object(drip.subprocess, "run", return_value=failed):
            with self.assertRaisesRegex(RuntimeError, "TWG"):
                drip.board(self.cfg)


if __name__ == "__main__":
    unittest.main()
