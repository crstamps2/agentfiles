"""launchd supervision: one LaunchAgent per active ticket keeps `runner.py run-once` alive until the
ticket reaches Human Gate 1 (or blocks / pauses for an owner decision).

Why launchd and not a monitor/child process: twice this week the loop died with the chat session
that had spawned it (2026-09-14 overnight, 2026-09-15 morning). launchd `KeepAlive` restarts the
job on exit; `reconcile()` on start recovers any in-flight attempt; run-once is idempotent against
the remote. The pane in cmux (later: the /loop-watch skill) only OBSERVES and triages; it never
owns the process.

Exit codes from `run-once --supervised`:
  0  ticket at human-gate-1 / done            -> SuccessfulExit=false keeps launchd from restarting; job unloads itself
  1  waiting (CI, bots, resources) or paused/blocked for an operator -> restart after ThrottleInterval
  3  fenced (another runner holds the ticket)   -> restart later
"""
from __future__ import annotations

import os
import pathlib
import plistlib
import subprocess
import sys

import identity

LABEL_PREFIX = identity.LABEL_PREFIX
# launchd has no login shell: list every place a tool the loop launches can live. mise shims first (the
# repo's pinned ruby/node); pi installs itself to ~/.pi/agent/bin, with a ~/.local/bin link. Git hooks run
# bash, which sources ~/.bashrc, so every tool it initialises (atuin) must resolve too.
LAUNCH_PATH = ":".join([os.path.expanduser("~/.local/share/mise/shims"), os.path.expanduser("~/.pi/agent/bin"),
                        os.path.expanduser("~/.local/bin"), os.path.expanduser("~/.atuin/bin"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin",
                        "/usr/sbin", "/sbin"])
AGENTS_DIR = pathlib.Path("~/Library/LaunchAgents").expanduser()
SCRIPTS = pathlib.Path(__file__).resolve().parent
PYTHON = "/opt/homebrew/bin/python3"
LAUNCHER = pathlib.Path("~/.local/bin/agent-loop-python").expanduser()
LAUNCHER_SRC = SCRIPTS.parent / "launcher" / "agent-loop-python.c"


def ensure_launcher() -> str:
    """Build + ad-hoc codesign the stable-identity launcher if missing/stale. macOS TCC keys its
    'access data from other apps' grant to the launchd job's binary; Homebrew python3's identity
    changes on every rebuild, so without this the owner was prompted on every launch (2026-09-15)."""
    if LAUNCHER.exists() and LAUNCHER.stat().st_mtime >= LAUNCHER_SRC.stat().st_mtime:
        return str(LAUNCHER)
    LAUNCHER.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["cc", "-O2", "-o", str(LAUNCHER), str(LAUNCHER_SRC)], check=True)
    subprocess.run(["codesign", "--force", "--sign", "-", "--identifier", f"{LABEL_PREFIX}.python", "--options", "runtime", str(LAUNCHER)], check=True)
    return str(LAUNCHER)


def label(key: str) -> str:
    return f"{LABEL_PREFIX}.{key.lower()}"


def plist_path(key: str) -> pathlib.Path:
    return AGENTS_DIR / f"{label(key)}.plist"


def write_plist(key: str, worktree: str, state_root: pathlib.Path, throttle_s: int = 180) -> pathlib.Path:
    logs = state_root / "launchd"; logs.mkdir(parents=True, exist_ok=True)
    plist = {
        "Label": label(key),
        "ProgramArguments": [ensure_launcher(), str(SCRIPTS / "runner.py"), "run-once", "--ticket", key, "--worktree", worktree,
                             "--max-steps", "40", "--wait-on-resource", "120", "--supervised"],
        "WorkingDirectory": str(SCRIPTS),
        # mise shims FIRST: under launchd there is no login shell, so `bundle`/`ruby`/`node` must
        # resolve to the repo's pinned versions via the shims, not /usr/bin (system Ruby 2.6 broke
        # `bin/wt prepare` for a premium worker on ZIP-4294, 2026-09-15).
        "EnvironmentVariables": {"PATH": LAUNCH_PATH,
                                 "HOME": os.path.expanduser("~"), "LANG": "en_US.UTF-8", "MISE_YES": "1"},
        "RunAtLoad": True,
        # restart whenever the job exits non-zero (waiting / paused / fenced); a zero exit (gate reached) unloads
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": throttle_s,
        "StandardOutPath": str(logs / f"{key.lower()}.out.log"),
        "StandardErrorPath": str(logs / f"{key.lower()}.err.log"),
        "ProcessType": "Background",
        "Nice": 5,
    }
    AGENTS_DIR.mkdir(parents=True, exist_ok=True)
    p = plist_path(key)
    with open(p, "wb") as f:
        plistlib.dump(plist, f)
    return p


def _launchctl(*args) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def start(key: str, worktree: str, state_root: pathlib.Path) -> str:
    import state
    tdir = pathlib.Path(state_root) / "tickets" / key
    if state.load(tdir).state == "retired":
        return "retired"
    if state.human_owned(tdir):
        return "interactive"
    if (tdir / "PARKED").exists():
        return "parked"                        # the drip resumes parked tickets when a slot frees
    p = write_plist(key, worktree, state_root)
    uid = os.getuid()
    _launchctl("bootout", f"gui/{uid}/{label(key)}")            # idempotent: ignore "not found"
    # launchd unloads asynchronously; a bootstrap that races the bootout fails with EIO (5). Retry briefly.
    import time
    last = None
    for _ in range(10):
        r = _launchctl("bootstrap", f"gui/{uid}", str(p))
        if r.returncode == 0:
            return label(key)
        last = r.stderr.strip(); time.sleep(0.5)
    raise RuntimeError(f"launchctl bootstrap failed: {last}")


