from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone

from execution_coordinator.engine import claim, release, wait
from execution_coordinator.model import CoordinatorState, MAX_IDEMPOTENCY_RECORDS, Role, WaitReason
from execution_coordinator.snapshot import (
    BEGIN_MARKER,
    END_MARKER,
    SnapshotError,
    parse_issue_body,
    render_issue_body,
    state_to_data,
)


UTC = timezone.utc
T0 = datetime(2026, 9, 27, 1, 0, tzinfo=UTC)


def generation_as_string(body: str, boundary: str) -> str:
    """Corrupt only a persisted generation's type, independent of JSON whitespace."""
    start = body.index(BEGIN_MARKER) + len(BEGIN_MARKER)
    end = body.index(END_MARKER, start)
    data = json.loads(body[start:end])
    value = data["generations"][boundary]
    if type(value) is not int:
        raise AssertionError("fixture must contain an integer generation")
    data["generations"][boundary] = str(value)
    return (body[:start] + "\n" + json.dumps(data, ensure_ascii=False)
            + "\n" + body[end:])


class SnapshotCodecTests(unittest.TestCase):
    def _state(self) -> CoordinatorState:
        claimed = claim(
            CoordinatorState.empty(),
            task="kinoko34077/example#1",
            role=Role.IMPLEMENTER,
            worker_id="worker-a",
            conflict_keys=("component:example:parser",),
            now=T0,
            idempotency_key="claim-1",
            base_sha="abc123",
            branch="work/example",
        )
        return wait(
            claimed.state,
            claim_id=claimed.claim_id,
            generation=claimed.generation,
            reason=WaitReason.CI,
            evidence_ref="example#2/checks",
            now=T0,
            idempotency_key="wait-1",
        ).state

    def _payload(self) -> dict[str, object]:
        rendered = render_issue_body("header\n", self._state())
        payload_text = rendered.split(BEGIN_MARKER, 1)[1].split(END_MARKER, 1)[0].strip()
        return json.loads(payload_text)

    def _body(self, payload: dict[str, object]) -> str:
        return f"human\n{BEGIN_MARKER}\n{json.dumps(payload)}\n{END_MARKER}\n"

    def _two_claim_payload(
        self,
        *,
        second_task: str,
        second_role: Role,
        second_worker: str,
        second_conflict_key: str,
    ) -> dict[str, object]:
        first = claim(
            CoordinatorState.empty(),
            task="kinoko34077/example#1",
            role=Role.IMPLEMENTER,
            worker_id="worker-a",
            conflict_keys=("component:example:parser",),
            now=T0,
            idempotency_key="claim-first",
        )
        second = claim(
            first.state,
            task=second_task,
            role=second_role,
            worker_id=second_worker,
            conflict_keys=(second_conflict_key,),
            now=T0,
            idempotency_key="claim-second",
        )
        rendered = render_issue_body("header\n", second.state)
        payload_text = rendered.split(BEGIN_MARKER, 1)[1].split(END_MARKER, 1)[0].strip()
        return json.loads(payload_text)

    def test_absent_marker_initializes_empty_state(self) -> None:
        body = "# Execution Coordination State\n\nHuman-readable warning only.\n"
        state = parse_issue_body(body)
        self.assertEqual(CoordinatorState.empty(), state)

    def test_persisted_read_distinguishes_explicit_empty_from_missing(self) -> None:
        with self.assertRaisesRegex(SnapshotError, "marker pair"):
            parse_issue_body("human only", require_persisted_snapshot=True)
        state = parse_issue_body(
            render_issue_body("human", CoordinatorState.empty()),
            require_persisted_snapshot=True,
        )
        self.assertEqual(state, CoordinatorState.empty())
        self.assertEqual(parse_issue_body("human only"), CoordinatorState.empty())

    def test_persisted_read_rejects_ambiguous_generation_types(self) -> None:
        for invalid in (True, False, "1", 1.0, 1.9, -1, None):
            with self.subTest(invalid=invalid):
                payload = self._payload()
                payload["generations"]["other/task#2|implementer"] = invalid
                with self.assertRaises(SnapshotError):
                    parse_issue_body(self._body(payload), require_persisted_snapshot=True)
        # Legacy coercion remains intentional for existing callers only.
        payload = self._payload()
        key = next(iter(payload["generations"]))
        payload["generations"][key] = "1"
        self.assertEqual(parse_issue_body(self._body(payload)).generations[key], 1)

    def test_persisted_read_rejects_claim_generation_coercion(self) -> None:
        for invalid in (True, "1", 1.0, 1.9, 0, -1, None):
            with self.subTest(invalid=invalid):
                payload = self._payload()
                next(iter(payload["claims"].values()))["generation"] = invalid
                with self.assertRaises(SnapshotError):
                    parse_issue_body(self._body(payload), require_persisted_snapshot=True)

    def test_persisted_read_rejects_duplicate_keys_and_nonfinite_constants(self) -> None:
        for payload in (
            '{"schema_version":1,"claims":{},"generations":{},"generations":{},"idempotency":{}}',
            '{"schema_version":1,"claims":{},"generations":{"task|implementer":2,"task|implementer":0},"idempotency":{}}',
            '{"schema_version":1,"claims":{},"generations":{"task|implementer":NaN},"idempotency":{}}',
            '{"schema_version":true,"claims":{},"generations":{},"idempotency":{}}',
        ):
            with self.subTest(payload=payload), self.assertRaises(SnapshotError):
                parse_issue_body(
                    f"{BEGIN_MARKER}\n{payload}\n{END_MARKER}",
                    require_persisted_snapshot=True,
                )

    def test_persisted_read_preserves_real_snapshot_and_legacy_boundary_names(self) -> None:
        expected = self._state()
        expected.generations["owner/repo#historical-smoke|implementer"] = 4
        actual = parse_issue_body(
            render_issue_body("header", expected), require_persisted_snapshot=True,
        )
        self.assertEqual(actual, expected)

    def test_render_preserves_human_text_and_round_trips_deterministically(self) -> None:
        prefix = "# Execution Coordination State\n\nDo not edit the machine snapshot manually.\n"
        state = self._state()
        first = render_issue_body(prefix, state)
        second = render_issue_body(first, state)

        self.assertEqual(first, second)
        self.assertTrue(first.startswith(prefix))
        self.assertEqual(1, first.count(BEGIN_MARKER))
        self.assertEqual(1, first.count(END_MARKER))
        self.assertEqual(state, parse_issue_body(first))

    def test_compact_snapshot_preserves_full_retention_and_legacy_format(self) -> None:
        # Saturate the real engine's retained-record budget without involving
        # GitHub, including Unicode, escapes and literal spaces in values.
        state = self._state()
        for i in range((MAX_IDEMPOTENCY_RECORDS - len(state.idempotency) - 2) // 2):
            acquired = claim(
                state, task=f"owner/repo#{i + 10}", role=Role.IMPLEMENTER,
                worker_id="worker fixture", conflict_keys=(), now=T0, base_sha="a" * 40,
                idempotency_key=f"claim-{i:03d}",
            )
            state = release(
                acquired.state, claim_id=acquired.claim_id,
                generation=acquired.generation, now=T0,
                idempotency_key=f"release-{i:03d}",
            ).state
        acquired = claim(
            state, task="owner/repo#999", role=Role.IMPLEMENTER,
            worker_id='worker 日本語 "fixture"', conflict_keys=("path:空 白",),
            base_sha="b" * 40, branch="work/日本語",
            now=T0, idempotency_key="last-claim",
        )
        state = wait(
            acquired.state, claim_id=acquired.claim_id,
            generation=acquired.generation, reason=WaitReason.CI,
            evidence_ref='fixture "with spaces" \\ path 日本語',
            now=T0, idempotency_key="last-wait",
        ).state
        self.assertEqual(MAX_IDEMPOTENCY_RECORDS, len(state.idempotency))
        data = state_to_data(state)
        prefix, suffix = "# Human header\n\n", "\n\nHuman suffix\n"
        legacy = (f"{prefix}{BEGIN_MARKER}\n"
                  + json.dumps(data, ensure_ascii=False, indent=2)
                  + f"\n{END_MARKER}{suffix}")
        compact = render_issue_body(legacy, state)
        self.assertEqual(
            prefix + BEGIN_MARKER + "\n"
            + json.dumps(data, ensure_ascii=False, separators=(",", ":"))
            + "\n" + END_MARKER + suffix, compact,
        )
        self.assertLess(len(compact.encode("utf-8")), len(legacy.encode("utf-8")))
        for strict in (False, True):
            for body in (legacy, compact):
                observed = parse_issue_body(body, require_persisted_snapshot=strict)
                self.assertEqual(state_to_data(observed), data)
                self.assertEqual(tuple(observed.idempotency), tuple(state.idempotency))
                self.assertEqual(render_issue_body(compact, observed), compact)
                # The next transition must evict exactly the same key.
                next_state = claim(
                    observed, task="owner/repo#1000", role=Role.IMPLEMENTER,
                    worker_id="new-worker", conflict_keys=(), now=T0,
                    idempotency_key="next-claim",
                ).state
                self.assertEqual(MAX_IDEMPOTENCY_RECORDS, len(next_state.idempotency))
                self.assertNotIn("wait-1", next_state.idempotency)
                self.assertEqual(
                    tuple(next_state.idempotency),
                    tuple(key for key in state.idempotency if key != "wait-1") + ("next-claim",),
                )

    def test_serialized_timestamps_are_utc_z_only(self) -> None:
        payload = self._payload()
        only_claim = next(iter(payload["claims"].values()))

        self.assertTrue(only_claim["claimed_at"].endswith("Z"))
        self.assertNotIn("+00:00", only_claim["claimed_at"])
        self.assertTrue(only_claim["lease_until"].endswith("Z"))

    def test_malformed_json_fails_closed(self) -> None:
        body = f"human\n{BEGIN_MARKER}\n{{not-json}}\n{END_MARKER}\n"
        with self.assertRaises(SnapshotError):
            parse_issue_body(body)

    def test_unsupported_schema_version_fails_closed(self) -> None:
        body = (
            f"human\n{BEGIN_MARKER}\n"
            '{"schema_version":2,"claims":{},"generations":{},"idempotency":{}}\n'
            f"{END_MARKER}\n"
        )
        with self.assertRaises(SnapshotError):
            parse_issue_body(body)

    def test_duplicate_marker_pairs_fail_closed(self) -> None:
        payload = '{"schema_version":1,"claims":{},"generations":{},"idempotency":{}}'
        body = (
            f"{BEGIN_MARKER}\n{payload}\n{END_MARKER}\n"
            f"{BEGIN_MARKER}\n{payload}\n{END_MARKER}\n"
        )
        with self.assertRaises(SnapshotError):
            parse_issue_body(body)
        with self.assertRaises(SnapshotError):
            render_issue_body(body, CoordinatorState.empty())

    def test_missing_single_end_marker_fails_closed(self) -> None:
        body = f"human\n{BEGIN_MARKER}\n{{}}\n"
        with self.assertRaises(SnapshotError):
            parse_issue_body(body)

    def test_active_claim_generation_must_match_generation_table(self) -> None:
        payload = self._payload()
        boundary = next(iter(payload["generations"]))
        payload["generations"][boundary] += 1
        with self.assertRaises(SnapshotError):
            parse_issue_body(self._body(payload))

    def test_duplicate_active_task_role_boundary_fails_closed(self) -> None:
        payload = self._payload()
        claim_id, claim_data = next(iter(payload["claims"].items()))
        duplicate = dict(claim_data)
        duplicate["claim_id"] = f"{claim_id}-duplicate"
        payload["claims"][duplicate["claim_id"]] = duplicate
        with self.assertRaises(SnapshotError):
            parse_issue_body(self._body(payload))

    def test_active_incompatible_conflict_keys_fail_closed(self) -> None:
        payload = self._two_claim_payload(
            second_task="kinoko34077/example#2",
            second_role=Role.IMPLEMENTER,
            second_worker="worker-b",
            second_conflict_key="component:example:renderer",
        )
        claims = list(payload["claims"].values())
        claims[1]["conflict_keys"] = list(claims[0]["conflict_keys"])
        with self.assertRaises(SnapshotError):
            parse_issue_body(self._body(payload))

    def test_same_worker_implementer_reviewer_overlap_fails_closed(self) -> None:
        payload = self._two_claim_payload(
            second_task="kinoko34077/example#1",
            second_role=Role.REVIEWER,
            second_worker="worker-b",
            second_conflict_key="component:example:review",
        )
        reviewer = next(
            claim_data
            for claim_data in payload["claims"].values()
            if claim_data["role"] == Role.REVIEWER.value
        )
        reviewer["worker_id"] = "worker-a"
        with self.assertRaises(SnapshotError):
            parse_issue_body(self._body(payload))

    def test_waiting_claim_requires_reason_and_evidence(self) -> None:
        payload = self._payload()
        claim_data = next(iter(payload["claims"].values()))
        claim_data["evidence_ref"] = None
        with self.assertRaises(SnapshotError):
            parse_issue_body(self._body(payload))

    def test_non_waiting_claim_must_not_carry_wait_metadata(self) -> None:
        payload = self._payload()
        claim_data = next(iter(payload["claims"].values()))
        claim_data["state"] = "RUNNING"
        with self.assertRaises(SnapshotError):
            parse_issue_body(self._body(payload))


if __name__ == "__main__":
    unittest.main()
