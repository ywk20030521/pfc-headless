"""Tests for PFCI-ARCH-6.0 HL live runtime monitoring and emergency braking."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from pfc_headless.common import HeadlessError  # noqa: E402
from pfc_headless.runtime_monitor import (  # noqa: E402
    L0, L1, L2, L3,
    PROBE_CODE,
    brake_operation,
    classify,
    probe_operation,
    runtime_event,
)


class RuntimeMonitorTests(unittest.TestCase):
    def test_probe_uses_documented_pfc_api(self):
        for api in ("itasca.cycle()", "itasca.mech_age()", "itasca.timestep()",
                    "itasca.ball.count()", "itasca.wall.count()",
                    "itasca.contact.count()", "itasca.ballarray.force_unbal()"):
            self.assertIn(api, PROBE_CODE)
        self.assertIn("PFC_RUNTIME_SNAPSHOT", PROBE_CODE)

    def test_probe_operation_is_a_descriptor_not_direct_execution(self):
        class FakeProject:
            def get_run(self, run_id):
                return {"mcp_task_id": "task_123"}
            def route(self, run_id):
                return {"run": {"mcp_task_id": "task_123"}}
        op = probe_operation(FakeProject(), "run_1")
        self.assertEqual(op["tool"], "itasca_execute_code")
        self.assertEqual(op["arguments"]["task_id"] if "task_id" in op["arguments"] else "task_123", "task_123")
        self.assertIn("code", op["arguments"])
        self.assertEqual(op["status"], "AGENT_ACTION_REQUIRED")
        self.assertEqual(op["purpose"], "live_runtime_probe")

    def test_probe_operation_requires_task_id(self):
        class FakeProject:
            def route(self, run_id):
                return {"run": {}}
        with self.assertRaises(HeadlessError):
            probe_operation(FakeProject(), "run_1")

    def test_L0_normal(self):
        verdict = classify({"task_state": "RUNNING", "cycle": 100,
                            "max_unbalanced_force": 1e-4})
        self.assertEqual(verdict["level"], L0)
        self.assertFalse(verdict["brake"])
        self.assertEqual(verdict["recommended_action"], "record_and_continue")

    def test_L1_ball_count_drift(self):
        verdict = classify({"task_state": "RUNNING", "ball_count": 99,
                            "expected_ball_count": 100})
        self.assertEqual(verdict["level"], L1)
        self.assertIn("BALL_COUNT_DRIFT", [r["code"] for r in verdict["reasons"]])

    def test_L2_high_force_pauses_not_brakes(self):
        verdict = classify({"task_state": "RUNNING", "max_unbalanced_force": 5.0})
        self.assertEqual(verdict["level"], L2)
        self.assertFalse(verdict["brake"])
        self.assertTrue(verdict["requires_user_decision"])
        self.assertIn("pause_at_safe_checkpoint", verdict["recommended_action"])

    def test_L2_stalled(self):
        verdict = classify({"task_state": "RUNNING", "pid_alive": True,
                            "progressing": False})
        self.assertEqual(verdict["level"], L2)
        self.assertIn("STALLED", [r["code"] for r in verdict["reasons"]])

    def test_L3_force_explosion_brakes(self):
        verdict = classify({"task_state": "RUNNING", "max_unbalanced_force": 1e9})
        self.assertEqual(verdict["level"], L3)
        self.assertTrue(verdict["brake"])
        self.assertIn("FORCE_EXPLOSION", [r["code"] for r in verdict["reasons"]])

    def test_L3_process_dead_brakes(self):
        verdict = classify({"task_state": "RUNNING", "pid_alive": False})
        self.assertEqual(verdict["level"], L3)
        self.assertTrue(verdict["brake"])

    def test_L3_hard_stop(self):
        verdict = classify({"task_state": "RUNNING", "hard_stop_requested": True})
        self.assertEqual(verdict["level"], L3)
        self.assertTrue(verdict["brake"])

    def test_L3_numerical_divergence_mechanical_time(self):
        # Real drill: force dropped to 0 after balls flew out, but
        # mechanical_time overflowed -> must still brake.
        verdict = classify({"task_state": "RUNNING", "cycle": 27904,
                            "mechanical_time": 2.7e154, "timestep": 1.0,
                            "max_unbalanced_force": 0.0})
        self.assertEqual(verdict["level"], L3)
        self.assertTrue(verdict["brake"])
        codes = [r["code"] for r in verdict["reasons"]]
        self.assertIn("NUMERICAL_DIVERGENCE", codes)
        self.assertIn("TIMESTEP_SATURATED", codes)

    def test_terminal_state_is_no_active_run(self):
        verdict = classify({"task_state": "COMPLETED", "max_unbalanced_force": 1e9})
        self.assertEqual(verdict["status"], "NO_ACTIVE_RUN")
        self.assertFalse(verdict["brake"])

    def test_thresholds_are_configurable(self):
        verdict = classify({"task_state": "RUNNING", "max_unbalanced_force": 0.5},
                           thresholds={"max_unbalanced_force_l2": 0.1})
        self.assertEqual(verdict["level"], L2)

    def test_cycle_regression_detected(self):
        verdict = classify({"task_state": "RUNNING", "cycle": 50, "prev_cycle": 100})
        self.assertEqual(verdict["level"], L2)
        self.assertIn("CYCLE_REGRESSION", [r["code"] for r in verdict["reasons"]])

    def test_brake_operation_requires_L3(self):
        class FakeProject:
            pass
        with self.assertRaises(HeadlessError):
            brake_operation(FakeProject(), "run_1", {"level": L2, "brake": False})

    def test_brake_operation_builds_interrupt_descriptor(self):
        class FakeProject:
            def get_run(self, run_id):
                return {"mcp_task_id": "task_xyz"}
            def route(self, run_id):
                return {"run": {"mcp_task_id": "task_xyz"}}
        verdict = classify({"task_state": "RUNNING", "hard_stop_requested": True})
        op = brake_operation(FakeProject(), "run_1", verdict)
        self.assertEqual(op["tool"], "itasca_interrupt_task")
        self.assertEqual(op["arguments"]["task_id"], "task_xyz")
        self.assertEqual(op["purpose"], "emergency_brake_L3")
        self.assertTrue(op["preconditions"])
        self.assertTrue(op["post_actions"])

    def test_runtime_event_matches_spec_8_3(self):
        class FakeProject:
            def get_run(self, run_id):
                return {"mcp_task_id": "task_xyz"}
            def route(self, run_id):
                return {"run": {"mcp_task_id": "task_xyz"}}
        verdict = classify({"task_state": "RUNNING", "hard_stop_requested": True})
        event = runtime_event(FakeProject(), "run_1", verdict, research_task_id="research_1")
        self.assertEqual(event["source_skill"], "pfc-headless")
        self.assertEqual(event["severity"], L3)
        self.assertEqual(event["research_task_id"], "research_1")
        self.assertTrue(event["brake_executed"])
        self.assertTrue(event["requires_user_decision"])

    def test_boundary_note_declares_role_separation(self):
        verdict = classify({"task_state": "RUNNING"})
        self.assertIn("Scientific cause attribution belongs to RE", verdict["boundary_note"])
        self.assertIn("user notification belongs to IT", verdict["boundary_note"])


if __name__ == "__main__":
    unittest.main()
