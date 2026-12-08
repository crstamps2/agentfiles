import io
import unittest
from unittest.mock import patch

import screenshots

NAV = """
<a href="/lookbook/inspect/zui/card/variants">v</a><a href="/lookbook/inspect/zui/card/playground">p</a>
<a href="/lookbook/inspect/zui/nav/nav_link/states">s</a><a href="/lookbook/inspect/zui/nav/nav_link/variants">v</a>
<a href="/lookbook/inspect/zui/well/playground">p</a>
"""


class GetTests(unittest.TestCase):
    def test_preview_path_reads_a_link_after_the_previous_success_limit(self):
        page = b"x" * 206_208 + b'<a href="/lookbook/inspect/zui/tophat/variants">v</a>'

        class Response:
            status = 200

            def __init__(self):
                self.body = io.BytesIO(page)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, size=-1):
                return self.body.read(size)

        with patch.object(screenshots.urllib.request, "urlopen", return_value=Response()):
            self.assertEqual(screenshots.preview_path("https://x", "tophat"), "zui/tophat")


class PreviewPathTests(unittest.TestCase):
    def test_namespaced_preview_is_found_from_the_nav(self):
        with patch.object(screenshots, "_get", return_value=(200, NAV)):
            self.assertEqual(screenshots.preview_path("https://x", "nav_link"), "zui/nav/nav_link")
            self.assertEqual(screenshots.preview_path("https://x", "well"), "zui/well")
            self.assertEqual(screenshots.scenarios("https://x", "nav_link"), ["states", "variants"])

    def test_a_declared_preview_matches_only_its_full_nav_path(self):
        with patch.object(screenshots, "_get", return_value=(200, NAV)):
            self.assertEqual(screenshots.preview_path("https://x", "zui/nav/nav_link"), "zui/nav/nav_link")
            with self.assertRaises(screenshots.VisualGateError):
                screenshots.preview_path("https://x", "zui/nav_link")

    def test_missing_preview_names_what_exists(self):
        with patch.object(screenshots, "_get", return_value=(200, NAV)), self.assertRaises(screenshots.VisualGateError) as cm:
            screenshots.preview_path("https://x", "stepper")
        self.assertIn("zui/card", str(cm.exception))

    def test_table_lists_every_scenario_and_marks_missing_upload(self):
        import pathlib
        shots = {"states": pathlib.Path("/tmp/a.png"), "variants": pathlib.Path("/tmp/b.png")}
        md = screenshots.screenshots_table(shots, {pathlib.Path("/tmp/a.png"): "![a](https://u/a)"})
        self.assertIn("|`states`|![a](https://u/a)|", md); self.assertIn("gh-image upload unavailable", md)


class CaptureTests(unittest.TestCase):
    def test_chrome_timeout_is_a_retryable_gate_failure_even_with_a_prior_capture(self):
        import pathlib, subprocess, tempfile
        import heal
        with tempfile.TemporaryDirectory() as d, patch.object(screenshots, "_get", return_value=(200, NAV)), \
             patch.object(screenshots, "chrome_binary", return_value="chrome"), \
             patch.object(screenshots.subprocess, "run", side_effect=subprocess.TimeoutExpired("chrome", 120)):
            out = pathlib.Path(d)
            (out / "well-playground.png").write_bytes(b"x" * 2000)
            with self.assertRaises(screenshots.VisualGateError) as cm:
                screenshots.capture("https://x", "well", out)
        self.assertIn("https://x/lookbook/preview/zui/well/playground", str(cm.exception))
        self.assertEqual(heal.policy(f"visual gate failed: {cm.exception}")[0], "retry")


if __name__ == "__main__":
    unittest.main()


