"""Visual gate: screenshot every Lookbook scenario of a component and turn the captures into the
PR's Screenshots table. Runs in the runner's own process (no model involved).

Policy (AGENTS.md): QA verification with screenshots happens BEFORE a PR leaves draft. For a
Lookbook-previewed ZUI component the deterministic version of that is: for each scenario the
preview class declares, render `/lookbook/preview/zui/<component>/<scenario>` in headless
Chrome for Testing against the worktree's own dev server, and fail the gate if any scenario
404s, 500s, or renders an exception page.

Chrome for Testing is resolved from Playwright's cache exactly like ~/.claude/bin/
playwright-mcp-chrome does (Browser Testing policy: never system Chrome). Uploads go through
`gh image` (drogers0/gh-image) when installed; otherwise the table lists local paths and the
PR body says so.
"""
from __future__ import annotations

import glob
import os
import pathlib
import re
import subprocess
import urllib.request
import ssl


class VisualGateError(RuntimeError):
    def __init__(self, message: str, detail: str = ""):
        super().__init__(message)
        self.detail = detail                         # the failing page, for the worker who fixes it


def chrome_binary() -> str:
    cands = glob.glob(os.path.expanduser("~/Library/Caches/ms-playwright/chromium-*/chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"))
    if not cands:
        raise VisualGateError("Chrome for Testing not found in Playwright cache (npx playwright install chromium)")
    return sorted(cands, key=os.path.getmtime)[-1]


def worktree_url(wt) -> str:
    """https://admin.<worktree>.test per bin/wt info."""
    name = pathlib.Path(wt).name
    return f"https://admin.{name}.test"


def _get(url: str, timeout=20) -> tuple[int, str]:
    ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    try:
        with urllib.request.urlopen(url, timeout=timeout, context=ctx) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read(20_000).decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        return 0, str(e)


def changed_preview(visual_files: set[str], changed_rb: list[str]) -> tuple[str | None, set[str]]:
    """A component can be demonstrated in a different family's preview. Only override the
    directory guess for an unambiguous, changed preview explicitly owned by a visual task."""
    routes = {m[1] for p in visual_files.intersection(changed_rb)
              if (m := re.fullmatch(r"app/views/components/previews/(zui/(?:[a-z0-9_]+/)*[a-z0-9_]+)_preview\.rb", p))}
    if len(routes) != 1:
        return None, set()
    route = routes.pop()
    template = rf"app/views/components/previews/{route}_preview/([a-z0-9][a-z0-9_]*)\.html\.(?:slim|erb|haml)"
    return route, {m[1] for p in visual_files if (m := re.fullmatch(template, p))}


def require_scenarios(component, required, found) -> None:
    missing = sorted(required.difference(found))
    if missing:
        raise VisualGateError(f"missing Lookbook scenarios for {component}: {', '.join(missing)}")


def ensure_dev_server(wt, component: str | None = None, required=frozenset()) -> str:
    """Make sure the worktree's dev server answers and migrations are current."""
    base = worktree_url(wt)
    code, body = _get(f"{base}/lookbook/")
    if code != 200:
        # Any non-200 (pending migrations, stale deps after a rebase, dead server) gets ONE repair pass:
        # prepare (deps + migrations), start the server if it is down, re-probe with patience. (ZIP-4294's
        # gate false-failed on a 500 that `bin/wt prepare` cleared in seconds, 2026-09-16.)
        subprocess.run(["bash", "-lc", "bin/wt prepare --for rails"], cwd=str(wt), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900)
        if code in (0, 502, 503, 504):              # refused, or the puma-dev proxy reporting a stopped app
            subprocess.run(["bash", "-lc", "bin/wt dev --start"], cwd=str(wt), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900)
        import time
        for probe in range(6):
            if probe == 3 and code == 500:
                # Prepare cannot reload pre-rebase Rails initializers. Leave three probes for the restarted server.
                try:
                    subprocess.run(["bash", "-lc", "bin/wt dev --restart"], cwd=str(wt), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900)
                except subprocess.TimeoutExpired as exc:
                    raise VisualGateError(f"verification timeout: restarting dev server for {base}/lookbook/") from exc
            code, body = _get(f"{base}/lookbook/")
            if code == 200:
                break
            time.sleep(10)
    if code != 200:
        raise VisualGateError(f"{base}/lookbook/ answered {code}")
    preview = pathlib.Path(wt) / "app/views/components/previews/zui" / f"{component.removeprefix('zui/')}_preview.rb" if component else None
    if preview and preview.is_file():
        try:
            preview_path(base, component, required)
        except VisualGateError:
            # A running server can retain an old Lookbook registry after a new preview is added (ZIP-4245).
            subprocess.run(["bash", "-lc", "bin/wt dev --restart"], cwd=str(wt), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900)
            preview_path(base, component, required)
    elif component and component.startswith("zui/"):
        raise VisualGateError(f"declared Lookbook preview missing from worktree: {component}")
    return base


