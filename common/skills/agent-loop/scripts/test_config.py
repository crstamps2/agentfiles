# test_config.py
import os, pathlib, re, tempfile, unittest
import config

MINI = """
[hopper]
epic = "ZIP-1"
owned_epics = ["ZIP-1"]
[[hopper.tickets]]
key = "ZIP-10"
[[hopper.tickets]]
key = "ZIP-11"
deps = ["ZIP-10"]
pin_arm = "cloud"
[paths]
state_root = "{root}"
cmux_chain_dir = "/tmp/cc"
pi_agents_dir = "/tmp/agents"
[timeouts]
heavy_stage_s = 10
light_stage_s = 5
[admission]
compressor_pct_max = 25.0
load_per_core_max = 1.0
disk_free_gb_min = 20.0
require_ac_power = true
defer_max_s = 60
[budgets]
premium_daily_usd = 1.0
premium_monthly_usd = 2.0
total_unattended_daily_usd = 3.0
cloud_starter_credit_usd = 0.0
ci_rerun_max = 5
[protection]
protected_paths = ["bin/"]
test_path_globs = ["test/**"]
[arms]
alternate = ["cloud", "local"]
[outcomes]
primary = "p"
secondary = []
[project]
configured = true
github_repo = "example-org/example-app"
jira_base_url = "https://example.atlassian.net/browse"
operator_email = "operator@example.org"
worktrees_root = "{root}/worktrees"
"""

