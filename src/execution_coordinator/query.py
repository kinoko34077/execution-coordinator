from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from typing import Iterable, Protocol

from .github_state import GitHubApiError, GitHubStateStore, IssueBodyRead
from .liveness_projection import project_liveness
from .model import (
    Claim,
    CoordinatorState,
    Role,
    roles_can_share_conflict_key,
    roles_can_share_task,
    same_worker_role_conflict,
)
from .snapshot import parse_issue_body, state_to_data


class StateReader(Protocol):
    def load_body(self) -> str: ...


@dataclass(frozen=True, slots=True)
class StateReadResult:
    """Validated runtime state plus optional transport-source freshness metadata."""

    state: CoordinatorState
    source_updated_at: str | None


@dataclass(frozen=True, slots=True)
class ClaimCandidate:
    """Normalized durable-work candidate for read-only eligibility projection.

    The caller remains responsible for deriving these fields from canonical
    devflow / owning-repository state. This object is not a durable task store.
    """

    task: str
    role: Role
    entry_ref: str | None
    conflict_keys: tuple[str, ...] = ()
    scope_ready: bool = True
    blocked: bool = False
    requires_user_confirmation: bool = False
    review_pr_number: int | None = None
    review_pr_head_sha: str | None = None
    initial_review_binding_sha256: str | None = None
    initial_consumer_attempt: str | None = None
    initial_head_sha: str | None = None

    def __post_init__(self) -> None:
        has_number = self.review_pr_number is not None
        has_head = self.review_pr_head_sha is not None
        if has_number != has_head:
            raise ValueError("review PR context requires both pr_number and pr_head_sha")
        if not has_number:
            return
        if self.role is not Role.REVIEWER:
            raise ValueError("review PR context is valid only for reviewer candidates")
        if (
            not isinstance(self.review_pr_number, int)
            or isinstance(self.review_pr_number, bool)
            or self.review_pr_number < 1
        ):
            raise ValueError("review_pr_number must be a positive integer")
        if (
            not isinstance(self.review_pr_head_sha, str)
            or re.fullmatch(r"[0-9a-f]{40}", self.review_pr_head_sha) is None
        ):
            raise ValueError("review_pr_head_sha must be a lowercase full commit SHA")


class ClaimabilityReason(StrEnum):
    CLAIMABLE = "CLAIMABLE"
    BLOCKED_LIVE = "BLOCKED_LIVE"
    EXPIRED_UNSWEPT = "EXPIRED_UNSWEPT"


@dataclass(frozen=True, slots=True)
class ClaimabilityProjection:
    candidate: ClaimCandidate
    reason: ClaimabilityReason


def _candidate_is_durably_eligible(candidate: ClaimCandidate) -> bool:
    return (
        candidate.scope_ready
        and not candidate.blocked
        and not candidate.requires_user_confirmation
        and bool(candidate.entry_ref and candidate.entry_ref.strip())
    )


def _candidate_runtime_blockers(
    candidate: ClaimCandidate,
    state: CoordinatorState,
    *,
    worker_id: str | None,
) -> tuple[Claim, ...]:
    blockers: list[Claim] = []
    candidate_keys = set(candidate.conflict_keys)
    for active in state.claims.values():
        if active.task == candidate.task and not roles_can_share_task(
            active.role, candidate.role
        ):
            blockers.append(active)
            continue
        if worker_id is not None and same_worker_role_conflict(
            active,
            task=candidate.task,
            role=candidate.role,
            worker_id=worker_id,
        ):
            blockers.append(active)
            continue
        if (
            candidate_keys.intersection(active.conflict_keys)
            and not roles_can_share_conflict_key(active.role, candidate.role)
        ):
            blockers.append(active)
    return tuple(blockers)


def _candidate_has_runtime_conflict(
    candidate: ClaimCandidate,
    state: CoordinatorState,
    *,
    worker_id: str | None,
) -> bool:
    return bool(_candidate_runtime_blockers(candidate, state, worker_id=worker_id))


def list_claimable(
    candidates: Iterable[ClaimCandidate],
    state: CoordinatorState,
    *,
    worker_id: str | None = None,
) -> tuple[ClaimCandidate, ...]:
    """Return candidates that remain eligible against current runtime state.

    This is a deterministic, read-only projection. Durable discovery/parsing,
    ranking, capability matching, scheduling, and claim mutation stay outside
    this bounded surface. Expired-but-unswept claims remain blockers until the
    serialized expire mutation commits an updated state snapshot.
    """

    claimable: list[ClaimCandidate] = []
    seen_task_roles: set[tuple[str, Role]] = set()
    for candidate in candidates:
        if not _candidate_is_durably_eligible(candidate):
            continue
        if _candidate_has_runtime_conflict(candidate, state, worker_id=worker_id):
            continue
        task_role = (candidate.task, candidate.role)
        if task_role in seen_task_roles:
            continue
        seen_task_roles.add(task_role)
        claimable.append(candidate)
    return tuple(claimable)


