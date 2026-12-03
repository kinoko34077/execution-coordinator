"""Explicit two-repo integration: run with a pinned devflow checkout path.

All GitHub observations, checkout HEADs and mutation stores here are fixtures.
No real provider, permission, GitHub write or dispatch is exercised.
"""
from __future__ import annotations

import json
import sys
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

from execution_coordinator.bootstrap_pickup import (
    execute_exact_selection, gather_evidence, GatherInputs, load_devflow_tools,
    run_pickup, SelectionChanged,
)
from execution_coordinator.capability import (
    CAPABILITY_SCHEMA_VERSION, CandidateRequirements, CapabilityMatch,
)
from execution_coordinator.execution_request import (
    BOOTSTRAP_CONTEXT_SCHEMA_VERSION, BootstrapContext,
)
from execution_coordinator.agent import AgentSession
from execution_coordinator.actions_gateway import MutationOutcomeUnknown
from execution_coordinator.exact_claim_recovery import observe_exact_claim_recovery
from execution_coordinator.engine import StaleGeneration
from execution_coordinator.model import GENERATION_BOUND_CLAIM, Role
from execution_coordinator.query import get_state
from test_bootstrap_pickup import NOW, TASK_BODY, _control, _doc, _Reader, _Store, _Gateway
from test_actions_gateway import _FakeActions, _gateway