def fixture_toml():
    """Public template with explicit unit-test settings, never the operator's file."""
    text = config.EXAMPLE_PATH.read_text()
    text = re.sub(r"^configured = false.*$", "configured = true", text, flags=re.M)
    text = re.sub(r"^capacity = 2.*$", "capacity = 4", text, flags=re.M)
    return re.sub(r"^max_open = 10.*$", "# Workspace-capacity tests enable their own mocked inventory.", text, flags=re.M)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = pathlib.Path(self.tmp.name) / "hopper.toml"
        self.path.write_text(MINI.format(root=self.tmp.name + "/state"))
    def tearDown(self):
        self.tmp.cleanup()

    def test_loads_tickets_in_order_with_deps_and_pin(self):
        c = config.load(self.path)
        self.assertEqual(c.epic, "ZIP-1")
        self.assertEqual(list(c.tickets), ["ZIP-10", "ZIP-11"])
        self.assertEqual(c.tickets["ZIP-11"].deps, ["ZIP-10"])
        self.assertEqual(c.tickets["ZIP-11"].pin_arm, "cloud")
        self.assertIsNone(c.tickets["ZIP-10"].pin_arm)

    def test_every_drip_epic_must_be_runner_owned(self):
        # The spinup work-listener skips only owned epics; a drip epic it does not skip gets spun up twice.
        self.path.write_text(MINI.format(root=self.tmp.name + "/state") + '\n[drip]\nepics = ["ZIP-1", "ZIP-2"]\n')
        with self.assertRaises(config.ConfigError):
            config.load(self.path)

    def test_example_owns_every_drip_epic(self):
        cfg = config.load(config.EXAMPLE_PATH)
        epics = cfg.drip["epics"]
        self.assertEqual(epics[0], "DEMO-100")
        self.assertTrue(set(epics) <= set(cfg.owned_epics))

    def test_ticket_index_alternates_for_tickets_outside_the_hopper_list(self):
        cfg = config.load(self.path)
        self.assertEqual(cfg.ticket_index("ZIP-10"), 1); self.assertEqual(cfg.ticket_index("ZIP-11"), 2)
        self.assertNotEqual(cfg.ticket_index("ZIP-4275") % 2, cfg.ticket_index("ZIP-4284") % 2)

    def test_cohort_capacity_is_four_and_hard_ceiling_is_seven(self):
        loaded = config.load(self.path)
        self.assertEqual(loaded.cohort_capacity, 4)
        self.assertEqual(loaded.hard_capacity, 7)

    def test_cohort_capacity_comes_from_hopper_and_never_exceeds_seven(self):
        self.path.write_text(MINI.format(root=self.tmp.name + "/state") + "\n[cohort]\ncapacity = 2\n")
        self.assertEqual(config.load(self.path).cohort_capacity, 2)
        self.path.write_text(MINI.format(root=self.tmp.name + "/state") + "\n[cohort]\ncapacity = 8\n")
        with self.assertRaises(config.ConfigError):
            config.load(self.path)

    def test_example_runs_two_workspaces_at_a_time(self):
        self.assertEqual(config.load(config.EXAMPLE_PATH).cohort_capacity, 2)
        self.assertEqual(config.load(config.EXAMPLE_PATH).drip["max_in_flight"], 2)

    def test_more_than_seven_tickets_in_flight_is_refused(self):
        # Owner decision, 2026-10-08: never more than 7 tickets processing.
        self.path.write_text(MINI.format(root=self.tmp.name + "/state") + '\n[drip]\nmax_in_flight = 8\n')
        with self.assertRaises(config.ConfigError):
            config.load(self.path)
        example = config.load(config.EXAMPLE_PATH)
        self.assertLessEqual(example.drip.get("max_in_flight", example.cohort_capacity), 7)

    def test_paths_expand_user_and_ticket_dir(self):
        c = config.load(self.path)
        self.assertTrue(c.state_root.is_absolute())
        self.assertEqual(c.ticket_dir("ZIP-10"), c.state_root / "tickets" / "ZIP-10")

    def test_ensure_dirs_creates_layout_with_0700(self):
        c = config.load(self.path)
        c.ensure_dirs()
        for sub in ("tickets", "locks", "attempts"):
            self.assertTrue((c.state_root / sub).is_dir())
        self.assertEqual(oct(c.state_root.stat().st_mode & 0o777), "0o700")

    def test_default_path_is_hopper_toml_beside_scripts(self):
        self.assertEqual(config.DEFAULT_PATH.name, "hopper.toml")
        self.assertEqual(config.DEFAULT_PATH.parent.name, "agent-loop")

    def test_missing_required_table_raises(self):
        self.path.write_text("[hopper]\nepic='X'\n")
        with self.assertRaises(config.ConfigError):
            config.load(self.path)

    def test_local_model_must_be_ctx_pinned(self):
        self.path.write_text(MINI.format(root=self.tmp.name + "/state") + '\n[local]\nmodel = "ollama-local/gpt-oss:20b"\n')
        with self.assertRaisesRegex(config.ConfigError, "ctx"):
            config.load(self.path)
        # Only the spec's exact ctx32k pin is accepted -- ctx4k (or any other context size) is
        # still rejected even though it matches the looser "-ctx\d+k:" shape.
        self.path.write_text(MINI.format(root=self.tmp.name + "/state") + '\n[local]\nmodel = "ollama-local/gpt-oss-ctx4k:20b"\n')
        with self.assertRaisesRegex(config.ConfigError, "ctx"):
            config.load(self.path)
        self.path.write_text(MINI.format(root=self.tmp.name + "/state") + '\n[local]\nmodel = "ollama-local/gpt-oss-ctx32k:20b"\nunload_after_attempt = true\n')
        self.assertEqual(config.load(self.path).local_model, "ollama-local/gpt-oss-ctx32k:20b")

    def test_local_table_present_with_missing_or_empty_model_raises(self):
        self.path.write_text(MINI.format(root=self.tmp.name + "/state") + '\n[local]\nunload_after_attempt = true\n')
        with self.assertRaises(config.ConfigError):
            config.load(self.path)
        self.path.write_text(MINI.format(root=self.tmp.name + "/state") + '\n[local]\nmodel = ""\n')
        with self.assertRaises(config.ConfigError):
            config.load(self.path)

if __name__ == "__main__":
    unittest.main()
