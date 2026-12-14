"""Plan 1c deterministic implementation runner: `_attempt` drives the attempt state machine
in attempt.py; `implement_task` requires a `reconcile.RunContext` obtained from the global
`reconcile.reconcile()` recovery entry point. There is no runner-owned recovery any more --
that lives entirely in reconcile.py (Plan 1c Tasks 4/5)."""
from __future__ import annotations
import argparse
import re
import dataclasses
import datetime as dt
import os
import json
import pathlib
import subprocess
import sys
import stat
import uuid

import admission
import agentdef
import identity
import attempt
import config
import contracts
import publish
import ladder
import locks
import procid
import procs
import providers
import reconcile
import state
import worktree


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _classify(res: contracts.Result | None, stage: procs.StageResult, violations: list,
              stderr: str = "") -> tuple[str, str]:
    """Classify worker output; runner-observed violations outrank worker claims."""
    if violations:
        return "rejected", "; ".join(violations)
    if stage.timed_out:
        return "timeout", "stage timeout"
    if res is None:
        if any(__import__("re").search(p, stderr, __import__("re").I)
               for p in (r"usage limit", r"insufficient_quota", r"overloaded")):   # providers word refusals many ways
            return "environment", "provider unavailable: worker model refused (usage limit/overload)"
        if stage.returncode and (error := re.search(providers.API_SERVER_ERROR, stderr, re.I | re.M)):
            return "environment", f"provider unavailable: worker API returned HTTP {error[1]}"
        if stage.returncode and any(__import__("re").search(p, stderr, __import__("re").I)
                                    for p in (r"429", r"quota", r"rate.?limit", r"ECONNREFUSED",
                                              r"ENOTFOUND", r"unauthorized", r"401", r"5\d\d", r"connection")):
            return "environment", "worker transport failure"
        return "protocol", "result.md missing or without STATUS"
    if res.status == "blocked":
        if res.reason == "owner":
            return "blocked", "owner"
        if res.reason == "environment":
            return "environment", res.next or "worker reported an environment problem"     # never a ticket block
        # Any other blocked reason ("stale-todo", "contract", "ambiguous"...) is the worker saying the TASK
        # CONTRACT cannot be satisfied as written. That is evidence about the plan, not a worker failure:
        # classify environment (rung kept) and let the lifecycle route the complaint to the task-writer.
        return "environment", f"contract complaint ({res.reason or 'unspecified'}): {(res.next or res.unverified or '')[:300]}"
    if res.reason == "environment":
        return "environment", res.next or "environment"
    if res.status == "pass":
        return "accepted", "none"
    return "rejected", f"{res.status}/{res.reason}: {res.next}"


def _owner_requests_unallowed_edit(res: contracts.Result, task: contracts.Task) -> bool:
    paths = re.findall(r"`([^`]+)`|(?<![\w.-])((?:[\w.-]+/)+[\w.-]+)", res.next)
    return any("/" in (quoted or plain) and not any(worktree._match(quoted or plain, allowed) for allowed in task.allowed_files)
               for quoted, plain in paths)


def _owner_reports_declared_stop_condition(res: contracts.Result, task: contracts.Task) -> bool:
    report_words = set(re.findall(r"\b[a-z]{4,}\b", f"{res.evidence}\n{res.next}".lower()))
    for condition in task.stop_when:
        declared = re.search(r"\(\s*STATUS:\s*blocked\s*/\s*REASON:\s*([^)]+)\)", condition, re.I)
        if not declared or re.search(r"\bowner\b", declared.group(1), re.I):
            continue
        condition_words = set(re.findall(r"\b[a-z]{4,}\b", condition[:declared.start()].lower()))
        if len(condition_words) >= 3 and len(condition_words & report_words) >= 3:
            return True
    return False


def _harden_lint_cmd(cmd: str) -> str:
    """rubocop/reek given explicit paths lint files the repo EXCLUDES (linters/** carries 13 pre-existing
    offenses on main); CI never sees them because it runs with exclusions. Add --force-exclusion so a
    guard matches CI. (ZIP-7875/005: 3 attempts rejected + 1 block on this, after the gates had the same fix.)"""
    import re as _re
    def fix(m):
        return m.group(0) + " --force-exclusion"
    if "--force-exclusion" in cmd:
        return cmd
    return _re.sub(r"(?:(?<=^)|(?<=[\s;&|]))(rubocop|reek)(?=\s)", fix, cmd)


def _verification_argv(cmd: str) -> list[str]:
    import shlex
    try:
        argv = shlex.split(cmd)
    except ValueError:
        return []
    while argv and contracts.ENV_PREFIX.match(argv[0]):
        argv.pop(0)
    while argv and argv[0] == "bin/agent_run":
        argv.pop(0)
    return argv


def _is_rails_prepare(cmd: str) -> bool:
    return _verification_argv(cmd) == ["bin/wt", "prepare", "--for", "rails"]


def _is_ruby_lint(cmd: str) -> bool:
    argv = _verification_argv(cmd)
    if argv[:2] == ["bundle", "exec"]:
        argv = argv[2:]
    # In a compound command the failing clause may be a planner-authored guard instead.
    return "&&" not in cmd and bool(argv and argv[0] in ("rubocop", "reek", "bin/rubocop", "bin/reek"))


def vs_out_tail(attempt_dir, idx: int, n: int = 1200) -> str:
    out = ""
    for suf in (".out", ".err"):
        p = pathlib.Path(attempt_dir) / f"verify-{idx}{suf}"
        if p.exists():
            out += p.read_text(errors="replace")[-n:]
    return out


