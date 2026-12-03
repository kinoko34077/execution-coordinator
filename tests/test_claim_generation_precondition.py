"""Generation compare-and-claim: existing serialized state, no live effects."""
from __future__ import annotations

import unittest
from datetime import timedelta

from execution_coordinator import engine
from execution_coordinator.agent import AgentSession, AdapterProtocolError
from execution_coordinator.bootstrap_pickup import execute_selection
from execution_coordinator.model import GENERATION_BOUND_CLAIM, MAX_IDEMPOTENCY_RECORDS, CoordinatorState, Role
from execution_coordinator.mutate import apply_mutation
from execution_coordinator.query import get_state
from execution_coordinator.snapshot import SnapshotError, render_issue_body
from execution_coordinator.ranking import candidate_fingerprint
from test_bootstrap_pickup import NOW, _control, _gather, _Store, _Gateway
from test_snapshot import generation_as_string


class GenerationPreconditionTests(unittest.TestCase):
    TASK = "owner/repo#8"
    HEAD = "a"*40

    def setUp(self):
        self.store = _Store()
        self.gateway = _Gateway(self.store)
        _, self.candidates = _gather(_control(), store=self.store)
        self.result = {
            "task_ref": self.TASK, "role": "implementer", "disposition": "CLAIM_AND_WORK",
            "claim_required": True, "coordinator_worker_id": "claude:s1",
            "claim_candidate_fingerprint": candidate_fingerprint(self.candidates[0]),
        }

    def select(self, previous, key="root"):
        return execute_selection(self.result, self.candidates, self.gateway,
                                 claim_key=key+":claim", acknowledge_key=key+":ack",
                                 base_sha=self.HEAD, reject_replay=True,
                                 expected_previous_generation=previous)

    def test_serialized_generation_precondition_survives_release_and_eviction(self):
        first = self.select(0)
        self.assertEqual(1, first.generation)
        first.release(idempotency_key="root:release")
        # Fill retention with real lifecycle events, not artificial key removal.
        for i in range(MAX_IDEMPOTENCY_RECORDS//2+2):
            task = f"owner/other#{i+1}"
            session = AgentSession(self.gateway, task=task, role=Role.IMPLEMENTER,
                                   worker_id="other", conflict_keys=(task,))
            session.claim(idempotency_key=f"other:{i}:claim")
            session.release(idempotency_key=f"other:{i}:release")
        state = get_state(self.store)
        self.assertNotIn("root:claim", state.idempotency)
        self.assertEqual(MAX_IDEMPOTENCY_RECORDS, len(state.idempotency))
        self.assertEqual(1, state.generations[self.TASK+"|implementer"])
        unchanged = self.store.body
        for key in ("root", "different-attempt"):
            with self.subTest(key=key), self.assertRaises(engine.StaleGeneration):
                self.select(0, key)
            self.assertEqual(unchanged, self.store.body)
        next_session = self.select(1, "new-original")
        self.assertEqual(2, next_session.generation)

    def test_competing_originals_with_same_previous_generation(self):
        first = self.select(0)
        before = self.store.body
        with self.assertRaises(engine.StaleGeneration):
            self.select(0, "other-original")
        self.assertEqual(before, self.store.body)
        first.release(idempotency_key="root:release")
        with self.assertRaises(engine.StaleGeneration):
            self.select(0, "other-original")

    def test_future_generation_rejected_before_any_mutation(self):
        # A future generation is as invalid as a consumed generation.
        # Observe the serialized store, not only the client's later fence.
        before = self.store.body
        with self.assertRaises(engine.StaleGeneration):
            self.select(5, "future-original")
        self.assertEqual(before, self.store.body)
        self.assertEqual([GENERATION_BOUND_CLAIM], self.gateway.calls)
        self.assertFalse(get_state(self.store).claims)

    def test_generation_precondition_requires_exact_internal_selection(self):
        defaults = dict(base_sha=self.HEAD, reject_replay=True,
                        chat_source_comment_id=None)
        before = self.store.body
        for override in ({"reject_replay": False}, {"base_sha": None},
                         {"chat_source_comment_id": 123}):
            with self.subTest(override=override), self.assertRaisesRegex(
                    ValueError, "generation precondition requires exact internal selection"):
                execute_selection(
                    self.result, self.candidates, self.gateway,
                    claim_key="invalid:claim", acknowledge_key="invalid:ack",
                    expected_previous_generation=0, **dict(defaults, **override))
            self.assertEqual(before, self.store.body)
            self.assertEqual([], self.gateway.calls)

    def test_expiration_preserves_consumed_generation(self):
        self.select(0)
        apply_mutation(self.store, operation="expire", payload={},
                       idempotency_key="expiry", now=NOW+timedelta(minutes=16))
        self.assertFalse(get_state(self.store).claims)
        with self.assertRaises(engine.StaleGeneration):
            self.select(0, "other-original")

    def test_precondition_is_part_of_retry_fingerprint(self):
        first = self.select(0)
        first.release(idempotency_key="root:release")
        with self.assertRaises(engine.IdempotencyConflict):
            self.select(1)
        self.assertEqual(1, get_state(self.store).generations[self.TASK+"|implementer"])

    def test_legacy_omission_and_unrelated_role_remain_compatible(self):
        normal = execute_selection(self.result, self.candidates, self.gateway,
                                   claim_key="normal:claim", acknowledge_key="normal:ack")
        self.assertEqual(1, normal.generation)
        normal.release(idempotency_key="normal:release")
        with self.assertRaises(engine.StaleGeneration):
            self.select(0, "old-original")
        reviewer = AgentSession(self.gateway, task=self.TASK, role=Role.REVIEWER,
                                worker_id="reviewer")
        reviewer.claim(idempotency_key="review:claim")
        reviewer.release(idempotency_key="review:release")
        self.assertEqual(2, self.select(1, "new-original").generation)

    def test_bad_precondition_and_noninternal_operation_rejected_without_write(self):
        payload = {"task": self.TASK, "role": "implementer", "worker_id": "claude:s1"}
        before = self.store.body
        for operation, extra in (
            ("claim", {"expected_previous_generation": -1}),
            ("claim", {"expected_previous_generation": True}),
            ("claim", {"expected_previous_generation": "0"}),
            ("claim", {"expected_previous_generation": None}),
            ("claim", {"expected_previous_generation": 0, "role": "reviewer"}),
            ("chat_claim", {"expected_previous_generation": 0}),
            ("takeover", {"expected_previous_generation": 0}),
        ):
            with self.subTest(operation=operation, extra=extra), self.assertRaises(ValueError):
                apply_mutation(self.store, operation=operation, payload=dict(payload, **extra),
                               idempotency_key="invalid", now=NOW, verified_actor_id=79015263)
            self.assertEqual(before, self.store.body)

    def test_generation_bound_rejects_invalid_input_and_legacy_operation(self):
        payload = {"task": self.TASK, "role": "implementer", "worker_id": "claude:s1",
                   "base_sha": self.HEAD, "expected_previous_generation": 0}
        before = self.store.body
        for override in (
            {"expected_previous_generation": None},
            {"expected_previous_generation": True},
            {"expected_previous_generation": -1},
            {"expected_previous_generation": "0"},
            {"role": "reviewer"}, {"base_sha": None}, {"base_sha": "x" * 40},
            {"task": "owner/repo#0"}, {"task": "owner/repo#08"},
            {"source_comment_id": 123}, {"claim_source": "github_comment"},
        ):
            with self.subTest(override=override), self.assertRaises(ValueError):
                apply_mutation(self.store, operation=GENERATION_BOUND_CLAIM,
                               payload=dict(payload, **override), idempotency_key="bad", now=NOW)
            self.assertEqual(before, self.store.body)
        for operation in ("claim", "chat_claim", "takeover", "acknowledge"):
            with self.subTest(operation=operation), self.assertRaises(ValueError):
                apply_mutation(self.store, operation=operation, payload=payload,
                               idempotency_key="bad", now=NOW, verified_actor_id=79015263)
            self.assertEqual(before, self.store.body)

    def test_generation_bound_requires_explicit_persisted_snapshot_and_exact_boundary(self):
        key = self.TASK + "|implementer"
        valid = render_issue_body("state", CoordinatorState(generations={key: 1}))
        for invalid in ("state only", generation_as_string(valid, key),
                        render_issue_body("state", CoordinatorState(
                            generations={self.TASK.upper() + "|implementer": 1}))):
            self.store.body = invalid
            with self.subTest(invalid=invalid), self.assertRaises((SnapshotError, ValueError)):
                self.select(0, "invalid")
            self.assertEqual(invalid, self.store.body)

    def test_missing_precondition_cannot_downgrade_distinct_operation(self):
        original = self.gateway.mutate
        before = self.store.body

        def strip_field(**kwargs):
            kwargs["payload"].pop("expected_previous_generation")
            return original(**kwargs)

        self.gateway.mutate = strip_field
        with self.assertRaises(ValueError):
            self.select(0)
        self.assertEqual([GENERATION_BOUND_CLAIM], self.gateway.calls)
        self.assertEqual(before, self.store.body)

    def test_wrong_generation_response_stops_before_ack(self):
        first = self.select(0)
        first.release(idempotency_key="root:release")
        # Simulate a legacy gateway that drops the new field. The client must
        # not trust that a returned generation belongs to the expected root.
        original = self.gateway.mutate
        def legacy(**kwargs):
            kwargs["operation"] = "claim"
            kwargs["payload"].pop("expected_previous_generation", None)
            return original(**kwargs)
        self.gateway.mutate = legacy
        with self.assertRaises(AdapterProtocolError):
            self.select(0, "other-original")
        self.assertEqual([GENERATION_BOUND_CLAIM, "acknowledge", "release", "claim"], self.gateway.calls)
        self.assertEqual(2, get_state(self.store).generations[self.TASK+"|implementer"])


if __name__ == "__main__":
    unittest.main()