def main(devflow_path: str) -> None:
    tools = load_devflow_tools(devflow_path)
    from tools.agent_inbox import observe_exact_implementation_source, observe_exact_implementation_history
    from tools.devflow_mcp_core import GitHubReader
    from tools.kaep_mailbox_codec import encode_comment, fingerprint, InvalidMessage
    from tools.kaep_request_sender import make_request
    from tools.kaep_reply_sender import make_reply

    repo, issue, head = "kinoko34077/devflow", 8, "a"*40
    task = f"{repo}#{issue}"
    profile = tools.chat_worker_profile
    worker_session = profile.new_session_id("codex", NOW, "abcdef")
    worker = f"codex:{worker_session}"
    control = _control()
    control = replace(control, body=control.body.replace("owner/repo", repo),
                      title="[REPO] devflow")
    task_doc = _doc(repo, issue, TASK_BODY)
    reader = _Reader(control, task_doc)
    original = make_request("[[]]", repository=repo, issue=issue,
                            recipient="codex", intent="IMPLEMENT",
                            request_key="kaep.impl.g0.fixture", request_text="Fixture only",
                            expected_head=head, expect_existing_actor="kinoko34077")[0]

    def comment(cid, message):
        return {"id": cid, "body": encode_comment(message),
                "user": {"login": "kinoko34077", "id": 79015263}}

    root = comment(11, original)
    source_binding = dict(repository=repo, issue_number=issue, recipient="codex",
                          source_comment_id=11, source_message_id=original["message_id"],
                          source_fingerprint=fingerprint(original), expected_head=head)
    terminal = make_reply(json.dumps([[root]]), repository=repo, issue=issue,
                          parent_message_id=original["message_id"], kind="RESULT",
                          response_text="Fixture terminal report", expect_actor="kinoko34077",
                          parent_recipient="codex")[0]
    blocked = make_reply(json.dumps([[root]]), repository=repo, issue=issue,
                         parent_message_id=original["message_id"], kind="BLOCKED",
                         response_text="Fixture blocked report", expect_actor="kinoko34077",
                         parent_recipient="codex")[0]
    cancel = dict(original, kind="CANCEL_REQUEST", intent="CANCEL",
                  message_id="msg_cancel_request", idempotency_key="kaep.cancel.request",
                  in_reply_to=original["message_id"], payload={"text": "Fixture cancellation"})
    observation = {
        "schema_version": profile.OBSERVATION_SCHEMA, "worker_system": "codex",
        "worker_session_id": worker_session, "cycle": 1,
        "observed_at": NOW.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "probes": {key: key != "os.macos" and key != "os.windows" for key in profile.PROBES},
    }

    for mode in ("normal", "terminal_before_claim", "cancel_after_ack", "head_after_ack",
                 "result_after_ack", "blocked_after_ack", "stale_original",
                 "lost_dispatch_recovery", "known_run_recovery", "history_callback_rejected",
                 "ack_response_lost", "release_response_lost"):
        store, calls = _Store(), []
        gateway = _Gateway(store)
        if mode == "stale_original":
            # Another legitimate claim advanced the persisted implementer
            # generation since this root was composed; the task is free again.
            intervening = AgentSession(_Gateway(store), task=task, role=Role.IMPLEMENTER,
                                       worker_id="codex:intervening", base_sha=head)
            intervening.claim(idempotency_key="fixture:intervening:claim")
            intervening.release(idempotency_key="fixture:intervening:release")
        comments, remote_head = [root], head
        issue_state = "open"
        if mode == "terminal_before_claim":
            comments.append(comment(12, terminal))
        def transport(url, headers):
            calls.append(url)
            base = "https://api.github.com/repos/" + repo
            if url == f"{base}/issues/{issue}":
                return {"number": issue, "state": issue_state,
                        "repository_url": base,
                        "html_url": f"https://github.com/{repo}/issues/{issue}"}
            if url.startswith(f"{base}/issues/{issue}/comments?"):
                return comments
            if url == f"{base}/branches/main":
                return {"name": "main", "commit": {"sha": remote_head}}
            raise AssertionError("unexpected fixture read")
        gh = GitHubReader(transport=transport)
        original_mutate = gateway.mutate
        def mutate(**kwargs):
            nonlocal remote_head
            result = original_mutate(**kwargs)
            if kwargs["operation"] == "acknowledge":
                if mode == "cancel_after_ack":
                    comments.append(comment(12, cancel))
                if mode == "result_after_ack":
                    comments.append(comment(12, terminal))
                if mode == "blocked_after_ack":
                    comments.append(comment(12, blocked))
                if mode == "head_after_ack":
                    remote_head = "b"*40
            return result
        gateway.mutate = mutate
        outcome = run_pickup(
            target_repository=repo, observation=observation, work_intent="IMPLEMENT",
            devflow_tools=tools, issue_reader=reader, state_reader=store,
            control_documents=(control,), agents_md_read=True, now=NOW,
            target_task_ref=task, expected_head=head,
            read_head=lambda repository: gh.get_branch_head(repository, "main"),
        )
        result = outcome["result"]
        assert result["disposition"] == "CLAIM_AND_WORK", result
        assert result["task_ref"] == task and result["coordinator_worker_id"] == worker
        assert gateway.calls == []
        evidence, candidates = gather_evidence(
            GatherInputs(repo, worker, (control,), True),
            issue_reader=reader, state_reader=store, now=NOW,
        )
        candidate, = [c for c in candidates if c.task == task and c.role is Role.IMPLEMENTER]
        projected, = [c for c in evidence["frontier"]["candidates"] if c["task_ref"] == task]
        # This fixture publishes no capability/environment requirements.
        assert projected["required_capabilities"] == [] and projected["required_environment"] == []
        match = CapabilityMatch(candidate, CandidateRequirements(
            CAPABILITY_SCHEMA_VERSION, f"kinoko34077/devflow#{control.number}",
            task, Role.IMPLEMENTER, result["claim_candidate_fingerprint"],
            frozenset(), frozenset(), NOW, NOW+timedelta(minutes=10)), worker)
        attempts = []
        actual_gateway = gateway
        fake = None
        recovery_modes = ("lost_dispatch_recovery", "known_run_recovery",
                          "ack_response_lost", "release_response_lost")
        if mode in recovery_modes:
            class RecoveryFixture(_FakeActions):
                def __call__(self, request, timeout):
                    response = super().__call__(request, timeout)
                    if request.get_method() == "POST":
                        operation = self.requests[-1][2]["inputs"]["operation"]
                        if mode == "release_response_lost" and operation == "acknowledge":
                            comments.append(comment(12, cancel))
                        if (mode == "lost_dispatch_recovery"
                                or (mode == "ack_response_lost" and operation == "acknowledge")
                                or (mode == "release_response_lost" and operation == "release")):
                            raise TimeoutError("fixture dispatch response lost")
                    return response

            fake = RecoveryFixture(pending_polls=0)
            fake.store = store
            fake.now = NOW
            if mode == "known_run_recovery":
                fake.raw_state_error = TimeoutError("fixture state read lost")
            actual_gateway = _gateway(fake, timeout=5)
        error = None
        try:
            session, request = execute_exact_selection(
                result, candidates, actual_gateway, match=match,
                bootstrap=BootstrapContext(BOOTSTRAP_CONTEXT_SCHEMA_VERSION,
                                           "fixture://checkout", base_sha=head),
                source_binding=source_binding,
                observe_source=lambda **binding: (
                    observe_exact_implementation_history(gh, **binding)
                    if mode == "history_callback_rejected" else
                    observe_exact_implementation_source(gh, **binding)),
                state_reader=store, read_checkout_head=lambda: head, clock=lambda: NOW,
                request_id="fixture:request", capture_claim_attempt=attempts.append,
            )
        except (SelectionChanged, InvalidMessage, StaleGeneration, MutationOutcomeUnknown, OSError) as exc:
            error = str(exc)
        if mode in recovery_modes:
            assert error is not None and len(attempts) == 1
            posts = [p["inputs"] for method, _, p in fake.requests if method == "POST"]
            expected_ops = [GENERATION_BOUND_CLAIM]
            if mode in ("ack_response_lost", "release_response_lost"):
                expected_ops.append("acknowledge")
            if mode == "release_response_lost":
                expected_ops.append("release")
            assert [p["operation"] for p in posts] == expected_ops
            sent = posts[0]
            attempt = attempts[0]
            assert json.loads(sent["payload_json"]) == json.loads(attempt.payload_json)
            assert sent["idempotency_key"] == attempt.idempotency_key
            assert sent["operation"] == GENERATION_BOUND_CLAIM
            # A later ACK/release run is not the original Claim run.
            known_run = actual_gateway.last_run_id if mode == "known_run_recovery" else None
            if mode in ("lost_dispatch_recovery", "known_run_recovery"):
                assert actual_gateway.last_run_id == known_run
            fake.raw_state_error = None
            if mode != "release_response_lost":
                comments.append(comment(12, cancel if known_run is None else terminal))
            issue_state, remote_head = "closed", "b"*40
            before = store.body
            calls.clear()
            fake.requests.clear()
            observed = observe_exact_claim_recovery(
                attempt, observe_history=lambda **binding: observe_exact_implementation_history(gh, **binding),
                reader=actual_gateway, run_id=known_run,
            )
            assert observed.non_authorizing and observed.issue_state_at_read == "closed"
            assert observed.retained_record.record_generation == 1
            assert observed.retained_record.observed_run_id == known_run
            lifecycle = observed.retained_record.lifecycle
            assert lifecycle.non_authorizing and lifecycle.observed_boundary_generation == 1
            assert lifecycle.observed_claim_state == (None if mode == "release_response_lost"
                else "RUNNING" if mode == "ack_response_lost" else "CLAIMED")
            assert lifecycle.acknowledge_record_status == ("MATCHED_RETAINED_RECORD"
                if mode in ("ack_response_lost", "release_response_lost") else "NOT_OBSERVED")
            assert lifecycle.release_record_status == ("MATCHED_RETAINED_RECORD"
                if mode == "release_response_lost" else "NOT_OBSERVED")
            assert observed.source_status == ("IMPLEMENTATION_RESULT_OBSERVED" if known_run
                                             else "IMPLEMENTATION_CANCEL_REQUEST_OBSERVED")
            assert len(calls) == 2 and not any(url.endswith("/branches/main") for url in calls)
            assert [r[0] for r in fake.requests] == (["GET"]*3 if known_run else [])
            assert store.body == before
            if mode in ("ack_response_lost", "release_response_lost"):
                # A later run's receipt lacks the initial Claim's notice.
                # Even a caller-supplied run ID may not be used as proof.
                try:
                    observe_exact_claim_recovery(
                        attempt, observe_history=lambda **binding: observe_exact_implementation_history(gh, **binding),
                        reader=actual_gateway, run_id=101,
                    )
                except MutationOutcomeUnknown:
                    pass
                else:
                    raise AssertionError("later run accepted as Claim evidence")
                assert all(r[0] == "GET" for r in fake.requests)
                assert store.body == before
            print(json.dumps({"mode": mode, "result": "PASS", "fixture_posts": len(posts),
                              "recovery_posts": 0, "source_reads": len(calls),
                              "known_run": known_run, "non_authorizing": True}), flush=True)
            continue
        if mode == "normal":
            assert error is None and gateway.calls == [GENERATION_BOUND_CLAIM, "acknowledge"]
            assert request.authority.task == task and request.bootstrap.base_sha == head
            assert get_state(store).claims[session.claim_id].base_sha == head
        elif mode in ("terminal_before_claim", "history_callback_rejected"):
            assert error == "exact source no longer pending or bound" and gateway.calls == []
            assert attempts == []
            assert get_state(store).claims == {}
        elif mode == "stale_original":
            assert error == "claim generation precondition no longer matches"
            assert gateway.calls == [GENERATION_BOUND_CLAIM] and get_state(store).claims == {}
            assert get_state(store).generations[task+"|implementer"] == 1
        else:
            expected = ("IMPLEMENTATION_CANCELLATION_OBSERVED" if mode == "cancel_after_ack"
                        else "IMPLEMENTATION_HEAD_CHANGED" if mode == "head_after_ack"
                        else "exact source no longer pending or bound")
            assert error == expected and gateway.calls == [GENERATION_BOUND_CLAIM, "acknowledge", "release"]
            assert get_state(store).claims == {}
        print(json.dumps({"mode": mode, "result": "PASS", "fixture_mutations": gateway.calls,
                          "fixture_reads": len(calls), "error": error}), flush=True)


if __name__ == "__main__":
    if len(sys.argv) != 2 or not Path(sys.argv[1]).is_dir():
        raise SystemExit("usage: python -B tests/kaep_exact_lifecycle_integration.py <devflow checkout>")
    main(sys.argv[1])
