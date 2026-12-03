from __future__ import annotations

import json
import unittest
from dataclasses import replace
from http.client import IncompleteRead
from urllib.error import HTTPError, URLError
from datetime import datetime, timezone

from execution_coordinator.actions_gateway import (
    ActionsMutationGateway,
    MutationOutcomeUnknown,
    MutationRunRejected,
)
from execution_coordinator.agent import AgentSession
from execution_coordinator.engine import CoordinationError
from execution_coordinator.github_state import GitHubApiError, StateStoreError
from execution_coordinator.model import GENERATION_BOUND_CLAIM, CoordinatorState, Role
from execution_coordinator.mutate import (
    CLAIM_REPLAY_ANNOTATION_TITLE,
    REJECTION_ANNOTATION_TITLE,
    claim_replay_evidence,
    validate_generation_bound_operation,
    apply_mutation,
    rejection_annotation,
)
from execution_coordinator.engine import ClaimConflict
from execution_coordinator.snapshot import parse_issue_body, render_issue_body


NOW = datetime(2026, 9, 28, 14, 0, tzinfo=timezone.utc)
REPO = "https://api.github.test/repos/owner/repo"


class _Response:
    def __init__(self, payload: object | None) -> None:
        self._raw = b"" if payload is None else json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def read(self) -> bytes:
        return self._raw


class _Store:
    def __init__(self) -> None:
        self.body = render_issue_body("# state\n", CoordinatorState.empty())

    def load_body(self) -> str:
        return self.body

    def save_body(self, body: str) -> None:
        self.body = body

    def add_comment(self, _body: str) -> None:
        pass


class _FakeActions:
    """Fake dispatch API that applies the mutation like mutate-state.yml."""

    def __init__(self, *, conclusion: str = "success", pending_polls: int = 1,
                 commit: bool = True, run_id: object = 101) -> None:
        self.store = _Store()
        self.conclusion = conclusion
        self.pending_polls = pending_polls
        self.commit = commit
        self.run_id = run_id
        self.requests: list[tuple[str, str, object]] = []
        self.annotations: list[dict[str, object]] = []
        self.jobs_error = False
        self.raw_run_error: Exception | None = None
        self.raw_state_error: Exception | None = None
        self.run_errors: list[int] = []
        self.state_errors: list[int] = []
        self.state_reads = 0
        self.now = NOW
        self.run_attempt = 1
        self.replay_annotations = []
        self.publish_replay_evidence = True
        self.replay_job_changes = {}
        self.replay_annotation_changes = {}
        self.duplicate_replay_annotation = False
        self.other_annotations = []

    def load_body(self) -> str:
        self.state_reads += 1
        if self.raw_state_error is not None:
            raise self.raw_state_error
        if self.state_errors:
            code = self.state_errors.pop(0)
            raise GitHubApiError(f"GitHub API GET failed with HTTP {code}") from HTTPError(
                f"{REPO}/issues/3", code, "test", {}, None
            )
        return self.store.load_body()

    def __call__(self, request, timeout):
        body = json.loads(request.data.decode("utf-8")) if request.data else None
        self.requests.append((request.get_method(), request.full_url, body))
        if request.full_url.endswith("/dispatches"):
            assert request.get_method() == "POST"
            inputs = body["inputs"]
            if self.commit and self.conclusion == "success":
                try:
                    payload = json.loads(inputs["payload_json"])
                    result = apply_mutation(
                        self.store,
                        operation=inputs["operation"],
                        payload=payload,
                        idempotency_key=inputs["idempotency_key"],
                        now=self.now,
                    )
                    self.replay_annotations = []
                    if self.publish_replay_evidence and inputs["operation"] == GENERATION_BOUND_CLAIM:
                        annotation = {
                            "title": CLAIM_REPLAY_ANNOTATION_TITLE,
                            "annotation_level": "notice",
                            "message": claim_replay_evidence(
                                inputs["idempotency_key"], result.claim_id,
                                result.generation, result.replayed,
                            ),
                            **self.replay_annotation_changes,
                        }
                        self.replay_annotations = [annotation, *self.other_annotations]
                        if self.duplicate_replay_annotation:
                            self.replay_annotations.append(dict(annotation))
                except CoordinationError:
                    self.conclusion = "failure"
            return _Response({"workflow_run_id": self.run_id})
        if request.full_url == f"{REPO}/actions/runs/{self.run_id}/attempts/1/jobs?per_page=100":
            return _Response({"total_count": 1, "jobs": [{
                "id": 555, "run_id": self.run_id,
                "name": "mutate", "status": "completed", "conclusion": "success",
                "check_run_url": f"{REPO}/check-runs/555",
                **self.replay_job_changes,
            }]})
        if request.full_url == f"{REPO}/check-runs/555/annotations?per_page=100":
            return _Response(self.replay_annotations)
        if request.full_url == f"{REPO}/actions/runs/{self.run_id}/jobs":
            if self.jobs_error:
                raise URLError("jobs unavailable")
            return _Response({"jobs": [{"id": 555}]})
        if request.full_url == f"{REPO}/check-runs/555/annotations":
            return _Response(self.annotations)
        assert request.full_url == f"{REPO}/actions/runs/{self.run_id}"
        if self.raw_run_error is not None:
            raise self.raw_run_error
        if self.run_errors:
            code = self.run_errors.pop(0)
            raise HTTPError(request.full_url, code, "test", {}, None)
        if self.pending_polls > 0:
            self.pending_polls -= 1
            return _Response({"id": self.run_id, "status": "in_progress", "conclusion": None,
                              "run_attempt": self.run_attempt})
        return _Response({"id": self.run_id, "status": "completed", "conclusion": self.conclusion,
                          "run_attempt": self.run_attempt})


