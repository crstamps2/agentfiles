"""Planning must hydrate Jira evidence through TWG, without ACLI credentials."""
import copy
import json
import pathlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import config
import plan


class TicketExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dest = pathlib.Path(self.tmp.name) / "stage" / "ticket.json"
        self.cfg = config.load(config.EXAMPLE_PATH)
        self.issue = {"key": "DEMO-1", "summary": "Card grid", "description": {"type": "doc", "content": []},
                      "status": {"name": "In Progress"}, "labels": ["ui"],
                      "parent": {"key": "DEMO-100"}, "issuelinks": []}
        self.payload = {"apiVersion": "v2", "command": "jira.workitem.get", "data": [self.issue],
                        "meta": {"acquisition": {"requested": 1, "returned": 1, "succeeded": 1,
                                                 "failed": 0, "omitted": 0, "truncated": 0},
                                 "evidence": {"coverage": {"status": "complete"}, "truncation": {"truncated": False}}}}
        self.calls = []

    def cli(self, payload):
        def run(argv, **kwargs):
            self.calls.append(argv)
            if argv[0] != "twg":
                return subprocess.CompletedProcess(argv, 1, "", "unauthorized")
            return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")
        return patch.object(plan.subprocess, "run", side_effect=run)

    def test_export_works_with_twg_when_acli_is_unauthorized(self):
        with self.cli(self.payload), patch.object(config, "load", return_value=self.cfg):
            try:
                result = plan.export_ticket("DEMO-1", self.dest)
            except plan.PlanError as exc:
                self.fail(f"Working TWG must allow planning without ACLI credentials: {exc}")
        self.assertEqual(result, self.dest)
        exported = json.loads(self.dest.read_text())
        self.assertEqual(exported, {"key": "DEMO-1", "fields": {
            "summary": "Card grid", "description": {"type": "doc", "content": []},
            "status": {"name": "In Progress"}, "labels": ["ui"],
            "parent": {"key": "DEMO-100"}, "issuelinks": [],
        }})
        argv = self.calls[0]
        self.assertEqual(argv[:5], ["twg", "jira", "workitem", "get", "DEMO-1"])
        self.assertEqual(argv[argv.index("--site") + 1], "https://example.atlassian.net")
        self.assertEqual(argv[argv.index("--fields") + 1], "summary,description,status,labels,parent,issuelinks")
        self.assertEqual(argv[argv.index("--output-summary") + 1], "none")

    def test_uses_the_explicit_planner_configuration(self):
        import dataclasses
        cfg = dataclasses.replace(self.cfg, jira_base_url="https://other.example.test/browse")
        with self.cli(self.payload), patch.object(config, "load", side_effect=AssertionError("Do not load another config")):
            plan.export_ticket("DEMO-1", self.dest, cfg)
        self.assertEqual(self.calls[0][self.calls[0].index("--site") + 1], "https://other.example.test")

    def test_bad_or_partial_hydration_does_not_overwrite_existing_evidence(self):
        bad = []
        for path, value in ((["data"], []), (["data", 0, "key"], "DEMO-2"),
                            (["meta", "acquisition", "failed"], 1),
                            (["meta", "acquisition", "truncated"], 1),
                            (["meta", "evidence", "coverage", "status"], "partial"),
                            (["command"], "jira.workitem.query"), (["errors"], [{"message": "denied"}])):
            payload = copy.deepcopy(self.payload)
            node = payload
            for key in path[:-1]:
                node = node[key]
            node[path[-1]] = value
            bad.append(payload)
        self.dest.parent.mkdir()
        self.dest.write_text("prior evidence")
        for payload in bad:
            with self.subTest(payload=payload), self.cli(payload):
                with self.assertRaises(plan.PlanError):
                    plan.export_ticket("DEMO-1", self.dest, self.cfg)
            self.assertEqual(self.dest.read_text(), "prior evidence")

    def test_existing_pr_title_reader_uses_the_newest_export(self):
        import dataclasses
        import lifecycle
        cfg = dataclasses.replace(self.cfg, state_root=pathlib.Path(self.tmp.name) / "state")
        old = cfg.state_root / "plans" / "DEMO-1" / "001" / "ticket.json"
        old.parent.mkdir(parents=True)
        old.write_text(json.dumps({"fields": {"summary": "Stale title"}}))
        current = cfg.state_root / "plans" / "DEMO-1" / "002" / "ticket.json"
        with self.cli(self.payload):
            plan.export_ticket("DEMO-1", current, cfg)
        self.assertEqual(lifecycle._ticket_summary(cfg, "DEMO-1"), "Card grid")

    def test_missing_requested_fields_does_not_replace_prior_evidence(self):
        self.dest.parent.mkdir()
        self.dest.write_text("prior evidence")
        issues = [{"key": "DEMO-1"}]
        for name in ("summary", "description", "status", "labels", "issuelinks"):
            issue = copy.deepcopy(self.issue)
            del issue[name]
            issues.append(issue)
        for issue in issues:
            payload = copy.deepcopy(self.payload)
            payload["data"] = [issue]
            with self.subTest(issue=issue), self.cli(payload):
                with self.assertRaises(plan.PlanError):
                    plan.export_ticket("DEMO-1", self.dest, self.cfg)
            self.assertEqual(self.dest.read_text(), "prior evidence")

    def test_omitted_parent_is_normalized_to_null_for_unparented_issues(self):
        payload = copy.deepcopy(self.payload)
        del payload["data"][0]["parent"]
        with self.cli(payload):
            plan.export_ticket("DEMO-1", self.dest, self.cfg)
        self.assertIsNone(json.loads(self.dest.read_text())["fields"]["parent"])

    def test_empty_or_nullable_optional_values_are_preserved(self):
        payload = copy.deepcopy(self.payload)
        payload["data"][0].update(description=None, parent=None, labels=[], issuelinks=[])
        with self.cli(payload):
            plan.export_ticket("DEMO-1", self.dest, self.cfg)
        fields = json.loads(self.dest.read_text())["fields"]
        self.assertIsNone(fields["description"])
        self.assertIsNone(fields["parent"])
        self.assertEqual(fields["labels"], [])
        self.assertEqual(fields["issuelinks"], [])

    def test_cli_failure_is_not_exported_as_ticket_data(self):
        failed = subprocess.CompletedProcess(["twg"], 1, "{\"error\":\"denied\"}", "denied")
        with patch.object(plan.subprocess, "run", return_value=failed):
            with self.assertRaises(plan.PlanError):
                plan.export_ticket("DEMO-1", self.dest, self.cfg)
        self.assertFalse(self.dest.exists())


if __name__ == "__main__":
    unittest.main()
