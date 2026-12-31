from __future__ import annotations

import types
import unittest
from datetime import datetime, timezone
from pathlib import Path

from execution_coordinator.actions_gateway import MutationOutcomeUnknown
from execution_coordinator.actions_pickup import (
    TRANSPORT_SURFACES,
    CommandRejected,
    build_observation,
    declared_probes,
    format_reply,
    handle,
    parse_command,
    pickup_read_token,
)

NOW = datetime(2026, 9, 28, 17, 0, tzinfo=timezone.utc)
ROOT = Path(__file__).resolve().parents[1]


class _Profile:
    OBSERVATION_SCHEMA = "chat-worker-observation.v1"
    PROBES = {
        "exec.python3": ("capabilities", "python"),
        "exec.unittest": ("capabilities", "tests"),
        "os.linux": ("environment", "linux"),
        "surface.github_read": ("tool_surfaces", "github:read"),
        "surface.github_write": ("tool_surfaces", "github:write"),
        "surface.coordinator_claim": ("tool_surfaces", "coordinator:claim"),
    }

    @staticmethod
    def new_session_id(system, started_at, entropy):
        return f"{system}-{started_at.strftime('%Y%m%dT%H%M%SZ')}-{entropy}"


TOOLS = types.SimpleNamespace(chat_worker_profile=_Profile, github_issue_trust=types.SimpleNamespace(
    is_trusted_principal=lambda comment: type((comment.get("user") or {}).get("id")) is int and (comment.get("user") or {}).get("id") == 79015263
))
PICKUP = "/pickup\ntarget: kinoko34077/execution-coordinator\nworker_system: chatgpt\ncapabilities: python\nintent: このリポ側に合わせてなんか作業して"
PORTFOLIO_PICKUP = "/pickup\nworker_system: chatgpt\nintent: portfolio maintenance pickup"
WORKCLASS_PICKUP = (
    "/pickup\n"
    "target: kinoko34077/devflow\n"
    "worker_system: chatgpt\n"
    "work_class: audit, triage, sync-check, quickfix\n"
    "intent: bounded Stage-1 maintenance pilot"
)


def event(body, association="OWNER", actor_id=79015263):
    return {"comment": {"id": 12345, "body": body, "author_association": association, "user": {"id": actor_id, "login": "kinoko34077"}}, "issue": {"number": 1}}


class PickupReadTokenTests(unittest.TestCase):
    def test_exact_public_devflow_uses_existing_lane_before_read(self):
        self.assertEqual(pickup_read_token("kinoko34077/devflow", "lane", "private"), "lane")
        self.assertEqual(pickup_read_token("kinoko34077/devflow", "lane", None), "lane")

    def test_other_targets_and_portfolio_keep_existing_selection(self):
        for target in (None, "kinoko34077/personal-3d-museum", "kinoko34077/execution-coordinator", "other/devflow"):
            with self.subTest(target=target):
                self.assertEqual(pickup_read_token(target, "lane", "private"), "private")
                self.assertEqual(pickup_read_token(target, "lane", None), "lane")

    def test_entrypoint_constructs_both_readers_from_lane_for_exact_public_target(self):
        import json
        from unittest.mock import Mock, mock_open, patch
        from execution_coordinator.actions_pickup import main
        tools = types.SimpleNamespace(**vars(TOOLS), devflow_mcp_core=types.SimpleNamespace(GitHubReader=Mock()))
        env = {"GITHUB_EVENT_PATH": "event.json", "GITHUB_TOKEN": "lane", "COORDINATOR_READ_TOKEN": "private",
               "GITHUB_REPOSITORY": "kinoko34077/execution-coordinator", "DEVFLOW_PATH": "devflow"}
        with patch.dict("os.environ", env, clear=True), \
             patch("builtins.open", mock_open(read_data=json.dumps(event(WORKCLASS_PICKUP)))), \
             patch("execution_coordinator.bootstrap_pickup.load_devflow_tools", return_value=tools), \
             patch("execution_coordinator.discovery.GitHubIssueReader") as issue_reader, \
             patch("execution_coordinator.github_state.GitHubStateStore"), \
             patch("execution_coordinator.bootstrap_pickup.list_exact_control_document", return_value=()) as exact, \
             patch("execution_coordinator.bootstrap_pickup.run_pickup", return_value={"claim_id": None, "result": {"disposition": "NO_ELIGIBLE_WORK"}}) as pickup, \
             patch("execution_coordinator.actions_gateway.ActionsMutationGateway") as mutation, \
             patch("urllib.request.urlopen"):
            self.assertEqual(main(), 0)
        issue_reader.assert_called_once_with(token="lane")
        tools.devflow_mcp_core.GitHubReader.assert_called_once_with(token="lane")
        exact.assert_called_once()
        pickup.assert_called_once()
        mutation.assert_not_called()


