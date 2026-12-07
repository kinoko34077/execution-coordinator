from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from unittest.mock import patch
from datetime import timedelta
from pathlib import Path
from uuid import UUID

from execution_coordinator.actions_controller import (
    _offer_dict,
    accept_and_claim,
    finalize_work,
    prepare_offer,
    reconcile_bootstrap,
)
from execution_coordinator.agent import AgentSession
from execution_coordinator.capability import CapabilityMatch
from execution_coordinator.controller_offer import OfferResponseCode, select_controller_offer
from execution_coordinator.model import ExecutionState, Role
from execution_coordinator.pull_request_read import PullRequestSnapshot
from tests.test_controller_offer import _review_read
from execution_coordinator.runtime_maintenance import expire_stale_claims
from execution_coordinator.snapshot import parse_issue_body
from tests.test_agent import _Gateway
from tests.test_bootstrap_pickup import NOW, _Reader, _Store, _doc, _portfolio_control, _digest
from tests.control_trust_fixtures import verified_control


class _PullReader:
    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.calls = []

    def read_pull_request(self, repository, pull_number):
        self.calls.append((repository, pull_number))
        return self.snapshot


class ActionsControllerCleanupBoundaryTests(unittest.TestCase):
    def test_cleanup_entries_do_not_read_or_load_control_discovery(self):
        from execution_coordinator import actions_controller

        for command, arg, handler in (
            ("reconcile-bootstrap", "--bootstrap-result", "reconcile_bootstrap"),
            ("finalize-work", "--work-result", "finalize_work"),
        ):
            with self.subTest(command=command), \
                 patch.dict("os.environ", {
                     "GITHUB_TOKEN": "fixture",
                     "GITHUB_REPOSITORY": "kinoko34077/execution-coordinator",
                 }, clear=True), \
                 patch("execution_coordinator.bootstrap_pickup.load_devflow_tools",
                       side_effect=AssertionError("unrelated verifier load")), \
                 patch("execution_coordinator.bootstrap_pickup.list_control_documents",
                       side_effect=AssertionError("unrelated Control discovery")), \
                 patch("execution_coordinator.github_state.GitHubStateStore.load_body",
                       return_value=_Store().body), \
                 patch.object(actions_controller, "_read_json", return_value={}), \
                 patch.object(actions_controller, "_emit_outputs"), \
                 patch.object(actions_controller, handler, return_value={}) as finish:
                self.assertEqual(0, actions_controller.main(
                    [command, arg, "unused.json", "--evidence-ref", "fixture"]
                ))
                finish.assert_called_once()


