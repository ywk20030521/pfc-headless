"""Live run-time monitoring and emergency braking for PFC simulation Runs.

PFCI-ARCH-6.0 role placement
----------------------------
HL is the *sole* authority for run control (spec 2.4 / 4.2).  This module is the
execution-side implementation of that authority:

  * real-time state probes via itasca-mcp ``itasca_execute_code`` (live REPL,
    runs *while* a task is cycling, without stopping it) and
    ``itasca_check_task_status`` (task lifecycle);
  * four-level anomaly classification (L0..L3, spec 3.3 step 4);
  * emergency braking decision -> ``itasca_interrupt_task`` descriptor.

Hard architectural boundary (spec 3.3 / 4.1 / 4.2):
  - HL publishes runtime events and *executes* the brake.
  - RE consumes the events and owns the scientific anomaly attribution.
  - IT owns user notification and cross-skill orchestration.
  HL never attributes a scientific cause, never asks the user for a decision,
  and never delegates to another skill. It only classifies *operational*
  severity and applies the mechanical stop defined by the safety policy.

Descriptor pattern (consistent with simulation.py)
---------------------------------------------------
This module does NOT call the MCP tools itself.  It produces JSON-serialisable
operation descriptors that the Host / IT executes, so the "skill generates,
host executes" boundary and the sealed evidence chain stay intact.  A probe
result is fed back by the caller through ``classify()`` to close the loop.
"""
from __future__ import annotations

from typing import Any

from .common import HeadlessError, utc_now

# ---------------------------------------------------------------------------
# Anomaly levels (spec 3.3 step 4)
# ---------------------------------------------------------------------------
L0 = "L0"  # normal hint: record only
L1 = "L1"  # minor deviation: record + monitor
L2 = "L2"  # may affect credibility: pause at safe checkpoint + RE analysis
L3 = "L3"  # severe / hard-stop violated: brake immediately, preserve evidence

LEVELS = (L0, L1, L2, L3)

# Terminal task states where probing/braking is meaningless.
TERMINAL_TASK_STATES = {
    "COMPLETED",
    "FAILED",
    "TIMEOUT_UNKNOWN",
    "INTERRUPTED",
    "INVALID",
    "CANCELLED",
}

# States that mean a task is actually moving.
ACTIVE_TASK_STATES = {"SUBMITTED", "RUNNING", "PAUSED"}


# ---------------------------------------------------------------------------
# Live probe code (uses itasca-mcp documented Python API)
# ---------------------------------------------------------------------------
# Verified against itasca-mcp python_api docs (PFC 9.0):
#   itasca.cycle()            -> int
#   itasca.mech_age()         -> float
#   itasca.timestep()         -> float
#   itasca.ball.count()       -> int   (O(1))
#   itasca.wall.count()       -> int
#   itasca.contact.count()    -> int
#   itasca.ballarray.force_unbal() -> numpy array {ball,3}
PROBE_CODE = '''# itasca.cycle() / itasca.mech_age() / itasca.timestep()
# itasca.ball.count() / itasca.wall.count() / itasca.contact.count()
# itasca.ballarray.force_unbal()
import json as _json
import itasca as _it

def _fmax(arr):
    try:
        import numpy as _np
        a = _np.asarray(arr)
        return float(_np.max(_np.linalg.norm(a, axis=1))) if a.size else 0.0
    except Exception:
        return 0.0

snap = {
    "cycle": int(_it.cycle()),
    "mechanical_time": float(_it.mech_age()),
    "timestep": float(_it.timestep()),
    "ball_count": int(_it.ball.count()),
    "wall_count": int(_it.wall.count()),
    "contact_count": int(_it.contact.count()),
    "max_unbalanced_force": _fmax(_it.ballarray.force_unbal()),
}
print("PFC_RUNTIME_SNAPSHOT " + _json.dumps(snap, separators=(",", ":")))
'''


