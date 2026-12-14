# test_agentdef.py
import pathlib, tempfile, unittest
import agentdef

WORKER = """---
name: cloud-worker
description: Cheap cloud worker.
model: ollama-cloud/deepseek-v4-flash
thinking: medium
tools: read, grep, find, ls, bash, edit, write
---

You are a worker. Body line two.
"""
UNSAFE_FALLBACK = WORKER.replace("tools:", "fallbackModels: anthropic/claude-sonnet-5\ntools:")
UNSAFE_TOOLS = WORKER.replace("edit, write", "edit, write, web_search")

class LoadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.d = pathlib.Path(self.tmp.name)
        (self.d/"cloud-worker.md").write_text(WORKER)
    def tearDown(self):
        self.tmp.cleanup()

    def test_load_parses_frontmatter_and_body(self):
        a = agentdef.load(self.d, "cloud-worker")
        self.assertEqual(a.model, "ollama-cloud/deepseek-v4-flash"); self.assertEqual(a.thinking, "medium")
        self.assertEqual(a.tools, ["read", "grep", "find", "ls", "bash", "edit", "write"])
        self.assertTrue(a.body.startswith("You are a worker.")); self.assertEqual(a.fallback_models, [])
    def test_missing_agent_raises(self):
        with self.assertRaises(agentdef.AgentDefError):
            agentdef.load(self.d, "nope")
    def test_worker_safe_ok(self):
        agentdef.assert_worker_safe(agentdef.load(self.d, "cloud-worker"))
    def test_worker_with_fallback_rejected(self):
        (self.d/"bad.md").write_text(UNSAFE_FALLBACK)
        with self.assertRaisesRegex(agentdef.AgentDefError, "fallbackModels"):
            agentdef.assert_worker_safe(agentdef.load(self.d, "bad"))
    def test_worker_with_extra_tool_rejected(self):
        (self.d/"bad.md").write_text(UNSAFE_TOOLS)
        with self.assertRaisesRegex(agentdef.AgentDefError, "web_search"):
            agentdef.assert_worker_safe(agentdef.load(self.d, "bad"))
    def test_pi_argv_shape(self):
        a = agentdef.load(self.d, "cloud-worker")
        argv = agentdef.pi_argv(a, self.d/"prompt.md", self.d/"sess", self.d/"body.md")
        self.assertEqual(argv[:2], ["pi", "-p"])
        self.assertIn("--model", argv); self.assertEqual(argv[argv.index("--model")+1], "ollama-cloud/deepseek-v4-flash")
        self.assertIn("--thinking", argv); self.assertEqual(argv[argv.index("--thinking")+1], "medium")
        self.assertEqual(argv[argv.index("--tools")+1], "read,grep,find,ls,bash,edit,write")
        self.assertEqual(argv[argv.index("--append-system-prompt")+1], str(self.d/"body.md"))
        self.assertEqual(argv[argv.index("--session-dir")+1], str(self.d/"sess"))
        self.assertEqual(argv[-1], f"@{self.d/'prompt.md'}")
    def test_only_implementation_attempts_load_the_receiver_without_adding_tools(self):
        a = agentdef.load(self.d, "cloud-worker")
        args = (a, self.d/"prompt", self.d/"session", self.d/"body")
        ordinary = agentdef.pi_argv(*args)
        writer = agentdef.pi_argv(*args, receive_guidance=True)
        extra = writer.index("-e")
        self.assertEqual(writer[:extra] + writer[extra+2:], ordinary)
        receiver = pathlib.Path(writer[extra+1])
        self.assertTrue(receiver.is_absolute() and receiver.is_file())
        self.assertEqual(receiver.name, "writer-receiver.ts")
        self.assertNotIn("-e", ordinary)
        self.assertIn("--no-extensions", writer)

    def test_pi_argv_model_with_colon_is_not_mangled(self):
        (self.d/"colon-model.md").write_text(WORKER.replace("ollama-cloud/deepseek-v4-flash", "ollama-local/gpt-oss:20b"))
        a = agentdef.load(self.d, "colon-model")
        argv = agentdef.pi_argv(a, self.d/"prompt.md", self.d/"sess", self.d/"body.md")
        self.assertEqual(argv[argv.index("--model")+1], "ollama-local/gpt-oss:20b")
        self.assertEqual(argv[argv.index("--thinking")+1], "medium")
    def test_worker_without_tools_line_rejected(self):
        (self.d/"no-tools.md").write_text(WORKER.split("tools:")[0] + "---\n\nBody without tools.\n")
        with self.assertRaisesRegex(agentdef.AgentDefError, "explicit tools allowlist"):
            agentdef.assert_worker_safe(agentdef.load(self.d, "no-tools"))

if __name__ == "__main__":
    unittest.main()


class NoExtensionsTests(unittest.TestCase):
    def test_loop_agents_run_without_extensions(self):
        # 2026-10-08: every loop agent started the user's MCP servers and pi-lens language servers through
        # extension discovery; with seven tickets that drove load past 30 on 10 cores. Loop agents use
        # pi's built-in tools only.
        import pathlib as _p
        a = agentdef.AgentDef(name="w", model="m", thinking="low", tools=["read", "bash"], body="b", fallback_models=[])
        self.assertIn("--no-extensions", agentdef.pi_argv(a, _p.Path("p"), _p.Path("s"), _p.Path("b")))

