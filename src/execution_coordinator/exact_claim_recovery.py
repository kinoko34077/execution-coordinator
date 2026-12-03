"""Internal KAEP attempt identity and historical read-only reconciliation.

The caller owns retention of its actual pre-dispatch input. Neither a capture
nor a matched historical record constitutes live authority or retry permission.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from .actions_gateway import ClaimLifecycleObservation, ClaimRecoveryObservation
from .model import GENERATION_BOUND_CLAIM
from .mutate import validate_generation_bound_operation


def exact_source_binding(source_binding: dict[str, Any]) -> dict[str, Any]:
    binding = dict(source_binding)
    if set(binding) != {
        "repository", "issue_number", "recipient", "source_comment_id",
        "source_message_id", "source_fingerprint", "expected_head",
    }:
        raise ValueError("exact original binding required")
    if (
        type(binding["repository"]) is not str
        or re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", binding["repository"]) is None
        or type(binding["issue_number"]) is not int or binding["issue_number"] < 1
        or type(binding["recipient"]) is not str
        or binding["recipient"] not in ("codex", "claude-code")
        or type(binding["source_comment_id"]) is not int or binding["source_comment_id"] < 1
        or type(binding["source_message_id"]) is not str
        or re.fullmatch(r"msg_[A-Za-z0-9_-]{1,72}", binding["source_message_id"]) is None
        or type(binding["source_fingerprint"]) is not str
        or re.fullmatch(r"[0-9a-f]{64}", binding["source_fingerprint"]) is None
        or type(binding["expected_head"]) is not str
        or re.fullmatch(r"[0-9a-f]{40}", binding["expected_head"]) is None
    ):
        raise ValueError("invalid exact original binding")
    return binding


def exact_task(binding: dict[str, Any]) -> str:
    return f"{binding['repository']}#{binding['issue_number']}"


def exact_claim_keys(binding: dict[str, Any]) -> tuple[str, str, str]:
    """Preserve the original wire-independent key derivation, including casefold."""
    root = "kaep:exact:" + hashlib.sha256(
        json.dumps([exact_task(binding).casefold(), binding["source_message_id"]],
                   separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return root + ":claim", root + ":ack", root + ":release"


def exact_source_matches(row: object, binding: dict[str, Any]) -> bool:
    return (
        type(row) is dict and row.get("task_ref") == exact_task(binding)
        and row.get("expected_head") == binding["expected_head"]
        and row.get("kind") == "REQUEST" and row.get("intent") == "IMPLEMENT"
        and row.get("read_only") is True and row.get("can_authorize_execution") is False
        and type(row.get("expected_previous_generation")) is int
        and row["expected_previous_generation"] >= 0
        and type(row.get("source_comment_id")) is int
        and all(row.get(key) == binding[key] for key in (
            "source_comment_id", "source_message_id", "source_fingerprint"
        ))
    )


def _canonical_json(value: dict[str, Any]) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _validate_attempt_payload(binding: dict[str, Any], payload: dict[str, object]) -> None:
    validate_generation_bound_operation(GENERATION_BOUND_CLAIM, payload)
    worker = payload.get("worker_id")
    prefix = "codex:" if binding["recipient"] == "codex" else "claude:"
    keys = payload.get("conflict_keys")
    if (
        set(payload) != {"task", "role", "worker_id", "conflict_keys", "base_sha",
                         "branch", "expected_previous_generation"}
        or payload["task"] != exact_task(binding)
        or payload["base_sha"] != binding["expected_head"]
        or payload["branch"] is not None
        or type(worker) is not str or not worker.startswith(prefix)
        or not worker[len(prefix):].strip()
        or type(keys) is not list or any(type(key) is not str for key in keys)
    ):
        raise ValueError("original claim payload does not match exact source")


@dataclass(frozen=True, slots=True)
class ExactClaimAttempt:
    """Immutable input captured before the original dispatch; not a receipt."""

    source_binding_json: str
    payload_json: str
    idempotency_key: str

    @classmethod
    def capture(
        cls, binding: dict[str, Any], payload: dict[str, object], key: str,
    ) -> ExactClaimAttempt:
        binding = exact_source_binding(binding)
        _validate_attempt_payload(binding, payload)
        if key != exact_claim_keys(binding)[0]:
            raise ValueError("original claim key does not match exact source")
        return cls(_canonical_json(binding), _canonical_json(payload), key)


class ClaimRecoveryReader(Protocol):
    def observe_generation_bound_claim(
        self, *, payload: dict[str, object], idempotency_key: str,
        run_id: int | None = None,
        lifecycle_keys: tuple[str, str] | None = None,
    ) -> ClaimRecoveryObservation: ...


@dataclass(frozen=True, slots=True)
class ExactClaimRecoveryObservation:
    task_ref: str
    source_message_id: str
    source_status: str
    issue_state_at_read: str
    expected_previous_generation: int
    retained_record: ClaimRecoveryObservation
    non_authorizing: bool = field(default=True, init=False)


def observe_exact_claim_recovery(
    attempt: ExactClaimAttempt, *, observe_history: Callable[..., dict[str, Any]],
    reader: ClaimRecoveryReader, run_id: int | None = None,
) -> ExactClaimRecoveryObservation:
    """Correlate the captured original, historical source, retained record and run.

    The independently authorized caller supplies its actual retained attempt,
    canonical devflow history callback, and the original Claim run ID if
    known (never a later ACK/release run or an inferred last run). No
    fallback to current candidates, no search, no mutation, no live ownership.
    """
    if not isinstance(attempt, ExactClaimAttempt):
        raise ValueError("original claim attempt required")
    binding = exact_source_binding(json.loads(attempt.source_binding_json))
    payload = json.loads(attempt.payload_json)
    if type(payload) is not dict or ExactClaimAttempt.capture(
        binding, payload, attempt.idempotency_key,
    ) != attempt:
        raise ValueError("invalid captured claim attempt")
    row = observe_history(**binding)
    if (
        not exact_source_matches(row, binding)
        or row.get("history_only") is not True or row.get("preview_only") is not True
        or row.get("is_authoritative_assignment") is not False
        or row.get("head_freshness") != "NOT_REVALIDATED" or "observed_head" in row
        or row.get("issue_state_at_read") not in ("open", "closed")
        or row.get("status") not in (
            "IMPLEMENTATION_REQUEST_OBSERVED", "IMPLEMENTATION_ACK_OBSERVED",
            "IMPLEMENTATION_BLOCKED_OBSERVED", "IMPLEMENTATION_RESULT_OBSERVED",
            "IMPLEMENTATION_CONFLICT_OBSERVED", "IMPLEMENTATION_CANCEL_REQUEST_OBSERVED",
            "IMPLEMENTATION_CANCEL_ACK_OBSERVED",
        )
        or row["expected_previous_generation"] != payload["expected_previous_generation"]
    ):
        raise ValueError("historical source does not match original claim attempt")
    _, acknowledge_key, release_key = exact_claim_keys(binding)
    retained = reader.observe_generation_bound_claim(
        payload=payload, idempotency_key=attempt.idempotency_key, run_id=run_id,
        lifecycle_keys=(acknowledge_key, release_key),
    )
    if (
        not isinstance(retained, ClaimRecoveryObservation)
        or retained.non_authorizing is not True
        or not isinstance(retained.lifecycle, ClaimLifecycleObservation)
        or retained.lifecycle.non_authorizing is not True
        or type(retained.record_generation) is not int
        or retained.record_generation != row["expected_previous_generation"] + 1
        or retained.observed_run_id != run_id
        or (run_id is None and retained.run_replayed is not None)
        or (run_id is not None and type(retained.run_replayed) is not bool)
    ):
        raise ValueError("invalid historical claim observation")
    return ExactClaimRecoveryObservation(
        exact_task(binding), binding["source_message_id"], row["status"],
        row["issue_state_at_read"], row["expected_previous_generation"], retained,
    )
