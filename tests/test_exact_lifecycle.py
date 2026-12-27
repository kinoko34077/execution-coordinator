"""Bounded exact-selection lifecycle; all mutations target an in-memory store."""
from __future__ import annotations

import os
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

from execution_coordinator.bootstrap_pickup import execute_exact_selection, SelectionChanged
from execution_coordinator.capability import CAPABILITY_SCHEMA_VERSION, CandidateRequirements, CapabilityMatch
from execution_coordinator.execution_request import BOOTSTRAP_CONTEXT_SCHEMA_VERSION, BootstrapContext
from execution_coordinator import engine
from execution_coordinator.engine import CoordinationError
from execution_coordinator.exact_claim_recovery import (
    ExactClaimAttempt, exact_claim_keys, observe_exact_claim_recovery,
)
from execution_coordinator.model import GENERATION_BOUND_CLAIM, CoordinatorState, ExecutionState, Role
from execution_coordinator.query import get_state
from execution_coordinator.ranking import candidate_fingerprint
from execution_coordinator.snapshot import SnapshotError, parse_issue_body, render_issue_body
from test_bootstrap_pickup import NOW, _control, _gather, _Store, _Gateway
from test_snapshot import generation_as_string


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
                        expected_previous_generation=0,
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
                    request_id="exact:request")
        args.update(overrides)
        return execute_exact_selection(**args)

    def _real_git_checkout(self):
        # No network, target repository or ambient Git configuration. Only
        # a disposable local repo and two commits made for this test.
        directory = tempfile.TemporaryDirectory(prefix="kaep-exact-git-")
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        repo = root / "checkout"
        repo.mkdir()
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_CEILING_DIRECTORIES=str(root))

        def git(*args, cwd=repo):
            return subprocess.run(
                ["git", "-c", "user.name=KAEP fixture",
                 "-c", "user.email=fixture@example.invalid", *args],
                cwd=cwd, env=env, check=True, capture_output=True,
                text=True, timeout=20,
            ).stdout.strip()

        git("init", "--quiet", "--object-format=sha1")
        git("commit", "--quiet", "--allow-empty", "-m", "first fixture")
        first = git("rev-parse", "--verify", "HEAD^{commit}")
        git("commit", "--quiet", "--allow-empty", "-m", "second fixture")
        second = git("rev-parse", "--verify", "HEAD^{commit}")
        self.assertNotEqual(first, second)
        git("checkout", "--quiet", "--detach", first)

        self.binding = dict(self.binding, expected_head=first)
        self.row = dict(self.row, expected_head=first, observed_head=first)
        self.observe.return_value = self.row
        self.bootstrap = replace(self.bootstrap, base_sha=first)
        return root, git, first, second

    def test_real_git_detached_head_matches_original(self):
        _, git, first, _ = self._real_git_checkout()
        session, request = self.execute(
            read_checkout_head=lambda: git("rev-parse", "--verify", "HEAD^{commit}"),
        )
        self.assertEqual(first, request.bootstrap.base_sha)
        self.assertEqual(first, get_state(self.store).claims[session.claim_id].base_sha)
        self.assertEqual([GENERATION_BOUND_CLAIM, "acknowledge"], self.gateway.calls)

    def test_real_git_head_moved_after_ack_rejects_and_releases(self):
        _, git, _, second = self._real_git_checkout()
        original_mutate = self.gateway.mutate

        def mutate(**kwargs):
            result = original_mutate(**kwargs)
            if kwargs["operation"] == "acknowledge":
                git("checkout", "--quiet", "--detach", second)
            return result

        self.gateway.mutate = mutate
        with self.assertRaisesRegex(ValueError, "HEAD mismatch"):
            self.execute(
                read_checkout_head=lambda: git("rev-parse", "--verify", "HEAD^{commit}"),
            )
        self.assertEqual(second, git("rev-parse", "--verify", "HEAD^{commit}"))
        self.assertEqual([GENERATION_BOUND_CLAIM, "acknowledge", "release"],
                         self.gateway.calls)
        self.assertEqual({}, get_state(self.store).claims)

    def test_real_git_checkout_unreadable_rejects_and_releases(self):
        root, git, _, _ = self._real_git_checkout()
        missing = root / "not-a-repository"
        missing.mkdir()
        with self.assertRaises(subprocess.CalledProcessError):
            self.execute(read_checkout_head=lambda: git(
                "rev-parse", "--verify", "HEAD^{commit}", cwd=missing,
            ))
        self.assertEqual([GENERATION_BOUND_CLAIM, "acknowledge", "release"],
                         self.gateway.calls)
        self.assertEqual({}, get_state(self.store).claims)

    def test_normal_returns_one_bound_request_without_dispatch(self):
        session, request = self.execute()
        claim = get_state(self.store).claims[session.claim_id]
        self.assertEqual(self.HEAD, claim.base_sha)
        self.assertEqual(session.generation, request.authority.generation)
        self.assertEqual(self.TASK, request.authority.task)
        self.assertEqual([GENERATION_BOUND_CLAIM, "acknowledge"], self.gateway.calls)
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
        self.assertEqual([GENERATION_BOUND_CLAIM, "acknowledge", "release"], self.gateway.calls)
        self.assertEqual({}, get_state(self.store).claims)
        self.checkout.assert_not_called()

    def test_postack_head_or_checkout_drift_releases(self):
        self.checkout.return_value = "b"*40
        with self.assertRaisesRegex(ValueError, "HEAD mismatch"):
            self.execute()
        self.assertEqual([GENERATION_BOUND_CLAIM, "acknowledge", "release"], self.gateway.calls)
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
        self.assertEqual([GENERATION_BOUND_CLAIM, "acknowledge"], self.gateway.calls)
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
        self.assertEqual([GENERATION_BOUND_CLAIM, "acknowledge"], self.gateway.calls)
        self.assertEqual(1, len(get_state(self.store).claims))
        self.checkout.assert_not_called()

    def test_replayed_claim_does_not_ack_or_release_again(self):
        self.execute()
        with self.assertRaisesRegex(SelectionChanged, "replay"):
            self.execute()
        self.assertEqual([GENERATION_BOUND_CLAIM, "acknowledge", GENERATION_BOUND_CLAIM], self.gateway.calls)
        self.assertEqual(1, len(get_state(self.store).claims))

    def test_real_actions_gateway_replay_does_not_return_second_execution(self):
        from test_actions_gateway import _FakeActions, _gateway

        fake = _FakeActions(pending_polls=0)
        fake.now = NOW
        gateway = _gateway(fake)
        session, request = self.execute(gateway=gateway, state_reader=fake.store)
        self.assertEqual(request.authority.generation, session.generation)
        self.assertEqual(1, len(get_state(fake.store).claims))
        before = fake.store.body
        fake.run_id = 102
        with self.assertRaisesRegex(SelectionChanged, "claim replay"):
            self.execute(gateway=gateway, state_reader=fake.store,
                         request_id="different:attempt")
        operations = [
            payload["inputs"]["operation"] for method, _, payload in fake.requests
            if method == "POST"
        ]
        self.assertEqual(operations, [GENERATION_BOUND_CLAIM, "acknowledge", GENERATION_BOUND_CLAIM])
        self.assertEqual(before, fake.store.body)
        self.checkout.assert_called_once_with()

    def history_row(self, **changes):
        row = dict(self.row, history_only=True, preview_only=True,
                   issue_state_at_read="closed", is_authoritative_assignment=False,
                   head_freshness="NOT_REVALIDATED",
                   status="IMPLEMENTATION_CANCEL_REQUEST_OBSERVED")
        row.pop("observed_head")
        row.update(changes)
        return row

    def test_attempt_capture_failure_prevents_dispatch(self):
        def fail(_attempt):
            raise RuntimeError("fixture retention unavailable")
        with self.assertRaisesRegex(RuntimeError, "retention unavailable"):
            self.execute(capture_claim_attempt=fail)
        self.assertEqual([], self.gateway.calls)
        self.assertEqual({}, get_state(self.store).claims)
        self.checkout.assert_not_called()

    def test_retention_drift_stops_before_any_gateway_mutation(self):
        variants = (
            {"status": "IMPLEMENTATION_CANCEL_REQUEST_OBSERVED"},
            {"observed_head": "b" * 40},
            {"expected_previous_generation": 1},
            None,
        )
        for changed in variants:
            with self.subTest(changed=changed):
                self.setUp()
                retained = []

                def capture(attempt):
                    retained.append(attempt)
                    if changed is None:
                        self.observe.side_effect = ValueError("source unavailable")
                    else:
                        self.observe.return_value = dict(self.row, **changed)

                with self.assertRaises((SelectionChanged, ValueError)):
                    self.execute(capture_claim_attempt=capture)
                self.assertEqual(1, len(retained))
                self.assertEqual([], self.gateway.calls)
                self.assertEqual({}, get_state(self.store).claims)

    def test_retention_expiry_stops_before_any_gateway_mutation(self):
        now = [NOW]

        def capture(_attempt):
            now[0] += timedelta(minutes=11)

        with self.assertRaisesRegex(SelectionChanged, "expired"):
            self.execute(capture_claim_attempt=capture, clock=lambda: now[0])
        self.assertEqual([], self.gateway.calls)
        self.assertEqual({}, get_state(self.store).claims)

    def test_retention_unchanged_allows_only_original_claim(self):
        retained = []
        session, request = self.execute(capture_claim_attempt=retained.append)
        self.assertEqual(1, len(retained))
        self.assertEqual(3, self.observe.call_count)
        self.assertEqual([GENERATION_BOUND_CLAIM, "acknowledge"], self.gateway.calls)
        self.assertEqual(self.HEAD, request.bootstrap.base_sha)
        self.assertEqual(self.HEAD, get_state(self.store).claims[session.claim_id].base_sha)

    def test_actual_lost_dispatch_capture_and_readonly_history_recovery(self):
        from execution_coordinator.actions_gateway import MutationOutcomeUnknown
        from test_actions_gateway import _FakeActions, _gateway

        class LostDispatch(_FakeActions):
            def __call__(self, request, timeout):
                response = super().__call__(request, timeout)
                if request.get_method() == "POST":
                    raise TimeoutError("fixture response lost")
                return response

        fake = LostDispatch(pending_polls=0)
        gateway = _gateway(fake)
        attempts = []
        with self.assertRaises(MutationOutcomeUnknown):
            self.execute(gateway=gateway, state_reader=fake.store,
                         capture_claim_attempt=attempts.append)
        attempt, = attempts
        sent, = [p["inputs"] for method, _, p in fake.requests if method == "POST"]
        self.assertEqual(json.loads(sent["payload_json"]), json.loads(attempt.payload_json))
        self.assertEqual(sent["idempotency_key"], attempt.idempotency_key)
        self.assertEqual(self.binding, json.loads(attempt.source_binding_json))
        self.assertEqual(exact_claim_keys(self.binding)[0], attempt.idempotency_key)
        self.assertIsNone(gateway.last_run_id)
        # The current candidate and worker are not inputs to recovery.
        before = fake.store.body
        fake.requests.clear()
        history = Mock(return_value=self.history_row())
        observed = observe_exact_claim_recovery(attempt, observe_history=history,
                                               reader=gateway)
        history.assert_called_once_with(**self.binding)
        self.assertEqual("closed", observed.issue_state_at_read)
        self.assertEqual(1, observed.retained_record.record_generation)
        self.assertIsNone(observed.retained_record.observed_run_id)
        self.assertTrue(observed.non_authorizing)
        self.assertEqual(before, fake.store.body)
        self.assertEqual([], fake.requests)
        self.checkout.assert_not_called()

    def test_recovery_known_run_matches_original_and_rejects_changes(self):
        from execution_coordinator.actions_gateway import MutationOutcomeUnknown
        from test_actions_gateway import _FakeActions, _gateway

        fake = _FakeActions(pending_polls=0)
        fake.raw_state_error = TimeoutError("fixture state read lost")
        gateway = _gateway(fake, timeout=5)
        attempts = []
        with self.assertRaises(MutationOutcomeUnknown):
            self.execute(gateway=gateway, state_reader=fake.store,
                         capture_claim_attempt=attempts.append)
        attempt, = attempts
        self.assertEqual(101, gateway.last_run_id)
        fake.raw_state_error = None
        before = fake.store.body
        fake.requests.clear()
        history = Mock(return_value=self.history_row(status="IMPLEMENTATION_RESULT_OBSERVED"))
        result = observe_exact_claim_recovery(attempt, observe_history=history,
                                             reader=gateway, run_id=gateway.last_run_id)
        self.assertIs(result.retained_record.run_replayed, False)
        self.assertEqual(101, result.retained_record.observed_run_id)
        self.assertEqual(["GET", "GET", "GET"], [r[0] for r in fake.requests])
        fake.requests.clear()
        for change in ({"expected_previous_generation": 1},
                       {"source_fingerprint": "d"*64},
                       {"history_only": False},
                       {"head_freshness": "MATCHED_AT_READ"},
                       {"source_comment_id": True}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                observe_exact_claim_recovery(attempt,
                    observe_history=Mock(return_value=self.history_row(**change)), reader=gateway)
        for change in ({"worker_id": "claude:different"},
                       {"conflict_keys": ["different"]}):
            payload = dict(json.loads(attempt.payload_json), **change)
            altered = ExactClaimAttempt.capture(self.binding, payload, attempt.idempotency_key)
            with self.subTest(change=change), self.assertRaises(MutationOutcomeUnknown):
                observe_exact_claim_recovery(altered,
                    observe_history=Mock(return_value=self.history_row()), reader=gateway)
        with self.assertRaises(ValueError):
            observe_exact_claim_recovery(replace(attempt, idempotency_key="other"),
                observe_history=history, reader=gateway)
        self.assertEqual([], fake.requests)
        self.assertEqual(before, fake.store.body)

    def test_real_actions_gateway_lost_claim_dispatch_never_acknowledges(self):
        from execution_coordinator.actions_gateway import MutationOutcomeUnknown
        from test_actions_gateway import _FakeActions, _gateway

        class LostDispatch(_FakeActions):
            def __call__(self, request, timeout):
                response = super().__call__(request, timeout)
                if request.get_method() == "POST":
                    raise TimeoutError("fixture response lost")
                return response

        fake = LostDispatch(pending_polls=0)
        with self.assertRaises(MutationOutcomeUnknown):
            self.execute(gateway=_gateway(fake), state_reader=fake.store)
        operations = [
            payload["inputs"]["operation"] for method, _, payload in fake.requests
            if method == "POST"
        ]
        self.assertEqual([GENERATION_BOUND_CLAIM], operations)
        self.assertEqual(1, len(get_state(fake.store).claims))
        self.checkout.assert_not_called()

    def test_real_actions_gateway_missing_replay_evidence_never_acknowledges(self):
        from test_actions_gateway import _FakeActions, _gateway
        from execution_coordinator.actions_gateway import MutationOutcomeUnknown

        fake = _FakeActions(pending_polls=0)
        fake.now = NOW
        fake.publish_replay_evidence = False
        with self.assertRaises(MutationOutcomeUnknown):
            self.execute(gateway=_gateway(fake), state_reader=fake.store)
        operations = [
            payload["inputs"]["operation"] for method, _, payload in fake.requests
            if method == "POST"
        ]
        self.assertEqual(operations, [GENERATION_BOUND_CLAIM])
        self.checkout.assert_not_called()
        # Missing proof after a successful write is ambiguous, not no mutation.
        self.assertEqual(1, len(get_state(fake.store).claims))

    def test_same_root_different_attempt_after_release_is_not_reclaimed(self):
        session, _ = self.execute()
        session.release(idempotency_key="fixture:finished")
        with self.assertRaisesRegex(SelectionChanged, "replay"):
            self.execute(request_id="different:attempt")
        self.assertEqual([GENERATION_BOUND_CLAIM, "acknowledge", "release", GENERATION_BOUND_CLAIM], self.gateway.calls)
        self.assertEqual({}, get_state(self.store).claims)

    def test_same_root_different_worker_is_idempotency_conflict(self):
        session, _ = self.execute()
        session.release(idempotency_key="fixture:finished")
        other = "claude:other-session"
        with self.assertRaises(engine.IdempotencyConflict):
            self.execute(request_id="different:attempt",
                         result=dict(self.result, coordinator_worker_id=other),
                         match=replace(self.match, worker_id=other))
        self.assertEqual({}, get_state(self.store).claims)
        self.assertEqual([GENERATION_BOUND_CLAIM, "acknowledge", "release", GENERATION_BOUND_CLAIM], self.gateway.calls)

    def test_different_root_is_not_consumed_by_previous_root(self):
        session, _ = self.execute()
        session.release(idempotency_key="fixture:finished")
        binding = dict(self.binding, source_message_id="msg_new")
        self.observe.return_value = dict(self.row, source_message_id="msg_new",
                                         expected_previous_generation=1)
        next_session, _ = self.execute(source_binding=binding, request_id="different:request")
        self.assertEqual(2, next_session.generation)

    def test_postack_terminal_and_invalid_source_rows_release(self):
        for changed in (
            {"status": "IMPLEMENTATION_RESULT_OBSERVED"},
            {"status": "IMPLEMENTATION_BLOCKED_OBSERVED"},
            {"kind": "QUESTION"}, {"intent": "ANALYZE"},
            {"read_only": False}, {"can_authorize_execution": True},
            {"cancellation_observation": "CANCEL_REQUEST_OBSERVED"},
            {"source_comment_id": 12}, {"source_message_id": "msg_other"},
            {"source_fingerprint": "d"*64},
            {"task_ref": "owner/repo#9"}, {"expected_head": "b"*40},
            {"head_freshness": "NOT_REVALIDATED"},
        ):
            with self.subTest(changed=changed):
                self.setUp()
                self.observe.side_effect = [self.row, dict(self.row, **changed)]
                with self.assertRaises(SelectionChanged):
                    self.execute()
                self.assertEqual([GENERATION_BOUND_CLAIM, "acknowledge", "release"], self.gateway.calls)
                self.assertEqual({}, get_state(self.store).claims)
                self.checkout.assert_not_called()

    def test_invalid_binding_or_request_id_no_mutations(self):
        for changes in (
            {"source_binding": dict(self.binding, unknown=True)},
            {"source_binding": dict(self.binding, repository="bad")},
            {"source_binding": dict(self.binding, issue_number=True)},
            {"source_binding": dict(self.binding, expected_head="x"*40)},
            {"source_binding": dict(self.binding, recipient="chatgpt")},
            {"source_binding": dict(self.binding, source_message_id="wrong")},
            {"request_id": ""}, {"request_id": 7}, {"request_id": "  "},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.execute(**changes)
        self.assertEqual([], self.gateway.calls)
        self.observe.assert_not_called()

    def test_result_match_and_evidence_fail_before_claim(self):
        for changes in (
            {"result": dict(self.result, target_repository="owner/other")},
            {"result": dict(self.result, claim_required=False)},
            {"result": dict(self.result, role="reviewer")},
            {"result": dict(self.result, action="REVIEW")},
            {"result": dict(self.result, disposition="REVIEW_WORK")},
            {"result": dict(self.result, claim_candidate_fingerprint="bad")},
            {"match": replace(self.match, candidate=replace(self.match.candidate, role=Role.REVIEWER))},
            {"match": replace(self.match, candidate=replace(self.match.candidate, entry_ref="https://github.com/owner/repo/issues/9"))},
            {"match": replace(self.match, requirements=replace(self.match.requirements, task="owner/repo#9"))},
            {"clock": lambda: NOW-timedelta(seconds=1)},
            {"clock": lambda: NOW+timedelta(minutes=11)},
        ):
            with self.subTest(changes=changes), self.assertRaises(SelectionChanged):
                self.execute(**changes)
        self.assertEqual([], self.gateway.calls)

    def test_recovery_refuses_unmatched_or_inactive_claim(self):
        # Inject reader observations only; serialized store stays untouched.
        for changed in (
            {"worker_id": "claude:other"},
            {"base_sha": "b"*40},
            {"claim_source": "github_comment", "pickup_actor_id": 79015263},
            {"pickup_actor_id": 79015263},
            {"state": ExecutionState.WAITING},
            {"lease_until": NOW},
            {"role": Role.REVIEWER},
            {"task": "owner/repo#9"},
            {"claim_id": "clm_other"},
            {"generation": 2},
        ):
            with self.subTest(changed=changed):
                self.setUp()
                def changed_state(reader, *, require_persisted_snapshot=False):
                    self.assertTrue(require_persisted_snapshot)
                    state = get_state(self.store)
                    original = next(iter(state.claims.values()))
                    return state.with_maps(claims={
                        original.claim_id: replace(original, **changed)})
                self.observe.side_effect = [self.row, ValueError("cancelled")]
                from unittest.mock import patch
                with patch("execution_coordinator.bootstrap_pickup.get_state",
                           side_effect=changed_state):
                    with self.assertRaisesRegex(ValueError, "cancelled") as error:
                        self.execute()
                self.assertIn("current authority not confirmed", str(error.exception.__notes__))
                self.assertEqual([GENERATION_BOUND_CLAIM, "acknowledge"], self.gateway.calls)
                self.assertEqual(1, len(get_state(self.store).claims))

    def test_original_generation_missing_or_changed_is_refused(self):
        for invalid in (None, True, -1, "0"):
            self.observe.return_value = dict(self.row, expected_previous_generation=invalid)
            with self.assertRaises(SelectionChanged):
                self.execute()
        self.assertEqual([], self.gateway.calls)
        self.observe.side_effect = [self.row, dict(self.row, expected_previous_generation=1)]
        with self.assertRaisesRegex(SelectionChanged, "generation changed"):
            self.execute()
        self.assertEqual([GENERATION_BOUND_CLAIM, "acknowledge", "release"], self.gateway.calls)

    def test_candidate_expiry_during_preclaim_read(self):
        clock = Mock(side_effect=[NOW, NOW+timedelta(minutes=11)])
        with self.assertRaisesRegex(SelectionChanged, "expired before claim"):
            self.execute(clock=clock)
        self.assertEqual([], self.gateway.calls)

    def test_exact_lifecycle_refuses_coerced_snapshot_in_both_postack_paths(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                self.setUp()
                reader = Mock(spec=["load_body"])

                def read_malformed():
                    body = self.store.body
                    malformed = generation_as_string(body, "owner/repo#8|implementer")
                    self.assertEqual(parse_issue_body(body), parse_issue_body(malformed))
                    return malformed

                reader.load_body.side_effect = read_malformed
                if cancel:
                    self.observe.side_effect = [self.row, ValueError("cancelled")]
                with self.assertRaises(ValueError if cancel else SnapshotError) as error:
                    self.execute(state_reader=reader)
                self.assertIn("recovery unconfirmed: SnapshotError", str(error.exception.__notes__))
                self.assertEqual([GENERATION_BOUND_CLAIM, "acknowledge"], self.gateway.calls)
                self.assertEqual(1, len(get_state(self.store).claims))

    def test_exact_lifecycle_refuses_noninternal_claim_observation(self):
        reader = Mock(spec=["load_body"])

        def read_other_origin():
            state = get_state(self.store)
            original = next(iter(state.claims.values()))
            other = replace(original, claim_source="github_comment", pickup_actor_id=79015263)
            return render_issue_body("# state", state.with_maps(claims={original.claim_id: other}))

        reader.load_body.side_effect = read_other_origin
        with self.assertRaisesRegex(ValueError, "current claim does not match") as error:
            self.execute(state_reader=reader)
        self.assertIn("current authority not confirmed", str(error.exception.__notes__))
        self.assertEqual([GENERATION_BOUND_CLAIM, "acknowledge"], self.gateway.calls)
        self.assertEqual(1, len(get_state(self.store).claims))

    def test_unreadable_recovery_state_no_release(self):
        reader = Mock()
        reader.load_body.side_effect = OSError("unavailable")
        with self.assertRaises(OSError) as error:
            self.execute(state_reader=reader)
        self.assertIn("recovery unconfirmed", str(error.exception.__notes__))
        self.assertEqual([GENERATION_BOUND_CLAIM, "acknowledge"], self.gateway.calls)
        self.assertEqual(1, len(get_state(self.store).claims))


if __name__ == "__main__":
    unittest.main()
