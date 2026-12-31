from __future__ import annotations

import hashlib
import io
import json
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from execution_coordinator.bootstrap_pickup import (
    GatherInputs,
    SelectionChanged,
    control_summary,
    execute_selection,
    gather_evidence,
    list_control_documents,
    run_pickup,
)
from execution_coordinator.discovery import (ControlSnapshotReader, GitHubIssueReader, IssueDocument, has_canonical_control_trust)
from tests.control_trust_fixtures import verified_control
from execution_coordinator.engine import CoordinationError
from execution_coordinator.model import CoordinatorState, MutationResult, Role
from execution_coordinator.mutate import apply_mutation
from execution_coordinator.query import ClaimCandidate
from execution_coordinator.ranking import candidate_fingerprint
from execution_coordinator.snapshot import render_issue_body

NOW = datetime(2026, 9, 28, 16, 0, tzinfo=timezone.utc)
MARK_BEGIN = "<!-- DEVFLOW_EXECUTION_CANDIDATES_V1_BEGIN -->"
MARK_END = "<!-- DEVFLOW_EXECUTION_CANDIDATES_V1_END -->"
TASK_BODY = "## Scope\n\nbounded pilot task"


def _digest(body: str) -> str:
    return "sha256:" + hashlib.sha256(body.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def _doc(repository, number, body, *, title="Task", association="OWNER", state="open"):
    return IssueDocument(
        repository=repository,
        number=number,
        state=state,
        body=body,
        html_url=f"https://github.com/{repository}/issues/{number}",
        title=title,
        author_association=association,
    )


def _control(*, roles=("implementer",), status="READY_FOR_IMPLEMENTATION", next_action="`[IMPLEMENT] pilot`",
             work_status="AUDITED", task_body=TASK_BODY, repository_state="ACTIVE", association="OWNER",
             pickup_scope=None):
    tags = {"implementer": "IMPLEMENT", "reviewer": "REVIEW"}
    envelope = {
        "task": "owner/repo#8",
        "task_body_sha256": _digest(task_body),
        "task_work_status": status,
        "entry_ref": "https://github.com/owner/repo/issues/8",
        "scope_ready": True,
        "blocked": False,
        "requires_user_confirmation": False,
        "roles": [{"role": role, "next_action_tag": tags[role]} for role in roles],
    }
    projection = {"schema_version": 1, "source_ref": "kinoko34077/devflow#107", "repository": "owner/repo", "candidates": [envelope]}
    body = (
        "## Repository\n\n`owner/repo`\n\n"
        f"## Work Status\n\n`{work_status}`\n\n"
        f"## Repository State\n\n`{repository_state}`\n\n"
        + (f"## Pickup External Block Scope\n\n`{pickup_scope}`\n\n" if pickup_scope is not None else "")
        + f"## Next Action\n\n{next_action}\n\n"
        + f"{MARK_BEGIN}\n{json.dumps(projection)}\n{MARK_END}\n"
    )
    return verified_control(
        _doc("kinoko34077/devflow", 107, body, title="[REPO] repo", association=association)
    )


class _Reader:
    def __init__(self, *documents):
        self.documents = {(d.repository, d.number): d for d in documents}

    def read_issue(self, repository, number):
        return self.documents[(repository, number)]


class ListControlDocumentsTests(unittest.TestCase):
    @staticmethod
    def _issue(number, title, state="open"):
        return {"number": number, "title": title, "state": state}

    @staticmethod
    def _response(issues):
        return io.BytesIO(json.dumps(issues).encode("utf-8"))

    def test_reads_later_pages_and_deduplicates_control_numbers(self):
        first_page = [self._issue(number, f"Discussion {number}") for number in range(1, 101)]
        first_page[11] = self._issue(12, "[REPO] old-name")
        second_page = [
            self._issue(12, "[REPO] old-name"),
            self._issue(15, "[REPO] dev_agent"),
        ]
        reader = unittest.mock.Mock()
        reader.read_issue.side_effect = lambda repository, number: (repository, number)

        with patch(
            "execution_coordinator.bootstrap_pickup.urllib.request.urlopen",
            side_effect=[self._response(first_page), self._response(second_page)],
        ) as urlopen:
            result = list_control_documents("test-token", reader)

        self.assertEqual(
            (("kinoko34077/devflow", 12), ("kinoko34077/devflow", 15)),
            result,
        )
        self.assertEqual(2, urlopen.call_count)
        reader.read_issue.assert_has_calls(
            [
                unittest.mock.call("kinoko34077/devflow", 12),
                unittest.mock.call("kinoko34077/devflow", 15),
            ]
        )

    def test_lists_all_states_to_keep_page_offsets_stable_then_filters_open(self):
        first_page = [self._issue(number, f"Discussion {number}", "closed") for number in range(1, 101)]
        first_page[0] = self._issue(1, "[REPO] closed-control", "closed")
        second_page = [self._issue(15, "[REPO] dev_agent")]
        reader = unittest.mock.Mock()
        reader.read_issue.side_effect = lambda repository, number: (repository, number)

        with patch(
            "execution_coordinator.bootstrap_pickup.urllib.request.urlopen",
            side_effect=[self._response(first_page), self._response(second_page)],
        ) as urlopen:
            result = list_control_documents("test-token", reader)

        self.assertEqual((("kinoko34077/devflow", 15),), result)
        self.assertIn("state=all", urlopen.call_args_list[0].args[0].full_url)
        reader.read_issue.assert_called_once_with("kinoko34077/devflow", 15)

    @classmethod
    def _native_issue(cls, number, *, body="body", state="open", repository="kinoko34077/devflow"):
        return {
            **cls._issue(number, f"[REPO] repo-{number}", state),
            "body": body, "html_url": f"https://github.com/{repository}/issues/{number}",
            "repository_url": f"https://api.github.com/repos/{repository}",
            "user": {"id": 79015263, "login": "kinoko34077"},
            "author_association": "OWNER", "updated_at": "2026-09-28T15:00:00Z",
        }

    def _native_reader(self, rows, details=None):
        calls = []
        details = details or {row["number"]: row for row in rows}

        class Response(io.BytesIO):
            status = 200
            headers = {}

            def __init__(self, data, url):
                super().__init__(json.dumps(data).encode())
                self.url = url

            def geturl(self):
                return self.url

        def opener(request, *, timeout):
            calls.append(request.full_url)
            data = rows if "?" in request.full_url else details[int(request.full_url.rsplit("/", 1)[1])]
            return Response(data, request.full_url)

        return GitHubIssueReader(token="test-token", opener=opener), calls

    def test_native_control_listing_reuses_exact_complete_rows(self):
        # Closed history is outside this source's accepted Control set.
        # Its detail identity must not become a new portfolio-wide prerequisite.
        rows = [self._native_issue(12), self._native_issue(15),
                self._native_issue(16, state="closed", repository="other/repo")]
        reader, calls = self._native_reader(rows)
        with patch("execution_coordinator.bootstrap_pickup.urllib.request.urlopen",
                   return_value=self._response(rows)) as legacy:
            result = list_control_documents("test-token", reader)
        self.assertEqual([12, 15], [row.number for row in result])
        self.assertEqual([79015263, 79015263], [row.author_id for row in result])
        self.assertEqual(1, len(calls))
        self.assertIn("state=all", calls[0])
        legacy.assert_not_called()

    def test_native_control_listing_rejects_mismatched_row_identity(self):
        row = self._native_issue(12)
        bad = dict(row, repository_url="https://api.github.com/repos/other/repo")
        reader, calls = self._native_reader([bad], {12: row})
        with patch("execution_coordinator.bootstrap_pickup.urllib.request.urlopen",
                   return_value=self._response([bad])):
            with self.assertRaises(RuntimeError):
                list_control_documents("test-token", reader)
        self.assertTrue(all("?" in call for call in calls))

    def test_native_control_listing_rejects_conflicting_duplicate_rows(self):
        row = self._native_issue(12)
        for other in (dict(row, body="different source"),
                      dict(row, state="closed"),
                      dict(row, title="unrelated discussion")):
            for rows in ([row, other], [other, row]):
                with self.subTest(state=other["state"], title=other["title"], reversed=rows[0] is other):
                    reader, calls = self._native_reader(rows, {12: row})
                    with patch("execution_coordinator.bootstrap_pickup.urllib.request.urlopen",
                               return_value=self._response(rows)):
                        with self.assertRaisesRegex(RuntimeError, "changed|conflicting"):
                            list_control_documents("test-token", reader)
                    self.assertEqual(1, len(calls))

    def test_second_page_failure_does_not_return_partial_controls(self):
        first_page = [self._issue(number, f"Discussion {number}") for number in range(1, 101)]
        first_page[0] = self._issue(1, "[REPO] partial")
        reader = unittest.mock.Mock()

        with patch(
            "execution_coordinator.bootstrap_pickup.urllib.request.urlopen",
            side_effect=[self._response(first_page), OSError("offline")],
        ):
            with self.assertRaisesRegex(RuntimeError, "control listing"):
                list_control_documents("test-token", reader)

        reader.read_issue.assert_not_called()

    def test_malformed_issue_state_fails_with_typed_listing_error(self):
        page = [self._issue(1, "[REPO] malformed")]
        page[0]["state"] = []
        reader = unittest.mock.Mock()

        with patch(
            "execution_coordinator.bootstrap_pickup.urllib.request.urlopen",
            return_value=self._response(page),
        ):
            with self.assertRaisesRegex(RuntimeError, "invalid issue identity"):
                list_control_documents("test-token", reader)

        reader.read_issue.assert_not_called()

    def test_full_page_at_defensive_limit_fails_closed(self):
        full_page = [self._issue(number, f"Discussion {number}") for number in range(1, 101)]
        full_page[0] = self._issue(1, "[REPO] partial")
        reader = unittest.mock.Mock()

        with patch("execution_coordinator.bootstrap_pickup.CONTROL_MAX_PAGES", 1, create=True):
            with patch(
                "execution_coordinator.bootstrap_pickup.urllib.request.urlopen",
                return_value=self._response(full_page),
            ):
                with self.assertRaisesRegex(RuntimeError, "control listing"):
                    list_control_documents("test-token", reader)

        reader.read_issue.assert_not_called()


class ExactControlDocumentTests(unittest.TestCase):
    def test_reuses_canonical_resolution_and_reads_only_selected_detail(self):
        from execution_coordinator.bootstrap_pickup import list_exact_control_document

        document = _doc("kinoko34077/devflow", 15, "body", title="[REPO] dev_agent")
        sections = {"Repository": "kinoko34077/dev_agent"}
        service = unittest.mock.Mock()
        service.get_repository_control.return_value = {
            "issue_number": 15, "repository": "kinoko34077/dev_agent",
            "title": document.title, "url": document.html_url, "sections": sections,
        }
        service.is_repository_control_trusted.return_value = True
        contract = types.SimpleNamespace(validate_repository_control_sections=lambda _: None)
        core = types.SimpleNamespace(
            DevflowService=unittest.mock.Mock(return_value=service),
            parse_sections=unittest.mock.Mock(return_value=sections),
            normalize_repository=lambda value: value if "/" in value else "kinoko34077/" + value,
            WORKFLOW_CONTRACT=contract,
        )
        reader = unittest.mock.Mock()
        reader.read_issue.return_value = document
        github_reader = object()
        self.assertEqual((verified_control(document),), list_exact_control_document(
            "kinoko34077/dev_agent", reader, core=core, github_reader=github_reader))
        core.DevflowService.assert_called_once()
        self.assertIs(core.DevflowService.call_args.args[0].delegate, github_reader)
        service.get_repository_control.assert_called_once_with("kinoko34077/dev_agent")
        reader.read_issue.assert_called_once_with("kinoko34077/devflow", 15)
        core.parse_sections.assert_called_once_with("body", reject_duplicates=True)

    def test_rejects_unresolved_or_changed_control_without_broad_fallback(self):
        from execution_coordinator.bootstrap_pickup import list_exact_control_document, ControlListingError
        from dataclasses import replace

        document = _doc("kinoko34077/devflow", 15, "body", title="[REPO] dev_agent")
        original = {"issue_number": 15, "repository": "kinoko34077/dev_agent",
                    "title": document.title, "url": document.html_url,
                    "sections": {"Repository": "kinoko34077/dev_agent"}}
        for change, detail, parsed in [
            ({"issue_number": True}, document, original["sections"]),
            ({"repository": "kinoko34077/other"}, document, original["sections"]),
            ({}, replace(document, state="closed"), original["sections"]),
            ({}, replace(document, title="[REPO] other"), original["sections"]),
            ({}, replace(document, is_pull_request=True), original["sections"]),
            ({}, document, {"Repository": "kinoko34077/other"}),
        ]:
            with self.subTest(change=change, detail=detail, parsed=parsed):
                service = unittest.mock.Mock()
                service.get_repository_control.return_value = dict(original, **change)
                service.is_repository_control_trusted.return_value = True
                contract = types.SimpleNamespace(validate_repository_control_sections=lambda _: None)
                core = types.SimpleNamespace(
                    DevflowService=unittest.mock.Mock(return_value=service),
                    parse_sections=unittest.mock.Mock(return_value=parsed),
                    normalize_repository=lambda value: value if "/" in value else "kinoko34077/" + value,
                    WORKFLOW_CONTRACT=contract,
                )
                reader = unittest.mock.Mock()
                reader.read_issue.return_value = detail
                with self.assertRaises(ControlListingError):
                    list_exact_control_document("kinoko34077/dev_agent", reader,
                                                core=core, github_reader=object())
        service = unittest.mock.Mock()
        service.get_repository_control.side_effect = RuntimeError("ambiguous")
        reader = unittest.mock.Mock()
        core = types.SimpleNamespace(DevflowService=lambda _: service)
        with self.assertRaises(ControlListingError):
            list_exact_control_document("kinoko34077/dev_agent", reader, core=core, github_reader=object())
        reader.read_issue.assert_not_called()


class ExactControlDiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.document = _doc("kinoko34077/devflow", 15, "body", title="[REPO] dev_agent")
        self.sections = {"Repository": "kinoko34077/dev_agent"}
        self.service = unittest.mock.Mock()
        self.control = {"issue_number": 15, "repository": "kinoko34077/dev_agent",
                        "title": self.document.title, "url": self.document.html_url,
                        "sections": self.sections}
        self.service.get_repository_control.return_value = self.control
        self.service.is_repository_control_trusted.return_value = True
        self.core = types.SimpleNamespace(
            DevflowService=unittest.mock.Mock(return_value=self.service),
            parse_sections=unittest.mock.Mock(return_value=self.sections),
            normalize_repository=lambda value: value if "/" in value else "kinoko34077/"+value,
            WORKFLOW_CONTRACT=types.SimpleNamespace(validate_repository_control_sections=lambda _: None),
        )
        self.reader = unittest.mock.Mock()
        self.reader.read_issue.return_value = self.document
        self.github = unittest.mock.Mock()

    def failure(self, phase, step, reason, classifier=None):
        from execution_coordinator.bootstrap_pickup import list_exact_control_document, ControlListingError
        with self.assertRaises(ControlListingError) as ctx:
            list_exact_control_document("kinoko34077/dev_agent", self.reader, core=self.core,
                github_reader=self.github, read_failure_code=classifier)
        self.assertEqual(str(ctx.exception), "exact Control could not be resolved and verified")
        fields = ctx.exception.diagnostic.public_fields()
        self.assertEqual((fields["control_failure_phase"], fields["control_failure_step"],
                          fields["control_failure_reason"]), (phase, step, reason))
        self.assertNotIn("secret", str(fields))

    def test_resolution_distinguishes_canonical_and_read_steps(self):
        class SourceError(RuntimeError):
            pass
        classify = lambda x: "GITHUB_HTTP_403_RATE_LIMIT" if isinstance(x, SourceError) else "UNKNOWN"
        for method, step in (
            ("list_issues", "CONTROL_LIST"), ("get_issue", "BOOTSTRAP_REQUEST"),
            ("get_file", "TARGET_PROVENANCE"), ("list_issue_comments", "BOOTSTRAP_COMPLETION"),
        ):
            with self.subTest(method=method):
                self.github.reset_mock(side_effect=True)
                getattr(self.github, method).side_effect = SourceError("secret")
                self.service.get_repository_control.side_effect = (
                    lambda _repo, meth=method: getattr(self.core.DevflowService.call_args.args[0], meth)("ignored"))
                self.failure("RESOLUTION", step, "GITHUB_HTTP_403_RATE_LIMIT", classify)
                self.reader.read_issue.assert_not_called()
        self.service.get_repository_control.side_effect = SourceError("secret")
        self.failure("RESOLUTION", "CANONICAL_RESOLVER", "GITHUB_HTTP_403_RATE_LIMIT", classify)

    def test_exact_detail_failure_and_malformed_resolve(self):
        from execution_coordinator.github_state import GitHubApiError
        self.reader.read_issue.return_value = None
        self.failure("EXACT_DETAIL", "NATIVE_DETAIL", "UNKNOWN")
        self.reader.read_issue.side_effect = GitHubApiError("secret", issue_read_reason="GITHUB_HTTP_404")
        self.failure("EXACT_DETAIL", "NATIVE_DETAIL", "GITHUB_HTTP_404")
        self.reader.read_issue.side_effect = None
        self.reader.reset_mock()
        self.service.get_repository_control.return_value = {"issue_number": 15}
        self.failure("RESOLVED_IDENTITY", "IDENTITY", "RESOLVED_CONTROL_MALFORMED")
        self.reader.read_issue.assert_not_called()

    def test_detail_schema_change_and_lost_trust(self):
        from dataclasses import replace
        self.core.parse_sections.side_effect = ValueError("secret")
        self.failure("DETAIL_SCHEMA", "SCHEMA", "CONTROL_SCHEMA_INVALID")
        # The pinned canonical parse_sections raises an untyped DevflowMCPError
        # on duplicate headings; its shared classifier gives this generic code.
        self.failure("DETAIL_SCHEMA", "SCHEMA", "CONTROL_SCHEMA_INVALID",
                     lambda _: "DEVFLOW_READ_UNAVAILABLE")
        self.core.parse_sections.side_effect = None
        self.reader.read_issue.return_value = replace(self.document, state="closed")
        self.core.parse_sections.reset_mock()
        self.failure("DETAIL_CHANGED", "IDENTITY", "CONTROL_CHANGED")
        self.core.parse_sections.assert_not_called()
        self.reader.read_issue.return_value = self.document
        self.core.parse_sections.return_value = {"Repository": "different/repo"}
        self.failure("DETAIL_CHANGED", "SCHEMA", "CONTROL_CHANGED")
        self.core.parse_sections.return_value = self.sections
        self.service.is_repository_control_trusted.return_value = False
        self.failure("TRUST_RECHECK", "CANONICAL_TRUST", "CONTROL_TRUST_NOT_VERIFIED")

    def test_recheck_provenance_phase_separate_from_resolution(self):
        class SourceError(RuntimeError):
            pass
        classify = lambda x: "GITHUB_HTTP_429" if isinstance(x, SourceError) else "UNKNOWN"
        self.github.get_file.side_effect = [dict(content="original"), SourceError("secret")]
        def resolved(_):
            self.core.DevflowService.call_args.args[0].get_file("ignored")
            return self.control
        self.service.get_repository_control.side_effect = resolved
        self.service.is_repository_control_trusted.side_effect = (
            lambda *_: self.core.DevflowService.call_args.args[0].get_file("ignored"))
        self.failure("TRUST_RECHECK", "TARGET_PROVENANCE", "GITHUB_HTTP_429", classify)
        self.assertEqual(2, self.github.get_file.call_count)

    def test_forged_reason_is_not_exposed(self):
        from execution_coordinator.bootstrap_pickup import canonical_read_classifier
        class SourceError(RuntimeError):
            pass
        tools = types.SimpleNamespace(
            devflow_mcp_core=types.SimpleNamespace(DevflowMCPError=SourceError),
            devflow_read_errors=types.SimpleNamespace(failure_reason_code=lambda _: "secret"))
        self.service.get_repository_control.side_effect = SourceError("private data")
        self.failure("RESOLUTION", "CANONICAL_RESOLVER", "UNKNOWN", canonical_read_classifier(tools))
        fake = RuntimeError("secret")
        fake.reason_code = "GITHUB_HTTP_429"
        tools.devflow_read_errors.failure_reason_code = lambda _: "GITHUB_HTTP_429"
        self.service.get_repository_control.side_effect = fake
        self.failure("RESOLUTION", "CANONICAL_RESOLVER", "UNKNOWN", canonical_read_classifier(tools))


class CanonicalControlTrustTests(unittest.TestCase):
    def _core(self, service):
        sections = {
            "Repository": "owner/repo",
            "Repository State": "ACTIVE",
            "Work Status": "AUDITED",
            "Next Action": "[IMPLEMENT] continue",
        }
        contract = types.SimpleNamespace(validate_repository_control_sections=lambda values: None)
        core = types.SimpleNamespace(
            parse_sections=unittest.mock.Mock(return_value=sections),
            normalize_repository=lambda value: value if "/" in value else "owner/" + value,
            WORKFLOW_CONTRACT=contract,
        )
        return core

    def test_shared_api_decision_supersedes_association_and_binds_exact_snapshot(self):
        from dataclasses import replace

        from execution_coordinator.bootstrap_pickup import _verify_control_document

        document = replace(
            _control(association="NONE"),
            author_id=41898282,
            author_login="github-actions[bot]",
            updated_at="2026-12-07T08:00:00Z",
        )
        service = unittest.mock.Mock()
        service.is_repository_control_trusted.return_value = True
        core = self._core(service)

        verified = _verify_control_document(document, core=core, service=service)

        self.assertTrue(has_canonical_control_trust(verified))
        issue = service.is_repository_control_trusted.call_args.args[0]
        self.assertEqual(
            {"id": 41898282, "login": "github-actions[bot]"},
            issue["user"],
        )
        self.assertEqual("NONE", issue["author_association"])
        self.assertFalse(
            has_canonical_control_trust(
                replace(verified, body=verified.body + "\nchanged")
            )
        )

    def test_shared_api_rejection_and_read_failure_remain_fail_closed(self):
        from execution_coordinator.bootstrap_pickup import (
            ControlTrustReadError,
            _verify_control_document,
        )

        document = _control(association="OWNER")
        service = unittest.mock.Mock()
        service.is_repository_control_trusted.return_value = False
        rejected = _verify_control_document(document, core=self._core(service), service=service)
        self.assertFalse(has_canonical_control_trust(rejected))

        service.is_repository_control_trusted.side_effect = RuntimeError("source unavailable")
        with self.assertRaises(ControlTrustReadError):
            _verify_control_document(document, core=self._core(service), service=service)


class ControlReadFailureBoundaryTests(unittest.TestCase):
    def test_untrusted_document_is_rejected_before_schema_and_excluded(self):
        from execution_coordinator.bootstrap_pickup import _verify_control_document

        fake = _doc("kinoko34077/devflow", 999999, "not a Control", title="[REPO] fake", association="NONE")
        service = unittest.mock.Mock()
        service.is_repository_control_trusted.return_value = False
        core = types.SimpleNamespace(
            normalize_repository=lambda value: "kinoko34077/" + value,
            parse_sections=unittest.mock.Mock(side_effect=ValueError("invalid schema")),
            DevflowService=unittest.mock.Mock(return_value=service),
        )
        reader = unittest.mock.Mock()
        reader.read_issue.return_value = fake
        raw = [{"number": fake.number, "title": fake.title, "state": "open"}]
        with patch("execution_coordinator.bootstrap_pickup.urllib.request.urlopen",
                   return_value=io.BytesIO(json.dumps(raw).encode())):
            self.assertEqual((), list_control_documents("", reader, core=core, github_reader=object()))
        core.parse_sections.assert_not_called()
        service.is_repository_control_trusted.assert_called_once()

    def test_unavailable_provenance_does_not_become_a_conclusive_rejection(self):
        from execution_coordinator.bootstrap_pickup import _ControlProvenanceReader, ControlTrustReadError

        delegate = unittest.mock.Mock()
        delegate.get_issue.side_effect = ValueError("read failed")
        delegate.get_file.return_value = None
        reader = _ControlProvenanceReader(delegate)
        # The canonical verifier's historical catch list includes ValueError,
        # but the adapter preserves actual read failures outside that list.
        with self.assertRaises(ControlTrustReadError):
            reader.get_issue("kinoko34077/devflow", 718)
        with self.assertRaises(ControlTrustReadError):
            reader.get_file("kinoko34077/example", ".github/repository-bootstrap.json")

    def test_trusted_malformed_control_remains_fail_closed(self):
        from execution_coordinator.bootstrap_pickup import _verify_control_document, ControlTrustReadError

        service = unittest.mock.Mock()
        service.is_repository_control_trusted.return_value = True
        core = types.SimpleNamespace(
            normalize_repository=lambda value: "kinoko34077/" + value,
            parse_sections=unittest.mock.Mock(side_effect=ValueError("invalid schema")),
        )
        with self.assertRaises(ControlTrustReadError):
            _verify_control_document(
                _doc("kinoko34077/devflow", 107, "malformed", title="[REPO] repo"),
                core=core, service=service,
            )


class _Store:
    def __init__(self):
        self.body = render_issue_body("# state\n", CoordinatorState.empty())

    def load_body(self):
        return self.body

    def save_body(self, body):
        self.body = body

    def add_comment(self, _body):
        pass


class _Gateway:
    def __init__(self, store):
        self.store = store
        self.calls = []

    def mutate(self, *, operation, payload, idempotency_key):
        self.calls.append(operation)
        return apply_mutation(self.store, operation=operation, payload=payload, idempotency_key=idempotency_key, now=NOW)


def _gather(control, *, task_body=TASK_BODY, store=None, worker="claude:s1", agents=True, published=frozenset()):
    store = store or _Store()
    reader = _Reader(control, _doc("owner/repo", 8, task_body))
    return gather_evidence(
        GatherInputs(target_repository="owner/repo", worker_id=worker, control_documents=(control,),
                     agents_md_read=agents, published=published),
        issue_reader=reader, state_reader=store, now=NOW,
    )


class GatherEvidenceTests(unittest.TestCase):
    def test_valid_control_projects_claimable_candidate(self):
        evidence, candidates = _gather(_control())
        self.assertEqual("chat-worker-bootstrap-evidence.v1", evidence["schema_version"])
        self.assertTrue(evidence["coordinator_state_read"])
        self.assertTrue(evidence["frontier"]["complete"])
        [item] = evidence["frontier"]["candidates"]
        self.assertEqual(("owner/repo#8", "implementer", "IMPLEMENT", "CLAIMABLE"),
                         (item["task_ref"], item["role"], item["action"], item["claimability"]))
        self.assertEqual(candidate_fingerprint(candidates[0]), item["fingerprint"])
        self.assertEqual("2026-09-28T16:10:00Z", evidence["fresh_until"])

    def test_control_summary_flags(self):
        self.assertTrue(control_summary(_control(next_action="`[HUMAN_GATE] decide`"))["human_gate"])
        self.assertTrue(control_summary(_control(work_status="BLOCKED"))["external_blocker"])
        # Canonical Devflow verification is authoritative even when GitHub's
        # association label is NONE.
        self.assertTrue(control_summary(_control(association="NONE"))["trusted"])
        self.assertEqual("PARKED", control_summary(_control(repository_state="PARKED"))["repository_state"])

    def test_control_blocked_default_requires_explicit_scope(self):
        self.assertTrue(control_summary(_control(work_status="BLOCKED"))["external_blocker"])
        for value in ("", "UNRECOGNIZED", "CANDIDATE_SCOPED_SUFFIX"):
            self.assertTrue(
                control_summary(_control(work_status="BLOCKED", pickup_scope=value))["external_blocker"]
            )
        # Duplicate declaration must not authorize scoped admission.
        dup = "CANDIDATE_SCOPED`\n\n## Pickup External Block Scope\n\n`CANDIDATE_SCOPED"
        self.assertTrue(control_summary(_control(work_status="BLOCKED", pickup_scope=dup))["external_blocker"])
        for value in ("candidate_scoped", "CANDIDATE_scoped", "CANDIDATE_SCOPED\\nother value"):
            self.assertTrue(
                control_summary(_control(work_status="BLOCKED", pickup_scope=value))["external_blocker"]
            )
        # A candidate-scope example inside a fenced code block must not act
        # as an authorization. The added ## Example End heading deliberately
        # makes the naive section parser return exactly CANDIDATE_SCOPED.
        source = _control(work_status="BLOCKED")
        fenced = source.body.replace(
            "## Next Action\n\n",
            "## Next Action\n\n```markdown\n## Pickup External Block Scope\n\n"
            "`CANDIDATE_SCOPED`\n## Example End\n```\n\n",
        )
        self.assertNotEqual(fenced, source.body)
        fenced_doc = _doc("kinoko34077/devflow", 107, fenced, title="[REPO] repo")
        self.assertTrue(control_summary(fenced_doc)["external_blocker"])
        # These are genuine source replacements: code-fence variants must
        # not turn the visually displayed sample into a Control permission.
        for opening, closing, middle in (
            ("```markdown", "```", ""),
            ("~~~markdown", "~~~", ""),
            ("````markdown", "````", "```not-a-valid-closing-line\n"),
        ):
            with self.subTest(opening=opening):
                spoof = source.body.replace(
                    "## Next Action\n\n",
                    "## Next Action\n\n" + opening + "\n" + middle
                    + "## Pickup External Block Scope\n\n`CANDIDATE_SCOPED`\n"
                    + "## Example End\n" + closing + "\n\n",
                )
                self.assertNotEqual(spoof, source.body)
                self.assertTrue(
                    control_summary(_doc("kinoko34077/devflow", 107, spoof, title="[REPO] repo"))["external_blocker"]
                )

    def test_fenced_decoy_and_real_heading_fail_closed_on_duplicate(self):
        for real_value in ("UNRECOGNIZED", "CANDIDATE_SCOPED"):
            with self.subTest(real_value=real_value):
                original = _control(work_status="BLOCKED", pickup_scope=real_value)
                decoy = ("```markdown\n"
                         "## Pickup External Block Scope\n\n"
                         "`CANDIDATE_SCOPED`\n## Example End\n```\n\n")
                changed = original.body.replace("## Pickup External Block Scope\n\n",
                                                decoy + "## Pickup External Block Scope\n\n")
                self.assertNotEqual(changed, original.body)
                # _sections sees both headings and refuses ambiguous values,
                # even when exactly one of the headings is not fenced.
                doc = _doc("kinoko34077/devflow", 107, changed, title="[REPO] repo")
                self.assertTrue(control_summary(doc)["external_blocker"])

    def test_html_comment_scope_example_is_not_authority(self):
        original = _control(work_status="BLOCKED")
        example = ("<!--\n## Pickup External Block Scope\n\n"
                   "`CANDIDATE_SCOPED`\n## Example End\n-->\n\n")
        changed = original.body.replace("## Next Action\n\n", "## Next Action\n\n" + example)
        self.assertNotEqual(changed, original.body)
        doc = _doc("kinoko34077/devflow", 107, changed, title="[REPO] repo")
        self.assertTrue(control_summary(doc)["external_blocker"])
    def test_candidate_scope_requires_trusted_control_authority(self):
        other = _control(work_status="BLOCKED", pickup_scope="CANDIDATE_SCOPED", association="NONE")
        self.assertTrue(control_summary(other)["trusted"])
        self.assertFalse(control_summary(other)["external_blocker"])
        valid = _control(work_status="BLOCKED", pickup_scope="CANDIDATE_SCOPED")
        wrong_title = _doc("kinoko34077/devflow", 107, valid.body, title="[REPO] another")
        self.assertFalse(control_summary(wrong_title)["trusted"])
        self.assertTrue(control_summary(wrong_title)["external_blocker"])
        self.assertFalse(control_summary(_control(work_status="AUDITED", pickup_scope="CANDIDATE_SCOPED"))["external_blocker"])

    def test_explicit_scoped_block_does_not_override_candidate_or_human_gates(self):
        control = _control(work_status="BLOCKED", pickup_scope="CANDIDATE_SCOPED")
        self.assertFalse(control_summary(control)["external_blocker"])
        evidence, _ = _gather(control)
        [candidate] = evidence["frontier"]["candidates"]
        self.assertEqual("CLAIMABLE", candidate["claimability"])
        self.assertFalse(candidate["external_blocker"])
        human_control = _control(
            work_status="BLOCKED", pickup_scope="CANDIDATE_SCOPED",
            next_action="`[HUMAN_GATE] approval needed`",
        )
        self.assertTrue(control_summary(human_control)["human_gate"])
        blocked = _doc(
            "kinoko34077/devflow", 107,
            control.body.replace('"blocked": false', '"blocked": true'),
            title="[REPO] repo",
        )
        blocked = verified_control(blocked)
        blocked_evidence, _ = _gather(blocked)
        [blocked_candidate] = blocked_evidence["frontier"]["candidates"]
        self.assertTrue(blocked_candidate["external_blocker"])

    def test_stale_digest_leaves_frontier_incomplete(self):
        evidence, candidates = _gather(_control(task_body="old body"), task_body=TASK_BODY)
        self.assertFalse(evidence["frontier"]["complete"])
        self.assertEqual((), candidates)

    def test_live_claim_is_reported_as_conflict(self):
        store = _Store()
        _Gateway(store).mutate(operation="claim", payload={"task": "owner/repo#8", "role": "implementer", "worker_id": "codex:other"}, idempotency_key="k")
        evidence, _ = _gather(_control(), store=store)
        self.assertEqual("BLOCKED_LIVE", evidence["frontier"]["candidates"][0]["claimability"])

    def test_reviewer_independence_conflict_for_same_worker(self):
        store = _Store()
        _Gateway(store).mutate(operation="claim", payload={"task": "owner/repo#8", "role": "implementer", "worker_id": "claude:s1"}, idempotency_key="k")
        evidence, _ = _gather(_control(roles=("reviewer",), status="AWAITING_REVIEW"), store=store)
        [item] = evidence["frontier"]["candidates"]
        self.assertEqual("reviewer", item["role"])
        self.assertTrue(item["reviewer_independence_conflict"])

    def test_published_by_this_attempt_is_marked(self):
        evidence, _ = _gather(_control(), published=frozenset({("owner/repo#8", Role.IMPLEMENTER)}))
        self.assertTrue(evidence["frontier"]["candidates"][0]["published_by_this_attempt"])

    def test_no_or_duplicate_control_gives_no_frontier(self):
        store = _Store()
        evidence, candidates = gather_evidence(
            GatherInputs(target_repository="other/repo", worker_id="claude:s1", control_documents=(_control(),), agents_md_read=True),
            issue_reader=_Reader(), state_reader=store, now=NOW,
        )
        self.assertFalse(evidence["coordinator_state_read"])
        self.assertEqual((), candidates)


def _portfolio_control(repository, control_number, task_number, *, priority="P2", metadata=True, next_action="`[IMPLEMENT] task`", ready_at=None, work_class=None):
    task_body = f"## Scope\n\n{repository} bounded task"
    role = Role.IMPLEMENTER
    task_ref = f"{repository}#{task_number}"
    entry_ref = f"https://github.com/{repository}/issues/{task_number}"
    candidate = ClaimCandidate(
        task=task_ref, role=role, entry_ref=entry_ref, conflict_keys=(),
        scope_ready=True, blocked=False, requires_user_confirmation=False,
    )
    source_ref = f"kinoko34077/devflow#{control_number}"
    envelope = {
        "task": task_ref,
        "task_body_sha256": _digest(task_body),
        "task_work_status": "READY_FOR_IMPLEMENTATION",
        "entry_ref": entry_ref,
        "scope_ready": True,
        "blocked": False,
        "requires_user_confirmation": False,
        "roles": [{"role": "implementer", "next_action_tag": "IMPLEMENT"}],
    }
    projection = {"schema_version": 1, "source_ref": source_ref, "repository": repository, "candidates": [envelope]}
    portfolio = {
        "schema_version": "execution-portfolio-metadata.v1",
        "source_ref": source_ref,
        "repository": repository,
        "entries": [{
            "task": task_ref, "role": "implementer", "task_body_sha256": _digest(task_body),
            "candidate_fingerprint": candidate_fingerprint(candidate), "controller_urgency": None,
            "dependency_ready": True, "dependency_order": task_number,
            "readiness_class": "IMPLEMENT", "ready_at": ready_at,
            "required_capabilities": ["python"], "required_environment": ["windows"],
            "observed_at": "2026-09-28T15:55:00Z", "fresh_until": "2026-09-28T16:10:00Z",
        }],
    }
    if work_class is not None:
        portfolio["entries"][0]["work_class"] = work_class
    pblock = (
        "\n<!-- DEVFLOW_EXECUTION_PORTFOLIO_METADATA_V1_BEGIN -->\n"
        + json.dumps(portfolio)
        + "\n<!-- DEVFLOW_EXECUTION_PORTFOLIO_METADATA_V1_END -->\n"
    ) if metadata else ""
    body = (
        f"## Repository\n\n`{repository}`\n\n"
        "## Work Status\n\n`READY_FOR_IMPLEMENTATION`\n\n"
        "## Repository State\n\n`ACTIVE`\n\n"
        f"## Priority\n\n`{priority}`\n\n"
        f"## Next Action\n\n{next_action}\n\n"
        f"{MARK_BEGIN}\n{json.dumps(projection)}\n{MARK_END}\n"
        + pblock
    )
    name = repository.split("/", 1)[1]
    return (
        verified_control(_doc("kinoko34077/devflow", control_number, body, title=f"[REPO] {name}")),
        _doc(repository, task_number, task_body),
        candidate,
    )


class PortfolioGatherEvidenceTests(unittest.TestCase):
    def test_targeted_explicit_audit_class_uses_same_bound_metadata_as_portfolio(self):
        control, task, _candidate = _portfolio_control(
            "owner/a", 201, 8, work_class="audit",
        )
        targeted, _ = gather_evidence(
            GatherInputs(
                target_repository="owner/a", worker_id="chatgpt:s1",
                control_documents=(control,), agents_md_read=True,
            ),
            issue_reader=_Reader(control, task), state_reader=_Store(), now=NOW,
        )
        portfolio, _ = gather_evidence(
            GatherInputs(
                target_repository=None, worker_id="chatgpt:s1",
                control_documents=(control,), agents_md_read=True,
            ),
            issue_reader=_Reader(control, task), state_reader=_Store(), now=NOW,
        )
        self.assertTrue(targeted["frontier"]["complete"])
        self.assertEqual("audit", targeted["frontier"]["candidates"][0]["work_class"])
        self.assertEqual("audit", portfolio["frontier"]["candidates"][0]["work_class"])

    def test_targeted_legacy_control_keeps_existing_role_fallback(self):
        control, task, _ = _portfolio_control("owner/a", 201, 8, metadata=False)
        evidence, _ = gather_evidence(
            GatherInputs(
                target_repository="owner/a", worker_id="chatgpt:s1",
                control_documents=(control,), agents_md_read=True,
            ),
            issue_reader=_Reader(control, task), state_reader=_Store(), now=NOW,
        )
        self.assertTrue(evidence["frontier"]["complete"])
        self.assertNotIn("work_class", evidence["frontier"]["candidates"][0])

    def test_targeted_invalid_and_stale_advertised_class_fails_closed(self):
        control, task, _ = _portfolio_control("owner/a", 201, 8, work_class="audit")
        invalid = _doc(
            "kinoko34077/devflow", 201,
            control.body.replace('"work_class": "audit"', '"work_class": "invalid"'),
            title=control.title,
        )
        for observed_control, now in (
            (invalid, NOW),
            (control, NOW + timedelta(minutes=11)),
        ):
            with self.subTest(malformed=observed_control is invalid):
                evidence, _ = gather_evidence(
                    GatherInputs(
                        target_repository="owner/a", worker_id="chatgpt:s1",
                        control_documents=(observed_control,), agents_md_read=True,
                    ),
                    issue_reader=_Reader(observed_control, task),
                    state_reader=_Store(), now=now,
                )
                self.assertFalse(evidence["frontier"]["complete"])
                self.assertEqual([], evidence["frontier"]["candidates"])

    def test_null_target_builds_complete_two_repository_frontier(self):
        ca, ta, _ = _portfolio_control("owner/a", 201, 8, priority="P1")
        cb, tb, _ = _portfolio_control("owner/b", 202, 9, priority="P2")
        evidence, candidates = gather_evidence(
            GatherInputs(target_repository=None, worker_id="chatgpt:s1", control_documents=(ca, cb), agents_md_read=True),
            issue_reader=_Reader(ca, cb, ta, tb), state_reader=_Store(), now=NOW,
        )
        self.assertTrue(evidence["coordinator_state_read"])
        self.assertTrue(evidence["frontier"]["complete"])
        self.assertEqual(2, len(candidates))
        by_task = {item["task_ref"]: item for item in evidence["frontier"]["candidates"]}
        self.assertEqual([1, 1, 0, 8, 1, 1, ""], by_task["owner/a#8"]["rank_key"])
        self.assertEqual(["python"], by_task["owner/a#8"]["required_capabilities"])
        self.assertEqual(["windows"], by_task["owner/a#8"]["required_environment"])
        self.assertEqual([2, 1, 0, 9, 1, 1, ""], by_task["owner/b#9"]["rank_key"])

    def test_future_ready_at_is_filtered_by_existing_ranker_semantics(self):
        ca, ta, _ = _portfolio_control("owner/a", 201, 8, ready_at="2026-09-28T16:05:00Z")
        cb, tb, _ = _portfolio_control("owner/b", 202, 9)
        evidence, candidates = gather_evidence(
            GatherInputs(target_repository=None, worker_id="chatgpt:s1", control_documents=(ca, cb), agents_md_read=True),
            issue_reader=_Reader(ca, cb, ta, tb), state_reader=_Store(), now=NOW,
        )
        self.assertTrue(evidence["frontier"]["complete"])
        self.assertEqual(2, len(candidates))
        self.assertEqual(["owner/b#9"], [item["task_ref"] for item in evidence["frontier"]["candidates"]])

    def test_missing_metadata_on_one_published_candidate_makes_frontier_incomplete(self):
        ca, ta, _ = _portfolio_control("owner/a", 201, 8)
        cb, tb, _ = _portfolio_control("owner/b", 202, 9, metadata=False)
        evidence, _ = gather_evidence(
            GatherInputs(target_repository=None, worker_id="chatgpt:s1", control_documents=(ca, cb), agents_md_read=True),
            issue_reader=_Reader(ca, cb, ta, tb), state_reader=_Store(), now=NOW,
        )
        self.assertTrue(evidence["coordinator_state_read"])
        self.assertFalse(evidence["frontier"]["complete"])

    def test_human_gated_repository_is_not_enumerated_into_other_repository_work(self):
        ca, ta, _ = _portfolio_control("owner/a", 201, 8, next_action="`[HUMAN_GATE] decide`")
        cb, tb, _ = _portfolio_control("owner/b", 202, 9)
        evidence, candidates = gather_evidence(
            GatherInputs(target_repository=None, worker_id="chatgpt:s1", control_documents=(ca, cb), agents_md_read=True),
            issue_reader=_Reader(ca, cb, ta, tb), state_reader=_Store(), now=NOW,
        )
        self.assertTrue(evidence["frontier"]["complete"])
        self.assertEqual(["owner/b#9"], [item["task_ref"] for item in evidence["frontier"]["candidates"]])
        self.assertEqual(("owner/b#9",), tuple(candidate.task for candidate in candidates))


class ExecuteSelectionTests(unittest.TestCase):
    def _result(self, candidate, **overrides):
        result = {
            "disposition": "CLAIM_AND_WORK", "claim_required": True, "task_ref": candidate.task,
            "role": candidate.role.value, "claim_candidate_fingerprint": candidate_fingerprint(candidate),
            "coordinator_worker_id": "claude:s1",
        }
        result.update(overrides)
        return result

    def test_claims_then_acknowledges_once(self):
        _, candidates = _gather(_control())
        store = _Store()
        gateway = _Gateway(store)
        session = execute_selection(self._result(candidates[0]), candidates, gateway, claim_key="a:claim", acknowledge_key="a:ack")
        self.assertEqual(["claim", "acknowledge"], gateway.calls)
        self.assertIsNotNone(session.claim_id)

    def test_explicit_base_is_bound_to_existing_claim_and_ack(self):
        from execution_coordinator.query import get_state
        _, candidates = _gather(_control())
        store = _Store()
        gateway = _Gateway(store)
        head = "a" * 40
        session = execute_selection(self._result(candidates[0]), candidates, gateway,
                                    claim_key="pinned:claim", acknowledge_key="pinned:ack",
                                    base_sha=head)
        claim = get_state(store).claims[session.claim_id]
        self.assertEqual(head, claim.base_sha)
        self.assertEqual(session.generation, claim.generation)
        self.assertEqual(["claim", "acknowledge"], gateway.calls)

    def test_invalid_explicit_base_refused_before_claim(self):
        _, candidates = _gather(_control())
        gateway = _Gateway(_Store())
        for base in ("", "A"*40, "a"*39, True):
            with self.subTest(base=base), self.assertRaises(ValueError):
                execute_selection(self._result(candidates[0]), candidates, gateway,
                                  claim_key="a", acknowledge_key="b", base_sha=base)
        with self.assertRaises(ValueError):
            execute_selection(self._result(candidates[0], role="reviewer"), candidates,
                              gateway, claim_key="a", acknowledge_key="b", base_sha="a"*40)
        self.assertEqual([], gateway.calls)

    def test_changed_candidate_is_not_claimed(self):
        _, candidates = _gather(_control())
        gateway = _Gateway(_Store())
        with self.assertRaises(SelectionChanged):
            execute_selection(self._result(candidates[0], claim_candidate_fingerprint="sha256:" + "0" * 64),
                              candidates, gateway, claim_key="a:claim", acknowledge_key="a:ack")
        self.assertEqual([], gateway.calls)

    def test_non_work_disposition_is_refused(self):
        _, candidates = _gather(_control())
        with self.assertRaises(ValueError):
            execute_selection(self._result(candidates[0], disposition="NEEDS_HUMAN"), candidates, _Gateway(_Store()),
                              claim_key="a", acknowledge_key="b")

    def test_conflicting_claim_rejection_ends_cycle(self):
        _, candidates = _gather(_control())
        store = _Store()
        _Gateway(store).mutate(operation="claim", payload={"task": "owner/repo#8", "role": "implementer", "worker_id": "codex:other"}, idempotency_key="k")
        gateway = _Gateway(store)
        with self.assertRaises(CoordinationError):
            execute_selection(self._result(candidates[0]), candidates, gateway, claim_key="a:claim", acknowledge_key="a:ack")
        self.assertEqual(["claim"], gateway.calls)


class RunPickupWiringTests(unittest.TestCase):
    def test_read_only_cycle_delegates_classification(self):
        seen = {}

        def build_request(observation, *, target_repository, work_intent, now):
            return {"worker_system": "claude", "worker_session_id": "s1", "execution_attempt_id": "s1:c1", "target_repository": target_repository}

        def classify(request, evidence):
            seen["evidence"] = evidence
            return {"claim_required": False, "disposition": "NO_ELIGIBLE_WORK"}

        tools = types.SimpleNamespace(
            chat_worker_profile=types.SimpleNamespace(build_request=build_request),
            chat_worker_bootstrap=types.SimpleNamespace(classify=classify, validate_result=lambda result: None),
        )
        control = _control()
        outcome = run_pickup(
            target_repository="owner/repo", observation={}, work_intent="なんか作業して", devflow_tools=tools,
            issue_reader=_Reader(control, _doc("owner/repo", 8, TASK_BODY)), state_reader=_Store(),
            control_documents=(control,), agents_md_read=True, now=NOW,
        )
        self.assertIsNone(outcome["claim_id"])
        self.assertEqual(1, len(seen["evidence"]["frontier"]["candidates"]))


class ExactPickupReadTests(unittest.TestCase):
    HEAD = "a" * 40
    TARGET = "owner/repo#8"

    def setUp(self):
        self.control = _control()
        self.reader = _Reader(self.control, _doc("owner/repo", 8, TASK_BODY))
        self.profile = unittest.mock.Mock()
        self.profile.build_request.return_value = {
            "worker_system": "claude", "worker_session_id": "s1",
            "execution_attempt_id": "s1:c1", "target_repository": "owner/repo",
        }
        self.classifier = unittest.mock.Mock()
        self.classifier.normalize_request.side_effect = lambda req: dict(req)
        self.classifier.classify.return_value = {
            "claim_required": True, "disposition": "CLAIM_AND_WORK",
            "target_repository": "owner/repo", "task_ref": self.TARGET,
            "role": "implementer", "action": "IMPLEMENT",
        }
        self.tools = types.SimpleNamespace(
            chat_worker_profile=self.profile,
            chat_worker_bootstrap=self.classifier,
        )
        # The real classifier has the optional work class vocabulary.
        self.classifier.WORK_CLASSES = None
        self.head_reader = unittest.mock.Mock(return_value=self.HEAD)

    def pickup(self, **overrides):
        args = dict(
            target_repository="owner/repo", observation={}, work_intent="audit text",
            devflow_tools=self.tools, issue_reader=self.reader, state_reader=_Store(),
            control_documents=(self.control,), agents_md_read=True, now=NOW,
            target_task_ref=self.TARGET, expected_head=self.HEAD, read_head=self.head_reader,
        )
        args.update(overrides)
        return run_pickup(**args)

    def test_exact_read_uses_existing_classifier_and_never_expires(self):
        with patch("execution_coordinator.bootstrap_pickup._expire_stale_before_pickup") as expire:
            result = self.pickup()
        expire.assert_not_called()
        self.assertEqual([unittest.mock.call("owner/repo")] * 2, self.head_reader.call_args_list)
        self.assertEqual(self.TARGET, self.classifier.classify.call_args.args[0]["target_task_ref"])
        self.assertIsNone(result["claim_id"])
        self.assertNotIn("session", result)
        self.assertEqual(
            {"task_ref": self.TARGET, "expected_head": self.HEAD,
             "head_matched_at_both_reads": True, "read_only": True,
             "can_authorize_execution": False},
            result["exact_target_observation"],
        )

    def test_exact_mode_refuses_gateway_before_any_read_or_expiry(self):
        gateway_factory = unittest.mock.Mock()
        with patch("execution_coordinator.bootstrap_pickup.gather_evidence") as gather:
            with patch("execution_coordinator.bootstrap_pickup._expire_stale_before_pickup") as expire:
                with self.assertRaisesRegex(ValueError, "read-only"):
                    self.pickup(gateway_factory=gateway_factory)
        for mock in (gateway_factory, self.head_reader, self.profile.build_request, gather, expire):
            mock.assert_not_called()

    def test_missing_or_malformed_binding_is_not_broad_pickup(self):
        for changes in ({"target_task_ref": None}, {"expected_head": None},
                        {"expected_head": "a" * 39}, {"expected_head": "A" * 40},
                        {"read_head": None}, {"target_repository": None}):
            with self.subTest(changes=changes):
                with self.assertRaises(ValueError):
                    self.pickup(**changes)
        self.head_reader.assert_not_called()
        self.classifier.classify.assert_not_called()

    def test_head_mismatch_or_unavailable_stops_before_frontier(self):
        for effect in (["b" * 40], [None], [OSError("offline")]):
            with self.subTest(effect=effect):
                self.head_reader.side_effect = effect
                with patch("execution_coordinator.bootstrap_pickup.gather_evidence") as gather:
                    with self.assertRaises(SelectionChanged):
                        self.pickup()
                gather.assert_not_called()
        self.classifier.classify.assert_not_called()

    def test_head_changed_after_classification_is_not_accepted(self):
        self.head_reader.side_effect = [self.HEAD, "b" * 40]
        with self.assertRaisesRegex(SelectionChanged, "HEAD"):
            self.pickup()
        self.classifier.classify.assert_called_once()

    def test_lost_constraint_and_wrong_result_never_return_selection(self):
        self.classifier.normalize_request.side_effect = lambda req: {
            k: v for k, v in req.items() if k != "target_task_ref"
        }
        with self.assertRaisesRegex(SelectionChanged, "constraint"):
            self.pickup()
        self.head_reader.assert_not_called()
        self.classifier.normalize_request.side_effect = lambda req: dict(req)
        original = dict(self.classifier.classify.return_value)
        for field, value in (("task_ref", "owner/repo#9"), ("target_repository", "owner/other"),
                             ("role", "reviewer"), ("action", "REVIEW"),
                             ("disposition", "RECOVERY_WORK")):
            with self.subTest(field=field):
                self.classifier.classify.return_value = dict(original, **{field: value})
                with self.assertRaisesRegex(SelectionChanged, "different"):
                    self.pickup()

    def test_no_eligible_target_remains_read_only_without_substitution(self):
        self.classifier.classify.return_value = {
            "claim_required": False, "disposition": "NO_ELIGIBLE_WORK",
            "task_ref": None,
        }
        result = self.pickup()
        self.assertEqual("NO_ELIGIBLE_WORK", result["result"]["disposition"])
        self.assertIsNone(result["claim_id"])
        self.assertFalse(result["exact_target_observation"]["can_authorize_execution"])


if __name__ == "__main__":
    unittest.main()



class PortfolioRunPickupWiringTests(unittest.TestCase):
    def test_null_target_delegates_complete_cross_repository_evidence(self):
        seen = {}

        def build_request(observation, *, target_repository, work_intent, now):
            self.assertIsNone(target_repository)
            return {
                "worker_system": "chatgpt", "worker_session_id": "s1",
                "execution_attempt_id": "s1:c1", "target_repository": None,
            }

        def classify(request, evidence):
            seen["request"] = request
            seen["evidence"] = evidence
            return {"claim_required": False, "disposition": "NO_ELIGIBLE_WORK"}

        tools = types.SimpleNamespace(
            chat_worker_profile=types.SimpleNamespace(build_request=build_request),
            chat_worker_bootstrap=types.SimpleNamespace(classify=classify, validate_result=lambda result: None),
        )
        ca, ta, _ = _portfolio_control("owner/a", 201, 8, priority="P1")
        cb, tb, _ = _portfolio_control("owner/b", 202, 9, priority="P2")
        outcome = run_pickup(
            target_repository=None, observation={}, work_intent="??????????????", devflow_tools=tools,
            issue_reader=_Reader(ca, cb, ta, tb), state_reader=_Store(),
            control_documents=(ca, cb), agents_md_read=True, now=NOW,
        )
        self.assertIsNone(outcome["claim_id"])
        self.assertTrue(seen["evidence"]["frontier"]["complete"])
        self.assertEqual(2, len(seen["evidence"]["frontier"]["candidates"]))

    def _portfolio_claim_case(self, *, changed=False, unavailable=False):
        from dataclasses import replace

        ca, ta, _ = _portfolio_control("owner/a", 201, 8, priority="P1")
        cb, tb, _ = _portfolio_control("owner/b", 202, 9, priority="P2")
        selected = replace(ca, body=ca.body + "\nchanged") if changed else ca
        actual = _Reader(cb, ta, tb) if unavailable else _Reader(selected, cb, ta, tb)
        fresh_reads = unittest.mock.Mock(side_effect=actual.read_issue)
        actual.read_issue = fresh_reads
        tools = types.SimpleNamespace(
            chat_worker_profile=types.SimpleNamespace(
                build_request=lambda *a, **k: {
                    "worker_system": "chatgpt", "worker_session_id": "s1",
                    "execution_attempt_id": "s1:c1", "target_repository": None,
                }),
            chat_worker_bootstrap=types.SimpleNamespace(
                classify=lambda *a: {
                    "claim_required": True, "disposition": "CLAIM_AND_WORK",
                    "task_ref": "owner/a#8", "role": "implementer",
                    "source_refs": ["kinoko34077/devflow#201", "owner/a#8"],
                },
                validate_result=lambda result: None),
        )
        gateway = unittest.mock.Mock()
        arguments = dict(
            target_repository=None, observation={}, work_intent="genuine portfolio",
            devflow_tools=tools, issue_reader=ControlSnapshotReader((ca, cb), actual),
            state_reader=_Store(), control_documents=(ca, cb),
            agents_md_read=True, now=NOW, gateway_factory=gateway,
        )
        return arguments, fresh_reads, gateway

    def test_portfolio_claim_rechecks_only_selected_control(self):
        arguments, fresh_reads, gateway = self._portfolio_claim_case()
        with patch("execution_coordinator.bootstrap_pickup.execute_selection",
                   return_value=types.SimpleNamespace(claim_id="claim-fixture")) as execute:
            outcome = run_pickup(**arguments)
        self.assertEqual("claim-fixture", outcome["claim_id"])
        controls = [call for call in fresh_reads.call_args_list
                    if call.args[0] == "kinoko34077/devflow"]
        self.assertEqual([unittest.mock.call("kinoko34077/devflow", 201)], controls)
        gateway.assert_called_once()
        execute.assert_called_once()

    def test_portfolio_claim_rejects_changed_or_unavailable_selected_control(self):
        for changes in (dict(changed=True), dict(unavailable=True)):
            with self.subTest(changes=changes):
                arguments, _, gateway = self._portfolio_claim_case(**changes)
                with patch("execution_coordinator.bootstrap_pickup.execute_selection") as execute:
                    with self.assertRaises(SelectionChanged):
                        run_pickup(**arguments)
                gateway.assert_not_called()
                execute.assert_not_called()

    def test_cli_pickup_target_is_optional_for_portfolio_scope(self):
        import inspect
        source = inspect.getsource(__import__("execution_coordinator.bootstrap_pickup", fromlist=["main"]).main)
        self.assertNotIn('pick.add_argument("--target", required=True', source)


class _Profile:
    PROBES = {name: None for name in (
        "exec.python3", "exec.git", "exec.node", "exec.unittest", "fs.repository_checkout",
        "os.linux", "os.macos", "os.windows", "net.github_api", "lane.github_actions",
        "surface.github_read", "surface.github_write", "surface.coordinator_claim",
    )}

    @staticmethod
    def new_session_id(system, started_at, entropy):
        return f"{system}-{started_at.strftime('%Y%m%dT%H%M%SZ')}-{entropy}"


class CommandTests(unittest.TestCase):
    tools = types.SimpleNamespace(chat_worker_profile=_Profile)

    def test_cli_exact_rejects_invalid_or_executable_before_io(self):
        from execution_coordinator.bootstrap_pickup import main

        base = ["pickup", "--worker-system", "codex", "--devflow", "."]
        valid = ["--target", "owner/repo", "--target-task-ref", "owner/repo#8",
                 "--expected-head", "a" * 40]
        invalid = [
            valid + ["--execute"],
            valid[:-2],
            valid[2:],
            valid[:2] + ["--expected-head", "a" * 40],
            valid[:3] + ["owner/other#8"] + valid[4:],
            valid[:3] + ["owner/repo#0"] + valid[4:],
            valid[:-1] + ["a" * 39],
            valid[:-1] + ["A" * 40],
        ]
        for options in invalid:
            with self.subTest(options=options), \
                    patch("execution_coordinator.bootstrap_pickup.load_devflow_tools") as load, \
                    patch("execution_coordinator.bootstrap_pickup.load_session") as session, \
                    patch("execution_coordinator.bootstrap_pickup.list_control_documents") as controls, \
                    patch("execution_coordinator.bootstrap_pickup.run_pickup") as pickup, \
                    patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit) as exc:
                main(base + options)
                self.assertEqual(2, exc.exception.code)
                load.assert_not_called()
                session.assert_not_called()
                controls.assert_not_called()
                pickup.assert_not_called()

    def test_cli_exact_uses_canonical_head_reader_and_no_gateway(self):
        from execution_coordinator.bootstrap_pickup import main
        from unittest.mock import Mock

        head = "a" * 40
        observation = {"task_ref": "owner/repo#8", "expected_head": head,
                       "head_matched_at_both_reads": True, "read_only": True,
                       "can_authorize_execution": False}
        reader = Mock()
        reader.get_branch_head.return_value = head
        core = types.SimpleNamespace(GitHubReader=Mock(return_value=reader))
        tools = types.SimpleNamespace(chat_worker_profile=types.SimpleNamespace(OBSERVATION_SCHEMA="v1"),
                                     chat_worker_bootstrap=types.SimpleNamespace(ContractError=ValueError),
                                     devflow_mcp_core=core,
                                     devflow_read_errors=types.SimpleNamespace(failure_reason_code=lambda _: "UNKNOWN"))

        def pickup(**kwargs):
            self.assertEqual("owner/repo", kwargs["target_repository"])
            self.assertEqual("owner/repo#8", kwargs["target_task_ref"])
            self.assertEqual(head, kwargs["expected_head"])
            self.assertIsNone(kwargs["gateway_factory"])
            self.assertEqual(head, kwargs["read_head"]("owner/repo"))
            return {"result": {"disposition": "NO_ELIGIBLE_WORK"},
                    "claim_id": None, "exact_target_observation": observation}

        with patch("execution_coordinator.bootstrap_pickup.load_devflow_tools", return_value=tools), \
                patch("execution_coordinator.bootstrap_pickup.load_session", return_value={"worker_session_id": "s", "cycle": 1}), \
                patch("execution_coordinator.bootstrap_pickup.probe_environment", return_value=({}, True)), \
                patch("execution_coordinator.bootstrap_pickup.list_control_documents") as broad, \
                patch("execution_coordinator.bootstrap_pickup.list_exact_control_document", return_value=()) as scoped, \
                patch.dict("sys.modules", {"tools.devflow_mcp_core": core}), \
                patch("execution_coordinator.bootstrap_pickup.run_pickup", side_effect=pickup), \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(0, main(["pickup", "--worker-system", "codex", "--devflow", ".",
                                     "--target", "owner/repo", "--target-task-ref", "owner/repo#8",
                                     "--expected-head", head]))
            result = json.loads(output.getvalue())
        broad.assert_not_called()
        scoped.assert_called_once()
        self.assertEqual("owner/repo", scoped.call_args.args[0])
        self.assertIs(reader, scoped.call_args.kwargs["github_reader"])
        reader.get_branch_head.assert_called_once_with("owner/repo", "main")
        self.assertIsNone(result["claim_id"])
        self.assertEqual(observation, result["exact_target_observation"])

    def test_probes_reflect_real_checks_only(self):
        from execution_coordinator.bootstrap_pickup import probe_environment

        class _Done:
            def __init__(self, code):
                self.returncode = code

        def runner(command, **_kw):
            return _Done(0 if command[0] != "node" else 1)

        probes, agents = probe_environment(token="", devflow_tools=self.tools, repository_checkout=False,
                                           runner=runner, system=lambda: "Linux", fetch=lambda url: True)
        self.assertTrue(agents)
        self.assertTrue(probes["exec.python3"])
        self.assertFalse(probes["exec.node"])
        self.assertTrue(probes["os.linux"])
        # Without a token there is no write or claim surface, whatever the provider.
        self.assertFalse(probes["surface.github_write"])
        self.assertFalse(probes["surface.coordinator_claim"])

    def test_unreachable_github_yields_no_surfaces(self):
        from execution_coordinator.bootstrap_pickup import probe_environment

        probes, agents = probe_environment(token="t", devflow_tools=self.tools, repository_checkout=False,
                                           runner=lambda *a, **k: (_ for _ in ()).throw(OSError()),
                                           system=lambda: "Windows", fetch=lambda url: False)
        self.assertFalse(agents)
        self.assertFalse(any(probes[name] for name in probes if name.startswith(("surface.", "exec."))))
        self.assertTrue(probes["os.windows"])

    def test_session_file_is_created_once_and_cycle_advances(self):
        import tempfile
        from pathlib import Path

        from execution_coordinator.bootstrap_pickup import load_session

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.json"
            first = load_session(path, "codex", now=NOW, devflow_tools=self.tools)
            second = load_session(path, "codex", now=NOW, devflow_tools=self.tools)
            self.assertEqual(first["worker_session_id"], second["worker_session_id"])
            self.assertEqual((1, 2), (first["cycle"], second["cycle"]))
            self.assertTrue(first["worker_session_id"].startswith("codex-20260928T160000Z-"))
            with self.assertRaises(ValueError):
                load_session(path, "claude", now=NOW, devflow_tools=self.tools)


class PythonVersionGuardTests(unittest.TestCase):
    def test_old_interpreter_gets_clear_error(self):
        import subprocess
        import sys
        from pathlib import Path

        src = Path(__file__).resolve().parents[1] / "src"
        code = (
            "import sys; sys.version_info = (3, 10, 0, 'final', 0); sys.path.insert(0, %r)\n"
            "try:\n import execution_coordinator\nexcept RuntimeError as e:\n print(e)\n" % str(src)
        )
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
        self.assertIn("requires Python 3.11 or newer", out.stdout)