class ActionsControllerTests(unittest.TestCase):
    def _fixture(self):
        control, task, _ = _portfolio_control("owner/a", 201, 8, priority="P1")
        return control, task, _Reader(control, task)

    @staticmethod
    def _as_maintenance(control, task):
        """Preserve exact Control/portfolio source digests for a real Ledger fixture."""
        body = task.body + "\n\n## Type\n\n`MAINTENANCE`\n"
        return (
            verified_control(replace(control, body=control.body.replace(_digest(task.body), _digest(body)))),
            replace(task, body=body),
        )

    def test_scheduled_controller_skips_high_priority_maintenance_and_uses_normal_work(self) -> None:
        maintenance, audit, _ = _portfolio_control("owner/a", 201, 8, priority="P0")
        maintenance, audit = self._as_maintenance(maintenance, audit)
        normal, task, _ = _portfolio_control("owner/b", 202, 9, priority="P2")
        reader = _Reader(maintenance, audit, normal, task)
        with tempfile.TemporaryDirectory() as tmp:
            result = prepare_offer(
                (maintenance, normal), issue_reader=reader, state_reader=_Store(),
                now=NOW, context_dir=Path(tmp),
            )
            self.assertTrue(result["has_offer"])
            self.assertEqual("owner/b", result["target_repository"])
            self.assertEqual(9, result["target_issue"])

    def test_scheduled_controller_does_not_offer_maintenance_only(self) -> None:
        control, task, _ = _portfolio_control("owner/a", 201, 8, priority="P0")
        control, task = self._as_maintenance(control, task)
        with tempfile.TemporaryDirectory() as tmp:
            result = prepare_offer(
                (control,), issue_reader=_Reader(control, task),
                state_reader=_Store(), now=NOW, context_dir=Path(tmp),
            )
            self.assertFalse(result["has_offer"])
            self.assertFalse((Path(tmp) / "offer.json").exists())

    def test_preclaim_rejects_stale_offer_reclassified_as_maintenance(self) -> None:
        control, task, reader = self._fixture()
        gateway = _Gateway(now=NOW)
        with tempfile.TemporaryDirectory() as tmp:
            context_dir = Path(tmp)
            prepared = prepare_offer(
                (control,), issue_reader=reader, state_reader=gateway.store,
                now=NOW, context_dir=context_dir,
            )
            self.assertTrue(prepared["has_offer"])
            maintenance, ledger = self._as_maintenance(control, task)
            result = accept_and_claim(
                (maintenance,), issue_reader=_Reader(maintenance, ledger),
                state_reader=gateway.store, gateway=gateway, now=NOW,
                context_dir=context_dir, preflight=self._preflight(),
                base_sha="a" * 40, attempt_id="smc-reclassified-148",
            )
            self.assertEqual("DEFERRED_BUSY", result["result"])
            self.assertIsNone(result["claim_id"])
            self.assertEqual([], gateway.calls)

    def _preflight(self, **overrides):
        value = {
            "github_app_ready": True,
            "wif_ready": True,
            "repository_checkout": True,
            "capabilities": ["python"],
            "environment": ["windows"],
        }
        value.update(overrides)
        return value

    def test_expire_stale_claims_sweeps_expired_runtime_before_discovery(self) -> None:
        gateway = _Gateway(now=NOW - timedelta(minutes=16))
        stale = AgentSession(
            gateway,
            task="owner/a#8",
            role=Role.IMPLEMENTER,
            worker_id="stale-worker",
        )
        stale.claim(idempotency_key="stale-claim")
        self.assertTrue(parse_issue_body(gateway.store.body).claims)

        gateway.now = NOW
        result = expire_stale_claims(gateway, attempt_id="controller-run-1")

        self.assertEqual("EXPIRED", result["state"])
        self.assertEqual(1, result["expired_count"])
        self.assertEqual(["claim", "expire"], [call[0] for call in gateway.calls])
        self.assertEqual({}, parse_issue_body(gateway.store.body).claims)

    def test_prepare_offer_is_read_only_and_derives_exact_target(self) -> None:
        control, task, reader = self._fixture()
        store = _Store()
        before = store.body
        with tempfile.TemporaryDirectory() as tmp:
            result = prepare_offer(
                (control,), issue_reader=reader, state_reader=store,
                now=NOW, context_dir=Path(tmp),
            )
            self.assertTrue(result["has_offer"])
            self.assertEqual("owner/a", result["target_repository"])
            self.assertEqual(8, result["target_issue"])
            self.assertTrue((Path(tmp) / "offer.json").exists())
        self.assertEqual(before, store.body)

    def test_prepare_offer_can_select_reviewer_and_emits_exact_checkout_ref(self) -> None:
        control, task, reader = self._fixture()
        review_read = _review_read()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch(
                "execution_coordinator.actions_controller.read_portfolio_runtime",
                return_value=review_read,
            ):
                result = prepare_offer(
                    (control,),
                    issue_reader=reader,
                    state_reader=_Store(),
                    now=NOW,
                    context_dir=root,
                )

            self.assertTrue(result["has_offer"])
            self.assertEqual("reviewer", result["role"])
            self.assertEqual(12, result["review_pr_number"])
            self.assertEqual("a" * 40, result["review_pr_head_sha"])
            self.assertEqual("a" * 40, result["checkout_ref"])
            offer_text = (root / "offer.json").read_text(encoding="utf-8")
            self.assertIn('"pr_number": 12', offer_text)
            self.assertIn('"pr_head_sha": "' + "a" * 40 + '"', offer_text)

    def test_no_offer_or_missing_preflight_never_claims(self) -> None:
        blocked, task, _ = _portfolio_control(
            "owner/a", 201, 8, next_action="`[HUMAN_GATE] decide`"
        )
        reader = _Reader(blocked, task)
        with tempfile.TemporaryDirectory() as tmp:
            result = prepare_offer(
                (blocked,), issue_reader=reader, state_reader=_Store(),
                now=NOW, context_dir=Path(tmp),
            )
            self.assertFalse(result["has_offer"])

        control, task, reader = self._fixture()
        gateway = _Gateway(now=NOW)
        with tempfile.TemporaryDirectory() as tmp:
            prepare_offer(
                (control,), issue_reader=reader, state_reader=gateway.store,
                now=NOW, context_dir=Path(tmp),
            )
            result = accept_and_claim(
                (control,), issue_reader=reader, state_reader=gateway.store,
                gateway=gateway, now=NOW, context_dir=Path(tmp),
                preflight=self._preflight(wif_ready=False),
                base_sha="a" * 40, attempt_id="run-123",
            )
            self.assertEqual("REQUIRES_USER_AUTHORITY", result["result"])
            self.assertEqual([], gateway.calls)

    def test_stale_offer_revalidation_fails_before_claim(self) -> None:
        control, task, reader = self._fixture()
        gateway = _Gateway(now=NOW)
        with tempfile.TemporaryDirectory() as tmp:
            prepare_offer(
                (control,), issue_reader=reader, state_reader=gateway.store,
                now=NOW, context_dir=Path(tmp),
            )
            changed_task = _doc("owner/a", 8, task.body + "\nchanged")
            result = accept_and_claim(
                (control,), issue_reader=_Reader(control, changed_task),
                state_reader=gateway.store, gateway=gateway, now=NOW,
                context_dir=Path(tmp), preflight=self._preflight(),
                base_sha="b" * 40, attempt_id="run-124",
            )
            self.assertNotEqual("ACCEPTED", result["result"])
            self.assertEqual([], gateway.calls)

    def test_accept_claim_binds_uuid_branch_request_and_secret_free_prompt(self) -> None:
        control, task, reader = self._fixture()
        gateway = _Gateway(now=NOW)
        expected_uuid = UUID("12345678-1234-5678-9234-567812345678")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prepare_offer(
                (control,), issue_reader=reader, state_reader=gateway.store,
                now=NOW, context_dir=root,
            )
            result = accept_and_claim(
                (control,), issue_reader=reader, state_reader=gateway.store,
                gateway=gateway, now=NOW, context_dir=root,
                preflight=self._preflight(), base_sha="c" * 40,
                attempt_id="run-125", uuid_factory=lambda: expected_uuid,
            )
            self.assertEqual("ACCEPTED", result["result"])
            self.assertEqual(str(expected_uuid), result["session_id"])
            self.assertEqual(["claim"], [call[0] for call in gateway.calls])
            prompt = (root / "work-prompt.txt").read_text(encoding="utf-8")
            context = (root / "launch-context.json").read_text(encoding="utf-8")
            self.assertIn("owner/a#8", prompt)
            self.assertIn("claim_id", prompt)
            self.assertIn("generation", prompt)
            self.assertIn("c" * 40, prompt)
            self.assertIn("agent/controller-8-", prompt)
            self.assertIn("Do not push", prompt)
            self.assertIn("Do not create or update pull requests", prompt)
            self.assertNotIn("ghp_", prompt)
            self.assertNotIn("github_pat_", prompt)
            self.assertIn(str(expected_uuid), context)
            self.assertTrue((root / "execution-request.json").exists())

    def _run_reviewer_accept(self, *, pull_state="open", pull_head=None, base_sha=None, include_reader=True):
        control, task, reader = self._fixture()
        gateway = _Gateway(now=NOW)
        review_read = _review_read()
        offer = select_controller_offer(
            review_read,
            supported_roles=frozenset({Role.REVIEWER}),
        )
        self.assertIsNotNone(offer)
        assert offer is not None
        expected_head = offer.review_pr_head_sha
        assert expected_head is not None
        pull_head = pull_head or expected_head
        base_sha = base_sha or expected_head
        pull_reader = _PullReader(
            PullRequestSnapshot(
                repository="owner/a",
                number=12,
                state=pull_state,
                head_sha=pull_head,
                html_url="https://github.com/owner/a/pull/12",
            )
        )

        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        import json
        (root / "offer.json").write_text(
            json.dumps(_offer_dict(offer)),
            encoding="utf-8",
        )
        expected_uuid = UUID("12345678-1234-5678-9234-567812345678")
        expected_worker = "claude-" + str(expected_uuid).replace("-", "")
        match = CapabilityMatch(
            candidate=review_read.ranked.ranked[0].candidate,
            requirements=review_read.requirements[0],
            worker_id=expected_worker,
        )
        with patch(
            "execution_coordinator.actions_controller.evaluate_controller_offer",
            return_value=(OfferResponseCode.ACCEPTED, match),
        ):
            result = accept_and_claim(
                (control,),
                issue_reader=reader,
                state_reader=gateway.store,
                gateway=gateway,
                now=NOW,
                context_dir=root,
                preflight=self._preflight(
                    capabilities=["repo-checkout"],
                    environment=["linux"],
                ),
                base_sha=base_sha,
                attempt_id="review-run-1",
                pull_request_reader=pull_reader if include_reader else None,
                uuid_factory=lambda: expected_uuid,
            )
        return tmp, root, gateway, pull_reader, result

    def test_reviewer_exact_pr_head_is_revalidated_before_claim_and_uses_review_prompt(self) -> None:
        tmp, root, gateway, pull_reader, result = self._run_reviewer_accept()
        try:
            self.assertEqual("ACCEPTED", result["result"])
            self.assertEqual(["claim"], [call[0] for call in gateway.calls])
            self.assertEqual([("owner/a", 12)], pull_reader.calls)
            self.assertEqual("reviewer", result["role"])
            self.assertEqual(12, result["review_pr_number"])
            self.assertEqual("a" * 40, result["review_pr_head_sha"])
            prompt = (root / "work-prompt.txt").read_text(encoding="utf-8")
            self.assertIn("Review the exact pull request head", prompt)
            self.assertIn("reviewed_commit: " + "a" * 40, prompt)
            self.assertIn("Do not modify repository files", prompt)
            self.assertNotIn("Implement the bounded owning task", prompt)
            context = (root / "launch-context.json").read_text(encoding="utf-8")
            self.assertIn('"pr_number": 12', context)
            self.assertIn('"pr_head_sha": "' + "a" * 40 + '"', context)
        finally:
            tmp.cleanup()

    def test_reviewer_stale_or_closed_pr_fails_before_claim(self) -> None:
        for state, head in (("open", "b" * 40), ("closed", "a" * 40)):
            with self.subTest(state=state, head=head[:1]):
                tmp, root, gateway, _pull_reader, result = self._run_reviewer_accept(
                    pull_state=state,
                    pull_head=head,
                )
                try:
                    self.assertEqual("DEFERRED_BUSY", result["result"])
                    self.assertEqual([], gateway.calls)
                    self.assertFalse((root / "work-prompt.txt").exists())
                finally:
                    tmp.cleanup()

    def test_reviewer_missing_reader_or_wrong_checkout_sha_fails_before_claim(self) -> None:
        cases = (
            {"include_reader": False},
            {"base_sha": "b" * 40},
        )
        for case in cases:
            with self.subTest(case=case):
                tmp, root, gateway, _pull_reader, result = self._run_reviewer_accept(**case)
                try:
                    self.assertEqual("DEFERRED_BUSY", result["result"])
                    self.assertEqual([], gateway.calls)
                    self.assertFalse((root / "work-prompt.txt").exists())
                finally:
                    tmp.cleanup()

    def test_bootstrap_reconciliation_and_finalize_use_runtime_lifecycle(self) -> None:
        control, task, reader = self._fixture()
        gateway = _Gateway(now=NOW)
        expected_uuid = UUID("12345678-1234-5678-9234-567812345678")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prepare_offer((control,), issue_reader=reader, state_reader=gateway.store, now=NOW, context_dir=root)
            accepted = accept_and_claim(
                (control,), issue_reader=reader, state_reader=gateway.store,
                gateway=gateway, now=NOW, context_dir=root,
                preflight=self._preflight(), base_sha="d" * 40,
                attempt_id="run-126", uuid_factory=lambda: expected_uuid,
            )
            transition = reconcile_bootstrap(
                context_dir=root,
                bootstrap_result={"status": "success", "session_id": str(expected_uuid)},
                gateway=gateway, current_state=parse_issue_body(gateway.store.body),
                now=NOW, evidence_ref="run:126:bootstrap",
            )
            self.assertEqual("RUNNING", transition["state"])
            claim_id = accepted["claim_id"]
            self.assertEqual(ExecutionState.RUNNING, parse_issue_body(gateway.store.body).claims[claim_id].state)
            final = finalize_work(
                context_dir=root,
                work_result={"status": "success", "has_diff": True, "pr_url": "https://github.com/owner/a/pull/1"},
                gateway=gateway, current_state=parse_issue_body(gateway.store.body),
                now=NOW, evidence_ref="run:126:work",
            )
            self.assertEqual("RELEASED", final["state"])
            self.assertNotIn(claim_id, parse_issue_body(gateway.store.body).claims)
            self.assertTrue((root / "task-evidence.json").exists())

    def test_bootstrap_non_success_outcomes_are_typed_and_leave_expected_authority(self) -> None:
        cases = (
            ({"status": "success", "session_id": "wrong-session"}, "WAITING:PROVIDER", True),
            ({"status": "failed", "session_id": "12345678-1234-5678-9234-567812345678", "terminal": True, "reason": "provider exited"}, "FAILED", False),
            ({"status": "unavailable", "session_started": False, "reason": "provider unavailable"}, "RELEASED", False),
        )
        for index, (bootstrap_result, expected_state, keeps_claim) in enumerate(cases):
            with self.subTest(expected_state=expected_state):
                control, task, reader = self._fixture()
                gateway = _Gateway(now=NOW)
                expected_uuid = UUID("12345678-1234-5678-9234-567812345678")
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    prepare_offer((control,), issue_reader=reader, state_reader=gateway.store, now=NOW, context_dir=root)
                    accepted = accept_and_claim(
                        (control,), issue_reader=reader, state_reader=gateway.store,
                        gateway=gateway, now=NOW, context_dir=root,
                        preflight=self._preflight(), base_sha=(hex(index + 1)[2:] * 40)[:40],
                        attempt_id=f"run-extra-{index}", uuid_factory=lambda: expected_uuid,
                    )
                    transition = reconcile_bootstrap(
                        context_dir=root, bootstrap_result=bootstrap_result,
                        gateway=gateway, current_state=parse_issue_body(gateway.store.body),
                        now=NOW, evidence_ref=f"run:extra:{index}",
                    )
                    self.assertEqual(expected_state, transition["state"])
                    claims = parse_issue_body(gateway.store.body).claims
                    self.assertEqual(keeps_claim, accepted["claim_id"] in claims)
                    if keeps_claim:
                        claim = claims[accepted["claim_id"]]
                        self.assertEqual(ExecutionState.WAITING, claim.state)

    def test_finalize_failure_fails_runtime_claim_and_records_bounded_evidence(self) -> None:
        control, task, reader = self._fixture()
        gateway = _Gateway(now=NOW)
        expected_uuid = UUID("12345678-1234-5678-9234-567812345678")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prepare_offer((control,), issue_reader=reader, state_reader=gateway.store, now=NOW, context_dir=root)
            accepted = accept_and_claim(
                (control,), issue_reader=reader, state_reader=gateway.store,
                gateway=gateway, now=NOW, context_dir=root,
                preflight=self._preflight(), base_sha="e" * 40,
                attempt_id="run-fail", uuid_factory=lambda: expected_uuid,
            )
            reconcile_bootstrap(
                context_dir=root,
                bootstrap_result={"status": "success", "session_id": str(expected_uuid)},
                gateway=gateway, current_state=parse_issue_body(gateway.store.body),
                now=NOW, evidence_ref="run:fail:bootstrap",
            )
            final = finalize_work(
                context_dir=root, work_result={"status": "failed", "reason": "tests failed"},
                gateway=gateway, current_state=parse_issue_body(gateway.store.body),
                now=NOW, evidence_ref="run:fail:work",
            )
            self.assertEqual("FAILED", final["state"])
            self.assertNotIn(accepted["claim_id"], parse_issue_body(gateway.store.body).claims)
            evidence = (root / "task-evidence.json").read_text(encoding="utf-8")
            self.assertIn("tests failed", evidence)


if __name__ == "__main__":
    unittest.main()
