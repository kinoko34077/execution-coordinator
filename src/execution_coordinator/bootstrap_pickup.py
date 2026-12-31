"""Repository-scoped broad-instruction pickup (devflow#190 Phase C).

Bridges an already-open chat worker to the accepted authorities:

* ``gather_evidence`` reads live devflow Controls, the accepted managed
  frontier and runtime state (GET-only) and emits
  ``chat-worker-bootstrap-evidence.v1`` for the devflow classifier
  (``tools/chat_worker_bootstrap.py``, the single classification authority).
* ``execute_selection`` turns a work disposition into the serialized
  claim -> acknowledge sequence, after re-observing that the selected
  candidate still exists with the same fingerprint.

No selection logic lives here; this module never picks a candidate itself.
"""

from __future__ import annotations

import argparse
import importlib
import hashlib
import json
import os
import platform
import re
import secrets
import subprocess
import sys
import types
import urllib.request
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable

from .agent import AgentSession, MutationGateway
from .capability import CapabilityMatch
from .execution_request import (
    BootstrapContext, ClaimAuthority, ExecutionRequest, build_execution_request,
    validate_exact_execution_binding,
)
from .discovery import (
    ControlSnapshotReader,
    DurableIssueSource,
    GitHubIssueReader,
    IssueDocument,
    IssueReader,
    _attach_control_trust_evidence,
    has_canonical_control_trust,
    _sections,
    _parse_json_block,
    _strip_code_value,
)
from .exact_claim_recovery import (
    ExactClaimAttempt, exact_claim_keys, exact_source_binding, exact_source_matches, exact_task,
)
from .initial_review import canonical_hash
from .initial_claim_recovery import InitialManualClaimAttempt
from .github_state import GitHubApiError, _validate_updated_at
from .managed_frontier import ManagedFrontierResult, enumerate_managed_frontier
from .model import ExecutionState, Role
from .portfolio_metadata import (
    DifferentReviewerRequirement,
    PortfolioMetadataError,
    WORK_CLASSES,
    parse_repository_reviewer_requirements,
    parse_portfolio_metadata,
    parse_repository_work_classes,
)
from .query import ClaimabilityProjection, ClaimabilityReason, ClaimCandidate, StateReader, get_state, get_state_result, project_claimability
from .portfolio_runtime import read_portfolio_runtime
from .ranking import candidate_fingerprint, portable_rank_class_key

# Source conformance only. Existing Host principal/retention/resource-side
# fencing and initial-publication recovery must be accepted before activation.
INITIAL_REVIEW_EXECUTION_ACCEPTED = False
EVIDENCE_SCHEMA = "chat-worker-bootstrap-evidence.v1"
EVIDENCE_TTL = timedelta(minutes=10)
DEVFLOW = "kinoko34077/devflow"
CONTROL_PAGE_SIZE = 100
CONTROL_MAX_PAGES = 100

# Accepted role -> default action tag when projecting a ClaimCandidate.
_ROLE_ACTION = {
    Role.IMPLEMENTER: "IMPLEMENT",
    Role.REVIEWER: "REVIEW",
    Role.RECOVERY: "RECOVERY_ASSESSMENT",
    Role.VERIFIER: "VERIFY",
    Role.INTEGRATOR: "MERGE",
}
_HUMAN_TOKENS = ("[HUMAN_GATE]", "[USER_DECISION]")


def _utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _has_unfenced_pickup_scope_heading(body: str) -> bool:
    """Require one real top-level heading; fenced examples are not opt-ins."""

    fence_char: str | None = None
    fence_width = 0
    in_comment = False
    count = 0
    for line in body.splitlines():
        if in_comment:
            if "-->" in line:
                in_comment = False
            continue
        stripped = line.lstrip()
        indent = len(line) - len(stripped)
        char = stripped[:1]
        if indent <= 3 and char in ("`", "~"):
            width = len(stripped) - len(stripped.lstrip(char))
            if width >= 3:
                if fence_char is None:
                    if char != "`" or "`" not in stripped[width:]:
                        fence_char, fence_width = char, width
                elif char == fence_char and width >= fence_width and not stripped[width:].strip():
                    fence_char, fence_width = None, 0
                continue
        if fence_char is not None:
            continue
        if "<!--" in line:
            # A Markdown/HTML example comment is not a Control opt-in.
            in_comment = "-->" not in line.split("<!--", 1)[1]
            continue
        if line.startswith("## ") and line.strip().casefold() == "## pickup external block scope":
            count += 1
    return count == 1

def control_summary(document: IssueDocument) -> dict[str, Any]:
    """Project one devflow Control into bootstrap evidence (no authority added)."""

    sections = _sections(document.body)

    def section(name: str) -> str:
        # A duplicated section is ambiguous and therefore treated as absent.
        # This binds the value to the unique heading: a fenced decoy plus
        # an actual scope heading is rejected, never interpreted by order.
        values = sections.get(name, [])
        return values[0] if len(values) == 1 else ""

    repository = _strip_code_value(section("repository")).strip()
    state = _strip_code_value(section("repository state")).strip()
    work_status = _strip_code_value(section("work status")).strip()
    next_action = section("next action")
    # A BLOCKED repository summary is still a global pickup stop by default.
    # An explicit, trusted Control-owned scope declaration may delegate only
    # external-wait decisions to validated published-candidate gates. Missing,
    # duplicated, or unknown declarations stay on the legacy fail-closed path.
    pickup_scope = _strip_code_value(section("pickup external block scope")).strip()
    trusted = (
        has_canonical_control_trust(document)
        and document.title.strip() == f"[REPO] {repository.split('/', 1)[-1]}"
    )
    scoped_external_wait = (
        trusted
        and pickup_scope == "CANDIDATE_SCOPED"
        and _has_unfenced_pickup_scope_heading(document.body)
    )
    return {
        "ref": f"{document.repository}#{document.number}",
        "managed_repository": repository,
        "state": "open" if document.state.casefold() == "open" and not document.is_pull_request else "closed",
        "trusted": trusted,
        "repository_state": state,
        "human_gate": any(token in next_action for token in _HUMAN_TOKENS),
        "external_blocker": work_status == "BLOCKED" and not scoped_external_wait,
    }


class ControlPhase(str, Enum):
    RESOLUTION = "RESOLUTION"
    RESOLVED_IDENTITY = "RESOLVED_IDENTITY"
    EXACT_DETAIL = "EXACT_DETAIL"
    DETAIL_SCHEMA = "DETAIL_SCHEMA"
    DETAIL_CHANGED = "DETAIL_CHANGED"
    TRUST_RECHECK = "TRUST_RECHECK"


class ControlReadStep(str, Enum):
    CANONICAL_RESOLVER = "CANONICAL_RESOLVER"
    CONTROL_LIST = "CONTROL_LIST"
    BOOTSTRAP_REQUEST = "BOOTSTRAP_REQUEST"
    TARGET_PROVENANCE = "TARGET_PROVENANCE"
    BOOTSTRAP_COMPLETION = "BOOTSTRAP_COMPLETION"
    NATIVE_DETAIL = "NATIVE_DETAIL"
    IDENTITY = "IDENTITY"
    SCHEMA = "SCHEMA"
    CANONICAL_TRUST = "CANONICAL_TRUST"


# Finite output vocabulary, not a second trust decision. Canonical Devflow
# reason classification comes from its existing read-errors implementation.
_CONTROL_READ_REASONS = frozenset({
    "UNKNOWN", "DEVFLOW_READ_UNAVAILABLE", "GITHUB_HTTP_401", "GITHUB_HTTP_403",
    "GITHUB_HTTP_403_RATE_LIMIT", "GITHUB_HTTP_404", "GITHUB_HTTP_429",
    "GITHUB_HTTP_OTHER", "GITHUB_NETWORK_UNAVAILABLE", "GITHUB_INVALID_JSON",
    "GITHUB_REDIRECTED_READ", "CONTROL_NOT_FOUND_OR_UNTRUSTED",
    "CONTROL_AMBIGUOUS", "CONTROL_SCHEMA_INVALID", "CONTROL_REPOSITORY_MISMATCH",
    "RESOLVED_CONTROL_MALFORMED", "CONTROL_CHANGED", "CONTROL_TRUST_NOT_VERIFIED",
    "GITHUB_RESPONSE_IDENTITY_MISMATCH", "GITHUB_RESPONSE_MALFORMED",
})
_RATE_LIMIT_REASONS = frozenset({"GITHUB_HTTP_403_RATE_LIMIT", "GITHUB_HTTP_429"})


