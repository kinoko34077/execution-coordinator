"""Bounded exact-selection lifecycle; all mutations target an in-memory store."""
from __future__ import annotations

import unittest
from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

from execution_coordinator.bootstrap_pickup import execute_exact_selection, SelectionChanged
from execution_coordinator.capability import CAPABILITY_SCHEMA_VERSION, CandidateRequirements, CapabilityMatch
from execution_coordinator.execution_request import BOOTSTRAP_CONTEXT_SCHEMA_VERSION, BootstrapContext
from execution_coordinator import engine
from execution_coordinator.engine import CoordinationError
from execution_coordinator.model import CoordinatorState, Role
from execution_coordinator.query import get_state
from execution_coordinator.ranking import candidate_fingerprint
from execution_coordinator.snapshot import render_issue_body
from test_bootstrap_pickup import NOW, _control, _gather, _Store, _Gateway


class ExactLifecycleTests(unittest.TestCase):
    HEAD = "a" * 40
    TASK = "owner/repo#8"

    def setUp(self):
        self.store = _Store()
        self.gateway = _Gateway(self.store)
        _, self.candidates = _gather(_control(), store=self.store)
        candidate = self.candidates[0]
        fingerprint = candidate_fingerprint(candidate)
        self.worker = "claude:s1"
        self.result = {
            "target_repository": "owner/repo", "task_ref": self.TASK,
            "disposition": "CLAIM_AND_WORK", "role": "implementer",
            "action": "IMPLEMENT", "claim_required": True,
            "coordinator_worker_id": self.worker,
            "claim_candidate_fingerprint": fingerprint,
        }
        self.match = CapabilityMatch(candidate, CandidateRequirements(
            schema_version=CAPABILITY_SCHEMA_VERSION, source_ref="kinoko34077/devflow#107",
            task=self.TASK, role=Role.IMPLEMENTER, candidate_fingerprint=fingerprint,
            required_capabilities=frozenset(), required_environment=frozenset(),
            observed_at=NOW, fresh_until=NOW+timedelta(minutes=10),
        ), self.worker)
        self.binding = dict(repository="owner/repo", issue_number=8,
                            recipient="claude-code", source_comment_id=11,
                            source_message_id="msg_original", source_fingerprint="c"*64,
                            expected_head=self.HEAD)
        self.row = dict(task_ref=self.TASK, expected_head=self.HEAD,
                        observed_head=self.HEAD, head_freshness="MATCHED_AT_READ",
                        status="IMPLEMENTATION_REQUEST_OBSERVED", kind="REQUEST",
                        intent="IMPLEMENT", read_only=True, can_authorize_execution=False,
                        source_comment_id=11, source_message_id="msg_original",
                        source_fingerprint="c"*64)
        self.observe = Mock(return_value=self.row)
        self.checkout = Mock(return_value=self.HEAD)
        self.bootstrap = BootstrapContext(
            BOOTSTRAP_CONTEXT_SCHEMA_VERSION, "fixture://checkout", base_sha=self.HEAD)

    def execute(self, **overrides):
        args = dict(result=self.result, live_candidates=self.candidates, gateway=self.gateway,
                    match=self.match, bootstrap=self.bootstrap, source_binding=self.binding,
                    observe_source=self.observe, state_reader=self.store,
                    read_checkout_head=self.checkout, clock=lambda: NOW,
                    claim_key="exact:claim", acknowledge_key="exact:ack",
                    release_key="exact:release", request_id="exact:request")
        args.update(overrides)
        return execute_exact_selection(**args)

    def test_normal_returns_one_bound_request_without_dispatch(self):
        session, request = self.execute()
        claim = get_state(self.store).claims[session.claim_id]
        self.assertEqual(self.HEAD, claim.base_sha)
        self.assertEqual(session.generation, request.authority.generation)
        self.assertEqual(self.TASK, request.authority.task)
        self.assertEqual(["claim", "acknowledge"], self.gateway.calls)
        self.assertEqual(2, self.observe.call_count)
        self.checkout.assert_called_once_with()

    def test_preclaim_terminal_or_source_drift_has_zero_mutations(self):
        for status in ("IMPLEMENTATION_RESULT_OBSERVED", "IMPLEMENTATION_BLOCKED_OBSERVED",
                       "IMPLEMENTATION_CONFLICT_OBSERVED", "IMPLEMENTATION_CANCEL_REQUEST_OBSERVED"):
            self.observe.return_value = dict(self.row, status=status)
            with self.subTest(status=status), self.assertRaises(SelectionChanged):
                self.execute()
        self.observe.return_value = dict(self.row, observed_head="b"*40)
        with self.assertRaises(SelectionChanged):
            self.execute()
        self.assertEqual([], self.gateway.calls)
        self.checkout.assert_not_called()

    def test_wrong_recipient_task_match_or_checkout_base_stops_preclaim(self):
        for overrides in (
            {"source_binding": dict(self.binding, recipient="codex")},
            {"result": dict(self.result, task_ref="owner/repo#9")},
            {"match": replace(self.match, worker_id="claude:other")},
            {"bootstrap": replace(self.bootstrap, base_sha="b"*40)},
        ):
            with self.subTest(overrides=list(overrides)), self.assertRaises(SelectionChanged):
                self.execute(**overrides)
        self.assertEqual([], self.gateway.calls)
        self.observe.assert_not_called()

    def test_postack_cancel_releases_only_confirmed_internal_claim(self):
        self.observe.side_effect = [self.row, ValueError("cancelled")]
        with self.assertRaisesRegex(ValueError, "cancelled"):
            self.execute()
        self.assertEqual(["claim", "acknowledge", "release"], self.gateway.calls)
        self.assertEqual({}, get_state(self.store).claims)
        self.checkout.assert_not_called()

    def test_postack_head_or_checkout_drift_releases(self):
        self.checkout.return_value = "b"*40
        with self.assertRaisesRegex(ValueError, "HEAD mismatch"):
            self.execute()
        self.assertEqual(["claim", "acknowledge", "release"], self.gateway.calls)
        self.assertEqual({}, get_state(self.store).claims)

    def test_replaced_generation_is_not_released(self):
        def replace_generation():
            state = get_state(self.store)
            claim = next(iter(state.claims.values()))
            # Model a real successor through the existing state transitions,
            # including the persisted generation table, not a malformed snapshot.
            released = engine.release(
                state, claim_id=claim.claim_id, generation=claim.generation,
                now=NOW, idempotency_key="fixture:old-release",
            )
            successor = engine.claim(
                released.state, task=claim.task, role=claim.role,
                worker_id="claude:successor", conflict_keys=claim.conflict_keys,
                now=NOW, base_sha=self.HEAD, idempotency_key="fixture:successor",
            )
            self.store.body = render_issue_body("# state", successor.state)
            return self.HEAD
        self.checkout.side_effect = replace_generation
        with self.assertRaises(CoordinationError) as error:
            self.execute()
        self.assertIn("current authority not confirmed", str(error.exception.__notes__))
        self.assertEqual(["claim", "acknowledge"], self.gateway.calls)
        self.assertEqual(2, next(iter(get_state(self.store).claims.values())).generation)

    def test_ambiguous_ack_never_guesses_release(self):
        original = self.gateway.mutate
        def uncertain(**kwargs):
            result = original(**kwargs)
            if kwargs["operation"] == "acknowledge":
                raise RuntimeError("response lost")
            return result
        self.gateway.mutate = uncertain
        with self.assertRaisesRegex(RuntimeError, "response lost"):
            self.execute()
        self.assertEqual(["claim", "acknowledge"], self.gateway.calls)
        self.assertEqual(1, len(get_state(self.store).claims))
        self.checkout.assert_not_called()

    def test_replayed_claim_does_not_ack_or_release_again(self):
        self.execute()
        with self.assertRaisesRegex(SelectionChanged, "replay"):
            self.execute()
        self.assertEqual(["claim", "acknowledge", "claim"], self.gateway.calls)
        self.assertEqual(1, len(get_state(self.store).claims))

    def test_unreadable_recovery_state_no_release(self):
        reader = Mock()
        reader.load_body.side_effect = OSError("unavailable")
        with self.assertRaises(OSError) as error:
            self.execute(state_reader=reader)
        self.assertIn("recovery unconfirmed", str(error.exception.__notes__))
        self.assertEqual(["claim", "acknowledge"], self.gateway.calls)
        self.assertEqual(1, len(get_state(self.store).claims))


if __name__ == "__main__":
    unittest.main()
