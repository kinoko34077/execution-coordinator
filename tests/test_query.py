from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import execution_coordinator.github_state as github_state
import execution_coordinator.query as query
from execution_coordinator.model import Claim, CoordinatorState, ExecutionState, Role, WaitReason
from execution_coordinator.query import get_state, main
from execution_coordinator.snapshot import SnapshotError, render_issue_body


NOW = datetime(2026, 9, 27, 4, 0, tzinfo=timezone.utc)


class RecordingStore:
    def __init__(self, body: str, *, read_error: Exception | None = None) -> None:
        self.body = body
        self.read_error = read_error
        self.load_calls = 0
        self.save_calls = 0
        self.comment_calls = 0

    def load_body(self) -> str:
        self.load_calls += 1
        if self.read_error is not None:
            raise self.read_error
        return self.body

    def save_body(self, body: str) -> None:
        self.save_calls += 1
        raise AssertionError("get_state must not write the system Issue")

    def add_comment(self, body: str) -> None:
        self.comment_calls += 1
        raise AssertionError("get_state must not append comments")


class MetadataRecordingStore(RecordingStore):
    def __init__(self, body: str, updated_at: str) -> None:
        super().__init__(body)
        self.updated_at = updated_at
        self.metadata_load_calls = 0

    def load_body_with_metadata(self):
        self.metadata_load_calls += 1
        metadata_type = getattr(github_state, "IssueBodyRead", None)
        if metadata_type is None:
            raise AssertionError("IssueBodyRead must exist")
        return metadata_type(body=self.body, updated_at=self.updated_at)


def _state_with_claim(*, state: ExecutionState) -> CoordinatorState:
    wait_reason = WaitReason.CI if state is ExecutionState.WAITING else None
    evidence_ref = "run:123" if state is ExecutionState.WAITING else None
    claim = Claim(
        claim_id="clm_query",
        generation=1,
        task="kinoko34077/example#1",
        role=Role.IMPLEMENTER,
        worker_id="worker-query",
        conflict_keys=("component:kinoko34077/example:core",),
        claimed_at=NOW,
        heartbeat_at=NOW,
        last_progress_at=NOW,
        lease_until=NOW + timedelta(minutes=15),
        state=state,
        wait_reason=wait_reason,
        evidence_ref=evidence_ref,
        base_sha="abc123",
        branch="work/example",
    )
    return CoordinatorState(
        claims={claim.claim_id: claim},
        generations={f"{claim.task}|{claim.role.value}": 1},
    )