def _finite_control_reason(value: object) -> str:
    return value if type(value) is str and value in _CONTROL_READ_REASONS else "UNKNOWN"


@dataclass(frozen=True)
class ControlDiagnostic:
    phase: ControlPhase
    step: ControlReadStep
    reason: str

    def public_fields(self) -> dict[str, str]:
        reason = _finite_control_reason(self.reason)
        return {
            "control_failure_phase": self.phase.value if type(self.phase) is ControlPhase else "UNKNOWN",
            "control_failure_step": self.step.value if type(self.step) is ControlReadStep else "UNKNOWN",
            "control_failure_reason": reason,
            "next_action": ("WAIT_RATE_LIMIT_THEN_REOBSERVE_CONTROL_SOURCE"
                            if reason in _RATE_LIMIT_REASONS else
                            "REOBSERVE_CONTROL_SOURCE_BEFORE_RETRY"),
        }


class ControlListingError(RuntimeError):
    """The complete open Repository Control listing could not be verified."""

    def __init__(self, message: str, diagnostic: ControlDiagnostic | None = None):
        super().__init__(message)
        self.diagnostic = diagnostic


class ControlTrustReadError(ControlListingError):
    """The shared Control verifier could not complete its source observation."""


def _canonical_read_reason(error: Exception, classifier: Callable[[Exception], str] | None) -> str:
    if isinstance(error, GitHubApiError):
        return _finite_control_reason(error.issue_read_reason)
    if classifier is None:
        return "UNKNOWN"
    try:
        return _finite_control_reason(classifier(error))
    except Exception:
        return "UNKNOWN"


class _ControlProvenanceReader:
    """Preserve unavailable reads across the canonical boolean verifier.

    The shared verifier owns all trust rules. Its historical boolean API
    also catches DevflowMCPError, so a missing observation must not be
    mistaken for a conclusive rejection when composing a portfolio.
    """

    _STEPS = {
        "list_issues": ControlReadStep.CONTROL_LIST,
        "get_issue": ControlReadStep.BOOTSTRAP_REQUEST,
        "get_file": ControlReadStep.TARGET_PROVENANCE,
        "list_issue_comments": ControlReadStep.BOOTSTRAP_COMPLETION,
    }

    def __init__(self, delegate: Any, *, phase: ControlPhase | None = None,
                 classifier: Callable[[Exception], str] | None = None) -> None:
        self.delegate = delegate
        self.phase = phase
        self.classifier = classifier

    def _read(self, method: str, *args: Any, **kwargs: Any) -> Any:
        try:
            result = getattr(self.delegate, method)(*args, **kwargs)
        except Exception as exc:
            raise ControlTrustReadError(
                "canonical Control source unavailable",
                ControlDiagnostic(self.phase, self._STEPS[method],
                                  _canonical_read_reason(exc, self.classifier)) if self.phase is not None else None,
            ) from exc
        if result is None:
            # Contents API 404 may mean unavailable access, not absence.
            raise ControlTrustReadError(
                "canonical Control source unavailable",
                ControlDiagnostic(self.phase, self._STEPS[method], "UNKNOWN") if self.phase is not None else None,
            )
        return result

    def list_issues(self, *args: Any, **kwargs: Any) -> Any:
        return self._read("list_issues", *args, **kwargs)

    def get_issue(self, *args: Any, **kwargs: Any) -> Any:
        return self._read("get_issue", *args, **kwargs)

    def get_file(self, *args: Any, **kwargs: Any) -> Any:
        return self._read("get_file", *args, **kwargs)

    def list_issue_comments(self, *args: Any, **kwargs: Any) -> Any:
        return self._read("list_issue_comments", *args, **kwargs)


def _verify_control_document(
    document: IssueDocument,
    *,
    core: Any,
    service: Any,
    parsed_sections: dict[str, str] | None = None,
) -> IssueDocument:
    """Attach a decision from Devflow's canonical verifier to this snapshot."""

    if (
        document.repository != DEVFLOW
        or document.state.casefold() != "open"
        or document.is_pull_request
        or document.html_url != f"https://github.com/{DEVFLOW}/issues/{document.number}"
    ):
        return _attach_control_trust_evidence(document, decision="UNTRUSTED")
    try:
        title = document.title.strip()
        if not title.startswith("[REPO] "):
            return _attach_control_trust_evidence(document, decision="UNTRUSTED")
        short_name = title.removeprefix("[REPO] ").strip()
        if not short_name or "/" in short_name or any(c.isspace() for c in short_name):
            return _attach_control_trust_evidence(document, decision="UNTRUSTED")
        repository = core.normalize_repository(short_name)
        issue = {
            "number": document.number,
            "state": document.state,
            "html_url": document.html_url,
            "title": document.title,
            "body": document.body,
            "author_association": document.author_association,
            "updated_at": document.updated_at,
            "user": {"id": document.author_id, "login": document.author_login},
        }
        trusted = service.is_repository_control_trusted(issue, repository)
        if type(trusted) is not bool:
            raise ControlTrustReadError("canonical Control verifier returned a non-boolean result")
        if not trusted:
            return _attach_control_trust_evidence(document, decision="UNTRUSTED")
        # Only a genuinely trusted source has the authority to make a
        # malformed Control schema an incomplete portfolio observation.
        sections = (
            parsed_sections
            if parsed_sections is not None
            else core.parse_sections(document.body, reject_duplicates=True)
        )
        core.WORKFLOW_CONTRACT.validate_repository_control_sections(sections)
        recorded_repository = sections.get("Repository", "").strip()
        if recorded_repository != repository or title != f"[REPO] {repository.split('/', 1)[-1]}":
            raise ControlTrustReadError("trusted Control identity/schema mismatch")
    except ControlTrustReadError as exc:
        if exc.diagnostic is not None:
            raise
        raise ControlTrustReadError(
            f"canonical trust verification failed for {DEVFLOW}#{document.number}"
        ) from exc
    except Exception as exc:
        raise ControlTrustReadError(
            f"canonical trust verification failed for {DEVFLOW}#{document.number}"
        ) from exc
    return _attach_control_trust_evidence(document, decision="VERIFIED")


def _candidate_evidence(
    candidate: ClaimCandidate,
    claimability: dict[tuple[str, Role], ClaimabilityReason],
    held_by_worker: set[tuple[str, Role]],
    published: frozenset[tuple[str, Role]],
    *,
    work_class: str | None = None,
    different_reviewer_requirement: DifferentReviewerRequirement | None = None,
) -> dict[str, Any]:
    key = (candidate.task, candidate.role)
    reason = claimability.get(key)
    independence_conflict = candidate.role is Role.REVIEWER and any(
        task == candidate.task and role in (Role.IMPLEMENTER, Role.RECOVERY)
        for task, role in held_by_worker
    )
    item = {
        "task_ref": candidate.task,
        "role": candidate.role.value,
        "action": _ROLE_ACTION[candidate.role],
        "fingerprint": candidate_fingerprint(candidate),
        # Discovery already verified the exact owning-body digest; a stale
        # digest fails the source closed upstream (frontier incomplete).
        "digest_fresh": True,
        "dependency_ready": candidate.scope_ready,
        "human_gate": candidate.requires_user_confirmation,
        "external_blocker": candidate.blocked,
        "reviewer_independence_conflict": independence_conflict,
        "published_by_this_attempt": key in published,
        "claimability": reason.value if reason is not None else "BLOCKED_LIVE",
        # No accepted ranking metadata is published yet; the classifier then
        # falls back to canonical (task, role) order.
        "rank_key": [],
        # No accepted CandidateRequirements are published yet.
        "required_capabilities": [],
        "required_environment": [],
    }
    if work_class is not None:
        item["work_class"] = work_class
    if different_reviewer_requirement is not None:
        item["different_reviewer_requirement"] = {
            "implementer_system": different_reviewer_requirement.implementer_system,
            "implementer_model": different_reviewer_requirement.implementer_model,
        }
    return item


@dataclass(frozen=True, slots=True)
class GatherInputs:
    target_repository: str | None
    worker_id: str
    control_documents: tuple[IssueDocument, ...]
    agents_md_read: bool
    published: frozenset[tuple[str, Role]] = frozenset()
    consumer_attempt: str | None = None