class ControlDiagnosticTransportTests(unittest.TestCase):
    def test_exact_diagnostic_reply_preserves_status_and_suppresses_exception_text(self):
        from execution_coordinator.bootstrap_pickup import (
            ControlDiagnostic, ControlListingError, ControlPhase, ControlReadStep,
        )
        from unittest.mock import Mock
        release = Mock()
        pickup = Mock(side_effect=ControlListingError(
            "secret private source",
            ControlDiagnostic(ControlPhase.TRUST_RECHECK, ControlReadStep.TARGET_PROVENANCE,
                              "GITHUB_HTTP_403_RATE_LIMIT")))
        reply = handle(event(PICKUP), now=NOW, devflow_tools=TOOLS,
                       run_pickup_fn=pickup, release_fn=release)
        self.assertEqual(("FAILED", "ControlListingError"),
                         (reply["status"], reply["reason_code"]))
        self.assertEqual(reply["control_failure_phase"], "TRUST_RECHECK")
        self.assertEqual(reply["control_failure_step"], "TARGET_PROVENANCE")
        self.assertEqual(reply["control_failure_reason"], "GITHUB_HTTP_403_RATE_LIMIT")
        self.assertEqual(reply["next_action"], "WAIT_RATE_LIMIT_THEN_REOBSERVE_CONTROL_SOURCE")
        self.assertNotIn("secret", format_reply(reply))
        self.assertNotIn("claim_id", reply)
        release.assert_not_called()

    def test_unknown_forged_diagnostic_reason_is_not_serialized(self):
        from execution_coordinator.bootstrap_pickup import (
            ControlDiagnostic, ControlListingError, ControlPhase, ControlReadStep,
        )
        from unittest.mock import Mock
        pickup = Mock(side_effect=ControlListingError("secret",
            ControlDiagnostic(ControlPhase.RESOLUTION, ControlReadStep.CONTROL_LIST, "secret")))
        reply = handle(event(PICKUP), now=NOW, devflow_tools=TOOLS,
                       run_pickup_fn=pickup, release_fn=Mock())
        self.assertEqual(reply["control_failure_reason"], "UNKNOWN")
        self.assertNotIn("secret", format_reply(reply))


class ParserTests(unittest.TestCase):
    def test_non_command_is_ignored(self):
        self.assertIsNone(parse_command("hello /pickup"))
        self.assertIsNone(parse_command(""))

    def test_pickup_fields(self):
        command, fields = parse_command(PICKUP)
        self.assertEqual("pickup", command)
        self.assertEqual("chatgpt", fields["worker_system"])
        self.assertEqual("このリポ側に合わせてなんか作業して", fields["intent"])

    def test_pickup_accepts_missing_target_for_portfolio_scope(self):
        command, fields = parse_command(PORTFOLIO_PICKUP)
        self.assertEqual("pickup", command)
        self.assertEqual("chatgpt", fields["worker_system"])
        self.assertNotIn("target", fields)

    def test_pickup_accepts_work_class_transport_field(self):
        command, fields = parse_command(WORKCLASS_PICKUP)
        self.assertEqual("pickup", command)
        self.assertEqual("audit, triage, sync-check, quickfix", fields["work_class"])

    def test_footer_after_rule_is_ignored(self):
        body = PICKUP + "\n\n---\n_Generated by [Claude Code](https://claude.ai/code)_"
        command, fields = parse_command(body)
        self.assertEqual("pickup", command)
        self.assertNotIn("---", fields)

    def test_malformed_commands_are_rejected(self):
        cases = [
            "/pickup\ntarget: a/b\nworker_system: claude\nbogus: 1",
            "/pickup\ntarget: a/b\ntarget: c/d\nworker_system: claude",
            "/pickup\ntarget: a/b\nworker_system: claude\nsession: ghp_abc",
            "/pickup\ntarget a/b",
            "/release\nsession: s\nclaim_id: clm_x",  # missing generation
        ]
        for body in cases:
            with self.subTest(body=body):
                with self.assertRaises(CommandRejected):
                    parse_command(body)