def probe_operation(project: Any, run_id: str, *, route: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build an ``itasca_execute_code`` descriptor for a live runtime snapshot.

    The code runs in the engine's main thread while the task is cycling, so it
    observes the *current* model state without pausing the task.  This is the
    "live REPL alongside running tasks" capability of itasca-mcp.
    """
    if route is None:
        route = _route_for(project, run_id)
    task_id = route.get("run", {}).get("mcp_task_id")
    if not task_id:
        raise HeadlessError(f"Run {run_id} has no MCP task ID; cannot probe live state")
    return {
        "status": "AGENT_ACTION_REQUIRED",
        "run_id": run_id,
        "mcp_task_id": str(task_id),
        "tool": "itasca_execute_code",
        "arguments": {"code": PROBE_CODE, "timeout": 10},
        "purpose": "live_runtime_probe",
        "evidence_extract": "PFC_RUNTIME_SNAPSHOT",
        "note": (
            "Read-only state probe; runs at cycle gaps without stopping the task. "
            "Feed the returned snapshot into runtime_monitor.classify()."
        ),
    }


def _route_for(project: Any, run_id: str) -> dict[str, Any]:
    """Resolve a run route using the project's public API, or fail clearly."""
    for name in ("route", "routes", "resolve"):
        fn = getattr(project, name, None)
        if callable(fn):
            try:
                return fn(run_id)
            except TypeError:
                continue
    # Project.get_run() is the canonical HL API (pfc_headless.project.Project).
    get_run = getattr(project, "get_run", None)
    if callable(get_run):
        run = get_run(run_id)
        if run:
            return {"run": run}
    if hasattr(project, "runs") and isinstance(project.runs, dict) and run_id in project.runs:
        return {"run": project.runs[run_id]}
    raise HeadlessError(f"Cannot resolve route for run {run_id}")


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------
def _finite(value: Any) -> float | None:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f == f and abs(f) != float("inf") else None


def classify(
    snapshot: dict[str, Any],
    *,
    thresholds: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Classify a runtime snapshot into L0..L3 and return a braking decision.

    ``snapshot`` may combine an itasca-mcp live probe (cycle, mechanical_time,
    max_unbalanced_force, ...) with task-lifecycle facts (task_state, pid_alive)
    and the local watchdog output (progressing).

    Thresholds (all optional, with conservative defaults):
      max_unbalanced_force_l2 : force above which results may be unreliable
      max_unbalanced_force_l3 : force above which a hard stop is required
      cycle_jump_limit        : implausible cycle jump between two probes
    """
    th = {
        "max_unbalanced_force_l2": 1.0,
        "max_unbalanced_force_l3": 1.0e6,
        "cycle_jump_limit": 10_000_000,
        "mechanical_time_limit": 1.0e12,
        "timestep_limit": 1.0,
        **(thresholds or {}),
    }
    reasons: list[dict[str, str]] = []
    level = L0
    brake = False

    def raise_to(new: str, code: str, detail: str) -> None:
        nonlocal level, brake
        if LEVELS.index(new) > LEVELS.index(level):
            level = new
        reasons.append({"code": code, "detail": detail})

    task_state = str(snapshot.get("task_state", "")).upper()
    if task_state in TERMINAL_TASK_STATES:
        return {
            "status": "NO_ACTIVE_RUN",
            "level": L0,
            "brake": False,
            "task_state": task_state,
            "reasons": [{"code": "terminal_state", "detail": f"task is {task_state}"}],
            "observed_utc": utc_now(),
        }

    # L3: hard-stop conditions -> brake immediately, no user wait (spec 3.3).
    pid_alive = snapshot.get("pid_alive")
    if pid_alive is False and task_state in ACTIVE_TASK_STATES:
        raise_to(L3, "PROCESS_DEAD", "console process no longer alive while task is active")
    if snapshot.get("hard_stop_requested") is True:
        raise_to(L3, "HARD_STOP", "an explicit hard-stop condition was supplied")

    force = _finite(snapshot.get("max_unbalanced_force"))
    if force is not None:
        if force > float(th["max_unbalanced_force_l3"]):
            raise_to(L3, "FORCE_EXPLOSION", f"max unbalanced force {force:.3g} exceeds L3 {th['max_unbalanced_force_l3']:.3g}")
        elif force > float(th["max_unbalanced_force_l2"]):
            raise_to(L2, "FORCE_HIGH", f"max unbalanced force {force:.3g} exceeds L2 {th['max_unbalanced_force_l2']:.3g}")

    # Numerical divergence: real PFC drills show force can drop to 0 when
    # balls fly out of a domain after an explosion, while mechanical_time
    # overflows (e.g. 2.7e154) and timestep saturates. Detect that signature.
    mech_time = _finite(snapshot.get("mechanical_time"))
    timestep = _finite(snapshot.get("timestep"))
    if mech_time is not None and mech_time > float(th["mechanical_time_limit"]):
        raise_to(L3, "NUMERICAL_DIVERGENCE", f"mechanical_time {mech_time:.3g} exceeds L3 {th['mechanical_time_limit']:.3g}")
    if timestep is not None and timestep >= float(th["timestep_limit"]):
        raise_to(L2, "TIMESTEP_SATURATED", f"timestep {timestep:.3g} >= limit {th['timestep_limit']:.3g}")

    cycle = _finite(snapshot.get("cycle"))
    prev_cycle = _finite(snapshot.get("prev_cycle"))
    if cycle is not None and prev_cycle is not None:
        jump = cycle - prev_cycle
        if jump < 0:
            raise_to(L2, "CYCLE_REGRESSION", f"cycle went backwards {prev_cycle:.0f} -> {cycle:.0f}")
        elif jump > float(th["cycle_jump_limit"]):
            raise_to(L2, "CYCLE_JUMP", f"implausible cycle jump {jump:.0f}")

    # L2: stalled but process alive (watchdog signal).
    progressing = snapshot.get("progressing")
    if progressing is False and task_state in ACTIVE_TASK_STATES and pid_alive is not False:
        raise_to(L2, "STALLED", "process alive but no progress signal advanced")
    if task_state in {"UNKNOWN", ""}:
        raise_to(L1, "STATE_UNKNOWN", "task state unresolved; keep monitoring")

    # L1: minor deviations worth recording.
    ball_count = _finite(snapshot.get("ball_count"))
    expected_balls = _finite(snapshot.get("expected_ball_count"))
    if ball_count is not None and expected_balls is not None and ball_count != expected_balls:
        raise_to(L1, "BALL_COUNT_DRIFT", f"ball count {ball_count:.0f} != expected {expected_balls:.0f}")

    brake = level == L3
    return {
        "status": "CLASSIFIED",
        "level": level,
        "brake": brake,
        "task_state": task_state or "UNKNOWN",
        "reasons": reasons,
        "recommended_action": {
            L0: "record_and_continue",
            L1: "record_and_monitor",
            L2: "pause_at_safe_checkpoint_and_notify_RE",
            L3: "emergency_brake_preserve_evidence_notify_IT_RE",
        }[level],
        "requires_user_decision": level in {L2, L3},
        "observed_utc": utc_now(),
        "boundary_note": (
            "HL classifies operational severity and executes brakes only. "
            "Scientific cause attribution belongs to RE; user notification "
            "belongs to IT (PFCI-ARCH-6.0 3.3/4.2)."
        ),
    }


def brake_operation(project: Any, run_id: str, verdict: dict[str, Any]) -> dict[str, Any]:
    """Build the emergency-brake descriptor, only for an L3 verdict."""
    if verdict.get("level") != L3 or not verdict.get("brake"):
        raise HeadlessError("brake_operation requires an L3 verdict with brake=true")
    status = simulate_status_operation(project, run_id)
    if status.get("status") == "NO_TASK":
        raise HeadlessError(f"Run {run_id} has no MCP task ID; cannot brake")
    return {
        "status": "AGENT_ACTION_REQUIRED",
        "run_id": run_id,
        "tool": "itasca_interrupt_task",
        "arguments": {"task_id": status["mcp_task_id"]},
        "purpose": "emergency_brake_L3",
        "preconditions": [
            "save current model state if a safe checkpoint exists",
            "preserve run.json / logs / data references as evidence",
        ],
        "post_actions": [
            "record_interrupt with itasca_interrupt_task evidence",
            "publish runtime_event severity=L3 to RE and IT",
        ],
        "level": L3,
        "reasons": verdict.get("reasons", []),
    }


def simulate_status_operation(project: Any, run_id: str) -> dict[str, Any]:
    """Build a minimal status descriptor via the robust local route resolver.

    Kept independent of ``simulation.status_operation`` so a live probe/brake
    works even when the run record is mid-update (the strict simulation route
    requires a registered instance and full run metadata).
    """
    route = _route_for(project, run_id)
    run = route.get("run", {}) if isinstance(route, dict) else {}
    task_id = run.get("mcp_task_id")
    return {
        "run_id": run_id,
        "task_status": run.get("task_status", "UNKNOWN"),
        "mcp_task_id": str(task_id) if task_id else None,
        "status": "OK" if task_id else "NO_TASK",
    }


def runtime_event(
    project: Any,
    run_id: str,
    verdict: dict[str, Any],
    *,
    research_task_id: str = "",
) -> dict[str, Any]:
    """Build the spec 8.3 ``runtime_event`` envelope for RE/IT consumption."""
    status = simulate_status_operation(project, run_id)
    return {
        "event_id": f"evt_{run_id}_{verdict.get('level', L0).lower()}",
        "research_task_id": research_task_id,
        "run_id": run_id,
        "source_skill": "pfc-headless",
        "event_type": "runtime_anomaly",
        "severity": verdict.get("level", L0),
        "timestamp": verdict.get("observed_utc", utc_now()),
        "parameter_version": "",
        "model_version": "",
        "evidence_refs": [{"run_id": run_id, "mcp_task_id": status.get("mcp_task_id")}],
        "recommended_action": verdict.get("recommended_action", "record_and_continue"),
        "requires_user_decision": bool(verdict.get("requires_user_decision")),
        "reasons": verdict.get("reasons", []),
        "brake_executed": bool(verdict.get("brake")),
    }