class EnsureDevServerTests(unittest.TestCase):
    def test_non_200_gets_one_repair_pass_then_reprobes(self):
        calls = []; probes = iter([(500, "boom"), (500, "boom"), (200, "ok")])
        with patch.object(screenshots, "_get", side_effect=lambda url, timeout=20: next(probes)), \
             patch.object(screenshots.subprocess, "run", side_effect=lambda cmd, **k: calls.append(cmd[2])), patch("time.sleep", lambda s: None):
            base = screenshots.ensure_dev_server("/wt/zip-x")
        self.assertEqual(base, "https://admin.zip-x.test"); self.assertEqual(calls, ["bin/wt prepare --for rails"])

    def test_a_stale_server_answering_500_after_prepare_is_restarted(self):
        commands = []
        def run(argv, **kwargs):
            self.assertEqual(kwargs["cwd"], "/wt/zip-x")
            commands.append(argv[-1])
        def get(url):
            self.assertEqual(url, "https://admin.zip-x.test/lookbook/")
            return (200, NAV) if "bin/wt dev --restart" in commands else (500, "NameError in stale initializer")
        with patch.object(screenshots, "_get", side_effect=get), \
             patch.object(screenshots.subprocess, "run", side_effect=run), patch("time.sleep"):
            base = screenshots.ensure_dev_server("/wt/zip-x")
        self.assertEqual(base, "https://admin.zip-x.test")
        self.assertEqual(commands, ["bin/wt prepare --for rails", "bin/wt dev --restart"])

    def test_a_timed_out_restart_after_a_persistent_500_is_a_gate_timeout(self):
        import subprocess
        with patch.object(screenshots, "_get", return_value=(500, "boom")), patch("time.sleep"), \
             patch.object(screenshots.subprocess, "run", side_effect=[None, subprocess.TimeoutExpired("restart", 900)]):
            with self.assertRaisesRegex(screenshots.VisualGateError, "verification timeout"):
                screenshots.ensure_dev_server("/wt/zip-x")

    def test_persistent_failure_raises(self):
        with patch.object(screenshots, "_get", return_value=(500, "boom")), patch.object(screenshots.subprocess, "run"), patch("time.sleep", lambda s: None):
            with self.assertRaises(screenshots.VisualGateError):
                screenshots.ensure_dev_server("/wt/zip-x")

    def test_a_slow_first_preview_render_is_given_time_and_one_retry(self):
        # A cold Lookbook preview took 32 s on ZIP-4287 (asset compile); a 20 s probe called it a failure.
        import pathlib, tempfile
        seen = []
        replies = iter([(0, "timed out"), (200, "<html>ok</html>")])
        def get(url, timeout=20):
            seen.append(timeout); return next(replies)
        def chrome(argv, **k):
            pathlib.Path(argv[-2].split("=", 1)[1]).write_bytes(b"x" * 2000)
            return subprocess.CompletedProcess(argv, 0, "", "")
        import subprocess
        with tempfile.TemporaryDirectory() as d, patch.object(screenshots, "_get", side_effect=get), \
             patch.object(screenshots, "preview_path", return_value="zui/list"), \
             patch.object(screenshots, "scenarios", return_value=["playground"]), \
             patch.object(screenshots, "chrome_binary", return_value="chrome"), \
             patch.object(screenshots.subprocess, "run", side_effect=chrome):
            shots = screenshots.capture("https://admin.x.test", "list", pathlib.Path(d))
        self.assertIn("playground", shots)
        self.assertGreaterEqual(min(seen), 90)

    def test_a_proxy_502_for_a_stopped_server_starts_it(self):
        # puma-dev answers 502 when the worktree's app is down (ZIP-4275 gate, 2026-10-16).
        cmds = []
        replies = iter([(502, "Bad Gateway"), (200, "<html>lookbook</html>")])
        with patch.object(screenshots, "_get", side_effect=lambda url: next(replies)), \
             patch.object(screenshots.subprocess, "run", side_effect=lambda argv, **k: cmds.append(argv[-1])), \
             patch("time.sleep"):
            screenshots.ensure_dev_server("/wt/zip-x")
        self.assertIn("bin/wt dev --start", cmds)

    def test_a_registered_preview_missing_a_declared_scenario_restarts_once(self):
        import pathlib, tempfile
        with tempfile.TemporaryDirectory() as d:
            wt = pathlib.Path(d)
            preview = wt / "app/views/components/previews/zui/commentable_preview.rb"
            preview.parent.mkdir(parents=True); preview.touch()
            old = '<a href="/lookbook/inspect/zui/commentable/playground">p</a>'
            new = old + '<a href="/lookbook/inspect/zui/commentable/standalone">s</a>'
            registry = {"nav": old}
            def restart(cmd, **kwargs):
                self.assertEqual(cmd[-1], "bin/wt dev --restart")
                registry["nav"] = new
            with patch.object(screenshots, "_get", side_effect=lambda url: (200, registry["nav"])), \
                 patch.object(screenshots.subprocess, "run", side_effect=restart) as run:
                base = screenshots.ensure_dev_server(wt, "zui/commentable", {"standalone"})
                self.assertEqual(screenshots.scenarios(base, "zui/commentable"), ["playground", "standalone"])
                run.assert_called_once()

    def test_a_stale_200_nav_with_an_existing_preview_restarts_the_server(self):
        import pathlib, tempfile
        with tempfile.TemporaryDirectory() as d:
            wt = pathlib.Path(d)
            preview = wt / "app/views/components/previews/zui/tag_preview.rb"
            preview.parent.mkdir(parents=True); preview.write_text("class TagPreview; end")
            stale = '<a href="/lookbook/inspect/zui/card/variants">v</a>'
            fresh = stale + '<a href="/lookbook/inspect/zui/tag/assigned">v</a>'
            server, cmds = {"fresh": False}, []
            def get(url, timeout=20):
                return 200, fresh if server["fresh"] else stale
            def restart(argv, **kwargs):
                cmds.append(argv[-1]); server["fresh"] = True
            with patch.object(screenshots, "_get", side_effect=get), \
                 patch.object(screenshots.subprocess, "run", side_effect=restart):
                base = screenshots.ensure_dev_server(wt, "tag")
                self.assertEqual(screenshots.preview_path(base, "tag"), "zui/tag")
            self.assertEqual(cmds, ["bin/wt dev --restart"])

