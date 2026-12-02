"""Durable ownership of the four tickets admitted to autonomous work."""
from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import json
import os
import pathlib
import subprocess
import threading

import locks
import state

SCHEMA_VERSION = 1
MAX_HARD_CAPACITY = 7
PHASES = frozenset(("empty", "reserved", "active"))


class CohortError(ValueError):
    pass


class WorkspaceCapacityError(CohortError):
    pass


@dataclasses.dataclass
class Slot:
    slot: int
    ticket: str | None = None
    phase: str = "empty"
    admitted_utc: str = ""
    admission_sequence: int = 0
    source: str = ""
    last_reconciled_utc: str = ""


@dataclasses.dataclass
class Cohort:
    schema_version: int
    capacity: int
    hard_capacity: int
    generation: int
    next_admission_sequence: int
    slots: list[Slot]
    history: list[dict] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class CohortReport:
    retained: list[str] = dataclasses.field(default_factory=list)
    released: list[str] = dataclasses.field(default_factory=list)
    resumed: list[str] = dataclasses.field(default_factory=list)
    parked: list[str] = dataclasses.field(default_factory=list)
    reserved: list[str] = dataclasses.field(default_factory=list)
    admitted: list[str] = dataclasses.field(default_factory=list)
    errors: list[str] = dataclasses.field(default_factory=list)
    waits: dict[str, str] = dataclasses.field(default_factory=dict)


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _path(cfg) -> pathlib.Path:
    return cfg.state_root / "cohort.json"


_HELD = threading.local()


@contextlib.contextmanager
def _lease(cfg, *, respect_pid_owner=False):
    key = str(cfg.state_root.resolve())
    held = getattr(_HELD, "roots", set())
    if key in held:
        yield True
        return
    lease = locks.Lease(cfg.state_root / "locks" / "cohort", "cohort")
    acquired = (lease.acquire(hold=True, respect_pid_owner=True)
                if respect_pid_owner else lease.acquire(hold=True))
    if acquired:
        _HELD.roots = held | {key}
    try:
        yield acquired
    finally:
        if acquired:
            _HELD.roots = held
            lease.release()