def _frontier_projection_context(
    frontier: ManagedFrontierResult,
    *,
    worker_id: str,
) -> tuple[dict[tuple[str, Role], ClaimabilityReason], set[tuple[str, Role]]]:
    assert getattr(frontier, "read", None) is not None
    state = frontier.read.state.state
    held = {
        (claim.task, claim.role)
        for claim in state.claims.values()
        if claim.worker_id == worker_id
    }
    claimability = {
        (projection.candidate.task, projection.candidate.role): projection.reason
        for projection in frontier.claimability
    }
    return claimability, held


def gather_evidence(
    inputs: GatherInputs,
    *,
    issue_reader: IssueReader,
    state_reader: StateReader,
    now: datetime,
) -> tuple[dict[str, Any], tuple[ClaimCandidate, ...]]:
    """Build one GET-only bootstrap evidence snapshot.

    Repository scope preserves the accepted v1 path.  Portfolio scope uses all
    eligible trusted Control snapshots and requires complete accepted companion
    metadata for every ordinary fresh candidate; any gap fails the portfolio
    frontier closed rather than falling back to repository-scoped ordering.
    """

    controls = [control_summary(document) for document in inputs.control_documents]
    evidence: dict[str, Any] = {
        "schema_version": EVIDENCE_SCHEMA,
        "observed_at": _utc(now),
        "fresh_until": _utc(now + EVIDENCE_TTL),
        "agents_md_read": inputs.agents_md_read,
        "controls": controls,
        "coordinator_state_read": False,
        "frontier": {"complete": False, "candidates": []},
    }

    if inputs.target_repository is not None:
        matching = [
            (summary, document)
            for summary, document in zip(controls, inputs.control_documents)
            if summary["managed_repository"].casefold() == inputs.target_repository.casefold()
            and summary["state"] == "open"
        ]
        if len(matching) != 1:
            return evidence, ()
        document = matching[0][1]
        source = DurableIssueSource(document.repository, document.number)
        frontier = enumerate_managed_frontier(
            [source], issue_reader=issue_reader, state_reader=state_reader, now=now,
            worker_id=inputs.worker_id,
            consumer_attempt=inputs.consumer_attempt,
        )
        if frontier.read is None:
            return evidence, ()
        evidence["coordinator_state_read"] = True
        claimability, held = _frontier_projection_context(
            frontier, worker_id=inputs.worker_id
        )
        candidates = frontier.candidates
        reviewer_requirement_by_key: dict[
            tuple[str, Role], DifferentReviewerRequirement
        ] = {}
        work_class_by_key: dict[tuple[str, Role], str] = {}
        try:
            work_class_by_key = {
                (task, role): work_class
                for task, role, work_class in parse_repository_work_classes(
                    document,
                    candidates=frontier.fresh_candidates,
                    now=now,
                )
            }
            reviewer_requirement_by_key = {
                (task, role): requirement
                for task, role, requirement in parse_repository_reviewer_requirements(
                    document,
                    candidates=frontier.fresh_candidates,
                    now=now,
                )
            }
        except PortfolioMetadataError:
            evidence["frontier"] = {"complete": False, "candidates": []}
            return evidence, candidates
        evidence["frontier"] = {
            "complete": not frontier.read.discovery.failures,
            "candidates": [
                _candidate_evidence(
                    candidate,
                    claimability,
                    held,
                    inputs.published,
                    work_class=work_class_by_key.get((candidate.task, candidate.role)),
                    different_reviewer_requirement=reviewer_requirement_by_key.get(
                        (candidate.task, candidate.role)
                    ),
                )
                for candidate in candidates
                if candidate.role in (Role.IMPLEMENTER, Role.REVIEWER, Role.RECOVERY)
            ],
        }
        if any(candidate.initial_review_binding_sha256 is not None for candidate in candidates):
            try:
                initial_metadata = {
                    (item.ranking.task, item.ranking.role.value): item
                    for item in parse_portfolio_metadata(document, candidates=frontier.fresh_candidates, now=now)
                }
                for item in evidence["frontier"]["candidates"]:
                    key = (item["task_ref"], item["role"])
                    if key in initial_metadata:
                        metadata = initial_metadata[key]
                        item["dependency_ready"] = metadata.ranking.dependency_ready
                        item["required_capabilities"] = sorted(metadata.requirements.required_capabilities)
                        item["required_environment"] = sorted(metadata.requirements.required_environment)
            except (PortfolioMetadataError, ValueError):
                evidence["frontier"] = {"complete": False, "candidates": []}
                return evidence, ()
        return evidence, candidates

    runtime = read_portfolio_runtime(
        inputs.control_documents,
        issue_reader=issue_reader,
        state_reader=state_reader,
        worker_id=inputs.worker_id,
        now=now,
        consumer_attempt=inputs.consumer_attempt,
    )
    frontier = runtime.frontier
    if frontier.read is None:
        return evidence, ()
    evidence["coordinator_state_read"] = True
    claimability, held = _frontier_projection_context(
        frontier, worker_id=inputs.worker_id
    )
    candidates = frontier.candidates

    projected: list[dict[str, Any]] = []
    if runtime.complete and runtime.ranked is not None:
        ranked_by_key = {
            (item.candidate.task, item.candidate.role): item
            for item in runtime.ranked.ranked
        }
        requirements_by_key = {
            (item.task, item.role): item for item in runtime.requirements
        }
        work_class_by_key = {
            (task, role): work_class
            for task, role, work_class in runtime.work_classes
        }
        reviewer_requirement_by_key = {
            (task, role): requirement
            for task, role, requirement in runtime.reviewer_requirements
        }
        for candidate in candidates:
            if candidate.role not in (Role.IMPLEMENTER, Role.REVIEWER, Role.RECOVERY):
                continue
            key = (candidate.task, candidate.role)
            if candidate.role is not Role.RECOVERY and key not in ranked_by_key:
                continue
            item = _candidate_evidence(
                candidate,
                claimability,
                held,
                inputs.published,
                work_class=work_class_by_key.get(key),
                different_reviewer_requirement=reviewer_requirement_by_key.get(key),
            )
            if candidate.role is not Role.RECOVERY:
                ranked_item = ranked_by_key[key]
                requirements = requirements_by_key[key]
                item["dependency_ready"] = ranked_item.metadata.dependency_ready
                item["rank_key"] = list(portable_rank_class_key(ranked_item.metadata))
                item["required_capabilities"] = sorted(requirements.required_capabilities)
                item["required_environment"] = sorted(requirements.required_environment)
            projected.append(item)

    evidence["frontier"] = {
        "complete": runtime.complete,
        "candidates": projected,
    }
    return evidence, candidates


class SelectionChanged(RuntimeError):
    """The selected candidate no longer matches live evidence; refresh."""


def execute_selection(
    result: dict[str, Any],
    live_candidates: Iterable[ClaimCandidate],
    gateway: MutationGateway,
    *,
    claim_key: str,
    acknowledge_key: str,
    chat_source_comment_id: int | None = None,
    base_sha: str | None = None,
    reject_replay: bool = False,
    expected_previous_generation: int | None = None,
    before_claim_dispatch: Callable[[dict[str, object]], None] | None = None,
    initial_expected_candidate: ClaimCandidate | None = None,
    initial_reobserve: Callable[[], ClaimCandidate] | None = None,
) -> AgentSession:
    """Ordinary/exact Claim path; initial manual admission is separate."""
    if initial_expected_candidate is not None or initial_reobserve is not None:
        raise SelectionChanged("initial review Claim HOLD: dedicated internal manual adapter required")
    return _execute_selection(
        result, live_candidates, gateway, claim_key=claim_key, acknowledge_key=acknowledge_key,
        chat_source_comment_id=chat_source_comment_id, base_sha=base_sha, reject_replay=reject_replay,
        expected_previous_generation=expected_previous_generation,
        before_claim_dispatch=before_claim_dispatch,
    )


