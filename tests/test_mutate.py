from __future__ import annotations

import hashlib
import io
import json
import unittest
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import patch
from datetime import datetime, timedelta, timezone

from execution_coordinator.chat_authority import ChatOriginRejected
from execution_coordinator.github_state import GitHubApiError
from execution_coordinator.model import GENERATION_BOUND_CLAIM, CoordinatorState, ExecutionState
from execution_coordinator.mutate import (
    CLAIM_REPLAY_ANNOTATION_TITLE, apply_mutation, claim_replay_evidence, main,
)
from execution_coordinator.snapshot import parse_issue_body, render_issue_body


UTC = timezone.utc
T0 = datetime(2026, 9, 27, 2, 0, tzinfo=UTC)


class _FakeStore:
    def __init__(self, *, fail_save: bool = False) -> None:
        self.body = render_issue_body(
            "# Execution Coordination State\n\nRuntime snapshot.\n",
            CoordinatorState.empty(),
        )
        self.fail_save = fail_save
        self.comments: list[str] = []
        self.save_count = 0

    def load_body(self) -> str:
        return self.body

    def save_body(self, body: str) -> None:
        if self.fail_save:
            raise GitHubApiError("synthetic save failure")
        self.body = body
        self.save_count += 1

    def add_comment(self, body: str) -> None:
        self.comments.append(body)