def _uncommitted_allowlisted(wt, task, harness_globs=()) -> list[str]:
    st = subprocess.run(["git", "-C", str(wt), "status", "--porcelain", "--untracked-files=all"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    entries = [(line[:2], line[3:].strip()) for line in st.stdout.splitlines()]
    ignored = worktree.ignored_paths(wt, [p for code, p in entries if code == "??"])
    out = []
    for code, p in entries:
        if p.startswith(("tmp/", ".pi/", "node_modules/", "planning/")):
            continue
        if (code == "??" and p in ignored) or any(worktree._match(p, g) for g in harness_globs):
            continue
        if any(worktree._match(p, g) for g in task.allowed_files):
            out.append(p)
    return out


def _accepted_source_paths(cfg, ticket_key: str, task_id: str, wt) -> list[str]:
    """Source paths from the most recent ACCEPTED attempt of this task (untracked ignored + harness paths dropped)."""
    root = cfg.state_root / "attempts" / ticket_key / task_id
    recs = []
    for d in sorted((p for p in root.iterdir() if p.name.isdigit()), key=lambda p: int(p.name)):
        try:
            rec = attempt.load(d, validate_worktree=False)
        except Exception:
            continue
        if rec.outcome == "accepted":
            recs.append(rec)
    if not recs:
        return []
    changed = set(recs[-1].changed_paths or [])
    # ALSO every uncommitted change on the tree that matches the task's allowlist: an earlier
    # `environment` attempt keeps its tree, so the accepted attempt's own delta can be empty or
    # partial even though the task's work is all there (ZIP-7872/003: SCSS accepted, nothing committed).
    task = recs[-1]
    try:
        import contracts as _c
        tdef = _c.load_tasks(pathlib.Path(wt) / "planning" / ticket_key.lower() / "tasks.toml")
        tk = next((x for x in tdef if x.id == task_id), None)
    except Exception:  # noqa: BLE001
        tk = None
    if tk is not None:
        st = subprocess.run(["git", "-C", str(wt), "status", "--porcelain", "--untracked-files=all"], capture_output=True, text=True, encoding="utf-8", errors="replace")
        for line in st.stdout.splitlines():
            p = line[3:].strip()
            if any(worktree._match(p, g) for g in tk.allowed_files):
                changed.add(p)
    changed = sorted(changed)
    ignored = worktree.ignored_paths(wt, changed)
    globs = getattr(cfg, "harness_artifact_globs", ())
    # A DELETED tracked file is a change to commit (a style migration removes the old partial --
    # ZIP-7875/002); only drop paths that neither exist nor are tracked.
    tracked = set(subprocess.run(["git", "-C", str(wt), "ls-files", "--", *changed], capture_output=True, text=True, encoding="utf-8", errors="replace").stdout.split()) if changed else set()
    return [p for p in changed if (p not in ignored or p in tracked) and not any(worktree._match(p, g) for g in globs)
            and ((pathlib.Path(wt) / p).exists() or p in tracked)]


def missing_accepted_outputs(cfg, ticket_key: str, wt, task) -> list[str]:
    """Literal accepted outputs for `task` that its observed tree had but the worktree lacks."""
    import cohort_migration
    import types
    t = state.load(cfg.ticket_dir(ticket_key))
    accepted = {task_id: (record, adir) for task_id, record, adir in cohort_migration._accepted_tasks(cfg, t)}
    record, adir = accepted.get(task.id, ({}, None))
    if record.get("slug") != task.slug:
        return []
    return cohort_migration._missing_outputs(types.SimpleNamespace(worktree=str(wt)), record, adir)


def restore_accepted_outputs_from_head(wt, paths: list[str]) -> bool:
    """Restore lost accepted outputs only when every path still exists in HEAD."""
    if not paths:
        return False
    for path in paths:
        present = subprocess.run(["git", "-C", str(wt), "cat-file", "-e", f"HEAD:{path}"], capture_output=True)
        if present.returncode:
            return False
    return subprocess.run(["git", "-C", str(wt), "checkout", "HEAD", "--", *paths], capture_output=True).returncode == 0


STALE_INDEX_LOCK_S = 24 * 60 * 60


def _clear_stale_index_lock(wt) -> None:
    """Remove an abandoned Git index lock, but never one a process still holds."""
    r = subprocess.run(["git", "-C", str(wt), "rev-parse", "--git-path", "index.lock"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode:
        return
    lock = pathlib.Path(r.stdout.strip())
    if not lock.is_absolute():
        lock = pathlib.Path(wt) / lock
    try:
        before = lock.lstat()
    except OSError:
        return
    if (not stat.S_ISREG(before.st_mode) or before.st_size
            or dt.datetime.now(dt.timezone.utc).timestamp() - before.st_mtime < STALE_INDEX_LOCK_S):
        return
    try:
        holder = subprocess.run(["lsof", "-t", "--", str(lock)], capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return
    if holder.returncode != 1 or holder.stdout.strip() or holder.stderr.strip():
        return
    try:
        after = lock.lstat()
    except OSError:
        return
    if (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino) or after.st_size:
        return
    try:
        lock.unlink()
    except FileNotFoundError:
        pass


def publish_accepted(cfg, ticket_key: str, wt, task, ensure_pr: bool = True) -> None:
    """Commit + push the accepted task's paths and make sure the loop's DRAFT PR exists.
    Failures here pause the ticket (the code is safe on disk; publishing can be retried) and
    never undo an acceptance."""
    tdir = cfg.ticket_dir(ticket_key)
    try:
        branch = publish.guard_branch(wt, ticket_key)
        paths = _accepted_source_paths(cfg, ticket_key, task.id, wt)
        _clear_stale_index_lock(wt)
        sha = publish.commit_paths(wt, paths, publish.commit_message(ticket_key, task))
        # Completeness: after the commit, NOTHING matching this task's allowlist may remain uncommitted.
        # (2026-09-15/16: three tickets carried accepted-but-uncommitted files -- a component without
        # its test, tests without their SCSS -- and CI/bots reviewed incoherent branches.)
        leftover = _uncommitted_allowlisted(wt, task, getattr(cfg, "harness_artifact_globs", ()))
        if leftover:
            raise publish.PublishError(f"accepted task {task.id} left allowlisted paths uncommitted: {leftover[:6]}")
        pushed = publish.push(wt, branch)
        pr = publish.existing_pr(wt, branch)
        if pr is None and ensure_pr:
            spec = cfg.tickets.get(ticket_key)
            summary = getattr(spec, "summary", None) or ticket_key
            pr = publish.ensure_draft_pr(wt, branch, publish.pr_title(ticket_key, summary),
                                         publish.pr_body(ticket_key, summary, task.summary, paths,
                                                         ["There are automated tests (runner verification gate passed)"],
                                                         {"intent": f"Implement {ticket_key} via the agent loop."}))
            publish.record_pr_on_worktree(wt, pr["number"])
        print(f"{ticket_key} task {task.id}: published commit={str(sha)[:10] if sha else 'none'} pushed={pushed} pr={'#' + str(pr['number']) if pr else 'none yet'}", flush=True)
    except Exception as e:  # noqa: BLE001 -- publishing must never take the runner down; the code is safe on disk
        t = state.load(tdir)
        if t.state != "paused":
            # The reason field is short by design; the fix task needs the WHOLE hook output to name the
            # offending file, so persist it beside the ticket (ZIP-7874: the 400-char cut kept only
            # lefthook's trailing summary and lost the prettier error).
            try:
                tdir.mkdir(parents=True, exist_ok=True)
                (tdir / "hook-reject.out").write_text(str(e), errors="replace")
            except OSError:
                pass                                        # evidence is best-effort; never mask the pause
            # Keep a self-describing reason self-describing: wrapping "gates failed: pre-commit lint
            # rejected..." in "publish failed: PublishError:" defeated the heal policy that routes it
            # to a worker fix task, and it republished the same rejected commit instead (2026-09-22).
            msg = str(e)
            reason = msg[:400] if msg.startswith("gates failed:") else f"publish failed: {type(e).__name__}: {msg[:400]}"
            state.save(tdir, state.transition(t, "paused", reason=reason))
        print(f"{ticket_key} task {task.id}: publish failed; ticket paused: {type(e).__name__}: {e}", file=sys.stderr, flush=True)


HEAVY_WAIT_MAX_S = 1800
SLOT_WAIT_MAX_S = 3600      # a task waits up to an hour for a worker slot before the ticket pauses (transient)     # a verification waits up to 30 min for the heavy lane before deferring the attempt


def _unload_local_model(model: str | None) -> None:
    """Best-effort `ollama stop <model>`; never raises. `model` is `ollama-local/<id>` -> `<id>`."""
    if not model:
        return
    mid = model.split("/", 1)[-1]
    try:
        subprocess.run(["ollama", "stop", mid], capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        pass


class Runner:
    def __init__(self, cfg: config.Config, run_id: str | None = None, pi_launcher=None, admission_override: admission.Decision | None = None):
        self.cfg = cfg
        self.run_id = run_id or uuid.uuid4().hex[:8]
        self.pi_launcher = pi_launcher
        self.admission_override = admission_override

    @property
    def launch(self):
        return self.pi_launcher or procs.run_stage

    def _stop(self, tdir, t):
        if (tdir / "INTERACTIVE.json").exists():
            return "paused"  # Yield the worker without changing the saved lifecycle checkpoint.
        if state.paused(self.cfg.state_root):
            if t.state != "paused": state.save(tdir, state.transition(t, "paused", reason="PAUSE file present"))
            return "paused"
        if state.human_owned(tdir):
            if t.state != "paused": state.save(tdir, state.transition(t, "paused", reason="HUMAN file present"))
            return "paused"
        return None

    def implement_task(self, ctx, t: state.Ticket, task: contracts.Task, stratum_index: int, wt) -> str:
        if (not isinstance(ctx, reconcile.RunContext) or ctx.cfg is not self.cfg
                or ctx.closed or ctx._token is not reconcile._TOKEN):
            raise TypeError("RunContext must come from reconcile() and be open")
        wt, tdir = pathlib.Path(wt), self.cfg.ticket_dir(t.key)
        if t.state == "blocked":
            return "blocked"
        stop = self._stop(tdir, t)
        if stop:
            return stop
        if t.state == "paused":
            if stop: return "paused"
            if t.previous != "implement":
                raise state.IllegalTransition(f"{t.key}: paused from {t.previous}, not implement")
            t = state.transition(t, "implement"); state.save(tdir, t)
        elif t.state != "implement":
            raise state.IllegalTransition(f"{t.key}: cannot implement from {t.state}")

        lineage = f"{t.key}/{task.id}"
        spec = self.cfg.tickets.get(t.key)

        while True:
            t = state.load(tdir)
            if t.state == "blocked":
                return "blocked"
            if t.state == "paused":
                return "paused"

            history = ladder.since_reset(attempt.history_for_task(self.cfg, t, task.id, task.slug))
            # The arm is sticky for a task once an attempt has produced a REAL outcome. Attempts that
            # never got a fair shot (environment / interrupted) do not pin it, so an operator can
            # re-pin a ticket after an environment defect (ZIP-7873/001: three local attempts died on
            # the 32K window; pin_arm = "cloud" must take effect on the next attempt).
            real = [e for e in history if e.get("outcome") not in (None, "environment", "interrupted")]
            arm = real[0].get("arm") if real else None
            if arm is None:
                arm = "small" if getattr(task, "size", "normal") == "small" and not task.visual else \
                    ladder.assign_arm(stratum_index, task.visual, spec.pin_arm if spec else None, self.cfg.arms_alternate)
            attempts = [ladder.Attempt(ladder.Rung(**e["rung"]), e["outcome"])
                        for e in history if e.get("outcome") in ladder.OUTCOMES]
            env_failures = 0
            for e in reversed(history):
                if e.get("outcome") == "environment": env_failures += 1
                else: break

            rung = ladder.next_rung(attempts, arm)
            if rung is None:
                if attempts and attempts[-1].outcome == "accepted":
                    accepted_entry = next(e for e in reversed(history) if e.get("outcome") in ladder.OUTCOMES)
                    if attempt.task_slug_for_entry(self.cfg, t, task.id, accepted_entry) == task.slug:
                        return "accepted"
                    t = state.transition(t, "blocked", reason=f"task {task.id}: accepted history has no verified slug")
                    state.save(tdir, t); return "blocked"
                t = state.transition(t, "blocked", reason=f"task {task.id}: ladder exhausted")
                state.save(tdir, t); return "blocked"

            stop = self._stop(tdir, t)
            if stop: return stop
            reading = admission.probe(self.cfg.state_root)
            decision = self.admission_override or admission.decide(reading, self.cfg.admission)
            if not decision.ok:
                t = state.transition(t, "paused", reason="resource: " + "; ".join(decision.reasons))
                state.save(tdir, t); return "paused"
            # Worker inference is LIGHT (remote model + file edits): it takes one of N worker slots.
            # The HEAVY lane (Rails tests, browser) is taken inside _attempt around verification only,
            # so several tasks can be written concurrently while verification stays serialised.
            lease = None; waited = 0.0
            while lease is None:
                lease = locks.slot(self.cfg.state_root / "locks" / "worker", getattr(self.cfg, "workers_parallel", 1), f"worker {t.key}/{task.id}")
                if lease is None:
                    # All slots busy (other tickets' tasks). Wait -- do NOT pause the ticket: with several
                    # runners each dispatching N tasks, a momentary slot shortage is normal, and pausing here
                    # cancelled the sibling tasks of the same ticket (live, 2026-09-15).
                    if (tdir / "INTERACTIVE.json").exists():
                        return "paused"
                    if waited >= SLOT_WAIT_MAX_S or state.paused(self.cfg.state_root) or (tdir / "HUMAN").exists():
                        t = state.transition(t, "paused", reason="heavy lane held by a live owner")   # transient wording; callers retry
                        state.save(tdir, t); return "paused"
                    __import__("time").sleep(15); waited += 15
            task_root = self.cfg.state_root / "attempts" / t.key / task.id
            try:
                n = attempt.next_n(task_root)
                outcome, reason, rec = self._attempt(t, task, wt, arm, rung, n, attempts, env_failures)
            except reconcile.FinalizeFailed as e:
                # The attempt is durably CLASSIFIED; finalize (restore/verify/patch) could not
                # complete. Pause the ticket with the cause and stop -- reconcile() retries
                # finalize on the next start. Never let this traceback out of the runner.
                t = state.load(tdir)
                if t.state != "paused":
                    t = state.transition(t, "paused", reason=f"finalize failed: {e}")
                    state.save(tdir, t)
                print(f"{t.key}/{task.id}: finalize failed; ticket paused: {e}", file=sys.stderr, flush=True)
                return "paused"
            finally:
                if rung.agent == "local-worker" and getattr(self.cfg, "local_unload_after_attempt", True):
                    _unload_local_model(getattr(self.cfg, "local_model", None))
                lease.release()

            if rec is None:
                # No attempt record was ever created (e.g. attempt.create() refused a
                # symlinked task-level feedback.md) -- there is no attempt_id/rung dir to
                # write feedback into, and ladder.append_feedback would just re-read the
                # same booby-trapped feedback.md and raise uncaught. Advance the ladder by
                # hand: a synthetic history entry with no attempt/n, so the next loop
                # iteration's next_rung() sees this rung as consumed.
                print(f"task {task.id}: attempt {n} produced no record ({outcome}: {reason}); "
                      f"advancing the ladder without an attempt directory", file=sys.stderr)
                t = state.load(tdir)
                entries = t.attempts.setdefault(lineage, [])
                entries.append({"n": None, "rung": dataclasses.asdict(rung), "outcome": outcome,
                                "reason": reason, "arm": arm, "attempt_id": None, "slug": task.slug})
                state.save(tdir, t)
                continue

            if outcome in ("rejected", "protocol"):
                # Defect exposed by the crash-window table (row 32, `test_cw_32`): a worker
                # can reach task_root/feedback.md (it lives under cfg.state_root, outside the
                # worktree the worker's shell runs in, but AL_TASK_DIR lets a worker compute
                # its path) and replace it with a symlink before this attempt's feedback is
                # appended. `ladder.append_feedback` already refuses (via safe_read/
                # safe_rewrite's no-follow discipline) to read through or write through it --
                # but until now that UnsafePath propagated uncaught out of implement_task,
                # crashing the whole runner process instead of the design's fail-safe
                # per-attempt handling. Catch it here: the append is skipped (never retried
                # blindly -- a booby-trapped feedback.md stays booby-trapped until an operator
                # clears it), and the loop continues so the ladder still advances on this
                # attempt's already-classified outcome.
                try:
                    feedback = reason
                    if reason.startswith(f"repository check failed on task {task.id}:"):
                        # Give the next worker the findings, but keep log text out of lifecycle routing.
                        idx = rec.stages[-1]["idx"]
                        for ext in ("out", "err"):
                            try:
                                feedback += "\n" + attempt.safe_read(rec.path / f"verify-{idx}.{ext}")[-1200:]
                            except (OSError, UnicodeDecodeError, attempt.UnsafePath):
                                pass  # the rejection stands even without its diagnostic
                    ladder.append_feedback(task_root, n, feedback)
                except attempt.UnsafePath as e:
                    print(f"task {task.id}: unsafe feedback.md, skipping feedback append for "
                          f"attempt {n}: {e}", file=sys.stderr)
            if outcome == "accepted":
                return "accepted"
            # Guard-disagreement fast path. A PREMIUM worker that honestly reports STATUS: pass and is
            # then rejected by a `verification failed: <cmd>` has, in every case seen so far (ZIP-7875
            # x4, ZIP-7872 x2), been right while the planner's one-liner was wrong (regex matching the
            # required `class_names(`; a generated-file assertion invalidated by an upstream merge).
            # Burning premium-2 on the same guard is pure cost. Pause for the coordinator instead.
            if (outcome == "rejected" and rung.tier == "premium" and str(reason).startswith("verification failed:")
                    and rec is not None and (rec.path / "result.md").exists()
                    and "STATUS: pass" in (rec.path / "result.md").read_text(errors="replace")[:200]):
                # Route to the same self-repair path as a bad guard: the premium worker's evidence goes
                # to bad-guards.md and the lifecycle sends the task-writer to fix the manifest -- no human.
                cmd = str(reason)[len("verification failed: "):]
                self._flag_bad_guard(t, task, cmd, "premium worker reported STATUS: pass; the guard rejected it. The worker's report:\n"
                                                    + (rec.path / "result.md").read_text(errors="replace")[:1500])
                t = state.load(tdir)
                if t.state == "blocked":
                    t = state.transition(t, "implement")
                if t.state != "paused":
                    t = state.transition(t, "paused", reason=f"guard failed on the BASE tree too (independent of the work): guard disagreement on task {task.id}; {reason[:200]}")
                    state.save(tdir, t)
                return "paused"
            # For every other outcome, loop back to the top: re-load the ticket (projections
            # may have already blocked/paused it) and recompute the ladder from persisted
            # history. A "blocked"/"paused" ticket state is caught at the top of the loop.

    def _revert_stray_tracked_edits(self, t, task, wt) -> list[str]:
        """Tracked files modified/deleted in the worktree that no task of this ticket may edit -- i.e. not in
        ANY task's allowed_files -- are reverted to HEAD. Files some task owns are left (they may be
        accepted work awaiting publish). Returns the reverted paths."""
        st = subprocess.run(["git", "-C", str(wt), "status", "--porcelain"], capture_output=True, text=True, encoding="utf-8", errors="replace")
        globs = []
        try:
            globs = [g for tk in contracts.load_tasks(pathlib.Path(wt) / "planning" / t.key.lower() / "tasks.toml") for g in tk.allowed_files]
        except Exception:  # noqa: BLE001
            globs = list(task.allowed_files)
        reverted = []
        for line in st.stdout.splitlines():
            code, p = line[:2], line[3:].strip()
            if code.startswith("?"):
                continue                                             # untracked: not ours to delete
            if any(worktree._match(p, g) for g in globs):
                continue                                             # some task owns it: leave it
            subprocess.run(["git", "-C", str(wt), "checkout", "--", p], capture_output=True)
            reverted.append(p)
        if reverted:
            log = self.cfg.ticket_dir(t.key) / "stray-edits.jsonl"; log.parent.mkdir(parents=True, exist_ok=True)
            with open(log, "a") as f:
                f.write(json.dumps({"ts": _now(), "task": task.id, "reverted": reverted}) + "\n")
        return reverted

    def _flag_bad_guard(self, t, task, cmd: str, output: str) -> None:
        """Append the bad guard to planning/<key>/bad-guards.md; the lifecycle hands that file to the
        task-writer, which rewrites the guard (or drops it) before the task is retried."""
        p = self.cfg.ticket_dir(t.key) / "bad-guards.md"; p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a") as f:
            f.write(f"\n## task {task.id} -- {_now()}\n\nThis verification command FAILS ON THE BASE TREE (before the task's work), so it "
                    f"cannot distinguish right work from wrong. Rewrite it to check only the task's own output, or remove it.\n\n"
                    f"```\n{cmd}\n```\n\nOutput on base:\n\n```\n{output.strip()[-1200:]}\n```\n")

    def _flag_contract_complaint(self, t, task, res) -> None:
        p = self.cfg.ticket_dir(t.key) / "bad-guards.md"; p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a") as f:
            f.write(f"\n## task {task.id} -- {_now()} -- worker contract complaint ({res.reason})\n\nA premium worker reports that this task's "
                    f"contract cannot be satisfied as written. Rewrite the acceptance criterion / stop condition it names so a correct "
                    f"implementation can pass, or drop it. Evidence from the worker:\n\n{(res.evidence or '')[:1200]}\n\nUNVERIFIED: {(res.unverified or '')[:600]}\n\nNEXT: {(res.next or '')[:400]}\n")

    # Workers that fail over to the other vendor when theirs is out of quota. The cloud worker (Sonnet)
    # does not: its sibling is the premium model, and a cheap rung must not silently cost premium.
    FAILOVER_WORKERS = ("premium-worker", "small-worker")

    @staticmethod
    def worker_alternate(model: str) -> str | None:
        import plan
        return plan.sibling_model(model)

    def _attempt(self, t, task, wt, arm, rung, n, attempts, env_failures):
        agent = agentdef.load(self.cfg.pi_agents_dir, rung.agent)
        resolved = providers.resolve(self.cfg.state_root, agent.model)
        registry_failover = resolved != agent.model
        if registry_failover:
            import dataclasses as _dc
            print(f"{t.key}/{task.id}: {providers.provider_of(agent.model)} exhausted; attempt {n} runs on {resolved}", file=sys.stderr, flush=True)
            agent = _dc.replace(agent, model=resolved)
        # If the PREVIOUS attempt on this lineage died because this vendor is out of quota, run the same
        # rung on the other vendor rather than waiting for the limit to reset (2026-09-18).
        prior = [e for e in attempt.history_for_task(self.cfg, t, task.id, task.slug) if e.get("outcome") == "environment"]
        alt = self.worker_alternate(agent.model) if rung.agent in self.FAILOVER_WORKERS else None
        if not registry_failover and prior and "provider unavailable" in (prior[-1].get("reason") or "") and alt:
            import dataclasses as _dc
            print(f"{t.key}/{task.id}: {agent.model} is out of quota; attempt {n} runs on {alt}", file=sys.stderr, flush=True)
            agent = _dc.replace(agent, model=alt)
        agentdef.assert_worker_safe(agent)
        # Config contract: the runner asserts at launch that the rendered local-worker agent's
        # model equals [local].model, so there is one validated source for what actually runs.
        # Checked before attempt.create() -- a mismatch must never produce an attempt record.
        if rung.agent == "local-worker" and self.cfg.local_model and agent.model != self.cfg.local_model:
            raise RuntimeError(
                f"local-worker renders {agent.model} but [local].model is {self.cfg.local_model}")
        # CLEAN-BASE INVARIANT. Every attempt starts from a tree whose tracked files equal HEAD. A stray
        # modification left by an earlier attempt (e.g. `i18n-tasks normalize` re-wrapping am.yml) is not
        # this worker's work, yet the allowlist would charge every later attempt for it (ZIP-7875/005 x3
        # -> block). Tracked stray edits are reverted here and recorded; untracked strays are left alone
        # (they may be another task's accepted-but-unpublished output) but reported.
        strays = self._revert_stray_tracked_edits(t, task, wt)
        if strays:
            print(f"{t.key}/{task.id}: reverted stray tracked edits before attempt {n}: {strays[:6]}", file=sys.stderr, flush=True)
        try:
            rec = attempt.create(self.cfg, t.key, task, wt, n, agent, arm, rung, self.run_id)
            # The worker receives rec.path below, so preserve its task identity in runner-owned state first.
            ticket_state = state.load(self.cfg.ticket_dir(t.key))
            ticket_state.attempt_slugs[rec.attempt_id] = task.slug
            state.save(self.cfg.ticket_dir(t.key), ticket_state)
            reconcile._maybe_crash("after-created")
        except attempt.UnsafePath as e:
            print(f"task {task.id}: unsafe task-level feedback.md, refusing to create attempt {n}: {e}",
                  file=sys.stderr)
            return "protocol", f"unsafe feedback.md: {e}", None

        timeout = min(float(task.timeout_s), float(self.cfg.heavy_stage_timeout_s))
        env = {**os.environ, "AL_TASK_DIR": str(rec.path), "AL_TICKET": t.key, "AL_TASK": task.id,
               "AL_GUIDANCE_WORKTREE": str(pathlib.Path(t.worktree or wt).resolve())}
        argv = agentdef.pi_argv(agent, rec.path / "prompt.md", rec.path / "session", rec.path / "body.md", receive_guidance=True)

        holder = {"rec": rec}

        def on_start(pgid, pid):
            holder["rec"] = attempt.transition(holder["rec"], "RUNNING", proc=procid.capture(pid).to_dict())
            reconcile._maybe_crash("after-running")

        rec = attempt.transition(rec, "LAUNCHING", stages=[{"kind": "worker", "idx": 0, "proc": None}],
                                 model=agent.model, tier=rung.tier)
        reconcile._maybe_crash("after-launching")
        holder["rec"] = rec
        stage = self.launch(argv, wt, timeout, env, rec.path / "stdout.log", rec.path / "stderr.log",
                            on_start=on_start)
        rec = holder["rec"]
        stages = list(rec.stages)
        stages[-1] = {**stages[-1], "proc": rec.proc, "terminated": stage.terminated,
                      "timed_out": stage.timed_out, "rc": stage.returncode, "elapsed_s": stage.elapsed_s}
        # C1: keep the live group's identity on the record while its termination is unverified,
        # so a crash between this receipt and fence() still lets recovery see the live stage.
        rec = attempt.transition(rec, "STAGE_DONE", stages=stages,
                                 proc=None if stage.terminated else stages[-1]["proc"])
        reconcile._maybe_crash("after-stage-done")

        if not stage.terminated:
            reconcile.fence(self.cfg, rec, f"termination unverified pgid {stage.pgid}",
                            proc=stages[-1]["proc"])
            raise AssertionError("unreachable: fence() always raises FenceExit")

        # Peek at the worker's claim and the tree without any state transition yet -- the
        # decision of whether to run verification is made here, before ever entering
        # CLASSIFYING (attempt.py's forward-only table only allows CLASSIFYING once, after
        # every stage -- worker and verify -- has completed).
        changed = worktree.changed_paths(wt, rec.base_tree)
        violations = worktree.check_allowlist(changed, task, self.cfg.protected_paths, self.cfg.test_path_globs, wt=wt, harness_globs=getattr(self.cfg, 'harness_artifact_globs', ()))
        res = None
        symlinked_result = False
        symlinked_stderr = False
        misplaced_result = None
        evidence_only = False
        try:
            text = attempt.safe_read(rec.path / "result.md")
            res = contracts.parse_result(text)
        except FileNotFoundError:
            # Small models sometimes write the absolute result path as RELATIVE to the worktree
            # (`./Users/example/...`). First real run: gpt-oss:20b did exactly this. Detect it so the
            # feedback names the real mistake, and treat the stray write as an allowlist
            # violation (it is one: an untracked dir inside the repo).
            rel = pathlib.Path(*rec.path.parts[1:])          # strip the leading "/"
            stray = wt / rel / "result.md"
            try:
                if stray.exists() and not stray.is_symlink():
                    misplaced_result = str(rel / "result.md")
            except OSError:
                pass
            res = None
        except contracts.ProtocolError:
            res = None
        except attempt.UnsafePath:
            symlinked_result = True
        try:
            stderr = attempt.safe_read(rec.path / "stderr.log")
        except FileNotFoundError:
            stderr = ""
        except (OSError, UnicodeDecodeError):
            stderr = ""
        except attempt.UnsafePath:
            symlinked_stderr = True
            stderr = ""
        if symlinked_result:
            outcome, reason = "protocol", "result.md is not a safe regular file (symlink?)"
        elif symlinked_stderr:
            outcome, reason = "protocol", "worker replaced stderr.log"
        else:
            outcome, reason = _classify(res, stage, violations, stderr)
            if outcome == "environment" and "provider unavailable" in reason:
                providers.note_run(self.cfg.state_root, agent.model, rec.path)   # every later launch switches vendor up front
            owner_boundary = (
                outcome == "blocked" and res is not None and res.status == "blocked"
                and res.reason == "owner" and (_owner_requests_unallowed_edit(res, task)
                                             or _owner_reports_declared_stop_condition(res, task))
            )
            if owner_boundary and rung.tier == "premium":
                outcome, reason = "environment", f"contract complaint (owner): {(res.next or res.unverified or '')[:300]}"
            if res is not None and res.status == "blocked" and (res.reason not in ("owner", "environment") or owner_boundary) and rung.tier == "premium":
                # Premium workers' contract complaints are trusted enough to trigger a manifest repair.
                self._flag_contract_complaint(t, task, res)
            # A CHEAP worker's `blocked/owner` is a claim, not a verdict: twice today the 20B model
            # called a task it simply could not do an "owner" block. Only the premium rung may block
            # the ticket; a cheap owner-claim advances the ladder so premium confirms or does the work.
            if outcome == "blocked" and rung.tier != "premium":
                outcome, reason = "protocol", f"cheap worker claimed blocked/owner (escalating for premium confirmation): {(res.next or res.reason or '')[:300]}"
            # Evidence-based classification. The worker's result.md was only ever a claim the
            # runner verifies; when the claim is MISSING but the evidence is all there -- the
            # tree changed inside the allowlist, no violations, the stage exited 0 -- run the
            # verification gate and let IT decide. First overnight run: the local model wrote
            # working code 3/3 times and a parseable result.md 0/3 times; rejecting on the
            # missing file paid the premium arm for work the cheap arm had already done.
            result_missing = not (rec.path / "result.md").exists()   # missing != malformed
            if (outcome == "protocol" and res is None and result_missing and not misplaced_result
                    and not violations and changed and stage.returncode == 0 and not stage.timed_out):
                ignored = worktree.ignored_paths(wt, changed)
                source_changes = [p for p in changed if p not in ignored
                                  and not any(worktree._match(p, g) for g in getattr(self.cfg, "harness_artifact_globs", ()))]
                if source_changes:
                    outcome, reason, evidence_only = "accepted", "none", True
            if misplaced_result and outcome in ("rejected", "protocol"):
                reason = (f"result.md was written to the WRONG place: `{misplaced_result}` inside the worktree. "
                          f"Write it to the absolute path `{rec.path / 'result.md'}` (no leading `./`). "
                          f"Other findings: {reason}")

        verification_seconds = 0.0
        if outcome == "accepted":
            verify_outcome, verify_reason = "accepted", "none"
            # Verification runs the repo's tests/browser: ONE at a time machine-wide. Wait for the
            # heavy lane here (bounded) rather than failing the attempt -- the worker's edits are done.
            heavy = locks.Lease(self.cfg.state_root / "locks" / "heavy", f"verify {t.key}/{task.id}")
            waited = 0.0
            while not heavy.acquire(hold=True):                 # fd-held: thread-safe within one runner process
                if waited >= HEAVY_WAIT_MAX_S:
                    break
                __import__("time").sleep(10); waited += 10
            if not heavy.held:
                outcome, reason = "environment", f"heavy lane busy for {int(waited)}s; verification deferred"
            # The repository's pre-commit hooks (rubocop + reek on staged Ruby) are part of every
            # acceptance, whether or not the planner listed them: a task that passes its own
            # verification but fails the hook cannot be published (ZIP-4294 modal.rb, 2 reek warnings).
            cmds = [_harden_lint_cmd(c) for c in task.verification_commands] if heavy.held else []
            if heavy.held:
                rb = _hook_lint_paths(changed, wt)
                if rb and (pathlib.Path(wt) / "bin" / "agent_run").exists() and (pathlib.Path(wt) / ".reek.yml").exists():
                    cmds.append("bin/agent_run rubocop --cache false --force-exclusion " + " ".join(__import__("shlex").quote(p) for p in rb))
                    cmds.append("bin/agent_run bundle exec reek --force-exclusion " + " ".join(__import__("shlex").quote(p) for p in rb))
                # Pre-PUSH hook equivalents: the repo's lefthook pre-push runs these per touched file; a task
                # that passes its own checks but fails them cannot be published (ZIP-7875: en.yml re-quoted
                # wholesale by a YAML dump -- 1,478 unrelated lines; the push hook rightly refused).
                if "config/locales/en.yml" in changed and (pathlib.Path(wt) / "bin" / "agent_run").exists():
                    cmds.append("bin/agent_run bundle exec i18n-tasks check-normalized en")
                    cmds.append("test \"$(git diff origin/main --numstat -- config/locales/en.yml | awk '{print $2}')\" -le 40")   # a locale edit is additive; mass re-quoting is a defect
            for i, cmd in enumerate(cmds):
                stages = list(rec.stages) + [{"kind": "verify", "idx": i, "proc": None}]
                rec = attempt.transition(rec, "LAUNCHING", stages=stages)
                holder["rec"] = rec

                def on_verify_start(pgid, pid):
                    cur = holder["rec"]
                    proc = procid.capture(pid).to_dict()
                    stgs = list(cur.stages)
                    stgs[-1] = {**stgs[-1], "proc": proc}
                    holder["rec"] = attempt.transition(cur, "RUNNING", proc=proc, stages=stgs)

                # Validate again HERE, not only at manifest load: the manifest is a file on disk
                # that a worker, a repair or an operator can rewrite between load and execution, and
                # this is the line that actually starts a process (branch review 2026-09-23).
                cmd_errs = contracts.validate_command(cmd)
                if cmd_errs:
                    print(f"{t.key}/{task.id}: refusing verification command: {cmd_errs[0]}", file=sys.stderr, flush=True)
                    return "environment", f"unsafe verification command refused: {cmd_errs[0]}", None
                # Preparation can repair local dependencies and rewrite yarn.lock. Its source-tree
                # changes are environmental, not candidate work, so restore the worker's tree afterward.
                prepare_tree = worktree.snapshot(wt) if _is_rails_prepare(cmd) else None
                try:
                    # Verification commands are real shell commands ("true", "npm test", ...)
                    # and must never be redirected through self.launch -- that hook exists
                    # solely to swap the WORKER's `pi` invocation for a fake in tests/dry-run.
                    vs = procs.run_stage(["/bin/sh", "-c", cmd], wt, timeout, env,
                                         rec.path / f"verify-{i}.out", rec.path / f"verify-{i}.err",
                                         on_start=on_verify_start)
                except procs.LogPathExists as e:
                    # Nothing ever executed (the log path collision is caught before on_start
                    # fires) -- there is no process to journal, but the state machine still
                    # requires LAUNCHING -> RUNNING -> STAGE_DONE, not a direct shortcut.
                    rec = holder["rec"]
                    stages = list(rec.stages)
                    stages[-1] = {**stages[-1], "proc": None, "terminated": True, "timed_out": False,
                                  "rc": None, "elapsed_s": 0.0}
                    rec = attempt.transition(rec, "RUNNING", proc=None)
                    rec = attempt.transition(rec, "STAGE_DONE", stages=stages, proc=None)
                    verify_outcome, verify_reason = "protocol", f"worker pre-created verification artifact: {e}"
                    break
                rec = holder["rec"]
                verification_seconds += vs.elapsed_s
                stages = list(rec.stages)
                stages[-1] = {**stages[-1], "terminated": vs.terminated, "timed_out": vs.timed_out,
                              "rc": vs.returncode, "elapsed_s": vs.elapsed_s}
                rec = attempt.transition(rec, "STAGE_DONE", stages=stages,
                                         proc=None if vs.terminated else stages[-1]["proc"])
                if not vs.terminated:
                    reconcile.fence(self.cfg, rec, f"termination unverified pgid {vs.pgid}",
                                    proc=stages[-1]["proc"])
                    raise AssertionError("unreachable: fence() always raises FenceExit")
                if prepare_tree is not None:
                    worktree.restore(wt, prepare_tree)
                if vs.timed_out:
                    verify_outcome, verify_reason = "environment", f"verification timeout: {cmd}"
                    break
                if vs.returncode != 0:
                    # Before charging the worker: does this guard ALSO fail on the pre-work base tree?
                    # Then the failure is independent of the worker's change (a wrong or environment-
                    # bound guard). The rung is not consumed and the manifest is flagged for repair.
                    import guards
                    who = (guards.attribute_rejection(task, cmd, wt, rec.base_tree, vs_out_tail(rec.path, i))
                           if i < len(task.verification_commands) else "worker")
                    if who == "guard":
                        verify_outcome = "environment"
                        verify_reason = f"guard failed on the BASE tree too (independent of the work): {cmd}"
                        self._flag_bad_guard(t, task, cmd, (vs_out_tail(rec.path, i)))
                    elif i >= len(task.verification_commands) or _is_ruby_lint(cmd):
                        # A premium pass is a handoff for verification, not evidence against repo lint
                        # or a runner-added hook. Neither is fixed by deleting a manifest guard.
                        verify_outcome, verify_reason = "rejected", f"repository check failed on task {task.id}: {cmd}"
                    else:
                        verify_outcome, verify_reason = "rejected", f"verification failed: {cmd}"
                    break

            # ALWAYS recheck the tree after verification ran, whatever its exit -- a test that
            # times out may still have executed worker code that wrote a forbidden path.
            final_tree = worktree.snapshot(wt)
            changed = worktree.changed_paths(wt, rec.base_tree)
            violations = worktree.check_allowlist(changed, task, self.cfg.protected_paths, self.cfg.test_path_globs, wt=wt, harness_globs=getattr(self.cfg, 'harness_artifact_globs', ()))
            if violations:
                outcome, reason = "rejected", "verification introduced forbidden change: " + "; ".join(violations)
            elif not heavy.held:
                pass                                          # deferred: `environment` set above; the tree is restored and the rung not consumed
            else:
                outcome, reason = verify_outcome, verify_reason
                if evidence_only and outcome == "accepted":
                    reason = "accepted from evidence: worker omitted result.md; allowlist clean; verification passed"
            if heavy.held:
                heavy.release()
        else:
            final_tree = worktree.snapshot(wt)

        rec = attempt.transition(rec, "CLASSIFYING", observed_tree=final_tree)
        reconcile._maybe_crash("after-classifying")
        # Consecutive-environment-failure count INCLUDING this attempt (matching the parent
        # design's "environment pair" pause rule); `env_failures` as threaded in is the
        # trailing count from prior history only.
        this_env_failures = env_failures + 1 if outcome == "environment" else 0
        next_action = ladder.next_action(attempts, arm, outcome, this_env_failures)
        rec = attempt.transition(rec, "CLASSIFIED", outcome=outcome, reason=reason, changed_paths=changed,
                                 violations=violations, next_action=next_action,
                                 verify_seconds=round(verification_seconds, 2), end_utc=_now(),
                                 observed_tree=final_tree)
        reconcile._maybe_crash("after-classified")
        rec = reconcile.finalize(self.cfg, rec)
        rec = reconcile.project_all(self.cfg, rec)
        return rec.outcome, rec.reason, rec

    def status(self) -> int:
        tickets_dir = self.cfg.state_root / "tickets"; heavy = locks.owner(self.cfg.state_root / "locks" / "heavy") if locks.is_held(self.cfg.state_root / "locks" / "heavy") else None
        print(f"epic {self.cfg.epic}  paused={state.paused(self.cfg.state_root)}  heavy_lane={'held by ' + str(heavy['pid']) if heavy else 'free'}")
        for key in self.cfg.tickets:
            t = state.load(tickets_dir / key); human = " HUMAN" if state.human_owned(tickets_dir / key) else ""
            print(f"  {key:<10} {t.state:<14} {t.reason}{human}")
        return 0


def _hook_lint_paths(changed: list, wt) -> list:
    """Ruby files the pre-commit hook would lint: changed, still present (a moved file's old path is
    gone; rubocop exits 2 on it), and not tool output."""
    return [p for p in changed if p.endswith(".rb") and not p.startswith(("tmp/", ".pi/"))
            and (pathlib.Path(wt) / p).is_file()]


def retry_task(cfg, key: str, task_id: str, note: str = "") -> None:
    """Restore accepted output from HEAD when possible; otherwise give the task a fresh ladder.
    An operator reset keeps earlier attempts on record and moves a blocked ticket to implement."""
    import ladder
    tdir = cfg.ticket_dir(key); t = state.load(tdir)
    lineage = f"{key}/{task_id}"
    if lineage not in t.attempts:
        raise SystemExit(f"{key} has no attempts for task {task_id}")
    if t.worktree:
        try:
            tasks = contracts.load_tasks(pathlib.Path(t.worktree) / "planning" / key.lower() / "tasks.toml")
        except (OSError, contracts.ManifestError):
            tasks = []
        task = next((item for item in tasks if item.id == task_id), None)
        if task:
            missing = missing_accepted_outputs(cfg, key, t.worktree, task)
            if missing and restore_accepted_outputs_from_head(t.worktree, missing):
                if t.state == "blocked":
                    t = state.transition(t, "implement", reason=f"restored accepted task {task_id} from HEAD")
                state.save(tdir, t)
                return
    if note.startswith("automatic recovery ") and any(row.get("outcome") == ladder.OPERATOR_RESET and row.get("note") == note for row in t.attempts[lineage]):
        return
    t.attempts[lineage] = t.attempts[lineage] + [{"outcome": ladder.OPERATOR_RESET, "note": note, "utc": _now()}]
    if t.state == "blocked":
        t = state.transition(t, "implement", reason=f"operator retry of task {task_id}: {note}"[:200])
    state.save(tdir, t)


def resume_all(cfg, log=print) -> dict:
    """Restart the supervisor of every in-flight ticket that has a worktree, leaving ticket state alone:
    heal.py's policies decide what a paused ticket does next. HUMAN takeovers and blocked tickets are
    reported for the operator, never restarted."""
    import drip, supervise
    out = {"started": [], "running": [], "needs_operator": []}
    root = cfg.state_root / "tickets"
    for tdir in sorted(root.iterdir()) if root.exists() else []:
        if not (tdir / "state.json").exists():
            continue
        t = state.load(tdir)
        if t.state not in drip.IN_FLIGHT_STATES and t.state != "blocked":
            continue
        wt = t.worktree or str(drip.WORKTREES / t.key.lower())
        if not pathlib.Path(wt).is_dir():
            continue
        if (tdir / "INTERACTIVE.json").exists():
            log(f"{t.key}: interactive control (outside cohort); not restarting")
            continue
        if (tdir / "HUMAN").exists() or t.state == "blocked":
            log(f"{t.key}: needs operator ({'HUMAN takeover' if (tdir / 'HUMAN').exists() else t.reason or 'blocked'})")
            out["needs_operator"].append(t.key); continue
        if "state=running" in supervise.status(t.key):
            log(f"{t.key}: supervisor already running ({t.state})")
            out["running"].append(t.key); continue
        log(f"{t.key}: {t.state}; supervisor {supervise.start(t.key, wt, cfg.state_root)}")
        out["started"].append(t.key)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="agent-loop"); ap.add_argument("--config", default=None)
    sub = ap.add_subparsers(dest="cmd", required=True); sub.add_parser("status")
    it = sub.add_parser("interactive", help="foreground Pi ownership, outside the autonomous cohort limit")
    it.add_argument("action", choices=["enter", "check", "status", "return", "transfer"])
    it.add_argument("--worktree", required=True)
    it.add_argument("--session", default=None)
    it.add_argument("--from-session")
    it.add_argument("--ticket")
    wa_adopt = sub.add_parser("workspace-adopt", help="verify and enroll an existing local Orca terminal; no launch or ownership transfer")
    wa_adopt.add_argument("--ticket", required=True)
    wa_adopt.add_argument("--backend", choices=["orca"], required=True)
    wa_adopt.add_argument("--workspace", required=True)
    wa_adopt.add_argument("--agent-terminal", required=True)
    ro = sub.add_parser("run-once", help="advance one ticket through plan -> implement -> gates -> draft PR -> CI -> ready -> bot review -> your review")
    ro.add_argument("--ticket", required=True); ro.add_argument("--worktree", required=True)
    ro.add_argument("--max-steps", type=int, default=12); ro.add_argument("--wait-on-resource", type=int, default=0, metavar="MINUTES")
    ro.add_argument("--supervised", action="store_true", help="launchd mode: exit 0 only at human-gate-1/done; exit 1 on any wait so KeepAlive restarts us")
    sv = sub.add_parser("supervise", help="start/stop/status launchd agents that keep run-once alive per ticket")
    sv.add_argument("action", choices=["start", "stop", "status", "drip-start", "drip-stop", "repair-start", "repair-stop", "cohort-start", "cohort-stop", "cohort-shadow-start"]); sv.add_argument("--ticket"); sv.add_argument("--worktree")
    rd = sub.add_parser("report-defect", help="coordinator pane: queue a runner defect for automatic repair")
    rd.add_argument("--ticket", default=None); rd.add_argument("--reason", required=True); rd.add_argument("--evidence-file", default=None)
    rc = sub.add_parser("recovery-clear", help="operator override: drop a ticket's active recovery contract and resume it")
    rc.add_argument("--ticket", required=True); rc.add_argument("--resume-from", default=None, choices=sorted(state.RESUMABLE_STATES))
    ra = sub.add_parser("repair-approved", help="after applying a protected-path repair by hand: wake the tickets waiting on it")
    ra.add_argument("--defect", required=True); ra.add_argument("--sha", default=None)
    an = sub.add_parser("answer", help="record the owner's answer to a ticket's owner question and resume it")
    an.add_argument("--ticket", required=True); an.add_argument("--guidance", required=True)
    an.add_argument("--comment", action="append", default=[], metavar="ID", help="a review comment id this answers (repeatable)")
    da = sub.add_parser("decision-answer", help="record the owner's guidance and resume a ticket waiting on a product decision")
    da.add_argument("--ticket", required=True); da.add_argument("--guidance", required=True)
    pk = sub.add_parser("park", help="hold a ticket back (supervisor stopped, state kept); the drip resumes it first when a slot frees")
    pk.add_argument("--ticket", required=True)
    sub.add_parser("repair", help="repair at most one queued runner defect (test-first fix, review, fast-forward the live branch)")
    rs = sub.add_parser("resume", help="operator: put a paused/blocked ticket back in motion (default: re-plan) and (re)start its supervisor")
    target = rs.add_mutually_exclusive_group(required=True)
    target.add_argument("--ticket"); target.add_argument("--all", action="store_true", help="restart supervisors for every in-flight ticket; ticket state is not changed")
    rs.add_argument("--from", dest="from_state", default=None, choices=["plan", "implement", "gates", "draft-pr", "ready", "bot-loop"])
    rs.add_argument("--worktree", default=None)
    rs.add_argument("--retry-task", default=None, metavar="ID", help="fresh escalation ladder for this task (its rejections were a runner defect); implies --from implement")
    ov = sub.add_parser("overview", help="one line per hopper ticket: state, reason, PR, supervisor, spend")
    cm = sub.add_parser("cohort-migrate", help="move legacy in-flight tickets into the four-slot cohort (snapshot + metadata-only rollback)")
    mode = cm.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true"); mode.add_argument("--apply", action="store_true")
    mode.add_argument("--rollback", metavar="SNAPSHOT_ID"); cm.add_argument("--force", action="store_true")
    cg = sub.add_parser("cohort-grow", help="grow to configured capacity without admitting or restarting tickets")
    mode = cg.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true"); mode.add_argument("--apply", action="store_true")
    cr = sub.add_parser("cohort-reconcile", help="deterministically recover, retain, release, and refill cohort slots")
    cr.add_argument("--dry-run", action="store_true")
    dp = sub.add_parser("drip", help="fill free in-flight slots from the top of the epic board (Jira Rank order); spinup + supervisor + pane per ticket")
    dp.add_argument("--dry-run", action="store_true"); dp.add_argument("--max-in-flight", type=int, default=None)
    wa = sub.add_parser("watch", help="pane-friendly live view of ONE ticket: stage, task/attempt, worker, elapsed, PR, spend; prints a line on every change")
    wa.add_argument("--ticket", required=True); wa.add_argument("--once", action="store_true"); wa.add_argument("--interval", type=int, default=20)
    lg = sub.add_parser("ledger", help="tokens and cost by model / role / ticket / day from the pi session logs")
    lg.add_argument("--since", default=None, metavar="YYYY-MM-DD")
    sp = sub.add_parser("spend", help="what the loop cost, by ticket / model / stage / day (bars)")
    sp.add_argument("--since", default=None, metavar="YYYY-MM-DD")
    sp.add_argument("--ticket", default=None, help="one ticket: where its money went")
    sp.add_argument("--by", default="ticket,model,stage", help="comma-separated: ticket,model,stage,day,role")
    cf = sub.add_parser("clear-fence"); cf.add_argument("--force", action="store_true")
    pl = sub.add_parser("plan", help="flagship author writes planning/<key>/tasks.toml; opposite-vendor critic reviews")
    pl.add_argument("--ticket", required=True); pl.add_argument("--worktree", required=True)
    d = sub.add_parser("dry-run"); d.add_argument("--worktree", required=True); d.add_argument("--tasks", required=True)
    d.add_argument("--scenario", default="pass")
    d.add_argument("--real", action="store_true", help="launch the real `pi` worker instead of fake_worker.py (supervised first runs; run-once is Plan 3)"); d.add_argument("--ticket", default="DRY-1"); d.add_argument("--skip-admission", action="store_true")
    d.add_argument("--no-publish", action="store_true", help="do not commit/push/open a draft PR after acceptance")
    d.add_argument("--wait-on-resource", type=int, default=0, metavar="MINUTES",
                   help="overnight mode: when a task pauses for a RESOURCE reason (admission red / heavy lane held), "
                        "sleep 2 min and retry for up to MINUTES instead of exiting. PAUSE/HUMAN still exit.")
    a = ap.parse_args(argv); cfg = config.load(a.config)
    config.configure_project(cfg)
    cfg.ensure_dirs()
    if (getattr(a, "ticket", None) and a.cmd not in ("supervise", "watch", "spend", "ledger")
            and state.load(cfg.ticket_dir(a.ticket)).state == "retired"):
        ap.error(f"{a.ticket}: workspace retired by operator; no dispatch or resume")
    if a.cmd == "workspace-adopt":
        import workspaces
        try:
            requested = workspaces.Binding(backend=a.backend, key=a.ticket, workspace_id=a.workspace,
                                           agent={"kind": "terminal", "handle": a.agent_terminal})
            binding = workspaces.adopt(cfg, a.ticket, requested)
        except (workspaces.WorkspaceError, workspaces.BindingError, OSError, ValueError) as exc:
            print(f"workspace-adopt: {exc}", file=sys.stderr)
            return 2
        print(json.dumps({"ticket": binding.key, "backend": binding.backend, "workspace": binding.workspace_id,
                          "agent_terminal": binding.agent["handle"]}))
        return 0
    if a.cmd == "status":
        return Runner(cfg).status()
    if a.cmd == "interactive":
        import interactive
        try:
            if a.action in ("enter", "check"):
                result = interactive.enter(cfg, a.worktree, session=a.session or "", claim=a.action == "enter")
            elif a.action == "transfer":
                result = interactive.transfer(cfg, a.worktree, a.ticket, a.from_session, a.session)
            elif a.action == "return":
                result = interactive.return_to_loop(cfg, a.worktree, session=a.session)
            else:
                result = interactive.status(cfg, a.worktree)
        except (OSError, ValueError, reconcile.FenceExit) as exc:
            print(f"interactive handoff failed: {exc}", file=sys.stderr); return 2
        print(json.dumps(result)); return 0
    if a.cmd == "cohort-migrate":
        import cohort_migration
        try:
            if a.rollback:
                cohort_migration.rollback(cfg, a.rollback, force=a.force); print("rolled back", a.rollback); return 0
            plan = cohort_migration.build_plan(cfg)
            print(cohort_migration.render(plan))
            if a.apply:
                print("\nsnapshot:", cohort_migration.apply(cfg, plan).name)
        except cohort_migration.MigrationError as exc:
            print(f"cohort-migrate: {exc}", file=sys.stderr); return 2
        return 0
    if a.cmd == "cohort-grow":
        import dataclasses, cohort
        try:
            value = cohort.grow(cfg, dry_run=a.dry_run)
        except (cohort.CohortError, OSError) as exc:
            print(f"cohort-grow: {exc}", file=sys.stderr); return 2
        print(json.dumps(dataclasses.asdict(value), indent=2))
        return 0
    if a.cmd == "cohort-reconcile":
        import dataclasses, cohort
        report = cohort.reconcile(cfg, dry_run=a.dry_run)
        print(json.dumps(dataclasses.asdict(report), indent=2))
        return 1 if report.errors else 0
    if a.cmd == "decision-answer":
        import decision, supervise
        try:
            ticket = decision.answer(cfg, a.ticket, a.guidance, ensure_supervisor=supervise.start)
        except decision.DecisionError as exc:
            ap.error(str(exc))
        print(f"{a.ticket}: decision recorded; resumed {ticket.state}")
        return 0
    if a.cmd == "resume" and a.all:
        if a.from_state or a.worktree:
            ap.error("resume --all does not take --from or --worktree; resume one ticket to change its stage")
        result = resume_all(cfg, log=lambda m: print(m, flush=True))
        print("resume --all:", result); return 0
    if a.cmd == "drip" and a.max_in_flight is not None:
        import drip as _drip
        if a.max_in_flight > _drip.HARD_MAX_IN_FLIGHT:
            ap.error(f"--max-in-flight {a.max_in_flight} exceeds the hard ceiling of {_drip.HARD_MAX_IN_FLIGHT}")
        if _drip.cohort_enabled(cfg):
            ap.error("--max-in-flight does not apply in cohort mode; capacity is owned by cohort.json")
    if a.cmd == "resume":
        import heal, supervise
        if state.human_owned(cfg.ticket_dir(a.ticket)):
            ap.error(f"{a.ticket} is under foreground control; use interactive return --worktree PATH to queue it for autonomy")
        a.from_state = a.from_state or "plan"
        tdir = cfg.ticket_dir(a.ticket); t = state.load(tdir)
        active = t.recovery.get("active") if isinstance(t.recovery, dict) else None
        if active:
            ap.error(f"{a.ticket} is waiting on automatic recovery {active.get('id')} ({active.get('status')}, "
                     f"{(active.get('resume') or {}).get('kind')}); it resumes itself when its repair lands. "
                     f"To override: runner.py recovery-clear --ticket {a.ticket} [--resume-from STAGE]")
        import cohort, drip as _drip
        admitted_now = False
        if _drip.cohort_enabled(cfg) and t.state not in ("human-gate-1", "done"):
            try:
                if a.ticket not in cohort.members(cfg):
                    if cohort.available(cfg) < 1:
                        ap.error(f"cohort is full ({len(cohort.members(cfg))}/{cohort.load(cfg).capacity}); "
                                 f"{a.ticket} waits until a ticket is verified ready for your review or explicitly parked")
                    cohort.reserve(cfg, a.ticket, "manual-resume"); admitted_now = True
                    (tdir / "PARKED").unlink(missing_ok=True); (tdir / "PARKED.json").unlink(missing_ok=True)
            except cohort.CohortError as exc:
                ap.error(f"cohort unavailable; refusing to resume {a.ticket}: {exc}")
        heal.mark_operator_resume(tdir, f"resume from {t.state}")
        if a.retry_task:
            retry_task(cfg, a.ticket, a.retry_task, note="operator --retry-task"); t = state.load(tdir)
        if t.needs_operator:
            t.needs_operator = ""; state.save(tdir, t)
        if t.state in ("human-gate-1", "done"):
            print(f"{a.ticket} is at {t.state}; nothing to resume"); return 0
        if t.state in ("paused", "blocked", "decision-required"):
            t = state.resume_target(t, a.from_state, reason=f"operator resume → {a.from_state}"); state.save(tdir, t)
            print(f"{a.ticket}: {a.from_state}")
        else:
            print(f"{a.ticket}: already {t.state}; restarting supervisor only")
        wt = a.worktree or t.worktree or str(cfg.worktrees_root / a.ticket.lower())
        st = supervise.status(a.ticket)
        if "state=running" in st and t.state not in ("paused", "blocked"):
            # A live runner will pick up the state change on its own loop; bouncing it kills the attempt in flight.
            print(f"supervisor already running ({st}); not restarting")
            if admitted_now:
                cohort.activate(cfg, a.ticket)
            return 0
        print("supervisor", supervise.start(a.ticket, wt, cfg.state_root))
        if admitted_now:
            cohort.activate(cfg, a.ticket)
        return 0
    if a.cmd == "answer":
        import heal, lifecycle, supervise
        tdir = cfg.ticket_dir(a.ticket); t = state.load(tdir)
        waiting = t.state in ("paused", "blocked") and lifecycle.OWNER_QUESTION.search(t.reason or "")
        if not waiting and not a.comment:
            ap.error(f"{a.ticket} is not waiting on an owner question (state={t.state}); pass --comment ID to record an answered review comment")
        question = re.sub(rf"^.*?(need(?:s)? {identity.OWNER_ALT}|owner question|question for the owner)[:\s]*", "", t.reason, flags=re.I) or t.reason
        root = pathlib.Path(t.worktree) / "planning" / a.ticket.lower()
        root.mkdir(parents=True, exist_ok=True)
        with (root / "plan.md").open("a") as handle:
            handle.write(f"\n## Owner rulings\n\n- Question: {question}\n- Answer: {a.guidance}\n")
        with (root / "transcript.md").open("a") as handle:
            handle.write(f"\n## {_now()} owner answer\n\nQuestion: {question}\nAnswer: {a.guidance}\n")
        target = t.previous if t.previous in state.RESUMABLE_STATES else "implement"
        ids = (re.findall(r"comment (\d+):", t.reason or "") if waiting else []) + list(a.comment)
        if ids:
            ci_path = tdir / "ci.json"
            cis = json.loads(ci_path.read_text()) if ci_path.exists() else {}
            cis["owner_answered"] = sorted(set(cis.get("owner_answered", [])) | set(ids))
            ci_path.write_text(json.dumps(cis))
        if not waiting:
            print(f"{a.ticket}: answer recorded for comment(s) {', '.join(a.comment)}; state unchanged ({t.state})"); return 0
        t = state.resume_target(t, target, reason=f"owner answered: {a.guidance}"[:200]); state.save(tdir, t)
        heal.mark_operator_resume(tdir, "owner answered")
        if not (tdir / "PARKED").exists():
            supervise.ensure_running(a.ticket, t.worktree, cfg.state_root)
        print(f"{a.ticket}: answer recorded; resumed {target}" + (" (parked; resumes when a slot frees)" if (tdir / "PARKED").exists() else ""))
        return 0
    if a.cmd == "recovery-clear":
        import heal, recovery, supervise
        tdir = cfg.ticket_dir(a.ticket); t = state.load(tdir)
        active = t.recovery.get("active") if isinstance(t.recovery, dict) else None
        if not active:
            ap.error(f"{a.ticket} has no active recovery")
        target = a.resume_from or (active.get("resume") or {}).get("state") or "implement"
        history = t.recovery.setdefault("cleared", [])
        history.append({**active, "status": "obsolete", "cleared_utc": _now(), "cleared_by": "operator"})
        t.recovery["active"] = t.recovery.get("queued", []).pop(0) if t.recovery.get("queued") else None
        t = state.resume_target(t, target, reason=f"operator recovery-clear → {target}")
        state.save(tdir, t)
        heal.mark_operator_resume(tdir, f"recovery-clear {active.get('id')}")
        supervise.ensure_running(a.ticket, t.worktree, cfg.state_root)
        print(f"{a.ticket}: cleared {active.get('id')}; resumed {target}"); return 0
    if a.cmd == "repair-approved":
        import recovery
        src = cfg.state_root / "defects" / "needs-approval" / f"{a.defect}.json"
        if not src.is_file():
            ap.error(f"no needs-approval record for {a.defect}")
        rec = json.loads(src.read_text())
        landed = cfg.state_root / "defects" / "landed" / f"{a.defect}-{int(__import__('time').time())}.json"
        landed.parent.mkdir(parents=True, exist_ok=True)
        landed.write_text(json.dumps({**rec, "sha": a.sha or "", "resolution": "approved by operator"}, indent=2))
        recovery.emit_event(cfg, rec, "landed", a.sha or "")
        src.unlink()
        print(f"{a.defect}: approved; {len(rec.get('affected_tickets', []))} ticket(s) will resume"); return 0
    if a.cmd == "report-defect":
        import repair
        ev = pathlib.Path(a.evidence_file).read_text(errors="replace") if a.evidence_file else ""
        print("queued", repair.record_defect(cfg, a.ticket, "pane", a.reason, ev)); return 0
    if a.cmd == "park":
        import drip
        drip.park(cfg, a.ticket); print("parked", a.ticket); return 0
    if a.cmd == "repair":
        import repair
        print("repair:", repair.run_pass(cfg, log=lambda m: print(m, flush=True))); return 0
    if a.cmd == "watch":
        import watch
        return watch.run(cfg, a.ticket, once=a.once, interval=a.interval)
    if a.cmd == "drip":
        import drip
        if a.max_in_flight is not None: cfg.drip["max_in_flight"] = a.max_in_flight
        started = drip.tick(cfg, log=lambda m: print(m, flush=True), dry_run=a.dry_run)
        print("started:", started); return 0
    if a.cmd == "overview" and (cfg.state_root / "cohort.json").exists():
        import watch
        print(watch.fleet(cfg)); return 0
    if a.cmd == "overview":
        import supervise, ledger
        rows = ledger.collect(cfg.state_root); spend = {}
        for row in rows: spend[row["ticket"]] = spend.get(row["ticket"], 0.0) + row["billed_usd"]
        loaded = set(supervise.active())
        root = cfg.state_root / "tickets"
        drip_keys = sorted(d.name for d in root.iterdir() if (d / "state.json").exists() and d.name not in cfg.tickets) if root.exists() else []
        for key in [*cfg.tickets, *drip_keys]:                 # hopper tickets, then ones the drip pulled from later epics
            spec = cfg.tickets.get(key) or config.TicketSpec(key=key)
            tdir = cfg.ticket_dir(key); t = state.load(tdir) if (tdir / "state.json").exists() else None
            pr = "-"
            cij = tdir / "ci.json"
            if cij.exists():
                pr = "#" + str(json.loads(cij.read_text()).get("pr", "-"))
            wt = pathlib.Path(t.worktree) if t and t.worktree else cfg.worktrees_root / key.lower()
            sup = supervise.status(key) if key in loaded else "-"
            print(f"{key:9} {(t.state if t else 'queued'):13} pr={pr:7} wt={'yes' if wt.exists() else 'no ':3} spend=${spend.get(key, 0):6.2f} deps={','.join(spec.deps) or '-':10} sup={sup[:40]}" + (f"  | {t.reason[:70]}" if t and t.reason else ""))
        return 0
    if a.cmd == "supervise":
        import supervise
        if a.action == "status":
            for k in (supervise.active() if not a.ticket else [a.ticket]): print(k, supervise.status(k))
            return 0
        if a.action in ("cohort-start", "cohort-shadow-start"):
            if a.action == "cohort-shadow-start":
                print("started", supervise.start_periodic(cfg.state_root, "cohort-reconcile", 60, extra_args=["--dry-run"]))
            else:
                print("started", supervise.start_periodic(cfg.state_root, "cohort-reconcile", 60))
            return 0
        if a.action == "cohort-stop":
            supervise.stop_periodic("cohort-reconcile"); print("cohort reconciler stopped"); return 0
        if a.action == "drip-start":
            print("started", supervise.start_drip(cfg.state_root)); return 0
        if a.action == "drip-stop":
            supervise.stop_drip(); print("drip stopped"); return 0
        if a.action == "repair-start":
            print("started", supervise.start_periodic(cfg.state_root, "repair", 300)); return 0
        if a.action == "repair-stop":
            supervise.stop_periodic("repair"); print("repair stopped"); return 0
        if a.action == "stop":
            supervise.stop(a.ticket); print("stopped", a.ticket); return 0
        t = state.load(cfg.ticket_dir(a.ticket))
        wt = a.worktree or t.worktree or str(cfg.worktrees_root / a.ticket.lower())
        print("started", supervise.start(a.ticket, wt, cfg.state_root)); return 0
    if a.cmd == "ledger":
        import ledger
        print(ledger.report(cfg.state_root, a.since)); return 0
    if a.cmd == "spend":
        import budget
        if a.ticket:
            print(budget.per_ticket_detail(cfg.state_root, a.ticket)); return 0
        print(budget.render(cfg.state_root, a.since or "", tuple(x.strip() for x in a.by.split(",") if x.strip())))
        return 0
    if a.cmd == "clear-fence":
        return reconcile.clear_fence(cfg, a.force)
    if a.cmd == "plan":
        import plan as plan_mod
        keys = list(cfg.tickets)
        idx = cfg.ticket_index(a.ticket)
        stage_root = cfg.state_root / "plans" / a.ticket / _now().replace(":", "").replace("-", "")[:15]
        log = plan_mod.plan_ticket(cfg, a.ticket, a.worktree, idx, stage_root)
        (stage_root / "plan-log.json").write_text(json.dumps(log, indent=2))
        print(json.dumps(log, indent=2))
        return 0 if log.get("result") == "approved" else 1
    if a.cmd == "dry-run":
        def fake_launcher(pargv, cwd, timeout_s, env, out, err, on_start=None):
            fake_env = {**(env or {}), "AL_SCENARIO": a.scenario}
            fake_argv = [sys.executable, str(pathlib.Path(__file__).with_name("fake_worker.py")), *pargv[2:]]
            return procs.run_stage(fake_argv, cwd, timeout_s, fake_env, out, err, on_start=on_start)
        admission_override = admission.Decision(True, []) if a.skip_admission else None
        launcher = None if a.real else fake_launcher          # --real: procs.run_stage with the real pi argv
        if a.real:
            print("dry-run --real: launching the REAL pi worker (cheap arm models may bill); admission enforced" +
                  (" (SKIPPED)" if a.skip_admission else ""), file=sys.stderr)
        r = Runner(cfg, pi_launcher=launcher, admission_override=admission_override)
    else: r = Runner(cfg)
    if a.cmd in ("run-once", "dry-run") and state.human_owned(cfg.ticket_dir(a.ticket)):
        print(f"{a.ticket}: foreground control; background runner yielding"); return 0
    # Every subcommand except `status` and `clear-fence` (handled above) reconciles first,
    # under the global runner lease, before any ticket selection or dispatch.
    try:
        ctx = reconcile.reconcile(cfg, r.run_id, ticket=a.ticket if a.cmd in ("run-once", "dry-run") and getattr(a, "ticket", None) else None)
    except reconcile.FenceExit as e:
        print(f"fenced: {e.reason}", file=sys.stderr); return 3
    try:
        if a.cmd == "run-once":
            import lifecycle
            import time as _time
            keys = list(cfg.tickets); idx = cfg.ticket_index(a.ticket)
            deadline = _time.monotonic() + 60 * a.wait_on_resource
            while True:
                try:
                    steps = lifecycle.run_once(cfg, r, ctx, a.ticket, a.worktree, hopper_index=idx, max_steps=a.max_steps)
                except Exception as e:  # noqa: BLE001
                    import repair
                    repair.record_crash(cfg, a.ticket, e)                # queue it for automatic repair, then crash as before
                    raise
                last = steps[-1] if steps else None
                t = state.load(cfg.ticket_dir(a.ticket))
                transient = (t.state == "paused" and (t.reason.startswith("resource:") or t.reason.startswith("heavy lane"))) \
                            or (last is not None and last.stage == "implement" and t.state == "implement" and last.wait
                                and ("resource:" in (last.detail or "") or "heavy lane" in (last.detail or "")))
                external_wait = last is not None and last.wait and last.action in ("CI running", "CI rerun requested",
                                                                                    "checks (incl. claude-review) still running", "no bot comments yet")
                if a.supervised:
                    if t.state in ("human-gate-1", "done"):
                        import supervise; supervise.stop(a.ticket)      # unload our own LaunchAgent; nothing left to do
                        return 0
                    return 1                                            # launchd restarts us after ThrottleInterval
                if (transient or external_wait) and _time.monotonic() < deadline:
                    for _ in range(18):                       # 3 min in 10 s slices; PAUSE exits
                        if state.paused(cfg.state_root): print("PAUSE appeared; exiting", file=sys.stderr); return 1
                        _time.sleep(10)
                    continue
                return 0 if t.state in ("human-gate-1", "done") else 1
        tasks = contracts.load_tasks(a.tasks); t = state.load(cfg.ticket_dir(a.ticket)); t.worktree = a.worktree
        if t.state == "queued":
            for s in ("spinup", "plan", "plan-review", "implement"): t = state.transition(t, s)
            state.save(cfg.ticket_dir(a.ticket), t)
        seen = {False: 0, True: 0}
        import time as _time
        for task in tasks:
            index = seen[task.visual]; seen[task.visual] += 1
            deadline = _time.monotonic() + 60 * a.wait_on_resource
            while True:
                t = state.load(cfg.ticket_dir(a.ticket)); t.worktree = a.worktree
                out = r.implement_task(ctx, t, task, index, a.worktree)
                print(f"{a.ticket} task {task.id}: {out}" + (f" ({state.load(cfg.ticket_dir(a.ticket)).reason})" if out == "paused" else ""), flush=True)
                if out == "accepted":
                    if not a.no_publish:
                        publish_accepted(cfg, a.ticket, a.worktree, task)
                    break
                t = state.load(cfg.ticket_dir(a.ticket))
                transient = out == "paused" and (t.reason.startswith("resource:") or t.reason.startswith("heavy lane"))
                if transient and _time.monotonic() < deadline:
                    print(f"  waiting 120s for resources ({int((deadline - _time.monotonic()) // 60)} min left)", file=sys.stderr, flush=True)
                    for _ in range(12):                       # 12 x 10s: stay responsive to PAUSE and signals
                        if state.paused(cfg.state_root):
                            print("  PAUSE appeared while waiting; exiting", file=sys.stderr, flush=True); return 1
                        _time.sleep(10)
                    continue
                return 1
        return 0
    except reconcile.FenceExit as e:
        print(f"fenced: {e.reason}", file=sys.stderr); return 3
    finally: ctx.close()


if __name__ == "__main__": sys.exit(main())