def _execute_selection(
    result: dict[str, Any],
    live_candidates: Iterable[ClaimCandidate],
    gateway: MutationGateway,
    *,
    claim_key: str,
    acknowledge_key: str,
    chat_source_comment_id: int | None = None,
    base_sha: str | None = None,
    reject_replay: bool = False,
    expected_previous_generation: int | None = None,
    before_claim_dispatch: Callable[[dict[str, object]], None] | None = None,
    initial_expected_candidate: ClaimCandidate | None = None,
    initial_reobserve: Callable[[], ClaimCandidate] | None = None,
) -> AgentSession:
    """Claim then acknowledge the classifier's selection.  One claim only.

    Raises ``SelectionChanged`` without mutating when the re-observed
    candidate differs; a claim rejection propagates as ``CoordinationError``
    and ends the discovery cycle.
    """

    if expected_previous_generation is not None and (
        not reject_replay or base_sha is None or chat_source_comment_id is not None
    ):
        raise ValueError("generation precondition requires exact internal selection")
    if base_sha is not None and (
        type(base_sha) is not str or re.fullmatch(r"[0-9a-f]{40}", base_sha) is None
        or result.get("disposition") != "CLAIM_AND_WORK"
        or result.get("role") != "implementer"
    ):
        raise ValueError("explicit base SHA requires exact implementation work and full SHA")
    if result.get("disposition") not in ("CLAIM_AND_WORK", "REVIEW_WORK", "RECOVERY_WORK"):
        raise ValueError("result is not a work disposition")
    if result.get("claim_required") is not True:
        raise ValueError("work result must require a claim")
    role = Role(result["role"])
    matches = [
        candidate
        for candidate in live_candidates
        if candidate.task == result["task_ref"] and candidate.role is role
    ]
    if len(matches) != 1 or candidate_fingerprint(matches[0]) != result["claim_candidate_fingerprint"]:
        raise SelectionChanged("selected candidate changed since classification")
    candidate = matches[0]
    if candidate.initial_review_binding_sha256 is not None or initial_expected_candidate is not None:
        if not INITIAL_REVIEW_EXECUTION_ACCEPTED:
            raise SelectionChanged("initial review Claim HOLD: execution authority not accepted")
        if (not reject_replay or expected_previous_generation is None
                or chat_source_comment_id is not None
                or candidate != initial_expected_candidate
                or candidate.initial_review_binding_sha256 is None
                or not isinstance(candidate.initial_consumer_attempt, str)
                or claim_key != f"{candidate.initial_consumer_attempt}:claim"
                or acknowledge_key != f"{candidate.initial_consumer_attempt}:ack"
                or base_sha != candidate.initial_head_sha
                or base_sha is None or not callable(initial_reobserve)
                or not callable(before_claim_dispatch)):
            raise SelectionChanged("initial review Claim HOLD: exact attempt/HEAD/preflight unavailable")
        # The original classification must survive a second independent GET-only
        # evidence cycle; the existing serialized mutation remains Claim authority.
        if initial_reobserve() != candidate:
            raise SelectionChanged("initial review fresh source changed")
    session = AgentSession(
        gateway,
        task=candidate.task,
        role=candidate.role,
        worker_id=result["coordinator_worker_id"],
        conflict_keys=candidate.conflict_keys,
        source_comment_id=chat_source_comment_id,
        base_sha=base_sha,
        expected_previous_generation=expected_previous_generation,
    )
    claimed = session.claim(idempotency_key=claim_key, before_dispatch=before_claim_dispatch)
    if reject_replay and claimed.replayed:
        raise SelectionChanged("claim replay requires reconciliation; no new execution")
    acknowledged = session.acknowledge(idempotency_key=acknowledge_key)
    if reject_replay and acknowledged.replayed:
        raise SelectionChanged("acknowledge replay requires reconciliation; no new execution")
    return session


def _execute_initial_manual_selection(
    result: dict[str, Any], candidate: ClaimCandidate, gateway: MutationGateway,
    *,
    request: dict[str, Any],
    agents_md_read: bool,
    source: DurableIssueSource,
    fresh_source: Callable[[], tuple[IssueDocument, IssueReader]],
    state_reader: StateReader,
    devflow_tools: Any,
    clock: Callable[[], datetime],
    capture_claim_attempt: Callable[[InitialManualClaimAttempt], None],
) -> AgentSession:
    """Source-only internal manual adapter; no CLI/auto caller or activation.

    A separately accepted host must supply live canonical Control verification,
    a new uncached Issue reader per observation, authenticated runtime reader and
    durable original-input retention. This adapter does not establish any of
    those principals, retention durability, dispatch permission or fencing.
    No expiry sweep or retry; ambiguous Claim/ACK requires reconciliation.
    """
    if not INITIAL_REVIEW_EXECUTION_ACCEPTED:
        raise SelectionChanged("initial review Claim HOLD: execution authority not accepted")
    if agents_md_read is not True or not callable(capture_claim_attempt) or not callable(fresh_source):
        raise SelectionChanged("initial manual host evidence or retention unavailable")
    # Do not let callbacks mutate the original selection/request.
    result = json.loads(json.dumps(result))
    request_json = json.dumps(request, sort_keys=True, separators=(",", ":"))
    request = json.loads(request_json)
    attempt = candidate.initial_consumer_attempt
    head = candidate.initial_head_sha
    worker = result.get("coordinator_worker_id")
    repository = candidate.task.rsplit("#", 1)[0]
    if (candidate.role is not Role.IMPLEMENTER
            or not candidate.initial_review_binding_sha256
            or type(attempt) is not str or not attempt
            or type(head) is not str or re.fullmatch(r"[0-9a-f]{40}", head) is None
            or type(worker) is not str or not worker.strip()
            or request.get("execution_attempt_id") != attempt
            or worker != f"{request.get('worker_system')}:{request.get('worker_session_id')}"
            or request.get("target_repository") != repository
            or result.get("target_repository") != repository
            or result.get("task_ref") != candidate.task
            or result.get("role") != "implementer"
            or result.get("action") != "IMPLEMENT"
            or result.get("disposition") != "CLAIM_AND_WORK"
            or result.get("claim_required") is not True
            or result.get("claim_candidate_fingerprint") != candidate_fingerprint(candidate)
            or source.repository != DEVFLOW):
        raise SelectionChanged("initial manual selection identity mismatch")
    keys = (f"{attempt}:claim", f"{attempt}:ack")
    readers: list[IssueReader] = []
    previous_updated: datetime | None = None

    def utc_clock() -> datetime:
        present = clock()
        if not isinstance(present, datetime) or present.utcoffset() != timedelta(0):
            raise SelectionChanged("initial manual current UTC unavailable")
        return present

    def reobserve() -> tuple[str, int]:
        nonlocal previous_updated
        now = utc_clock()
        control, reader = fresh_source()
        if (any(reader is old for old in readers)
                or (control.repository, control.number) != (source.repository, source.issue_number)
                or not has_canonical_control_trust(control)):
            raise SelectionChanged("initial manual fresh canonical Control/reader unavailable")
        _validate_updated_at(control.updated_at)
        readers.append(reader)
        # Only reuse this observation's verified Control; initial_review also
        # independently re-GETs Control, receipt, owner, repository/HEAD and conflicts.
        fresh_evidence, candidates = gather_evidence(
            GatherInputs(target_repository=repository, worker_id=worker,
                         control_documents=(control,), agents_md_read=agents_md_read,
                         consumer_attempt=attempt),
            issue_reader=ControlSnapshotReader((control,), reader),
            state_reader=state_reader, now=now,
        )
        fresh_result = devflow_tools.chat_worker_bootstrap.classify(json.loads(request_json), fresh_evidence)
        devflow_tools.chat_worker_bootstrap.validate_result(fresh_result)
        fields = ("target_repository", "task_ref", "role", "disposition", "claim_required",
                  "claim_candidate_fingerprint", "action", "coordinator_worker_id")
        selected = [item for item in candidates if item.task == candidate.task and item.role is candidate.role]
        if (not fresh_evidence.get("frontier", {}).get("complete")
                or any(fresh_result.get(k) != result.get(k) for k in fields)
                or selected != [candidate]):
            raise SelectionChanged("initial manual fresh classification or binding changed")
        projection = _parse_json_block(control.body)
        binding = projection["candidates"][0]["initial_review_binding"]
        if canonical_hash(binding) != candidate.initial_review_binding_sha256:
            raise SelectionChanged("initial manual receipt binding changed")
        captured_binding = json.dumps({
            "control_ref": f"{source.repository}#{source.issue_number}",
            "control_body_sha256": hashlib.sha256(control.body.encode()).hexdigest(),
            "control_updated_at": control.updated_at,
            "candidate_fingerprint": candidate_fingerprint(candidate),
            "consumer_attempt": attempt,
            "initial_review_binding_sha256": candidate.initial_review_binding_sha256,
            "initial_review_binding": binding,
        }, sort_keys=True, separators=(",", ":"))
        persisted = get_state_result(state_reader, require_persisted_snapshot=True)
        updated = datetime.fromisoformat(persisted.source_updated_at.replace("Z", "+00:00"))
        end = utc_clock()
        expiry = datetime.fromisoformat(binding["fresh_until"].replace("Z", "+00:00"))
        if (end < now or updated > end or expiry <= end
                or datetime.fromisoformat(control.updated_at.replace('Z', '+00:00')) > end
                or (previous_updated is not None and updated < previous_updated)):
            raise SelectionChanged("initial manual source timestamp or expiry invalid")
        previous_updated = updated
        generation = persisted.state.generations.get(f"{candidate.task}|{candidate.role.value}", 0)
        if (type(generation) is not int or generation < 0
                or keys[0] in persisted.state.idempotency or keys[1] in persisted.state.idempotency
                or project_claimability((candidate,), persisted.state, now=end, worker_id=worker)
                != (ClaimabilityProjection(candidate, ClaimabilityReason.CLAIMABLE),)):
            raise SelectionChanged("initial manual persisted generation or claimability changed")
        return captured_binding, generation

    source_binding, generation = reobserve()

    def reobserve_same() -> ClaimCandidate:
        if reobserve() != (source_binding, generation):
            raise SelectionChanged("initial manual binding/generation changed")
        return candidate

    def capture(payload: dict[str, object]) -> None:
        expected = {"task": candidate.task, "role": "implementer", "worker_id": worker,
                    "conflict_keys": list(candidate.conflict_keys), "base_sha": head,
                    "branch": None, "expected_previous_generation": generation}
        if payload != expected:
            raise SelectionChanged("initial manual original payload differs")
        capture_claim_attempt(InitialManualClaimAttempt(
            source_binding, json.dumps(payload, sort_keys=True, separators=(",", ":")), *keys,
        ))
        # Durable retention may block; re-read all canonical evidence and
        # persisted generation immediately before the existing serialized Claim.
        reobserve_same()

    return _execute_selection(
        result, (candidate,), gateway, claim_key=keys[0], acknowledge_key=keys[1],
        base_sha=head, reject_replay=True, expected_previous_generation=generation,
        before_claim_dispatch=capture, initial_expected_candidate=candidate,
        initial_reobserve=reobserve_same,
    )