def _from_dict(raw) -> Cohort:
    if not isinstance(raw, dict):
        raise CohortError("cohort record must be an object")
    try:
        value = Cohort(
            schema_version=raw["schema_version"],
            capacity=raw["capacity"],
            hard_capacity=raw["hard_capacity"],
            generation=raw["generation"],
            next_admission_sequence=raw["next_admission_sequence"],
            slots=[Slot(**row) for row in raw["slots"]],
            history=list(raw.get("history", [])),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise CohortError(f"malformed cohort record: {exc}") from exc
    validate(value)
    return value


def validate(value: Cohort) -> None:
    if not isinstance(value, Cohort):
        raise CohortError("cohort value must be a Cohort")
    if value.schema_version != SCHEMA_VERSION:
        raise CohortError(f"unsupported cohort schema {value.schema_version!r}")
    if not isinstance(value.capacity, int) or value.capacity < 1:
        raise CohortError("capacity must be a positive integer")
    if not isinstance(value.hard_capacity, int) or not value.capacity <= value.hard_capacity <= MAX_HARD_CAPACITY:
        raise CohortError(f"hard capacity must be between capacity and {MAX_HARD_CAPACITY}")
    if len(value.slots) != value.capacity:
        raise CohortError("slot count must equal capacity")
    if [row.slot for row in value.slots] != list(range(1, value.capacity + 1)):
        raise CohortError("slots must be consecutively numbered")
    tickets = []
    for row in value.slots:
        if row.phase not in PHASES:
            raise CohortError(f"invalid slot phase {row.phase!r}")
        if row.ticket is None:
            if row.phase != "empty":
                raise CohortError("an empty ticket must have empty phase")
            continue
        if not isinstance(row.ticket, str) or not row.ticket:
            raise CohortError("ticket must be a non-empty string or null")
        if row.phase == "empty":
            raise CohortError("an occupied slot cannot have empty phase")
        if row.admission_sequence < 1:
            raise CohortError("occupied slots need an admission sequence")
        tickets.append(row.ticket)
    if len(tickets) != len(set(tickets)):
        raise CohortError("a ticket may own only one slot")
    if not isinstance(value.generation, int) or value.generation < 1:
        raise CohortError("generation must be positive")
    if not isinstance(value.next_admission_sequence, int) or value.next_admission_sequence < 1:
        raise CohortError("next admission sequence must be positive")
    if not isinstance(value.history, list):
        raise CohortError("history must be a list")


def _load_unlocked(cfg) -> Cohort:
    try:
        raw = json.loads(_path(cfg).read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise CohortError(f"cannot load cohort: {exc}") from exc
    return _from_dict(raw)


def load(cfg) -> Cohort:
    return _load_unlocked(cfg)


def _save_unlocked(cfg, value: Cohort) -> None:
    validate(value)
    cfg.state_root.mkdir(parents=True, exist_ok=True)
    target = _path(cfg)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(dataclasses.asdict(value), indent=2))
    os.replace(tmp, target)


def save(cfg, value: Cohort) -> None:
    with _lease(cfg) as acquired:
        if not acquired:
            raise CohortError("cohort lease is already held")
        _save_unlocked(cfg, value)


def initialize(cfg, capacity: int | None = None, hard_capacity: int | None = None) -> Cohort:
    capacity = cfg.cohort_capacity if capacity is None else capacity
    hard_capacity = cfg.hard_capacity if hard_capacity is None else hard_capacity
    with _lease(cfg) as acquired:
        if not acquired:
            raise CohortError("cohort lease is already held")
        if _path(cfg).exists():
            return _load_unlocked(cfg)
        value = Cohort(
            schema_version=SCHEMA_VERSION,
            capacity=capacity,
            hard_capacity=hard_capacity,
            generation=1,
            next_admission_sequence=1,
            slots=[Slot(slot=n) for n in range(1, capacity + 1)],
        )
        _save_unlocked(cfg, value)
        return value


def grow(cfg, *, dry_run: bool = False) -> Cohort:
    """Increase only the configured slot limit; never admit, evict, or restart tickets."""
    target = cfg.cohort_capacity
    if type(target) is not int or not 1 <= target <= MAX_HARD_CAPACITY:
        raise CohortError(f"configured capacity must be between 1 and {MAX_HARD_CAPACITY}")
    with _lease(cfg, respect_pid_owner=True) as acquired:
        if not acquired:
            raise CohortError("cohort lease is already held; retry after its owner yields")
        value = _load_unlocked(cfg)
        if target > min(value.hard_capacity, cfg.hard_capacity):
            raise CohortError("configured capacity exceeds the existing hard ceiling")
        if target < value.capacity:
            raise CohortError("cohort-grow cannot shrink or evict existing slots")
        if target == value.capacity:
            return value
        before = value.capacity
        value.slots.extend(Slot(slot=n) for n in range(before + 1, target + 1))
        value.capacity = target
        value.generation += 1
        value.history.append({"event": "capacity-increased", "from": before, "to": target, "utc": _now()})
        validate(value)
        if not dry_run:
            _save_unlocked(cfg, value)
        return value


def _find(value: Cohort, key: str) -> Slot | None:
    return next((row for row in value.slots if row.ticket == key), None)


def reserve(cfg, key: str, source: str) -> Slot:
    if not isinstance(key, str) or not key or not isinstance(source, str) or not source:
        raise CohortError("ticket and source must be non-empty strings")
    import workspace_capacity
    inventory = None
    generation = None
    if cfg.workspace_limit is not None:
        before = load(cfg)
        if _find(before, key) is None and any(row.ticket is None for row in before.slots):
            if str(cfg.state_root.resolve()) in getattr(_HELD, "roots", set()):
                raise WorkspaceCapacityError("workspace inventory must be observed outside the cohort lease")
            try:
                inventory = workspace_capacity.observe(cfg)
            except workspace_capacity.CapacityError as exc:
                raise WorkspaceCapacityError(str(exc)) from exc
            generation = before.generation
    with _lease(cfg) as acquired:
        if not acquired:
            raise CohortError("cohort lease is already held")
        value = _load_unlocked(cfg)
        if state.load(cfg.ticket_dir(key)).state == "retired":
            raise CohortError(f"{key}: workspace retired by operator")
        if state.human_owned(cfg.ticket_dir(key)):
            raise CohortError(f"{key} is under foreground control")
        for row in value.history:
            if (row.get('ticket') == key and row.get('event') == 'released'
                    and row.get('reason') == 'verified-external-review'):
                proof = row.get('review_evidence')
                obsolete = proof.get('obsolete_recovery_id') if isinstance(proof, dict) else None
                pending = state.load(cfg.ticket_dir(key)).recovery
                if (not obsolete or not isinstance(pending, dict)
                        or not isinstance(pending.get('queued', []), list)):
                    raise CohortError('external-review recovery handback is unverified')
                contracts = [pending.get('active'), *pending.get('queued', [])]
                if any(item is not None and (not isinstance(item, dict)
                       or item.get('id') == obsolete) for item in contracts):
                    raise CohortError('externally reviewed recovery requires explicit resolution before re-entry')
        existing = _find(value, key)
        if existing:
            return existing
        slot = next((row for row in value.slots if row.ticket is None), None)
        if slot is None:
            raise CohortError(f"cohort is full ({value.capacity}/{value.capacity})")
        if cfg.workspace_limit is not None:
            if generation != value.generation:
                raise WorkspaceCapacityError("workspace admission changed; retry next cycle")
            try:
                workspace_capacity.check(cfg, inventory, key=key, cohort=value)
            except workspace_capacity.CapacityError as exc:
                raise WorkspaceCapacityError(str(exc)) from exc
        now = _now()
        slot.ticket = key
        slot.phase = "reserved"
        slot.admitted_utc = now
        slot.admission_sequence = value.next_admission_sequence
        slot.source = source
        slot.last_reconciled_utc = now
        value.next_admission_sequence += 1
        value.generation += 1
        _save_unlocked(cfg, value)
        return dataclasses.replace(slot)


def activate(cfg, key: str) -> Slot:
    with _lease(cfg) as acquired:
        if not acquired:
            raise CohortError("cohort lease is already held")
        value = _load_unlocked(cfg)
        slot = _find(value, key)
        if slot is None:
            raise CohortError(f"{key} has no cohort reservation")
        if slot.phase != "active":
            slot.phase = "active"
            slot.last_reconciled_utc = _now()
            value.generation += 1
            _save_unlocked(cfg, value)
        return dataclasses.replace(slot)


def members(cfg) -> list[str]:
    return [row.ticket for row in load(cfg).slots if row.ticket is not None]


def available(cfg) -> int:
    return sum(row.ticket is None for row in load(cfg).slots)


def _ci(ticket_dir: pathlib.Path) -> dict:
    try:
        value = json.loads((ticket_dir / "ci.json").read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


PAST_HUMAN_GATE_1 = frozenset(("colleague-loop", "human-gate-2", "done"))


def _review_evidence(cfg, key, *, pr_lookup, head_lookup):
    """(pr, reason) when the ticket's slot may be released, else None."""
    ticket_dir = cfg.ticket_dir(key)
    ticket = state.load(ticket_dir)
    if ticket.state in PAST_HUMAN_GATE_1:
        return _ci(ticket_dir).get("pr") or 0, "passed-human-gate-1"
    if ticket.state != "human-gate-1" or ticket.decision_request:
        return None
    if not isinstance(ticket.recovery, dict) or ticket.recovery.get("active") is not None or ticket.recovery.get("queued"):
        return None
    if not ticket.worktree or not pathlib.Path(ticket.worktree).is_dir():
        return None
    ci = _ci(ticket_dir)
    pr = ci.get("pr")
    if not isinstance(pr, int) or isinstance(pr, bool) or pr < 1:
        return None
    try:
        pr_status = pr_lookup(pr)
        if pr_status == "merged":
            return pr, "passed-human-gate-1"
        head = head_lookup(ticket.worktree)
    except Exception:
        return None
    if not isinstance(head, str) or not head or pr_status != "ready":
        return None
    if ticket.evidence_sha != head and ci.get("ready_marked_sha") != head:
        return None
    return pr, "verified-human-gate-1"


def _release(value, slot, pr, reason="verified-human-gate-1"):
    value.history.append({"event": "released", "ticket": slot.ticket, "slot": slot.slot,
                          "pr": pr, "reason": reason, "utc": _now()})
    value.slots[slot.slot - 1] = Slot(slot=slot.slot)
    value.generation += 1


def _park_slot(value, slot):
    value.history.append({"event": "parked", "ticket": slot.ticket, "slot": slot.slot,
                          "admission_sequence": slot.admission_sequence, "reason": "operator park", "utc": _now()})
    value.slots[slot.slot - 1] = Slot(slot=slot.slot)
    value.generation += 1


def park_member(cfg, key: str) -> bool:
    """Release a member that the operator explicitly parked; its durable marker keeps its admission order."""
    with _lease(cfg) as acquired:
        if not acquired:
            raise CohortError("cohort lease is already held")
        value = _load_unlocked(cfg)
        slot = _find(value, key)
        if slot is None:
            return False
        _park_slot(value, slot)
        _save_unlocked(cfg, value)
        return True


def release_if_review_ready(cfg, key: str, *, pr_lookup, head_lookup) -> bool:
    with _lease(cfg) as acquired:
        if not acquired:
            raise CohortError("cohort lease is already held")
        value = _load_unlocked(cfg)
        slot = _find(value, key)
        if slot is None:
            return False
        evidence = _review_evidence(cfg, key, pr_lookup=pr_lookup, head_lookup=head_lookup)
        if evidence is None:
            return False
        _release(value, slot, *evidence)
        _save_unlocked(cfg, value)
        return True


def _head(worktree):
    result = subprocess.run(["git", "-C", worktree, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=30, check=True)
    return result.stdout.strip()


def release_on_hold(cfg, key, *, inventory=None, supervisor=None) -> bool:
    """Honor operator On Hold without parking, clearing decisions, or admitting work."""
    import supervise
    import workspace_capacity
    supervisor = supervisor or supervise
    if str(cfg.state_root.resolve()) in getattr(_HELD, "roots", set()):
        raise CohortError("On Hold status must be observed outside the cohort lease")
    inventory = inventory if inventory is not None else workspace_capacity.observe(cfg)
    if not workspace_capacity.on_hold(cfg, key, inventory):
        return False
    admission = locks.Lease(cfg.state_root / "locks" / "drip", "on-hold-handback")
    if not admission.acquire(hold=True, respect_pid_owner=True):
        return False
    try:
        with _lease(cfg, respect_pid_owner=True) as acquired:
            if not acquired:
                return False
            value = _load_unlocked(cfg)
            slot = _find(value, key)
            if slot is None:
                return False
            writer = locks.Lease(cfg.state_root / "locks" / f"runner-{key.lower()}", "on-hold-handback")
            if not writer.acquire(hold=True, respect_pid_owner=True):
                return False
            try:
                if not workspace_capacity.on_hold(cfg, key, inventory):
                    return False
                supervisor.stop(key)
                if supervisor.status(key) != "not loaded":
                    raise CohortError(f"{key}: supervisor still loaded; On Hold slot retained")
                _release(value, slot, None, "operator-on-hold")
                value.history[-1]["supervisor_stopped"] = True
                _save_unlocked(cfg, value)
                return True
            finally:
                writer.release()
    finally:
        admission.release()


def reconcile(cfg, *, dry_run=False, pr_lookup=None, supervisor=None, head_lookup=None) -> CohortReport:
    import supervise
    import watch
    report = CohortReport()
    pr_lookup = pr_lookup or watch.pr_state
    head_lookup = head_lookup or _head
    supervisor = supervisor or supervise
    import workspace_capacity
    try:
        inventory = workspace_capacity.observe(cfg)
        membership = (_virtual(cfg) if dry_run and not _path(cfg).exists() else load(cfg)) if inventory else None
        on_hold = frozenset(slot.ticket for slot in membership.slots
                            if slot.ticket and workspace_capacity.on_hold(cfg, slot.ticket, inventory)) if membership else frozenset()
        if not dry_run:
            for key in sorted(on_hold):
                if release_on_hold(cfg, key, inventory=inventory, supervisor=supervisor):
                    report.released.append(key)
    except (CohortError, OSError, ValueError, TypeError) as exc:
        report.errors.append(f"On Hold reconciliation: {exc}")
        return report
    if dry_run:
        try:
            return _reconcile_locked(cfg, report, True, pr_lookup, head_lookup, supervisor, on_hold=on_hold)
        except (CohortError, OSError, ValueError, TypeError) as exc:
            report.errors.append(str(exc))
            return report
    with _lease(cfg) as acquired:
        if not acquired:
            report.errors.append("cohort lease is already held; retry next cycle")
            return report
        try:
            _reconcile_locked(cfg, report, False, pr_lookup, head_lookup, supervisor, on_hold=on_hold)
        except (CohortError, OSError, ValueError, TypeError) as exc:
            report.errors.append(str(exc))
            return report
    # Spinup can take half an hour; it runs outside the cohort lease so releases, events and resumes continue.
    # reserve()/activate() take the lease briefly; the drip lease keeps two admitters off the same ticket.
    import drip
    admission = locks.Lease(cfg.state_root / "locks" / "drip", "cohort-admission")
    if admission.acquire(hold=True):
        try:
            report.admitted.extend(drip._tick_locked(cfg, log=lambda message: None, supervisor=supervisor))
        except Exception as exc:  # noqa: BLE001
            report.errors.append(f"admission: {type(exc).__name__}: {exc}")
        finally:
            admission.release()
    try:
        import sidebar
        sidebar.sync(cfg)                          # cosmetic; never affects the report
        sidebar.watchdog(cfg)
    except Exception:  # noqa: BLE001
        pass
    return report


def _virtual(cfg) -> Cohort:
    import cohort_migration
    plan = cohort_migration.build_plan(cfg)
    order = {e.ticket: i for i, e in enumerate(plan.candidates, 1)}
    slots = [Slot(slot=i, ticket=key, phase="active", admission_sequence=order[key], source="migration-plan")
             for i, key in enumerate(plan.members, 1)]
    slots += [Slot(slot=i) for i in range(len(slots) + 1, cfg.cohort_capacity + 1)]
    return Cohort(SCHEMA_VERSION, cfg.cohort_capacity, cfg.hard_capacity, 1, len(order) + 1, slots)


def _reconcile_locked(cfg, report, dry_run, pr_lookup, head_lookup, supervisor, *, on_hold=frozenset()):
    import decision
    import drip
    import providers
    import recovery
    import repair
    import runner
    if dry_run and not _path(cfg).exists():
        value = _virtual(cfg)                        # shadow mode before migration: the proposed membership
    else:
        value = _load_unlocked(cfg)
    if state.paused(cfg.state_root):
        report.retained = [row.ticket for row in value.slots if row.ticket]
        report.waits = {key: "operator PAUSE" for key in report.retained}
        return report

    def can_resume(key):
        tdir = cfg.ticket_dir(key)
        return key not in on_hold and _find(value, key) is not None and not state.human_owned(tdir) and not (tdir / "PARKED").exists()

    if not dry_run:
        try:
            event_errors = []
            applied = recovery.consume_events(cfg, retry_task=runner.retry_task, ensure_supervisor=supervisor.ensure_running,
                                             can_resume=can_resume, errors=event_errors)
            report.resumed.extend(row.rsplit(":", 1)[0] for row in applied if row.endswith(":resumed"))
            report.errors.extend(f"repair event: {error}" for error in event_errors)
        except (recovery.RecoveryError, OSError, ValueError, TypeError) as exc:
            report.errors.append(f"repair events: {exc}")

    for slot in list(value.slots):
        key = slot.ticket
        if not key:
            continue
        if key in on_hold:
            if dry_run:
                _release(value, slot, None, "operator-on-hold")
                report.released.append(key)
            else:
                report.retained.append(key)
                report.waits[key] = "On Hold: handback waiting for current writer/admission lease"
            continue
        tdir = cfg.ticket_dir(key)
        import interactive
        if interactive.owned(tdir):
            if not dry_run:
                try:
                    result = interactive._settle_locked(cfg, key, supervisor)
                    value = _load_unlocked(cfg)
                    if result["mode"] == "interactive":
                        report.released.append(key)
                        continue
                except (ValueError, OSError) as exc:
                    report.errors.append(f"{key}: interactive handoff: {exc}")
            report.retained.append(key); report.waits[key] = "interactive handoff: runner yielding"
            continue
        if (tdir / "PARKED").exists():
            _park_slot(value, slot)
            if not dry_run:
                _save_unlocked(cfg, value)
            report.parked.append(key)
            continue
        if (tdir / "HUMAN").exists():
            report.retained.append(key); report.waits[key] = "HUMAN takeover; slot retained"
            continue
        if slot.phase == "reserved":
            report.reserved.append(key)
            continue
        ticket_lease = locks.Lease(cfg.state_root / "locks" / f"runner-{key.lower()}", "cohort-ticket")
        if not dry_run and not ticket_lease.acquire(hold=True):
            report.retained.append(key); report.waits[key] = "runner live"
            continue
        try:
            if not (tdir / "state.json").is_file():
                raise CohortError("missing state.json")
            ticket = state.load(tdir)
            if ticket.key != key or ticket.state not in state.STATES:
                raise CohortError("invalid ticket identity or lifecycle state")
            if not ticket.worktree or not pathlib.Path(ticket.worktree).is_dir():
                raise CohortError("missing worktree")
            if (tdir / "PARKED").exists():
                raise CohortError("occupied active slot has a PARKED marker")
            if not isinstance(ticket.recovery, dict):
                raise CohortError("malformed recovery container")
            active = ticket.recovery.get("active")
            if active is not None:
                active = recovery.validate_contract(active)
                if active["status"] == "waiting-provider":
                    model = active["checkpoint"].get("model")
                    if not model:
                        raise CohortError("provider wait missing checkpoint model")
                    selected = providers.resolve(cfg.state_root, model)
                    if not providers.is_exhausted(cfg.state_root, providers.provider_of(selected)):
                        if not dry_run:
                            recovery.mark_ready(cfg, key, f"provider-ready-{active['id']}")
                        active["status"] = "ready-to-resume"
                if active["status"] in ("ready-to-resume", "resuming"):
                    if dry_run:
                        report.resumed.append(key)
                    else:
                        outcome = recovery.resume_active(cfg, key, retry_task=runner.retry_task, ensure_supervisor=supervisor.ensure_running)
                        if outcome == "resumed" and key not in report.resumed:
                            report.resumed.append(key)
                    ticket = state.load(tdir)
                else:
                    report.retained.append(key); report.waits[key] = f"recovery {active['status']}: {active['resume']['kind']}"
                    continue
            if ticket.state == "decision-required":
                request = decision.validate_request(ticket.decision_request)
                answered = next((row for row in ticket.decisions if isinstance(row, dict) and row.get("id") == request["id"]), None)
                if answered and not dry_run:
                    ticket = decision.answer(cfg, key, answered["guidance"], ensure_supervisor=supervisor.ensure_running)
                    report.resumed.append(key)
                else:
                    report.retained.append(key); report.waits[key] = f"product decision {request['id']}"
                    continue
            evidence = _review_evidence(cfg, key, pr_lookup=pr_lookup, head_lookup=head_lookup)
            if evidence is not None:
                _release(value, slot, *evidence)
                if not dry_run:
                    _save_unlocked(cfg, value)
                report.released.append(key)
                continue
            report.retained.append(key)
            if not dry_run:
                supervisor.ensure_running(key, ticket.worktree, cfg.state_root)
                slot.last_reconciled_utc = _now()
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            report.retained.append(key)
            report.errors.append(f"{key}: {exc}")
            report.waits[key] = f"diagnostic recovery: {exc}"
            if not dry_run:
                repair.record_defect(cfg, key, "cohort", f"invalid controller state: {exc}")
        except Exception as exc:  # noqa: BLE001 -- e.g. launchctl: one ticket must not stall the pass
            report.retained.append(key)
            report.errors.append(f"{key}: {type(exc).__name__}: {exc}")
            report.waits[key] = f"retrying next cycle: {exc}"
        finally:
            if not dry_run:
                ticket_lease.release()

    if not dry_run:
        _save_unlocked(cfg, value)
        occupied = {row.ticket for row in value.slots if row.ticket}
        for entry in value.history:
            if entry.get("event") == "released" and entry.get("ticket") not in occupied and not entry.get("supervisor_stopped"):
                supervisor.stop(entry["ticket"])
                entry["supervisor_stopped"] = True
                _save_unlocked(cfg, value)
    else:
        free = sum(row.ticket is None for row in value.slots)
        if free <= 0:
            return report
        import workspace_capacity
        try:
            inventory = workspace_capacity.observe(cfg)
        except workspace_capacity.CapacityError as exc:
            report.waits["admission"] = str(exc)
            return report
        occupied = {row.ticket for row in value.slots if row.ticket}
        waiting = [key for key in drip.parked(cfg) if key not in occupied and not state.human_owned(cfg.ticket_dir(key))]
        if len(waiting) < free:
            waiting.extend(row["key"] for row in drip.candidates(cfg, log=lambda message: None) if row["key"] not in occupied and row["key"] not in waiting)
        extra = 0
        for key in waiting[:free]:
            try:
                extra += workspace_capacity.check(cfg, inventory, key=key, cohort=value, extra=extra)
            except workspace_capacity.CapacityError as exc:
                report.waits["admission"] = str(exc)
                break
            report.admitted.append(key)
    return report
