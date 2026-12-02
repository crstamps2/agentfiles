import contextlib
import dataclasses
import io
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

import cohort
import config
import runner
from test_config import fixture_toml


class CohortGrowthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = pathlib.Path(self.tmp.name)
        self.path = root / "hopper.toml"
        text = fixture_toml().replace("\ncapacity = 4", "\ncapacity = 2")
        text = text.replace('state_root = "~/.local/state/agent-loop"', f'state_root = "{root}/state"')
        text = text.replace('pi_agents_dir = "~/.pi/agent/agents"', f'pi_agents_dir = "{root}/agents"')
        self.path.write_text(text)
        self.cfg = config.load(self.path)
        self.cfg.ensure_dirs()
        cohort.initialize(self.cfg, capacity=2)
        cohort.reserve(self.cfg, "DEMO-1", "drip")
        cohort.activate(self.cfg, "DEMO-1")
        cohort.reserve(self.cfg, "DEMO-2", "drip")
        self.target = self.cfg.state_root / "cohort.json"

    def test_growth_preserves_existing_members_and_order_without_admission(self):
        before = cohort.load(self.cfg)
        artifact = self.cfg.ticket_dir("DEMO-3") / "INTERACTIVE.json"
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text('{"mode":"interactive"}')
        value = cohort.grow(dataclasses.replace(self.cfg, cohort_capacity=7))
        actual = cohort.load(self.cfg)
        self.assertEqual(actual.capacity, 7)
        self.assertEqual(actual.hard_capacity, 7)
        self.assertEqual(actual.slots[:2], before.slots)
        self.assertEqual([s.ticket for s in actual.slots], ["DEMO-1", "DEMO-2", None, None, None, None, None])
        self.assertEqual([s.slot for s in actual.slots], [1, 2, 3, 4, 5, 6, 7])
        self.assertEqual(actual.next_admission_sequence, before.next_admission_sequence)
        self.assertEqual(actual.generation, before.generation + 1)
        self.assertEqual(actual.history[:-1], before.history)
        self.assertEqual(actual.history[-1]["event"], "capacity-increased")
        self.assertEqual((actual.history[-1]["from"], actual.history[-1]["to"]), (2, 7))
        self.assertEqual(value, actual)
        self.assertEqual(artifact.read_text(), '{"mode":"interactive"}')
        self.assertFalse(self.target.with_suffix(".json.tmp").exists())

    def test_preview_does_not_change_the_existing_ledger(self):
        before = self.target.read_bytes()
        value = cohort.grow(dataclasses.replace(self.cfg, cohort_capacity=7), dry_run=True)
        self.assertEqual(value.capacity, 7)
        self.assertEqual(self.target.read_bytes(), before)
        self.assertEqual(cohort.members(self.cfg), ["DEMO-1", "DEMO-2"])

    def test_equal_capacity_is_an_idempotent_noop(self):
        before = self.target.read_bytes()
        inode = self.target.stat().st_ino
        cohort.grow(self.cfg)
        self.assertEqual(self.target.read_bytes(), before)
        self.assertEqual(self.target.stat().st_ino, inode)

    def test_shrinking_cannot_evict_or_renumber_members(self):
        before = self.target.read_bytes()
        with self.assertRaises(cohort.CohortError):
            cohort.grow(dataclasses.replace(self.cfg, cohort_capacity=1))
        self.assertEqual(self.target.read_bytes(), before)

    def test_invalid_configured_capacity_is_rejected_without_changes(self):
        before = self.target.read_bytes()
        for capacity in (0, -1, 8, True, "7"):
            with self.subTest(capacity=capacity):
                with self.assertRaises(cohort.CohortError):
                    cohort.grow(dataclasses.replace(self.cfg, cohort_capacity=capacity))
                self.assertEqual(self.target.read_bytes(), before)

    def test_growth_cannot_raise_a_lower_existing_hard_ceiling(self):
        value = cohort.load(self.cfg)
        value.hard_capacity = 4
        cohort.save(self.cfg, value)
        before = self.target.read_bytes()
        with self.assertRaises(cohort.CohortError):
            cohort.grow(dataclasses.replace(self.cfg, cohort_capacity=7))
        self.assertEqual(self.target.read_bytes(), before)

    def test_growth_requires_an_existing_valid_cohort(self):
        for content in ("not-json", '{"schema_version":99}'):
            self.target.write_text(content)
            with self.subTest(content=content):
                with self.assertRaises(cohort.CohortError):
                    cohort.grow(dataclasses.replace(self.cfg, cohort_capacity=7))
                self.assertEqual(self.target.read_text(), content)
        self.target.unlink()
        with self.assertRaises(cohort.CohortError):
            cohort.grow(dataclasses.replace(self.cfg, cohort_capacity=7))
        self.assertFalse(self.target.exists())

    def test_growth_cannot_bypass_another_live_cohort_lease(self):
        code = ('import locks,pathlib,sys; lease=locks.Lease(pathlib.Path(sys.argv[1])/"locks/cohort","test-owner"); '
                'assert lease.acquire(hold=True); print("ready",flush=True); sys.stdin.readline(); lease.release()')
        proc = subprocess.Popen([sys.executable, "-B", "-c", code, str(self.cfg.state_root)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            assert proc.stdout is not None
            self.assertEqual(proc.stdout.readline().strip(), "ready")
            before = self.target.read_bytes()
            with self.assertRaises(cohort.CohortError):
                cohort.grow(dataclasses.replace(self.cfg, cohort_capacity=7))
            self.assertEqual(self.target.read_bytes(), before)
        finally:
            proc.communicate("release\n", timeout=5)

    def test_cli_requires_an_explicit_preview_or_apply_mode(self):
        self.path.write_text(self.path.read_text().replace("capacity = 2", "capacity = 7"))
        before = self.target.read_bytes()
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            runner.main(["--config", str(self.path), "cohort-grow"])
        self.assertEqual(error.exception.code, 2)
        self.assertEqual(self.target.read_bytes(), before)

    def test_cli_preview_and_apply_keep_membership_and_require_explicit_apply(self):
        self.path.write_text(self.path.read_text().replace("capacity = 2", "capacity = 7"))
        before = self.target.read_bytes()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rc = runner.main(["--config", str(self.path), "cohort-grow", "--dry-run"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue())["capacity"], 7)
        self.assertEqual(self.target.read_bytes(), before)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rc = runner.main(["--config", str(self.path), "cohort-grow", "--apply"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue())["capacity"], 7)
        self.assertEqual(cohort.members(self.cfg), ["DEMO-1", "DEMO-2"])
        self.assertEqual(cohort.available(self.cfg), 5)