def execute_exact_selection(
    result: dict[str, Any],
    live_candidates: Iterable[ClaimCandidate],
    gateway: MutationGateway,
    *,
    match: CapabilityMatch,
    bootstrap: BootstrapContext,
    source_binding: dict[str, Any],
    observe_source: Callable[..., dict[str, Any]],
    state_reader: StateReader,
    read_checkout_head: Callable[[], str],
    clock: Callable[[], datetime],
    request_id: str,
    capture_claim_attempt: Callable[[ExactClaimAttempt], None] | None = None,
) -> tuple[AgentSession, ExecutionRequest]:
    """Internal integration candidate, not a production entry or permission gate.

    An independently authorized caller must provide the existing serialized
    internal gateway, a freshly classified/matched candidate, and the canonical
    devflow source observer bound to its authenticated reader. Neither these
    arguments nor a successful observation grant worker authority. No dispatch.
    A returned request is bounded evidence, not an atomic external fence.
    """
    if isinstance(match, CapabilityMatch) and match.candidate.initial_review_binding_sha256 is not None:
        raise SelectionChanged("initial review is not admitted to exact request Claim")
    binding = exact_source_binding(source_binding)
    repository = binding["repository"]
    issue = binding["issue_number"]
    head = binding["expected_head"]
    recipient = binding["recipient"]
    task = exact_task(binding)
    worker = result.get("coordinator_worker_id")
    system = "codex" if recipient == "codex" else "claude"
    if (type(worker) is not str or not worker.startswith(system + ":")
            or result.get("target_repository") != repository
            or result.get("task_ref") != task
            or result.get("role") != "implementer"
            or result.get("action") != "IMPLEMENT"
            or result.get("disposition") != "CLAIM_AND_WORK"
            or result.get("claim_required") is not True):
        raise SelectionChanged("exact task, worker or disposition mismatch")
    if (not isinstance(match, CapabilityMatch) or not isinstance(bootstrap, BootstrapContext)
            or match.worker_id != worker or match.candidate.task != task
            or match.candidate.role is not Role.IMPLEMENTER
            or match.candidate.entry_ref != f"https://github.com/{repository}/issues/{issue}"
            or match.requirements.task != task or match.requirements.role is not Role.IMPLEMENTER
            or match.requirements.candidate_fingerprint != candidate_fingerprint(match.candidate)
            or result.get("claim_candidate_fingerprint") != match.requirements.candidate_fingerprint
            or bootstrap.base_sha != head
            or not match.requirements.observed_at <= clock() <= match.requirements.fresh_until):
        raise SelectionChanged("exact candidate or bootstrap evidence mismatch")
    if type(request_id) is not str or not request_id.strip():
        raise ValueError("request ID required")
    # Bind retry identity to the original message, not to the mutable
    # attempt/worker/session, source content, or checkout. Keep the existing
    # serialized engine as the only replay authority. Its retention is
    # bounded; this is not permanent consumption or permission to retry
    # after eviction.
    claim_key, acknowledge_key, release_key = exact_claim_keys(binding)

    def reobserve() -> dict[str, Any]:
        row = observe_source(**binding)
        if (not exact_source_matches(row, binding)
                or row.get("observed_head") != head
                or row.get("head_freshness") != "MATCHED_AT_READ"
                or row.get("history_only") is True
                or row.get("status") not in ("IMPLEMENTATION_REQUEST_OBSERVED", "IMPLEMENTATION_ACK_OBSERVED")
                or "cancellation_observation" in row):
            raise SelectionChanged("exact source no longer pending or bound")
        return row

    # No expiry pass, no broader fallback. Any original-read failure occurs
    # before the single existing Claim lane. A replay/ambiguous ACK never
    # reaches recovery or a new execution request.
    original_generation = reobserve()["expected_previous_generation"]
    if not match.requirements.observed_at <= clock() <= match.requirements.fresh_until:
        raise SelectionChanged("exact candidate evidence expired before claim")
    def capture(payload: dict[str, object]) -> None:
        if payload["expected_previous_generation"] != original_generation:
            raise SelectionChanged("captured claim generation differs from original")
        capture_claim_attempt(ExactClaimAttempt.capture(binding, payload, claim_key))
        # Retention may block on durable storage. The earlier source and
        # freshness checks predate that boundary; never dispatch stale input.
        if reobserve()["expected_previous_generation"] != original_generation:
            raise SelectionChanged("original generation changed during attempt retention")
        if not match.requirements.observed_at <= clock() <= match.requirements.fresh_until:
            raise SelectionChanged("exact candidate evidence expired during attempt retention")

    session = execute_selection(
        result, live_candidates, gateway,
        claim_key=claim_key, acknowledge_key=acknowledge_key,
        base_sha=head, reject_replay=True,
        expected_previous_generation=original_generation,
        before_claim_dispatch=capture if capture_claim_attempt is not None else None,
    )
    claim_id, generation = session.claim_id, session.generation
    try:
        row = reobserve()
        if row["expected_previous_generation"] != original_generation:
            raise SelectionChanged("original generation changed after claim")
        checkout = read_checkout_head()
        current = get_state(state_reader, require_persisted_snapshot=True)
        now = clock()
        request = build_execution_request(
            match, ClaimAuthority(claim_id, generation, task, Role.IMPLEMENTER, worker),
            bootstrap, request_id=request_id, now=now,
        )
        validate_exact_execution_binding(
            request, current, expected_task=task, expected_head=head,
            observed_head=row["observed_head"], checkout_head=checkout, now=now,
        )
        return session, request
    except BaseException as error:
        # Re-read rather than releasing based on an ACK response alone. The
        # established generation and lease checks are repeated by the engine.
        # No actor-bound chat claim is released through the internal path.
        try:
            current = get_state(state_reader, require_persisted_snapshot=True).claims.get(claim_id)
            now = clock()
            if (current is None or current.generation != generation
                    or current.claim_id != claim_id or current.task != task
                    or current.role is not Role.IMPLEMENTER or current.worker_id != worker
                    or current.base_sha != head or current.claim_source != "internal"
                    or current.pickup_actor_id is not None
                    or current.state is not ExecutionState.RUNNING or current.lease_until <= now):
                error.add_note("exact recovery not attempted: current authority not confirmed")
            else:
                session.release(idempotency_key=release_key)
        except BaseException as recovery_error:
            error.add_note(f"exact recovery unconfirmed: {type(recovery_error).__name__}")
        raise