def project_claimability(
    candidates: Iterable[ClaimCandidate],
    state: CoordinatorState,
    *,
    now: datetime,
    worker_id: str | None = None,
) -> tuple[ClaimabilityProjection, ...]:
    """Explain runtime claimability without changing claim authority.

    Only durably eligible candidates participate. A current snapshot blocker
    remains authoritative even after its lease time elapses; this projection
    merely distinguishes whether an explicit expire sweep is the useful next
    action. It never removes or mutates a claim.
    """

    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")

    projected: list[ClaimabilityProjection] = []
    seen_task_roles: set[tuple[str, Role]] = set()
    for candidate in candidates:
        if not _candidate_is_durably_eligible(candidate):
            continue
        task_role = (candidate.task, candidate.role)
        if task_role in seen_task_roles:
            continue
        seen_task_roles.add(task_role)

        blockers = _candidate_runtime_blockers(candidate, state, worker_id=worker_id)
        if not blockers:
            reason = ClaimabilityReason.CLAIMABLE
        elif any(blocker.lease_until > now for blocker in blockers):
            reason = ClaimabilityReason.BLOCKED_LIVE
        else:
            reason = ClaimabilityReason.EXPIRED_UNSWEPT
        projected.append(ClaimabilityProjection(candidate=candidate, reason=reason))
    return tuple(projected)


def get_state(
    store: StateReader, *, require_persisted_snapshot: bool = False,
) -> CoordinatorState:
    """Read state only, optionally requiring explicit persisted generation data.

    This body-only observation carries no source freshness metadata. Call
    get_state_result for the producer's metadata-bearing evidence contract.
    """

    return parse_issue_body(
        store.load_body(), require_persisted_snapshot=require_persisted_snapshot,
    )


def get_state_result(
    store: StateReader, *, require_persisted_snapshot: bool = False,
) -> StateReadResult:
    """Load state with source metadata; generation binding requires persisted evidence."""

    load_with_metadata = getattr(store, "load_body_with_metadata", None)
    if callable(load_with_metadata):
        source = load_with_metadata()
        if not isinstance(source, IssueBodyRead):
            raise RuntimeError("metadata-bearing state read returned an invalid result")
        if require_persisted_snapshot:
            # The canonical GitHub adapter validates source identity and UTC metadata.
            # Also reject incomplete metadata from any other injected reader.
            from .github_state import _validate_updated_at
            _validate_updated_at(source.updated_at)
        return StateReadResult(
            state=parse_issue_body(
                source.body, require_persisted_snapshot=require_persisted_snapshot,
            ),
            source_updated_at=source.updated_at,
        )
    if require_persisted_snapshot:
        raise RuntimeError("persisted snapshot read requires source metadata")
    return StateReadResult(
        state=parse_issue_body(store.load_body()),
        source_updated_at=None,
    )


def _build_store_from_env() -> GitHubStateStore:
    token = os.environ.get("GITHUB_TOKEN", "")
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    issue_raw = os.environ.get("STATE_ISSUE_NUMBER", "")
    if not repository:
        raise ValueError("GITHUB_REPOSITORY is required")
    try:
        issue_number = int(issue_raw)
    except ValueError as exc:
        raise ValueError("STATE_ISSUE_NUMBER must be an integer") from exc
    return GitHubStateStore(
        token=token,
        repository=repository,
        issue_number=issue_number,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read execution-coordinator state without mutating authority"
    )
    parser.add_argument("operation", choices=("get_state", "get_liveness"))
    parser.add_argument("--evidence-json", type=Path,
                        help="read-only devflow producer-reported liveness JSON; no GitHub mutation")
    parser.add_argument("--expected-mailbox",
                        help="exact devflow owner/name#issue allowlist for get_liveness")
    args = parser.parse_args(argv)

    try:
        if args.operation == "get_liveness":
            if args.evidence_json is None or not args.expected_mailbox:
                raise ValueError("get_liveness requires --evidence-json and --expected-mailbox")
            data = json.loads(args.evidence_json.read_text(encoding="utf-8"))
            projected = project_liveness(
                data, now=datetime.now(timezone.utc),
                expected_mailbox=args.expected_mailbox,
            )
            print(json.dumps(projected, sort_keys=True))
            return 0
        if args.evidence_json is not None or args.expected_mailbox is not None:
            raise ValueError("get_state does not accept liveness arguments")
        result = get_state_result(_build_store_from_env())
    except (ValueError, GitHubApiError, RuntimeError, OSError) as exc:
        print(f"query failed: {exc}", file=sys.stderr)
        return 2

    payload = state_to_data(result.state)
    payload["source_updated_at"] = result.source_updated_at
    print(json.dumps(payload, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