class ProbeTests(unittest.TestCase):
    def test_declared_tags_only_and_transport_surfaces(self):
        probes = declared_probes({"capabilities": "python", "environment": "linux"}, _Profile)
        self.assertTrue(probes["exec.python3"])
        self.assertFalse(probes["exec.unittest"])
        self.assertTrue(probes["os.linux"])
        for surface in TRANSPORT_SURFACES:
            self.assertTrue(probes[surface])

    def test_actions_adds_no_capability(self):
        probes = declared_probes({}, _Profile)
        self.assertFalse(any(probes[p] for p in ("exec.python3", "exec.unittest", "os.linux")))

    def test_unknown_tag_is_rejected(self):
        with self.assertRaises(CommandRejected):
            declared_probes({"capabilities": "rust"}, _Profile)

    def test_observation_generates_session_when_absent(self):
        obs = build_observation({"worker_system": "chatgpt"}, _Profile, NOW)
        self.assertTrue(obs["worker_session_id"].startswith("chatgpt-20260928T170000Z-"))
        self.assertEqual(1, obs["cycle"])
        with self.assertRaises(CommandRejected):
            build_observation({"worker_system": "chatgpt", "cycle": "two"}, _Profile, NOW)


class HandleTests(unittest.TestCase):
    def _run(self, body, association="OWNER", outcome=None, actor_id=79015263):
        calls = {"pickup": [], "release": []}

        def pickup(**kwargs):
            calls["pickup"].append(kwargs)
            return outcome or {"result": {"disposition": "NO_ELIGIBLE_WORK"}, "claim_id": None}

        def release(claim_id, generation, key, comment_id, session):
            calls["release"].append((claim_id, generation, key, comment_id, session))

        reply = handle(event(body, association, actor_id), now=NOW, devflow_tools=TOOLS, run_pickup_fn=pickup, release_fn=release)
        return reply, calls

    def test_untrusted_author_is_ignored_silently(self):
        for association in ("NONE", "CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR", ""):
            reply, calls = self._run(PICKUP, association, actor_id=456)
            self.assertIsNone(reply)
            self.assertEqual([], calls["pickup"])

    def test_unlisted_collaborator_and_invalid_numeric_actor_ignored(self):
        for actor in (456, None, True, "79015263"):
            with self.subTest(actor=actor):
                reply, calls = self._run(PICKUP, "COLLABORATOR", actor_id=actor)
                self.assertIsNone(reply)
                self.assertEqual([], calls["pickup"])

    def test_non_command_comment_is_ignored(self):
        reply, calls = self._run("thanks!")
        self.assertIsNone(reply)
        self.assertEqual([], calls["pickup"])

    def test_malformed_trusted_command_gets_typed_rejection_without_mutation(self):
        reply, calls = self._run("/pickup\nworker_system: claude\nbogus: 1")
        self.assertEqual(("REJECTED", "COMMAND_MALFORMED"), (reply["status"], reply["reason_code"]))
        self.assertEqual([], calls["pickup"])

    def test_pickup_without_claim(self):
        reply, calls = self._run(PICKUP)
        self.assertEqual("NO_CLAIM", reply["status"])
        self.assertEqual("kinoko34077/execution-coordinator", calls["pickup"][0]["target_repository"])
        self.assertTrue(calls["pickup"][0]["observation"]["probes"]["exec.python3"])
        self.assertIsNone(calls["pickup"][0]["accepted_work_classes"])
        self.assertIsNone(reply["release_command"])

    def test_pickup_without_target_forwards_portfolio_scope(self):
        reply, calls = self._run(PORTFOLIO_PICKUP)
        self.assertEqual("NO_CLAIM", reply["status"])
        self.assertIsNone(calls["pickup"][0]["target_repository"])
        self.assertEqual(12345, calls["pickup"][0]["chat_source_comment_id"])

    def test_pickup_forwards_requested_work_classes(self):
        reply, calls = self._run(WORKCLASS_PICKUP)
        self.assertEqual("NO_CLAIM", reply["status"])
        self.assertEqual(
            ("audit", "triage", "sync-check", "quickfix"),
            calls["pickup"][0]["accepted_work_classes"],
        )

    def test_pickup_with_claim_returns_release_command(self):
        session = types.SimpleNamespace(generation=1)
        outcome = {"result": {"disposition": "CLAIM_AND_WORK"}, "claim_id": "clm_" + "a" * 32, "session": session}
        reply, _ = self._run(PICKUP, outcome=outcome)
        self.assertEqual("CLAIMED", reply["status"])
        self.assertIn("/release", reply["release_command"])
        self.assertIn("clm_" + "a" * 32, reply["release_command"])
        self.assertEqual(2, reply["next_cycle"])

    def test_release(self):
        claim = "clm_" + "b" * 32
        reply, calls = self._run(f"/release\nsession: chatgpt-x\nclaim_id: {claim}\ngeneration: 3")
        self.assertEqual("RELEASED", reply["status"])
        self.assertEqual([(claim, 3, f"chatgpt-x:release:{claim}", 12345, "chatgpt-x")], calls["release"])

    def test_release_with_bad_claim_id_is_rejected(self):
        reply, calls = self._run("/release\nsession: s\nclaim_id: nope\ngeneration: 1")
        self.assertEqual("REJECTED", reply["status"])
        self.assertEqual([], calls["release"])

    def test_unknown_mutation_result_is_not_reported_as_failure_or_replayed(self):
        for body in (PICKUP, "/release\nsession: chatgpt-x\nclaim_id: " + "clm_" + "b" * 32 + "\ngeneration: 3"):
            with self.subTest(body=body):
                calls = []
                def unknown(*args, **kwargs):
                    calls.append(1)
                    raise MutationOutcomeUnknown("mutation readback unavailable")
                reply = handle(
                    event(body), now=NOW, devflow_tools=TOOLS,
                    run_pickup_fn=unknown, release_fn=unknown,
                )
                self.assertEqual("OUTCOME_UNKNOWN", reply["status"])
                self.assertEqual("MutationOutcomeUnknown", reply["reason_code"])
                self.assertEqual(1, len(calls))

    def test_reply_is_fenced_json(self):
        text = format_reply({"status": "NO_CLAIM"})
        self.assertIn("```json", text)
        self.assertIn('"status": "NO_CLAIM"', text)


class WorkflowTests(unittest.TestCase):
    def test_pickup_workflow_contract(self):
        text = (ROOT / ".github/workflows/chat-pickup.yml").read_text(encoding="utf-8")
        self.assertIn("issue_comment:", text)
        self.assertIn('["OWNER","MEMBER","COLLABORATOR"]', text)
        self.assertIn('queue: max', text)
        self.assertIn("actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1", text)
        self.assertIn("actions/setup-python@5fda3b95a4ea91299a34e894583c3862153e4b97", text)
        self.assertIn("ref: e11c977d099235f777d655c6c7d64e8515c459fe", text)
        self.assertIn("persist-credentials: false", text)
        self.assertIn("python -m execution_coordinator.actions_pickup", text)
        # Untrusted comment text must never reach a shell.
        self.assertNotIn("${{ github.event.comment.body }}", text.split("if:")[-1].split("steps:")[1])
        self.assertIn("actions: write", text)
        self.assertNotIn("contents: write", text)


if __name__ == "__main__":
    unittest.main()