class GetStateTests(unittest.TestCase):
    def test_empty_snapshot_is_returned_without_writes(self) -> None:
        store = RecordingStore(render_issue_body("", CoordinatorState.empty()))

        state = get_state(store)

        self.assertEqual(state.claims, {})
        self.assertEqual(store.load_calls, 1)
        self.assertEqual(store.save_calls, 0)
        self.assertEqual(store.comment_calls, 0)

    def test_active_claim_is_decoded(self) -> None:
        expected = _state_with_claim(state=ExecutionState.RUNNING)
        store = RecordingStore(render_issue_body("", expected))

        state = get_state(store)

        claim = state.claims["clm_query"]
        self.assertEqual(claim.state, ExecutionState.RUNNING)
        self.assertEqual(claim.generation, 1)
        self.assertEqual(claim.task, "kinoko34077/example#1")

    def test_waiting_claim_preserves_wait_evidence(self) -> None:
        expected = _state_with_claim(state=ExecutionState.WAITING)
        store = RecordingStore(render_issue_body("", expected))

        state = get_state(store)

        claim = state.claims["clm_query"]
        self.assertEqual(claim.state, ExecutionState.WAITING)
        self.assertEqual(claim.wait_reason, WaitReason.CI)
        self.assertEqual(claim.evidence_ref, "run:123")

    def test_metadata_query_result_returns_state_and_source_updated_at(self) -> None:
        get_state_result = getattr(query, "get_state_result", None)
        self.assertIsNotNone(get_state_result, "metadata-bearing get_state result must exist")
        expected = _state_with_claim(state=ExecutionState.RUNNING)
        store = MetadataRecordingStore(
            render_issue_body("", expected),
            "2026-09-27T12:00:00Z",
        )

        result = get_state_result(store)

        self.assertEqual(result.state, expected)
        self.assertEqual(result.source_updated_at, "2026-09-27T12:00:00Z")
        self.assertEqual(store.metadata_load_calls, 1)
        self.assertEqual(store.load_calls, 0)
        self.assertEqual(store.save_calls, 0)
        self.assertEqual(store.comment_calls, 0)

    def test_metadata_query_result_falls_back_for_legacy_reader(self) -> None:
        get_state_result = getattr(query, "get_state_result", None)
        self.assertIsNotNone(get_state_result, "metadata-bearing get_state result must exist")
        store = RecordingStore(render_issue_body("", CoordinatorState.empty()))

        result = get_state_result(store)

        self.assertEqual(result.state, CoordinatorState.empty())
        self.assertIsNone(result.source_updated_at)
        self.assertEqual(store.load_calls, 1)

    def test_persisted_metadata_read_rejects_missing_marker_and_fallback(self) -> None:
        for store in (
            MetadataRecordingStore("human only", "2026-09-27T12:00:00Z"),
            RecordingStore(render_issue_body("", CoordinatorState.empty())),
        ):
            with self.subTest(store=type(store).__name__):
                with self.assertRaises((SnapshotError, RuntimeError)):
                    query.get_state_result(store, require_persisted_snapshot=True)
                self.assertEqual(store.load_calls, 0)
                self.assertEqual(store.save_calls, 0)
                self.assertEqual(store.comment_calls, 0)

    def test_persisted_read_requires_valid_source_metadata(self) -> None:
        for timestamp in (None, "", "2026-09-27T12:00:00", "invalid"):
            with self.subTest(timestamp=timestamp):
                store = MetadataRecordingStore(
                    render_issue_body("", CoordinatorState.empty()), timestamp,
                )
                with self.assertRaises(github_state.GitHubApiError):
                    query.get_state_result(store, require_persisted_snapshot=True)
                self.assertEqual(store.metadata_load_calls, 1)
                self.assertEqual(store.save_calls, 0)

    def test_persisted_read_preserves_explicit_empty_and_generation(self) -> None:
        for expected in (CoordinatorState.empty(),
                         _state_with_claim(state=ExecutionState.RUNNING)):
            store = MetadataRecordingStore(
                render_issue_body("", expected), "2026-09-27T12:00:00Z",
            )
            result = query.get_state_result(store, require_persisted_snapshot=True)
            self.assertEqual(result.state, expected)
            self.assertEqual(result.source_updated_at, store.updated_at)
            self.assertEqual(store.metadata_load_calls, 1)
            self.assertEqual(store.load_calls, 0)
            self.assertEqual(store.save_calls, 0)
            self.assertEqual(store.comment_calls, 0)

    def test_malformed_snapshot_fails_closed_without_writes(self) -> None:
        store = RecordingStore(
            "<!-- EXECUTION_COORDINATOR_STATE_V1_BEGIN -->\n{bad json}\n"
            "<!-- EXECUTION_COORDINATOR_STATE_V1_END -->"
        )

        with self.assertRaises(SnapshotError):
            get_state(store)

        self.assertEqual(store.save_calls, 0)
        self.assertEqual(store.comment_calls, 0)

    def test_read_failure_is_propagated_without_writes(self) -> None:
        store = RecordingStore("", read_error=RuntimeError("read failed"))

        with self.assertRaisesRegex(RuntimeError, "read failed"):
            get_state(store)

        self.assertEqual(store.save_calls, 0)
        self.assertEqual(store.comment_calls, 0)

    def test_cli_prints_validated_state_json(self) -> None:
        store = RecordingStore(render_issue_body("", _state_with_claim(state=ExecutionState.RUNNING)))
        stdout = io.StringIO()

        with patch("execution_coordinator.query._build_store_from_env", return_value=store):
            with redirect_stdout(stdout):
                exit_code = main(["get_state"])

        self.assertEqual(exit_code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["claims"]["clm_query"]["state"], "RUNNING")
        self.assertIsNone(payload["source_updated_at"])
        self.assertEqual(store.save_calls, 0)
        self.assertEqual(store.comment_calls, 0)

    def test_cli_prints_source_updated_at_when_metadata_is_available(self) -> None:
        store = MetadataRecordingStore(
            render_issue_body("", _state_with_claim(state=ExecutionState.RUNNING)),
            "2026-09-27T12:00:00Z",
        )
        stdout = io.StringIO()

        with patch("execution_coordinator.query._build_store_from_env", return_value=store):
            with redirect_stdout(stdout):
                exit_code = main(["get_state"])

        self.assertEqual(exit_code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["source_updated_at"], "2026-09-27T12:00:00Z")
        self.assertEqual(payload["claims"]["clm_query"]["state"], "RUNNING")
        self.assertEqual(store.save_calls, 0)
        self.assertEqual(store.comment_calls, 0)


if __name__ == "__main__":
    unittest.main()