def _gateway(fake: _FakeActions, *, timeout: float = 300.0) -> ActionsMutationGateway:
    clock = [0.0]

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    return ActionsMutationGateway(
        token="t",
        repository="owner/repo",
        state_reader=fake.load_body,
        api_base_url="https://api.github.test",
        timeout_seconds=timeout,
        poll_interval_seconds=5.0,
        opener=fake,
        sleep=sleep,
        monotonic=lambda: clock[0],
    )


class ActionsMutationGatewayTests(unittest.TestCase):
    def test_successful_run_reads_committed_idempotency_record(self) -> None:
        fake = _FakeActions()
        session = AgentSession(
            _gateway(fake), task="owner/repo#1", role=Role.IMPLEMENTER, worker_id="w1"
        )

        session.claim(idempotency_key="k-claim")
        session.acknowledge(idempotency_key="k-ack")
        session.release(idempotency_key="k-release")

        dispatches = [r for r in fake.requests if r[1].endswith("/dispatches")]
        self.assertEqual(3, len(dispatches))
        self.assertEqual("main", dispatches[0][2]["ref"])
        self.assertTrue(dispatches[0][2]["return_run_details"])
        self.assertEqual("claim", dispatches[0][2]["inputs"]["operation"])
        self.assertEqual({}, dict(parse_issue_body(fake.store.body).claims))

    def _exact_claim(self, fake, gateway=None):
        return (gateway if gateway is not None else _gateway(fake)).mutate(
            operation=GENERATION_BOUND_CLAIM,
            payload={"task": "owner/repo#1", "role": "implementer",
                     "worker_id": "w1", "base_sha": "a" * 40,
                     "expected_previous_generation": 0},
            idempotency_key="exact:claim",
        )

    def _recover_exact_claim(self, gateway, *, run_id=101, payload=None,
                             key="exact:claim"):
        if payload is None:
            payload = {"task": "owner/repo#1", "role": "implementer",
                       "worker_id": "w1", "base_sha": "a" * 40,
                       "expected_previous_generation": 0}
        return gateway.observe_generation_bound_claim(
            payload=payload, idempotency_key=key, run_id=run_id,
        )

    def _recover_lifecycle(self, gateway):
        return gateway.observe_generation_bound_claim(
            payload={"task": "owner/repo#1", "role": "implementer",
                     "worker_id": "w1", "base_sha": "a" * 40,
                     "expected_previous_generation": 0},
            idempotency_key="exact:claim", lifecycle_keys=("exact:ack", "exact:release"),
        ).lifecycle

    def test_lifecycle_uses_one_snapshot_and_distinguishes_retained_records(self):
        fake = _FakeActions(pending_polls=0)
        gateway = _gateway(fake)
        original = self._exact_claim(fake, gateway)
        payload = {"claim_id": original.claim_id, "generation": original.generation}
        fake.requests.clear()
        for operation, key, expected_state, expected_ack, expected_release in (
            (None, None, "CLAIMED", "NOT_OBSERVED", "NOT_OBSERVED"),
            ("acknowledge", "exact:ack", "RUNNING", "MATCHED_RETAINED_RECORD", "NOT_OBSERVED"),
            ("release", "exact:release", None, "MATCHED_RETAINED_RECORD", "MATCHED_RETAINED_RECORD"),
        ):
            if operation:
                apply_mutation(fake.store, operation=operation, payload=payload,
                               idempotency_key=key, now=NOW)
            before, reads = fake.store.body, fake.state_reads
            observed = self._recover_lifecycle(gateway)
            self.assertEqual(1, fake.state_reads - reads)
            self.assertEqual(expected_state, observed.observed_claim_state)
            self.assertEqual(expected_ack, observed.acknowledge_record_status)
            self.assertEqual(expected_release, observed.release_record_status)
            self.assertEqual(1, observed.observed_boundary_generation)
            self.assertEqual(expected_state is None, observed.observed_lease_until is None)
            self.assertTrue(observed.non_authorizing)
            self.assertEqual(before, fake.store.body)
        # A newer generation must not be misidentified as this historical one.
        apply_mutation(fake.store, operation="claim",
                       payload={"task": "owner/repo#1", "role": "implementer", "worker_id": "new"},
                       idempotency_key="new:claim", now=NOW)
        state = parse_issue_body(fake.store.body)
        records = dict(state.idempotency)
        del records["exact:ack"]
        fake.store.body = render_issue_body("# state", state.with_maps(idempotency=records))
        observed = self._recover_lifecycle(gateway)
        self.assertEqual(2, observed.observed_boundary_generation)
        self.assertIsNone(observed.observed_claim_state)
        self.assertEqual("NOT_OBSERVED", observed.acknowledge_record_status)
        self.assertEqual("MATCHED_RETAINED_RECORD", observed.release_record_status)
        self.assertEqual([], fake.requests)

    def test_lifecycle_rejects_corrupt_retained_followup_and_current_claim(self):
        fake = _FakeActions(pending_polls=0)
        gateway = _gateway(fake)
        original = self._exact_claim(fake, gateway)
        payload = {"claim_id": original.claim_id, "generation": original.generation}
        apply_mutation(fake.store, operation="acknowledge", payload=payload,
                       idempotency_key="exact:ack", now=NOW)
        state = parse_issue_body(fake.store.body)
        ack = state.idempotency["exact:ack"]
        claim = state.claims[original.claim_id]
        fake.requests.clear()
        for record in (replace(ack, fingerprint="x"), replace(ack, generation=True),
                       replace(ack, claim_id="wrong"),
                       replace(ack, events=state.idempotency["exact:claim"].events)):
            records = dict(state.idempotency, **{"exact:ack": record})
            fake.store.body = render_issue_body("# state", state.with_maps(idempotency=records))
            before = fake.store.body
            with self.subTest(record=record), self.assertRaises(MutationOutcomeUnknown):
                self._recover_lifecycle(gateway)
            self.assertEqual(before, fake.store.body)
        for changed in (replace(claim, worker_id="other"),
                        replace(claim, base_sha="b"*40)):
            fake.store.body = render_issue_body("# state", state.with_maps(
                claims={original.claim_id: changed}))
            before = fake.store.body
            with self.subTest(changed=changed), self.assertRaises(MutationOutcomeUnknown):
                self._recover_lifecycle(gateway)
            self.assertEqual(before, fake.store.body)
        fake.store.body = render_issue_body("# state", state)
        apply_mutation(fake.store, operation="release", payload=payload,
                       idempotency_key="exact:release", now=NOW)
        state = parse_issue_body(fake.store.body)
        release = state.idempotency["exact:release"]
        for record in (replace(release, fingerprint="x"), replace(release, events=()),
                       replace(release, events=(replace(release.events[0], generation=True),))):
            records = dict(state.idempotency, **{"exact:release": record})
            fake.store.body = render_issue_body("# state", state.with_maps(idempotency=records))
            with self.subTest(record=record), self.assertRaises(MutationOutcomeUnknown):
                self._recover_lifecycle(gateway)
        self.assertEqual([], fake.requests)

    def test_recovery_observes_historical_record_even_after_release(self):
        fake = _FakeActions(pending_polls=0)
        gateway = _gateway(fake)
        original = self._exact_claim(fake, gateway)
        # The original claim has already ended. The historical record and
        # notice are still meaningful, but cannot authorize renewed work.
        apply_mutation(fake.store, operation="release",
                       payload={"claim_id": original.claim_id, "generation": original.generation},
                       idempotency_key="fixture:release", now=NOW)
        before = fake.store.body
        fake.requests.clear()
        observed = self._recover_exact_claim(gateway)
        self.assertEqual(original.claim_id, observed.record_claim_id)
        self.assertEqual(1, observed.record_generation)
        self.assertEqual(101, observed.observed_run_id)
        self.assertIs(observed.run_replayed, False)
        self.assertIs(observed.non_authorizing, True)
        self.assertEqual({}, parse_issue_body(before).claims)
        self.assertEqual(before, fake.store.body)
        self.assertEqual(["GET", "GET", "GET"], [r[0] for r in fake.requests])

    def test_recovery_without_run_id_never_searches_or_dispatches(self):
        fake = _FakeActions(pending_polls=0)
        gateway = _gateway(fake)
        original = self._exact_claim(fake, gateway)
        fake.requests.clear()
        gateway.last_run_id = 99
        before = fake.store.body
        observed = self._recover_exact_claim(gateway, run_id=None)
        self.assertEqual(original.claim_id, observed.record_claim_id)
        self.assertIsNone(observed.observed_run_id)
        self.assertIsNone(observed.run_replayed)
        self.assertIs(observed.non_authorizing, True)
        self.assertEqual([], fake.requests)
        self.assertEqual(99, gateway.last_run_id)
        self.assertEqual(before, fake.store.body)

    def test_recovery_refuses_wrong_original_and_missing_or_corrupt_record(self):
        fake = _FakeActions(pending_polls=0)
        gateway = _gateway(fake)
        self._exact_claim(fake, gateway)
        before = fake.store.body
        state = parse_issue_body(before)
        record = state.idempotency["exact:claim"]
        payload = {"task": "owner/repo#1", "role": "implementer",
                   "worker_id": "w1", "base_sha": "a" * 40,
                   "expected_previous_generation": 0}
        fake.requests.clear()
        for override in ({"worker_id": "different"}, {"base_sha": "b"*40},
                         {"conflict_keys": ["different"]},
                         {"expected_previous_generation": 1}):
            with self.subTest(override=override), self.assertRaises(MutationOutcomeUnknown):
                self._recover_exact_claim(gateway, run_id=None,
                                          payload=dict(payload, **override))
        with self.assertRaises(MutationOutcomeUnknown):
            self._recover_exact_claim(gateway, run_id=None, key="wrong")
        for records in ({},
                        {"exact:claim": replace(record, generation=True)},
                        {"exact:claim": replace(record, events=())},
                        {"exact:claim": replace(record, events=(
                            replace(record.events[0], generation=True),))},
                        {"exact:claim": replace(record, events=(
                            replace(record.events[0], task="owner/repo#2"),))}):
            fake.store.body = render_issue_body("# state", state.with_maps(idempotency=records))
            unchanged = fake.store.body
            with self.subTest(records=records), self.assertRaises(MutationOutcomeUnknown):
                self._recover_exact_claim(gateway, run_id=None)
            self.assertEqual(unchanged, fake.store.body)
        self.assertEqual([], fake.requests)

    def test_recovery_refuses_failed_run_missing_notice_or_unreadable_snapshot(self):
        for mode in ("failure", "cancelled", "attempt", "notice", "transport", "snapshot"):
            with self.subTest(mode=mode):
                fake = _FakeActions(pending_polls=0)
                gateway = _gateway(fake)
                self._exact_claim(fake, gateway)
                if mode in ("failure", "cancelled"):
                    fake.conclusion = mode
                elif mode == "attempt":
                    fake.run_attempt = 2
                elif mode == "notice":
                    fake.replay_annotations = []
                elif mode == "transport":
                    fake.raw_state_error = TimeoutError()
                elif mode == "snapshot":
                    fake.store.body = "# state without persisted snapshot"
                before = fake.store.body
                fake.requests.clear()
                with self.assertRaises(MutationOutcomeUnknown):
                    self._recover_exact_claim(gateway)
                self.assertEqual(before, fake.store.body)
                self.assertTrue(all(r[0] == "GET" for r in fake.requests))

    def test_generation_bound_client_rejects_legacy_operation_before_dispatch(self):
        fake = _FakeActions()
        with self.assertRaises(ValueError):
            _gateway(fake).mutate(operation="claim",
                                  payload={"expected_previous_generation": 0},
                                  idempotency_key="bad")
        self.assertEqual([], fake.requests)

    def test_generation_bound_validator_rejects_nonimplementer_before_dispatch(self):
        fake = _FakeActions()
        payload = {"task": "owner/repo#1", "role": "reviewer", "worker_id": "w1",
                   "base_sha": "a" * 40, "expected_previous_generation": 0}
        with self.assertRaises(ValueError):
            validate_generation_bound_operation(GENERATION_BOUND_CLAIM, payload)
        with self.assertRaises(ValueError):
            _gateway(fake).mutate(operation=GENERATION_BOUND_CLAIM,
                                  payload=payload, idempotency_key="bad")
        self.assertEqual([], fake.requests)

    def test_exact_claim_rejects_legacy_coerced_snapshot_readback(self):
        fake = _FakeActions()
        read_body = fake.load_body

        def legacy_readback():
            # The commit and notice are genuine; only the observation is
            # malformed in a way the legacy decoder would coerce to integer 1.
            body = read_body()
            old = '"owner/repo#1|implementer": 1'
            self.assertIn(old, body)
            malformed = body.replace(old, '"owner/repo#1|implementer": "1"')
            self.assertEqual(parse_issue_body(body), parse_issue_body(malformed))
            return malformed

        fake.load_body = legacy_readback
        with self.assertRaises(MutationOutcomeUnknown):
            self._exact_claim(fake)
        self.assertIn("exact:claim", parse_issue_body(fake.store.body).idempotency)
        self.assertEqual(1, sum(r[0] == "POST" for r in fake.requests))

    def test_exact_claim_lost_dispatch_response_is_unknown_after_commit(self):
        for error in (TimeoutError(), ConnectionResetError(), IncompleteRead(b"partial"),
                      URLError("unavailable"),
                      HTTPError(f"{REPO}/dispatches", 502, "test", {}, None)):
            with self.subTest(error=type(error).__name__):
                class LostResponse(_FakeActions):
                    def __call__(self, request, timeout):
                        response = super().__call__(request, timeout)
                        if request.get_method() == "POST":
                            raise error
                        return response

                fake = LostResponse()
                gateway = _gateway(fake)
                gateway.last_run_id = 99  # prior attempt, not this one
                with self.assertRaisesRegex(MutationOutcomeUnknown, "dispatch outcome unknown"):
                    self._exact_claim(fake, gateway)
                self.assertIsNone(gateway.last_run_id)
                self.assertIn("exact:claim", parse_issue_body(fake.store.body).idempotency)
                self.assertEqual(["POST"], [r[0] for r in fake.requests])

    def test_exact_claim_missing_run_id_does_not_reuse_prior_id(self):
        fake = _FakeActions(run_id=None)
        gateway = _gateway(fake)
        gateway.last_run_id = 99
        with self.assertRaises(MutationOutcomeUnknown):
            self._exact_claim(fake, gateway)
        self.assertIsNone(gateway.last_run_id)
        self.assertIn("exact:claim", parse_issue_body(fake.store.body).idempotency)
        self.assertEqual(["POST"], [r[0] for r in fake.requests])

    def test_exact_claim_failed_run_and_evicted_record_are_unknown(self):
        for conclusion in ("failure", "cancelled", "unknown"):
            with self.subTest(conclusion=conclusion):
                class FailedAfterCommit(_FakeActions):
                    def __call__(self, request, timeout):
                        response = super().__call__(request, timeout)
                        if request.get_method() == "POST":
                            state = parse_issue_body(self.store.body)
                            assert "exact:claim" in state.idempotency
                            # Simulate lost bounded retry evidence after a
                            # successful save, with consumed generation retained.
                            self.store.body = render_issue_body(
                                self.store.body, state.with_maps(idempotency={}),
                            )
                            self.conclusion = conclusion
                        return response

                fake = FailedAfterCommit(pending_polls=0)
                gateway = _gateway(fake)
                with self.assertRaisesRegex(MutationOutcomeUnknown, "non-commit not proven"):
                    self._exact_claim(fake, gateway)
                self.assertEqual(101, gateway.last_run_id)
                state = parse_issue_body(fake.store.body)
                self.assertEqual(1, state.generations["owner/repo#1|implementer"])
                self.assertEqual(1, len(state.claims))
                self.assertNotIn("exact:claim", state.idempotency)
                self.assertEqual(1, sum(r[0] == "POST" for r in fake.requests))

    def test_exact_claim_no_record_and_generic_rejection_are_not_noncommit_proof(self):
        fake = _FakeActions(conclusion="failure", commit=False)
        fake.annotations = [{"title": REJECTION_ANNOTATION_TITLE,
                             "message": '{"error_class":"ClaimConflict","message":"fixture"}'}]
        with self.assertRaisesRegex(MutationOutcomeUnknown, "non-commit not proven"):
            self._exact_claim(fake)
        self.assertEqual(1, sum(r[0] == "POST" for r in fake.requests))
        self.assertFalse(parse_issue_body(fake.store.body).claims)

    def test_exact_claim_preserves_serialized_replayed_result(self):
        fake = _FakeActions()
        first = self._exact_claim(fake)
        self.assertIs(first.replayed, False)
        before = fake.store.body
        fake.run_id = 102
        retry = self._exact_claim(fake)
        self.assertIs(retry.replayed, True)
        self.assertEqual(retry.claim_id, first.claim_id)
        self.assertEqual(retry.generation, first.generation)
        self.assertEqual(fake.store.body, before)

    def test_exact_claim_accepts_consistent_optional_job_attempt(self):
        fake = _FakeActions()
        fake.replay_job_changes = {"run_attempt": 1}
        self.assertIs(self._exact_claim(fake).replayed, False)

    def test_exact_claim_ignores_unrelated_annotations(self):
        fake = _FakeActions()
        fake.other_annotations = [
            {"title": "unrelated-warning", "annotation_level": "warning", "message": "fixture"},
            {"title": "unrelated-notice", "annotation_level": "notice", "message": "fixture"},
        ]
        self.assertIs(self._exact_claim(fake).replayed, False)
        fake.run_id = 102
        self.assertIs(self._exact_claim(fake).replayed, True)

    def test_exact_claim_rejects_full_annotation_page(self):
        fake = _FakeActions()
        fake.other_annotations = [
            {"title": f"other-{i}", "annotation_level": "notice", "message": "fixture"}
            for i in range(99)
        ]
        with self.assertRaises(MutationOutcomeUnknown):
            self._exact_claim(fake)
        self.assertEqual(1, sum(r[0] == "POST" for r in fake.requests))

    def test_exact_claim_fails_closed_for_missing_or_wrong_run_evidence(self):
        for changes in (
            {"publish_replay_evidence": False},
            {"run_attempt": 2},
            {"run_attempt": True},
            {"replay_job_changes": {"run_id": 999}},
            {"replay_job_changes": {"run_attempt": 2}},
            {"replay_job_changes": {"run_attempt": True}},
            {"replay_job_changes": {"run_attempt": None}},
            {"replay_job_changes": {"name": "other"}},
            {"replay_job_changes": {"check_run_url": f"{REPO}/check-runs/999"}},
            {"replay_annotation_changes": {"message": "{}"}},
            {"replay_annotation_changes": {"annotation_level": "warning"}},
            {"duplicate_replay_annotation": True},
        ):
            with self.subTest(changes=changes):
                fake = _FakeActions()
                for name, value in changes.items():
                    setattr(fake, name, value)
                with self.assertRaises(MutationOutcomeUnknown):
                    self._exact_claim(fake)
                self.assertIn("exact:claim", parse_issue_body(fake.store.body).idempotency)
                self.assertEqual(1, sum(r[0] == "POST" for r in fake.requests))

    def test_exact_claim_evidence_must_match_key_and_claim_tuple(self):
        fake = _FakeActions()
        first = self._exact_claim(fake)
        for key, claim_id, generation in (
            ("other-key", first.claim_id, first.generation),
            ("exact:claim", "other-claim", first.generation),
            ("exact:claim", first.claim_id, first.generation + 1),
        ):
            with self.subTest(key=key, claim_id=claim_id, generation=generation):
                fake.replay_annotation_changes = {"message": claim_replay_evidence(
                    key, claim_id, generation, True,
                )}
                before = fake.store.body
                with self.assertRaises(MutationOutcomeUnknown):
                    self._exact_claim(fake)
                self.assertEqual(before, fake.store.body)

    def test_transient_run_404_after_dispatch_recovers_without_second_write(self) -> None:
        fake = _FakeActions()
        session = AgentSession(
            _gateway(fake), task="owner/repo#1", role=Role.IMPLEMENTER, worker_id="w1"
        )
        session.claim(idempotency_key="k-claim")
        session.acknowledge(idempotency_key="k-ack")
        fake.requests.clear()
        fake.run_errors = [404, 404]
        session.release(idempotency_key="k-release")
        state = parse_issue_body(fake.store.body)
        self.assertEqual({}, dict(state.claims))
        self.assertEqual("RELEASED", state.idempotency["k-release"].events[0].kind)
        self.assertEqual(1, sum(r[0] == "POST" for r in fake.requests))
        self.assertEqual(3, sum(r[0] == "GET" for r in fake.requests))

    def test_transient_state_read_404_recovers_without_second_write(self) -> None:
        fake = _FakeActions(pending_polls=0)
        fake.state_errors = [404]
        result = _gateway(fake).mutate(
            operation="claim",
            payload={"task": "owner/repo#1", "role": "implementer", "worker_id": "w1"},
            idempotency_key="k",
        )
        self.assertEqual(result.claim_id, result.state.idempotency["k"].claim_id)
        self.assertEqual(2, fake.state_reads)
        self.assertEqual(1, sum(r[0] == "POST" for r in fake.requests))

    def test_persistent_read_404_is_unknown_even_if_record_exists(self) -> None:
        for phase in ("run", "state"):
            with self.subTest(phase=phase):
                fake = _FakeActions(pending_polls=0)
                if phase == "run":
                    fake.run_errors = [404] * 20
                else:
                    fake.state_errors = [404] * 20
                with self.assertRaises(MutationOutcomeUnknown):
                    _gateway(fake, timeout=10.0).mutate(
                        operation="claim",
                        payload={"task": "owner/repo#1", "role": "implementer", "worker_id": "w1"},
                        idempotency_key="k",
                    )
                self.assertIn("k", parse_issue_body(fake.store.body).idempotency)
                self.assertEqual(1, sum(r[0] == "POST" for r in fake.requests))
                self.assertLessEqual(len(fake.requests) + fake.state_reads, 5)

    def test_auth_failure_after_dispatch_is_unknown_without_retry(self) -> None:
        for phase in ("run", "state"):
            for code in (401, 403):
                with self.subTest(phase=phase, code=code):
                    fake = _FakeActions(pending_polls=0)
                    if phase == "run":
                        fake.run_errors = [code, 404]
                    else:
                        fake.state_errors = [code, 404]
                    with self.assertRaises(MutationOutcomeUnknown):
                        _gateway(fake).mutate(
                            operation="claim",
                            payload={"task": "owner/repo#1", "role": "implementer", "worker_id": "w1"},
                            idempotency_key="k",
                        )
                    self.assertEqual(1, sum(r[0] == "POST" for r in fake.requests))
                    self.assertEqual([404], fake.run_errors if phase == "run" else fake.state_errors)

    def test_post_dispatch_transport_errors_are_unknown_without_retry(self) -> None:
        for phase in ("run", "state"):
            for error in (TimeoutError(), ConnectionResetError(), IncompleteRead(b"partial"), URLError("unavailable")):
                with self.subTest(phase=phase, error=type(error).__name__):
                    fake = _FakeActions(pending_polls=0)
                    if phase == "run":
                        fake.raw_run_error = error
                    else:
                        fake.raw_state_error = error
                    with self.assertRaises(MutationOutcomeUnknown):
                        _gateway(fake).mutate(
                            operation="claim",
                            payload={"task": "owner/repo#1", "role": "implementer", "worker_id": "w1"},
                            idempotency_key="k",
                        )
                    self.assertIn("k", parse_issue_body(fake.store.body).idempotency)
                    self.assertEqual(1, sum(r[0] == "POST" for r in fake.requests))
                    self.assertEqual(1, sum(r[0] == "GET" for r in fake.requests))
                    self.assertEqual(int(phase == "state"), fake.state_reads)

    def test_release_record_must_prove_release_even_with_matching_tuple(self) -> None:
        fake = _FakeActions(pending_polls=0)
        session = AgentSession(
            _gateway(fake), task="owner/repo#1", role=Role.IMPLEMENTER, worker_id="w1"
        )
        session.claim(idempotency_key="k-claim")
        state = parse_issue_body(fake.store.body)
        records = dict(state.idempotency)
        records["k-release"] = records["k-claim"]
        fake.store.body = render_issue_body(fake.store.body, state.with_maps(idempotency=records))
        fake.commit = False
        with self.assertRaisesRegex(MutationOutcomeUnknown, "did not prove release"):
            _gateway(fake).mutate(
                operation="release",
                payload={"claim_id": session.claim_id, "generation": session.generation},
                idempotency_key="k-release",
            )

    def test_nonrelease_record_must_match_requested_tuple(self) -> None:
        fake = _FakeActions(pending_polls=0)
        session = AgentSession(
            _gateway(fake), task="owner/repo#1", role=Role.IMPLEMENTER, worker_id="w1"
        )
        session.claim(idempotency_key="k-claim")
        state = parse_issue_body(fake.store.body)
        records = dict(state.idempotency)
        records["k-ack"] = records["k-claim"]
        fake.store.body = render_issue_body(fake.store.body, state.with_maps(idempotency=records))
        fake.commit = False
        with self.assertRaisesRegex(MutationOutcomeUnknown, "requested claim authority"):
            _gateway(fake).mutate(
                operation="acknowledge",
                payload={"claim_id": session.claim_id, "generation": session.generation + 1},
                idempotency_key="k-ack",
            )

    def test_mismatched_record_is_unknown(self) -> None:
        fake = _FakeActions(pending_polls=0)
        session = AgentSession(
            _gateway(fake), task="owner/repo#1", role=Role.IMPLEMENTER, worker_id="w1"
        )
        session.claim(idempotency_key="k-claim")
        session.acknowledge(idempotency_key="k-ack")
        original_body = fake.store.body
        # A successful run with a snapshot that contains the wrong key/tuple
        # must not be interpreted as a successful release.
        state = parse_issue_body(original_body)
        records = dict(state.idempotency)
        records["k-release"] = records["k-claim"]
        fake.store.body = render_issue_body(original_body, state.with_maps(idempotency=records))
        fake.commit = False
        fake.requests.clear()
        with self.assertRaises(MutationOutcomeUnknown):
            _gateway(fake).mutate(
                operation="release",
                payload={"claim_id": session.claim_id, "generation": session.generation + 1},
                idempotency_key="k-release",
            )
        self.assertEqual(1, sum(r[0] == "POST" for r in fake.requests))

    def test_invalid_state_authority_is_unknown_without_retry(self) -> None:
        fake = _FakeActions(pending_polls=0)
        gateway = _gateway(fake)
        reads = []
        def bad_state():
            reads.append(1)
            raise StateStoreError("authority mismatch")
        gateway._state_reader = bad_state
        with self.assertRaises(MutationOutcomeUnknown):
            gateway.mutate(
                operation="claim",
                payload={"task": "owner/repo#1", "role": "implementer", "worker_id": "w1"},
                idempotency_key="k",
            )
        self.assertEqual(1, len(reads))
        self.assertEqual(1, sum(r[0] == "POST" for r in fake.requests))

    def test_failed_run_is_rejection_not_success(self) -> None:
        fake = _FakeActions(conclusion="failure", commit=False)
        with self.assertRaises(MutationRunRejected) as ctx:
            _gateway(fake).mutate(
                operation="claim",
                payload={"task": "owner/repo#1", "role": "implementer", "worker_id": "w1"},
                idempotency_key="k",
            )
        self.assertIsInstance(ctx.exception, CoordinationError)

    def test_cancelled_run_is_rejection(self) -> None:
        fake = _FakeActions(conclusion="cancelled", commit=False)
        with self.assertRaisesRegex(MutationRunRejected, "cancelled"):
            _gateway(fake).mutate(operation="claim", payload={}, idempotency_key="k")

    def test_conflicting_claim_surfaces_as_coordination_rejection(self) -> None:
        fake = _FakeActions()
        winner = AgentSession(
            _gateway(fake), task="owner/repo#1", role=Role.IMPLEMENTER, worker_id="w1"
        )
        winner.claim(idempotency_key="k-winner")
        loser = AgentSession(
            _gateway(fake), task="owner/repo#1", role=Role.IMPLEMENTER, worker_id="w2"
        )
        with self.assertRaises(CoordinationError):
            loser.claim(idempotency_key="k-loser")

    def test_timeout_is_ambiguous_not_rejection(self) -> None:
        fake = _FakeActions(pending_polls=10_000)
        with self.assertRaises(MutationOutcomeUnknown) as ctx:
            _gateway(fake, timeout=30.0).mutate(
                operation="claim",
                payload={"task": "owner/repo#1", "role": "implementer", "worker_id": "w1"},
                idempotency_key="k",
            )
        self.assertNotIsInstance(ctx.exception, CoordinationError)

    def test_success_without_committed_record_is_ambiguous(self) -> None:
        fake = _FakeActions(commit=False)
        with self.assertRaisesRegex(MutationOutcomeUnknown, "no idempotency record"):
            _gateway(fake).mutate(operation="claim", payload={}, idempotency_key="k")

    def test_missing_run_id_is_ambiguous(self) -> None:
        fake = _FakeActions(run_id=None, commit=False)
        with self.assertRaisesRegex(MutationOutcomeUnknown, "run id"):
            _gateway(fake).mutate(operation="claim", payload={}, idempotency_key="k")

    def test_failed_run_surfaces_typed_rejection_from_annotation(self) -> None:
        fake = _FakeActions(conclusion="failure", commit=False)
        line = rejection_annotation(ClaimConflict("task already claimed"))
        title, _, encoded = line.removeprefix("::error ").partition("::")
        self.assertEqual(f"title={REJECTION_ANNOTATION_TITLE}", title)
        fake.annotations = [
            {"title": "other", "message": "noise"},
            {"title": REJECTION_ANNOTATION_TITLE, "message": encoded},
        ]
        with self.assertRaises(MutationRunRejected) as ctx:
            _gateway(fake).mutate(operation="claim", payload={}, idempotency_key="k")
        self.assertEqual("ClaimConflict", ctx.exception.error_class)
        self.assertIn("task already claimed", str(ctx.exception))

    def test_unreadable_rejection_reason_is_still_a_rejection(self) -> None:
        for setup in ("no-annotation", "jobs-error", "bad-json"):
            with self.subTest(setup=setup):
                fake = _FakeActions(conclusion="failure", commit=False)
                if setup == "jobs-error":
                    fake.jobs_error = True
                if setup == "bad-json":
                    fake.annotations = [
                        {"title": REJECTION_ANNOTATION_TITLE, "message": "{not json"}
                    ]
                with self.assertRaises(MutationRunRejected) as ctx:
                    _gateway(fake).mutate(operation="claim", payload={}, idempotency_key="k")
                self.assertIsNone(ctx.exception.error_class)

    def test_rejection_annotation_escapes_newlines_and_percent(self) -> None:
        line = rejection_annotation(ValueError("100%\nsecond line"))
        self.assertNotIn("\n", line)
        self.assertIn("%25", line)
        self.assertTrue(line.startswith(f"::error title={REJECTION_ANNOTATION_TITLE}::"))

    def test_constructor_validates_inputs(self) -> None:
        with self.assertRaises(ValueError):
            ActionsMutationGateway(token="", repository="o/r", state_reader=lambda: "")
        with self.assertRaises(ValueError):
            ActionsMutationGateway(token="t", repository="bad", state_reader=lambda: "")


if __name__ == "__main__":
    unittest.main()