def list_control_documents(
    token: str,
    reader: IssueReader,
    *,
    core: Any | None = None,
    github_reader: Any | None = None,
) -> tuple[IssueDocument, ...]:
    """Read the complete bounded open-Control listing, then use the exact reader."""

    if (core is None) != (github_reader is None):
        raise ValueError("core and github_reader must be supplied together")

    control_numbers: set[int] = set()
    # Only the concrete native reader can bind a full listed Issue with the
    # same transport, credential and identity parser as a detail GET. Other
    # IssueReader implementations retain their existing exact detail path.
    native = reader if type(reader) is GitHubIssueReader else None
    snapshots: dict[int, IssueDocument] = {}
    noncontrol_numbers: set[int] = set()
    for page in range(1, CONTROL_MAX_PAGES + 1):
        try:
            if native is not None:
                issues = native.read_stable_issue_page(
                    DEVFLOW, page=page, per_page=CONTROL_PAGE_SIZE, listing_token=token,
                )
            else:
                request = urllib.request.Request(
                    f"https://api.github.com/repos/{DEVFLOW}/issues"
                    f"?state=all&per_page={CONTROL_PAGE_SIZE}&page={page}&sort=created&direction=asc",
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
                )
                with urllib.request.urlopen(request, timeout=20) as response:
                    issues = json.load(response)
        except Exception as error:
            raise ControlListingError(f"control listing page {page} could not be read") from error

        if not isinstance(issues, list):
            raise ControlListingError(f"control listing page {page} returned an invalid response")
        for issue in issues:
            if not isinstance(issue, dict):
                raise ControlListingError(f"control listing page {page} contained an invalid issue")
            number = issue.get("number")
            title = issue.get("title")
            state = issue.get("state")
            if (
                isinstance(number, bool)
                or not isinstance(number, int)
                or not isinstance(title, str)
                or not isinstance(state, str)
                or state not in {"open", "closed"}
            ):
                raise ControlListingError(f"control listing page {page} contained an invalid issue identity")
            is_control = state == "open" and title.startswith("[REPO] ") and "pull_request" not in issue
            if native is not None:
                # A Control closing/opening or changing role between repeated
                # rows makes this listing ambiguous in either input order.
                # Unrelated closed/non-Control bodies need no further parsing.
                if is_control:
                    if number in noncontrol_numbers:
                        raise ControlListingError("conflicting duplicate Control listing rows")
                    try:
                        observed = native.document_from_payload(DEVFLOW, number, issue)
                    except Exception:
                        raise ControlListingError(f"control listing page {page} contained an invalid Control identity") from None
                    if number in snapshots and snapshots[number] != observed:
                        raise ControlListingError("conflicting duplicate Control listing rows")
                    snapshots[number] = observed
                else:
                    if number in snapshots:
                        raise ControlListingError("conflicting duplicate Control listing rows")
                    noncontrol_numbers.add(number)
            if is_control:
                control_numbers.add(number)

        if len(issues) < CONTROL_PAGE_SIZE:
            break
    else:
        raise ControlListingError(f"control listing exceeded the {CONTROL_MAX_PAGES}-page safety limit")

    documents = tuple(
        snapshots[number] if native is not None else reader.read_issue(DEVFLOW, number)
        for number in sorted(control_numbers)
    )
    if core is None or github_reader is None:
        return documents
    service = core.DevflowService(_ControlProvenanceReader(github_reader))
    verified = tuple(
        checked
        for document in documents
        if has_canonical_control_trust(
            checked := _verify_control_document(document, core=core, service=service)
        )
    )
    identities = [document.title.strip().casefold() for document in verified]
    if len(identities) != len(set(identities)):
        raise ControlListingError("multiple trusted Controls identify one repository")
    return verified


def list_exact_control_document(repository: str, reader: IssueReader, *, core: Any,
                                github_reader: Any,
                                read_failure_code: Callable[[Exception], str] | None = None) -> tuple[IssueDocument, ...]:
    """Resolve one Control through devflow's canonical read-only service.

    Do not fall back to portfolio discovery when the canonical resolution or
    exact detail read fails. Resolution and detail are separate observations;
    require matching identity and sections before composing the frontier.
    """
    phase, step = ControlPhase.RESOLUTION, ControlReadStep.CANONICAL_RESOLVER
    fallback = "UNKNOWN"
    try:
        provenance = _ControlProvenanceReader(github_reader, phase=phase, classifier=read_failure_code)
        service = core.DevflowService(provenance)
        control = service.get_repository_control(repository)
        phase, step = ControlPhase.RESOLVED_IDENTITY, ControlReadStep.IDENTITY
        fallback = "RESOLVED_CONTROL_MALFORMED"
        number = control["issue_number"]
        if type(number) is not int or number < 1 or control["repository"] != repository:
            raise ValueError("invalid resolved Control identity")
        # Validate required resolved identity fields before the separate GET.
        if (control["title"] != f"[REPO] {repository.split('/', 1)[-1]}"
                or control["url"] != f"https://github.com/{DEVFLOW}/issues/{number}"
                or not isinstance(control["sections"], dict)):
            raise ValueError("invalid resolved Control fields")
        phase, step = ControlPhase.EXACT_DETAIL, ControlReadStep.NATIVE_DETAIL
        fallback = "UNKNOWN"
        document = reader.read_issue(DEVFLOW, number)
        if not isinstance(document, IssueDocument):
            raise ValueError("missing exact Control detail")
        phase, step = ControlPhase.DETAIL_CHANGED, ControlReadStep.IDENTITY
        fallback = "CONTROL_CHANGED"
        if (
            document.repository != DEVFLOW
            or document.number != number
            or document.state != "open"
            or document.is_pull_request
            or document.title != control["title"]
            or document.html_url != control["url"]
        ):
            raise ValueError("resolved Control changed before exact detail read")
        phase, step = ControlPhase.DETAIL_SCHEMA, ControlReadStep.SCHEMA
        fallback = "CONTROL_SCHEMA_INVALID"
        sections = core.parse_sections(document.body, reject_duplicates=True)
        phase, step = ControlPhase.DETAIL_CHANGED, ControlReadStep.SCHEMA
        fallback = "CONTROL_CHANGED"
        if sections != control["sections"]:
            raise ValueError("resolved Control sections changed before exact detail read")
        phase, step = ControlPhase.TRUST_RECHECK, ControlReadStep.CANONICAL_TRUST
        fallback = "CONTROL_TRUST_NOT_VERIFIED"
        provenance.phase = phase
        verified = _verify_control_document(
            document, core=core, service=service, parsed_sections=sections
        )
        if not has_canonical_control_trust(verified):
            raise ValueError("exact Control lost canonical trust before detail read")
        return (verified,)
    except Exception as exc:
        if isinstance(exc, ControlTrustReadError) and exc.diagnostic is not None:
            diagnostic = exc.diagnostic
        else:
            reason = _canonical_read_reason(exc, read_failure_code)
            # At a known local validation boundary the canonical parser may
            # raise a DevflowMCPError without a typed code. Its generic read
            # unavailable classification must not erase the known stage cause.
            if reason == "UNKNOWN" or (reason == "DEVFLOW_READ_UNAVAILABLE" and fallback != "UNKNOWN"):
                reason = fallback
            diagnostic = ControlDiagnostic(phase, step, reason)
        raise ControlListingError("exact Control could not be resolved and verified", diagnostic) from exc


def canonical_read_classifier(tools: Any) -> Callable[[Exception], str]:
    """Use the existing pinned devflow finite diagnostic contract only."""
    core = tools.devflow_mcp_core
    failure_code = getattr(getattr(tools, "devflow_read_errors", None), "failure_reason_code", None)

    def classify(error: Exception) -> str:
        # Values from an arbitrary exception's reason_code are not trusted.
        if failure_code is not None and isinstance(error, core.DevflowMCPError):
            return failure_code(error)
        return "UNKNOWN"
    return classify