def ensure_running(key: str, worktree: str, state_root: pathlib.Path) -> bool:
    tdir = pathlib.Path(state_root) / "tickets" / key
    import state
    if (pathlib.Path(state_root) / "PAUSE").exists() or state.human_owned(tdir) or (tdir / "PARKED").exists():
        return False
    if status(key) != "not loaded":
        return False
    start(key, worktree, state_root)
    return True


def stop(key: str) -> None:
    # Remove the plist BEFORE bootout: when a runner stops its own agent, bootout kills it.
    p = plist_path(key)
    if p.exists():
        p.unlink()
    _launchctl("bootout", f"gui/{os.getuid()}/{label(key)}")


def status(key: str) -> str:
    r = _launchctl("print", f"gui/{os.getuid()}/{label(key)}")
    if r.returncode:
        return "not loaded"
    st = {}
    for line in r.stdout.splitlines():
        line = line.strip()
        for k in ("state", "pid", "last exit code", "runs"):
            if line.startswith(k + " ="):
                st[k] = line.split("=", 1)[1].strip()
    return ", ".join(f"{k}={v}" for k, v in st.items()) or "loaded"


def active() -> list[str]:
    periodic = {"drip", "repair", "cohort-reconcile"}
    return sorted(p.stem[len(LABEL_PREFIX) + 1:].upper() for p in AGENTS_DIR.glob(f"{LABEL_PREFIX}.*.plist")
                  if p.stem[len(LABEL_PREFIX) + 1:] not in periodic)


if __name__ == "__main__":
    for k in active():
        print(k, status(k))


DRIP_LABEL = f"{LABEL_PREFIX}.drip"


def start_drip(state_root: pathlib.Path, interval_s: int = 900) -> str:
    """A periodic LaunchAgent that runs `runner.py drip` every `interval_s` (default 15 min): fills free
    in-flight slots from the top of the epic board. Idempotent; no-ops when slots are full."""
    logs = state_root / "launchd"; logs.mkdir(parents=True, exist_ok=True)
    plist = {"Label": DRIP_LABEL,
             "ProgramArguments": [ensure_launcher(), str(SCRIPTS / "runner.py"), "drip"],
             "WorkingDirectory": str(SCRIPTS),
             "EnvironmentVariables": {"PATH": LAUNCH_PATH,
                                      "HOME": os.path.expanduser("~"), "LANG": "en_US.UTF-8", "MISE_YES": "1"},
             "RunAtLoad": True, "StartInterval": interval_s, "ProcessType": "Background", "Nice": 5,
             "StandardOutPath": str(logs / "drip.out.log"), "StandardErrorPath": str(logs / "drip.err.log")}
    AGENTS_DIR.mkdir(parents=True, exist_ok=True); p = AGENTS_DIR / f"{DRIP_LABEL}.plist"
    with open(p, "wb") as f:
        plistlib.dump(plist, f)
    uid = os.getuid(); _launchctl("bootout", f"gui/{uid}/{DRIP_LABEL}")
    import time
    for _ in range(10):
        r = _launchctl("bootstrap", f"gui/{uid}", str(p))
        if r.returncode == 0:
            return DRIP_LABEL
        time.sleep(0.5)
    raise RuntimeError(f"launchctl bootstrap failed: {r.stderr.strip()}")


def stop_drip() -> None:
    _launchctl("bootout", f"gui/{os.getuid()}/{DRIP_LABEL}")
    p = AGENTS_DIR / f"{DRIP_LABEL}.plist"
    if p.exists():
        p.unlink()



def start_periodic(state_root: pathlib.Path, verb: str, interval_s: int, *, extra_args=()) -> str:
    """A LaunchAgent that runs `runner.py <verb>` every `interval_s`, the same way the drip runs."""
    label = f"{LABEL_PREFIX}.{verb}"
    logs = state_root / "launchd"; logs.mkdir(parents=True, exist_ok=True)
    plist = {"Label": label, "ProgramArguments": [ensure_launcher(), str(SCRIPTS / "runner.py"), verb, *extra_args],
             "WorkingDirectory": str(SCRIPTS),
             "EnvironmentVariables": {"PATH": LAUNCH_PATH,
                                      "HOME": os.path.expanduser("~"), "LANG": "en_US.UTF-8", "MISE_YES": "1"},
             "RunAtLoad": True, "StartInterval": interval_s, "ProcessType": "Background", "Nice": 5,
             "StandardOutPath": str(logs / f"{verb}.out.log"), "StandardErrorPath": str(logs / f"{verb}.err.log")}
    AGENTS_DIR.mkdir(parents=True, exist_ok=True); p = AGENTS_DIR / f"{label}.plist"
    with open(p, "wb") as f:
        plistlib.dump(plist, f)
    uid = os.getuid(); _launchctl("bootout", f"gui/{uid}/{label}")
    r = _launchctl("bootstrap", f"gui/{uid}", str(p))
    if r.returncode:
        raise RuntimeError(f"launchctl bootstrap failed: {r.stderr.strip()}")
    return label


def stop_periodic(verb: str) -> None:
    label = f"{LABEL_PREFIX}.{verb}"
    _launchctl("bootout", f"gui/{os.getuid()}/{label}")
    p = AGENTS_DIR / f"{label}.plist"
    if p.exists():
        p.unlink()