def preview_path(base: str, component: str, required=frozenset()) -> str:
    """Discover the Lookbook preview path for a component from the Lookbook nav itself. Previews may be
    namespaced (`ZUI::Nav::NavLinkPreview` -> `/lookbook/inspect/zui/nav/nav_link/...`) so the path is not
    simply `zui/<component_dir>` (ZIP-7872 gate false-failed on that assumption, 2026-09-16)."""
    code, body = _get(f"{base}/lookbook/")
    paths = set(re.findall(r'href="/lookbook/inspect/(zui/[a-z0-9_/]+)/[a-z0-9_]+"', body))
    if "/" in component:
        matches = paths.intersection({component})           # a declared route, not a component-name guess
    else:
        matches = ([p for p in paths if p.endswith("/" + component)] or
                   [p for p in paths if p.split("/")[-1].replace("_", "") == component.replace("_", "")])
    if not matches:
        raise VisualGateError(f"no Lookbook preview found for component {component!r}; nav has {sorted(paths)[:12]}")
    path = sorted(matches, key=len)[0]
    if required:
        require_scenarios(path, required, _nav_scenarios(body, path))
    return path


def _nav_scenarios(body, path):
    return sorted(set(re.findall(rf'href="/lookbook/inspect/{re.escape(path)}/([a-z0-9_]+)"', body)))


def scenarios(base: str, component: str) -> list[str]:
    """Scenario names for the component's preview, from the Lookbook nav."""
    path = preview_path(base, component)
    code, body = _get(f"{base}/lookbook/")
    names = _nav_scenarios(body, path)
    if not names:
        raise VisualGateError(f"no Lookbook scenarios found for {path}")
    return names


PREVIEW_TIMEOUT_S = 90                                   # first render after a restart took 32 s (ZIP-4287)


def exception_summary(page: str) -> str:
    """`Class: message` from a Rails exception page, else ""."""
    import html
    lookbook = "lookbook/errors" in (page or "")      # Lookbook's own error template: <h2> class, <pre> message
    title = re.search(r"<h2[^>]*>(.*?)</h2>" if lookbook else r"<h1>(.*?)</h1>", page or "", re.S)
    message = (re.search(r"<pre[^>]*>(.*?)</pre>", page or "", re.S) if lookbook else None) or \
        re.search(r'class="message"[^>]*>(.*?)</div>', page or "", re.S) or \
        re.search(r'class="exception-message"[^>]*>(.*?)</div>', page or "", re.S)
    clean = lambda m: re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", m.group(1)))).strip() if m else ""
    head, body = clean(title), clean(message)
    return f"{head}: {body}" if head and body else head or body


def capture(base: str, component: str, out_dir: pathlib.Path, width=1280, height=720) -> dict[str, pathlib.Path]:
    out_dir.mkdir(parents=True, exist_ok=True); chrome = chrome_binary(); shots = {}
    path = preview_path(base, component)
    for name in scenarios(base, component):
        url = f"{base}/lookbook/preview/{path}/{name}"
        code, body = _get(url, timeout=PREVIEW_TIMEOUT_S)
        if code == 0:                                   # a cold render compiles assets; one patient retry
            code, body = _get(url, timeout=PREVIEW_TIMEOUT_S)
        if code != 200 or "Action Controller: Exception caught" in body:
            error = exception_summary(body)
            raise VisualGateError(f"{url} -> {code}" + (f" ({error[:240]})" if error else ""), detail=body)
        png = out_dir / f"{component.replace('/', '-')}-{name}.png"
        try:
            r = subprocess.run([chrome, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--ignore-certificate-errors",
                                "--virtual-time-budget=8000", f"--window-size={width},{height}", f"--screenshot={png}", url],
                               capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
        except subprocess.TimeoutExpired as exc:
            raise VisualGateError(f"verification timeout: Chrome screenshot for {url} exceeded {exc.timeout}s") from exc
        if not png.exists() or png.stat().st_size < 1000:
            raise VisualGateError(f"screenshot failed for {url}: {r.stderr.strip()[-300:]}")
        shots[name] = png
    return shots


def upload(paths: list[pathlib.Path], cwd) -> dict[pathlib.Path, str]:
    """`gh image a.png b.png` -> one markdown line per image; returns path -> markdown."""
    if subprocess.run(["gh", "extension", "list"], capture_output=True, text=True, encoding="utf-8", errors="replace").stdout.find("gh-image") < 0:
        return {}
    r = subprocess.run(["gh", "image", *map(str, paths)], cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    if r.returncode:
        return {}
    lines = [l for l in r.stdout.splitlines() if l.strip().startswith("![")]
    return dict(zip(paths, lines)) if len(lines) == len(paths) else {}


def screenshots_table(shots: dict[str, pathlib.Path], uploaded: dict[pathlib.Path, str]) -> str:
    rows = ["|Scenario|AFTER|", "|----|----|"]
    for name, p in shots.items():
        cell = uploaded.get(p) or f"`{p}` (local; gh-image upload unavailable)"
        rows.append(f"|`{name}`|{cell}|")
    note = "" if uploaded else "\n\n_Captures exist locally; upload with `gh image` was unavailable when this PR was drafted._"
    return "Headless Chrome for Testing against the worktree's Lookbook, one capture per declared scenario (no BEFORE: net-new component).\n\n" + "\n".join(rows) + note