def _expire_stale_before_pickup(
    *,
    state_reader: StateReader,
    gateway_factory: Callable[[], MutationGateway] | None,
    now: datetime,
    attempt_id: str,
) -> bool:
    """Expire lease-stale runtime claims before an executable pickup read.

    Read-only discovery remains mutation-free when no gateway is supplied.
    Executable pickup first checks the current authoritative snapshot and
    dispatches the existing serialized expire mutation only when at least
    one claim is already lease-expired. The caller then performs its normal
    evidence gather, which re-reads runtime state after the mutation commits.
    """

    if gateway_factory is None:
        return False
    state = get_state_result(state_reader).state
    if not any(claim.lease_until <= now for claim in state.claims.values()):
        return False
    gateway_factory().mutate(
        operation="expire",
        payload={},
        idempotency_key=f"{attempt_id}:expire",
    )
    return True

def _recheck_selected_portfolio_control(
    result: dict[str, Any], controls: tuple[IssueDocument, ...], reader: IssueReader,
) -> None:
    """Reobserve only the chosen Control before Claim, never the entire list."""
    task = result.get("task_ref")
    refs = result.get("source_refs")
    if not isinstance(task, str) or "#" not in task or not isinstance(refs, list):
        raise SelectionChanged("selected Repository Control identity unavailable")
    repository = task.rsplit("#", 1)[0]
    matches = [
        control for control in controls
        if f"{control.repository}#{control.number}" in refs
        and control_summary(control)["managed_repository"].casefold() == repository.casefold()
        and has_canonical_control_trust(control)
    ]
    if len(matches) != 1:
        raise SelectionChanged("selected Repository Control identity unavailable")
    original = matches[0]
    try:
        fresh = (
            reader.read_fresh_issue(original.repository, original.number)
            if isinstance(reader, ControlSnapshotReader)
            else reader.read_issue(original.repository, original.number)
        )
    except Exception:
        raise SelectionChanged("selected Repository Control unavailable before claim") from None
    if not isinstance(fresh, IssueDocument):
        raise SelectionChanged("selected Repository Control unavailable before claim")
    # The initial trust proof is exact-source-bound. Reuse it only if every
    # observed field of the fresh, canonical detail matches that source.
    current = replace(fresh, control_trust=original.control_trust)
    if current != original or not has_canonical_control_trust(current):
        raise SelectionChanged("selected Repository Control changed before claim")