class MutationTests(unittest.TestCase):
    def test_claim_saves_snapshot_and_emits_one_lifecycle_comment(self) -> None:
        store = _FakeStore()
        result = apply_mutation(
            store,
            operation="claim",
            payload={
                "task": "kinoko34077/example#1",
                "role": "implementer",
                "worker_id": "worker-a",
                "conflict_keys": ["component:example:parser"],
            },
            idempotency_key="claim-1",
            now=T0,
        )
        state = parse_issue_body(store.body)
        self.assertIn(result.claim_id, state.claims)
        self.assertEqual(1, store.save_count)
        self.assertEqual(1, len(store.comments))
        self.assertIn("CLAIMED", store.comments[0])
        self.assertNotIn("worker-a", store.comments[0])

    def test_claim_replay_evidence_wire_golden_value(self):
        expected = (
            '{"claim_id":"fixture-claim","generation":7,'
            '"key_sha256":"ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",'
            '"replayed":true}'
        )
        self.assertEqual(claim_replay_evidence("abc", "fixture-claim", 7, True), expected)
        self.assertEqual(claim_replay_evidence("abc", "fixture-claim", 7, False),
                         expected.replace("true", "false"))

    def test_cli_emits_bounded_replay_evidence_from_actual_serialized_result(self):
        store = _FakeStore()
        key = "fixture-private-key"
        payload = {"task": "owner/repo#1", "role": "implementer",
                   "worker_id": "worker-a", "base_sha": "a" * 40,
                   "expected_previous_generation": 0}
        args = ["--operation", GENERATION_BOUND_CLAIM, "--payload-json", json.dumps(payload),
                "--idempotency-key", key]
        prefix = f"::notice title={CLAIM_REPLAY_ANNOTATION_TITLE}::"
        with patch("execution_coordinator.mutate._build_store_from_env", return_value=store), \
                patch("execution_coordinator.chat_authority.authorize_internal_release_dispatch", return_value=79015263):
            for replayed in (False, True):
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(0, main(args))
                lines = output.getvalue().splitlines()
                evidence, = [line[len(prefix):] for line in lines if line.startswith(prefix)]
                record = parse_issue_body(store.body).idempotency[key]
                self.assertEqual(json.loads(evidence), {
                    "key_sha256": hashlib.sha256(key.encode()).hexdigest(),
                    "claim_id": record.claim_id, "generation": record.generation,
                    "replayed": replayed,
                })
                self.assertNotIn(key, evidence)
                self.assertNotIn(payload["worker_id"], evidence)
                self.assertIs(json.loads(lines[-1])["replayed"], replayed)
        self.assertEqual(1, len(store.comments))

    def test_cli_does_not_emit_replay_evidence_for_legacy_or_failed_mutation(self):
        prefix = f"::notice title={CLAIM_REPLAY_ANNOTATION_TITLE}::"
        for expected, fail_save, exit_code in ((None, False, 0), (0, True, 2)):
            store = _FakeStore(fail_save=fail_save)
            payload = {"task": "owner/repo#1", "role": "implementer",
                       "worker_id": "worker-a", "base_sha": "a" * 40}
            if expected is not None:
                payload["expected_previous_generation"] = expected
            with patch("execution_coordinator.mutate._build_store_from_env", return_value=store), \
                 patch("execution_coordinator.chat_authority.authorize_internal_release_dispatch", return_value=79015263), \
                 redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()):
                self.assertEqual(exit_code, main([
                    "--operation", GENERATION_BOUND_CLAIM if expected is not None else "claim",
                    "--payload-json", json.dumps(payload),
                    "--idempotency-key", "fixture",
                ]))
            self.assertNotIn(prefix, output.getvalue())

    def test_generation_bound_cli_rejects_untrusted_dispatch_before_store(self):
        payload = {"task": "owner/repo#1", "role": "implementer",
                   "worker_id": "worker-a", "base_sha": "a" * 40,
                   "expected_previous_generation": 0}
        with patch.dict("os.environ", {"GITHUB_ACTOR_ID": "999",
                                      "GITHUB_ACTOR": "untrusted", "DEVFLOW_PATH": "fixture"}), \
                patch("execution_coordinator.chat_authority.authorize_internal_release_dispatch",
                      side_effect=ChatOriginRejected("direct mutation requester is not allowlisted")) as auth, \
                patch("execution_coordinator.mutate._build_store_from_env") as store, \
                redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()):
            self.assertEqual(2, main([
                "--operation", GENERATION_BOUND_CLAIM, "--payload-json", json.dumps(payload),
                "--idempotency-key", "fixture",
            ]))
        auth.assert_called_once_with(actor_id="999", actor_login="untrusted", devflow_path="fixture")
        store.assert_not_called()
        self.assertNotIn(CLAIM_REPLAY_ANNOTATION_TITLE, output.getvalue())

    def test_renew_updates_snapshot_without_lifecycle_comment(self) -> None:
        store = _FakeStore()
        claimed = apply_mutation(
            store,
            operation="claim",
            payload={
                "task": "kinoko34077/example#1",
                "role": "implementer",
                "worker_id": "worker-a",
                "conflict_keys": [],
            },
            idempotency_key="claim-1",
            now=T0,
        )
        store.comments.clear()
        apply_mutation(
            store,
            operation="renew",
            payload={"claim_id": claimed.claim_id, "generation": claimed.generation},
            idempotency_key="renew-1",
            now=T0 + timedelta(minutes=5),
        )
        self.assertEqual([], store.comments)
        current = parse_issue_body(store.body).claims[claimed.claim_id]
        self.assertEqual(T0 + timedelta(minutes=20), current.lease_until)

    def test_wait_updates_snapshot_without_lifecycle_comment(self) -> None:
        store = _FakeStore()
        claimed = apply_mutation(
            store,
            operation="claim",
            payload={
                "task": "kinoko34077/example#1",
                "role": "implementer",
                "worker_id": "worker-a",
                "conflict_keys": [],
            },
            idempotency_key="claim-1",
            now=T0,
        )
        store.comments.clear()
        apply_mutation(
            store,
            operation="wait",
            payload={
                "claim_id": claimed.claim_id,
                "generation": claimed.generation,
                "reason": "CI",
                "evidence_ref": "example#2/checks",
            },
            idempotency_key="wait-1",
            now=T0 + timedelta(minutes=1),
        )
        self.assertEqual([], store.comments)

    def test_resume_updates_waiting_claim_without_lifecycle_comment(self) -> None:
        store = _FakeStore()
        claimed = apply_mutation(
            store,
            operation="claim",
            payload={
                "task": "kinoko34077/example#1",
                "role": "implementer",
                "worker_id": "worker-a",
                "conflict_keys": [],
            },
            idempotency_key="claim-1",
            now=T0,
        )
        apply_mutation(
            store,
            operation="wait",
            payload={
                "claim_id": claimed.claim_id,
                "generation": claimed.generation,
                "reason": "CI",
                "evidence_ref": "example#2/checks",
            },
            idempotency_key="wait-1",
            now=T0 + timedelta(minutes=1),
        )
        store.comments.clear()
        apply_mutation(
            store,
            operation="resume",
            payload={"claim_id": claimed.claim_id, "generation": claimed.generation},
            idempotency_key="resume-1",
            now=T0 + timedelta(minutes=2),
        )
        self.assertEqual([], store.comments)
        current = parse_issue_body(store.body).claims[claimed.claim_id]
        self.assertEqual(ExecutionState.RUNNING, current.state)
        self.assertIsNone(current.wait_reason)
        self.assertIsNone(current.evidence_ref)

    def test_release_emits_durable_comment(self) -> None:
        store = _FakeStore()
        claimed = apply_mutation(
            store,
            operation="claim",
            payload={
                "task": "kinoko34077/example#1",
                "role": "implementer",
                "worker_id": "worker-a",
                "conflict_keys": [],
            },
            idempotency_key="claim-1",
            now=T0,
        )
        store.comments.clear()
        apply_mutation(
            store,
            operation="release",
            payload={"claim_id": claimed.claim_id, "generation": claimed.generation},
            idempotency_key="release-1",
            now=T0 + timedelta(minutes=1),
        )
        self.assertEqual(1, len(store.comments))
        self.assertIn("RELEASED", store.comments[0])

    def test_failed_snapshot_save_does_not_emit_success_comment(self) -> None:
        store = _FakeStore(fail_save=True)
        with self.assertRaises(GitHubApiError):
            apply_mutation(
                store,
                operation="claim",
                payload={
                    "task": "kinoko34077/example#1",
                    "role": "implementer",
                    "worker_id": "worker-a",
                    "conflict_keys": [],
                },
                idempotency_key="claim-1",
                now=T0,
            )
        self.assertEqual([], store.comments)

    def test_unknown_operation_fails_without_writing(self) -> None:
        store = _FakeStore()
        with self.assertRaises(ValueError):
            apply_mutation(
                store,
                operation="erase-everything",
                payload={},
                idempotency_key="bad-op",
                now=T0,
            )
        self.assertEqual(0, store.save_count)
        self.assertEqual([], store.comments)


if __name__ == "__main__":
    unittest.main()