def run_pickup(
    *,
    target_repository: str | None,
    observation: dict[str, Any],
    work_intent: str | None,
    accepted_work_classes: tuple[str, ...] | None = None,
    devflow_tools: Any,
    issue_reader: IssueReader,
    state_reader: StateReader,
    control_documents: tuple[IssueDocument, ...],
    agents_md_read: bool,
    now: datetime,
    gateway_factory: Callable[[], MutationGateway] | None = None,
    published: frozenset[tuple[str, Role]] = frozenset(),
    chat_source_comment_id: int | None = None,
    target_task_ref: str | None = None,
    expected_head: str | None = None,
    read_head: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """One discovery cycle: profile -> evidence -> classify -> (claim+ack).

    ``devflow_tools`` provides ``chat_worker_profile`` and
    ``chat_worker_bootstrap`` from the devflow checkout: classification stays
    in devflow.  Without ``gateway_factory`` the cycle is read-only.

    Exact implementation preview is read-only: the caller must supply the
    target, full expected SHA and a repository-bound HEAD reader. The two
    HEAD observations are not an atomic fence or authorization.
    """

    exact = any(value is not None for value in (target_task_ref, expected_head, read_head))
    if exact:
        if gateway_factory is not None:
            raise ValueError("exact pickup is read-only; mutation gateway forbidden")
        if (not isinstance(target_repository, str) or not isinstance(target_task_ref, str)
                or not isinstance(expected_head, str)
                or re.fullmatch(r"[0-9a-f]{40}", expected_head) is None
                or not callable(read_head)):
            raise ValueError("exact pickup requires task, repository, full expected HEAD and reader")

    def check_head() -> None:
        try:
            observed = read_head(target_repository)
        except Exception as exc:
            raise SelectionChanged("exact pickup HEAD unavailable") from exc
        if observed != expected_head:
            raise SelectionChanged("exact pickup HEAD changed or unavailable")

    devflow_work_classes = getattr(devflow_tools.chat_worker_bootstrap, "WORK_CLASSES", None)
    if devflow_work_classes is not None and frozenset(devflow_work_classes) != WORK_CLASSES:
        raise RuntimeError("work-class contract mismatch between execution-coordinator and devflow")

    request = devflow_tools.chat_worker_profile.build_request(
        observation, target_repository=target_repository, work_intent=work_intent, now=now
    )
    if accepted_work_classes is not None:
        request["accepted_work_classes"] = list(accepted_work_classes)
    if exact:
        request["target_task_ref"] = target_task_ref
    if accepted_work_classes is not None or exact:
        request = devflow_tools.chat_worker_bootstrap.normalize_request(request)
        # Preserve optional-field omission for classifier revalidation.
        for field in ("accepted_work_classes", "review_provenance"):
            if request.get(field) is None:
                request.pop(field, None)
    attempt = request["execution_attempt_id"]
    if exact:
        if (request.get("target_task_ref") != target_task_ref
                or request.get("target_repository") != target_repository):
            raise SelectionChanged("exact pickup constraint lost in normalization")
        check_head()
    else:
        _expire_stale_before_pickup(
            state_reader=state_reader,
            gateway_factory=gateway_factory,
            now=now,
            attempt_id=attempt,
        )
    worker_id = f"{request['worker_system']}:{request['worker_session_id']}"
    evidence, candidates = gather_evidence(
        GatherInputs(
            target_repository=target_repository,
            worker_id=worker_id,
            control_documents=control_documents,
            agents_md_read=agents_md_read,
            published=published,
            consumer_attempt=attempt,
        ),
        issue_reader=issue_reader,
        state_reader=state_reader,
        now=now,
    )
    result = devflow_tools.chat_worker_bootstrap.classify(request, evidence)
    devflow_tools.chat_worker_bootstrap.validate_result(result)
    outcome: dict[str, Any] = {"request": request, "evidence": evidence, "result": result, "claim_id": None}
    if exact:
        if result["claim_required"] and (
            result.get("task_ref") != target_task_ref
            or result.get("target_repository") != target_repository
            or result.get("role") != "implementer"
            or result.get("action") != "IMPLEMENT"
            or result.get("disposition") != "CLAIM_AND_WORK"
        ):
            raise SelectionChanged("classifier returned a different exact implementation target")
        check_head()
        outcome["exact_target_observation"] = {
            "task_ref": target_task_ref, "expected_head": expected_head,
            "head_matched_at_both_reads": True,
            "read_only": True, "can_authorize_execution": False,
        }
        return outcome
    if gateway_factory is not None and result["claim_required"]:
        selected = next((candidate for candidate in candidates if candidate.task == result.get("task_ref")
                         and candidate.role.value == result.get("role")), None)
        initial = selected if selected and selected.initial_review_binding_sha256 is not None else None

        if initial is not None:
            raise SelectionChanged("initial review Claim HOLD: ordinary pickup not admitted")
        if target_repository is None:
            _recheck_selected_portfolio_control(result, control_documents, issue_reader)

        session = execute_selection(
            result, candidates, gateway_factory(),
            claim_key=f"{attempt}:claim", acknowledge_key=f"{attempt}:ack",
            chat_source_comment_id=chat_source_comment_id,
        )
        outcome["claim_id"] = session.claim_id
        outcome["session"] = session
    return outcome


# ---------------------------------------------------------------------------
# Common entry command for already-open chats (devflow#199, #190 Phase E).
# Same command for every provider; provider differences only show up in the
# probe results.  The session file is chat-local identity, never task truth.
# ---------------------------------------------------------------------------



def _command_ok(runner: Callable[..., Any], command: list[str]) -> bool:
    try:
        return runner(command, capture_output=True, timeout=20).returncode == 0
    except Exception:
        return False


def probe_environment(
    *,
    token: str,
    devflow_tools: Any,
    repository_checkout: bool,
    runner: Callable[..., Any] = subprocess.run,
    system: Callable[[], str] = platform.system,
    fetch: Callable[[str], bool] | None = None,
) -> tuple[dict[str, bool], bool]:
    """Run the Phase B probes for real.  Returns (probes, agents_md_read)."""

    def default_fetch(url: str) -> bool:
        try:
            request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"} if token else {})
            with urllib.request.urlopen(request, timeout=20) as response:
                response.read()
            return True
        except Exception:
            return False

    fetch = fetch or default_fetch
    agents = fetch(f"https://api.github.com/repos/{DEVFLOW}/contents/AGENTS.md")
    os_name = system()
    probes = {name: False for name in devflow_tools.chat_worker_profile.PROBES}
    probes.update(
        {
            "exec.python3": _command_ok(runner, [sys.executable, "--version"]),
            "exec.git": _command_ok(runner, ["git", "--version"]),
            "exec.node": _command_ok(runner, ["node", "--version"]),
            "exec.unittest": _command_ok(runner, [sys.executable, "-c", "import unittest"]),
            "fs.repository_checkout": repository_checkout,
            "os.linux": os_name == "Linux",
            "os.macos": os_name == "Darwin",
            "os.windows": os_name == "Windows",
            "net.github_api": agents,
            "lane.github_actions": agents and bool(token),
            "surface.github_read": agents,
            # A token is the only write/dispatch surface this command uses.
            "surface.github_write": agents and bool(token),
            "surface.coordinator_claim": agents and bool(token),
        }
    )
    return probes, agents


def load_session(path: Path, worker_system: str, *, now: datetime, devflow_tools: Any) -> dict[str, Any]:
    """Load or create the chat-local session file and advance the cycle."""

    data: dict[str, Any] = {}
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        if not str(data.get("worker_session_id", "")).startswith(worker_system + "-"):
            raise ValueError("session file belongs to another worker_system")
    else:
        data = {
            "worker_session_id": devflow_tools.chat_worker_profile.new_session_id(
                worker_system, now.replace(microsecond=0), secrets.token_hex(3)
            ),
            "cycle": 0,
        }
    data["cycle"] = int(data.get("cycle", 0)) + 1
    path.write_text(json.dumps(data, sort_keys=True) + "\n", encoding="utf-8")
    return data


def load_devflow_tools(devflow_path: str) -> Any:
    root = str(Path(devflow_path).resolve())
    if root not in sys.path:
        sys.path.insert(0, root)
    try:
        read_errors = importlib.import_module("tools.devflow_read_errors")
    except ModuleNotFoundError as exc:
        # Older local Devflow checkouts lacked the additive diagnostic helper.
        # Preserve their existing read path; only the reason remains UNKNOWN.
        if exc.name != "tools.devflow_read_errors":
            raise
        read_errors = None
    return types.SimpleNamespace(
        chat_worker_profile=importlib.import_module("tools.chat_worker_profile"),
        chat_worker_bootstrap=importlib.import_module("tools.chat_worker_bootstrap"),
        github_issue_trust=importlib.import_module("tools.github_issue_trust"),
        devflow_mcp_core=importlib.import_module("tools.devflow_mcp_core"),
        devflow_read_errors=read_errors,
    )


def main(argv: list[str] | None = None) -> int:
    from .actions_gateway import ActionsMutationGateway
    from .discovery import GitHubIssueReader
    from .github_state import GitHubStateStore

    parser = argparse.ArgumentParser(prog="python -m execution_coordinator.bootstrap_pickup")
    sub = parser.add_subparsers(dest="command", required=True)
    pick = sub.add_parser("pickup", help="one discovery cycle for one repository or the managed portfolio")
    pick.add_argument("--target", default=None, help="owner/name of the managed repository; omit for portfolio scope")
    pick.add_argument("--target-task-ref", default=None, help="exact owner/repo#issue (read-only preflight)")
    pick.add_argument("--expected-head", default=None, help="full expected main SHA for exact preflight")
    pick.add_argument("--worker-system", required=True, choices=("codex", "claude", "chatgpt"))
    pick.add_argument("--devflow", required=True, help="path to a devflow checkout (contract tools)")
    pick.add_argument("--session-file", default=".chat-worker-session.json")
    pick.add_argument("--intent", default=None, help="the user's broad instruction (audit only)")
    pick.add_argument("--work-class", dest="accepted_work_classes", action="append", default=None, help="accepted Stage-1 work class; repeat to accept multiple classes")
    pick.add_argument("--reviewer-system", default=None, help="direct Review Provenance v2 Reviewer-System; must be paired with --reviewer-model")
    pick.add_argument("--reviewer-model", default=None, help="direct Review Provenance v2 Reviewer-Model; must be paired with --reviewer-system")
    pick.add_argument("--repository-checkout", action="store_true", help="a target working tree is present")
    pick.add_argument("--execute", action="store_true", help="claim + acknowledge a work disposition")
    rel = sub.add_parser("release", help="release a claim obtained by pickup --execute")
    rel.add_argument("--claim-id", required=True)
    rel.add_argument("--generation", required=True, type=int)
    rel.add_argument("--idempotency-key", required=True)
    args = parser.parse_args(argv)
    exact = args.command == "pickup" and (
        args.target_task_ref is not None or args.expected_head is not None
    )
    if exact:
        if args.execute:
            parser.error("exact pickup is read-only; --execute is forbidden")
        if (args.target is None or args.target_task_ref is None or args.expected_head is None
                or re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[1-9][0-9]*", args.target_task_ref) is None
                or args.target_task_ref.rsplit("#", 1)[0] != args.target
                or re.fullmatch(r"[0-9a-f]{40}", args.expected_head) is None):
            parser.error("exact pickup requires matching --target, --target-task-ref and full --expected-head")

    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    ec = "kinoko34077/execution-coordinator"
    state = GitHubStateStore(token=token, repository=ec, issue_number=3)
    if args.command == "release":
        gateway = ActionsMutationGateway(token=token, repository=ec, state_reader=state.load_body)
        gateway.mutate(
            operation="release",
            payload={"claim_id": args.claim_id, "generation": args.generation},
            idempotency_key=args.idempotency_key,
        )
        print(json.dumps({"released": args.claim_id}))
        return 0

    tools = load_devflow_tools(args.devflow)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    session = load_session(Path(args.session_file), args.worker_system, now=now, devflow_tools=tools)
    probes, agents = probe_environment(token=token, devflow_tools=tools, repository_checkout=args.repository_checkout)
    observation = {
        "schema_version": tools.chat_worker_profile.OBSERVATION_SCHEMA,
        "worker_system": args.worker_system,
        "worker_session_id": session["worker_session_id"],
        "cycle": session["cycle"],
        "observed_at": _utc(now),
        "probes": probes,
    }
    if (args.reviewer_system is None) != (args.reviewer_model is None):
        parser.error("--reviewer-system and --reviewer-model must be supplied together")
    if args.reviewer_system is not None:
        observation["review_provenance"] = {
            "system": args.reviewer_system,
            "model": args.reviewer_model,
        }
    reader = GitHubIssueReader(token=token)
    core = tools.devflow_mcp_core
    head_reader = core.GitHubReader(token=token)
    exact_options = {}
    if exact:
        # Use the canonical GET-only branch observation, not a local ref or
        # a second HEAD implementation.
        exact_options = {
            "target_task_ref": args.target_task_ref,
            "expected_head": args.expected_head,
            "read_head": lambda repository: head_reader.get_branch_head(repository, "main"),
        }
    try:
        if not agents:
            control_documents = ()
        elif args.target is not None:
            control_documents = list_exact_control_document(
                args.target, reader, core=core, github_reader=head_reader,
                read_failure_code=canonical_read_classifier(tools),
            )
        else:
            control_documents = list_control_documents(
                token, reader, core=core, github_reader=head_reader
            )
        outcome = run_pickup(
            target_repository=args.target,
            observation=observation,
            work_intent=args.intent,
            accepted_work_classes=tuple(args.accepted_work_classes) if args.accepted_work_classes is not None else None,
            devflow_tools=tools,
            issue_reader=ControlSnapshotReader(control_documents, reader),
            state_reader=state,
            control_documents=control_documents,
            agents_md_read=agents,
            now=now,
            gateway_factory=(lambda: ActionsMutationGateway(token=token, repository=ec, state_reader=state.load_body))
            if args.execute
            else None,
            **exact_options,
        )
    except ControlListingError as exc:
        if exc.diagnostic is not None:
            parser.error(str(exc) + " " + json.dumps(exc.diagnostic.public_fields(), sort_keys=True))
        parser.error(str(exc))
    except tools.chat_worker_bootstrap.ContractError as exc:
        detail = getattr(exc, "detail", str(exc))
        parser.error(f"pickup request rejected: {detail}")
    live = outcome.get("session")
    print(
        json.dumps(
            {
                "result": outcome["result"],
                "probes": probes,
                "claim_id": outcome["claim_id"],
                "generation": live.generation if live is not None else None,
                **({"exact_target_observation": outcome["exact_target_observation"]} if exact else {}),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
