from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from typing import Protocol

from .engine import acknowledge, claim, expire, fail, progress, release, renew, resume, takeover, wait
from .github_state import GitHubApiError, GitHubStateStore
from .model import GENERATION_BOUND_CLAIM, MutationResult, Role, WaitReason
from .snapshot import parse_issue_body, render_issue_body


class StateStore(Protocol):
    def load_body(self) -> str: ...
    def save_body(self, body: str) -> None: ...
    def add_comment(self, body: str) -> None: ...


LIFECYCLE_EVENT_KINDS = {"CLAIMED", "RELEASED", "FAILED", "EXPIRED"}


def _required(payload: dict[str, object], key: str) -> object:
    if key not in payload:
        raise ValueError(f"missing payload field: {key}")
    return payload[key]


def _event_comment(result: MutationResult) -> str:
    event = result.events[0]
    lines = [
        "### Execution Coordination Event",
        f"- Kind: `{event.kind}`",
        f"- Claim: `{event.claim_id or 'n/a'}`",
        f"- Task: `{event.task or 'n/a'}`",
        f"- Role: `{event.role.value if event.role else 'n/a'}`",
        f"- Generation: `{event.generation if event.generation is not None else 'n/a'}`",
        f"- At: `{event.at.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')}`",
    ]
    if event.reason:
        lines.append(f"- Reason: `{event.reason}`")
    return "\n".join(lines)


def validate_generation_bound_operation(operation: str, payload: dict[str, object]) -> bool:
    """Require the distinct operation; never downgrade to a legacy claim."""
    if operation != GENERATION_BOUND_CLAIM:
        if "expected_previous_generation" in payload:
            raise ValueError("generation precondition requires generation-bound operation")
        return False
    expected = payload.get("expected_previous_generation")
    task = payload.get("task")
    head = payload.get("base_sha")
    if (type(expected) is not int or expected < 0
            or payload.get("role") != Role.IMPLEMENTER.value
            or type(task) is not str
            or re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[1-9][0-9]*", task) is None
            or type(head) is not str or re.fullmatch(r"[0-9a-f]{40}", head) is None
            or set(payload) - {"task", "role", "worker_id", "conflict_keys", "base_sha",
                               "branch", "expected_previous_generation"}):
        raise ValueError("invalid generation-bound internal implementer claim")
    return True


def _apply_to_state(
    state,
    *,
    operation: str,
    payload: dict[str, object],
    idempotency_key: str,
    now: datetime,
    verified_actor_id: int | None = None,
) -> MutationResult:
    if operation in {"claim", "takeover", "chat_claim", GENERATION_BOUND_CLAIM}:
        common_claim = {
            "task": str(_required(payload, "task")),
            "role": Role(str(_required(payload, "role"))),
            "worker_id": str(_required(payload, "worker_id")),
            "conflict_keys": tuple(str(item) for item in payload.get("conflict_keys", [])),
            "now": now,
            "idempotency_key": idempotency_key,
            "base_sha": str(payload["base_sha"]) if payload.get("base_sha") is not None else None,
            "branch": str(payload["branch"]) if payload.get("branch") is not None else None,
            "claim_source": "github_comment" if operation == "chat_claim" else "internal",
            "pickup_actor_id": verified_actor_id if operation == "chat_claim" else None,
        }
        if operation == GENERATION_BOUND_CLAIM:
            common_claim["expected_previous_generation"] = payload["expected_previous_generation"]
        if operation in ("claim", "chat_claim", GENERATION_BOUND_CLAIM):
            return claim(state, **common_claim)
        return takeover(state, **common_claim)

    if operation == "expire":
        return expire(state, now=now, idempotency_key=idempotency_key)

    claim_id = str(_required(payload, "claim_id"))
    generation = int(_required(payload, "generation"))
    common_current = {
        "claim_id": claim_id,
        "generation": generation,
        "now": now,
        "idempotency_key": idempotency_key,
    }
    if operation == "acknowledge":
        return acknowledge(state, **common_current)
    if operation == "renew":
        return renew(state, **common_current)
    if operation == "progress":
        return progress(state, **common_current)
    if operation == "wait":
        return wait(
            state,
            **common_current,
            reason=WaitReason(str(_required(payload, "reason"))),
            evidence_ref=str(_required(payload, "evidence_ref")),
        )
    if operation == "resume":
        return resume(state, **common_current)
    if operation == "release":
        return release(state, **common_current)
    if operation == "chat_release":
        return release(state, **common_current, chat_release=True, caller_actor_id=verified_actor_id)
    if operation == "fail":
        return fail(state, **common_current, reason=str(_required(payload, "reason")), caller_actor_id=verified_actor_id)
    raise ValueError(f"unsupported operation: {operation}")


def apply_mutation(
    store: StateStore,
    *,
    operation: str,
    payload: dict[str, object],
    idempotency_key: str,
    now: datetime,
    verified_actor_id: int | None = None,
) -> MutationResult:
    if operation in ("chat_claim", "chat_release") and (type(verified_actor_id) is not int or verified_actor_id < 1):
        raise ValueError("chat mutation requires independently verified numeric actor ID")
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    if not idempotency_key.strip():
        raise ValueError("idempotency_key must not be empty")

    exact_claim = validate_generation_bound_operation(operation, payload)
    existing_body = store.load_body()
    state = parse_issue_body(existing_body, require_persisted_snapshot=exact_claim)
    if exact_claim:
        boundary = f"{payload['task']}|{Role.IMPLEMENTER.value}"
        if any(key.casefold() == boundary.casefold() and key != boundary
               for key in state.generations):
            raise ValueError("ambiguous persisted generation boundary")
    result = _apply_to_state(
        state,
        operation=operation,
        payload=payload,
        idempotency_key=idempotency_key,
        now=now.astimezone(timezone.utc),
        verified_actor_id=verified_actor_id,
    )
    next_body = render_issue_body(existing_body, result.state)

    # The body update is the authority commit point. If it fails, no success
    # event may be emitted and callers must treat the mutation as unsuccessful.
    store.save_body(next_body)

    # Event comments are durable audit evidence, not authority. They are best
    # effort after the authoritative snapshot has committed; an idempotent retry
    # must not duplicate them.
    if not result.replayed:
        for event in result.events:
            if event.kind not in LIFECYCLE_EVENT_KINDS:
                continue
            try:
                store.add_comment(_event_comment(
                    MutationResult(
                        state=result.state,
                        claim_id=result.claim_id,
                        generation=result.generation,
                        events=(event,),
                    )
                ))
            except GitHubApiError as exc:
                print(f"warning: lifecycle comment failed: {exc}", file=sys.stderr)
    return result


def _build_store_from_env() -> GitHubStateStore:
    token = os.environ.get("GITHUB_TOKEN", "")
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    issue_raw = os.environ.get("STATE_ISSUE_NUMBER", "")
    if not token:
        raise ValueError("GITHUB_TOKEN is required")
    if not repository:
        raise ValueError("GITHUB_REPOSITORY is required")
    try:
        issue_number = int(issue_raw)
    except ValueError as exc:
        raise ValueError("STATE_ISSUE_NUMBER must be an integer") from exc
    return GitHubStateStore(token=token, repository=repository, issue_number=issue_number)


REJECTION_ANNOTATION_TITLE = "execution-coordinator-rejection"
CLAIM_REPLAY_ANNOTATION_TITLE = "execution-coordinator-claim-replay-v1"


def claim_replay_evidence(
    idempotency_key: str, claim_id: str, generation: int, replayed: bool,
) -> str:
    """Canonical, non-secret per-run evidence; never an authority record."""
    return json.dumps(
        {"key_sha256": hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest(),
         "claim_id": claim_id, "generation": generation, "replayed": replayed},
        sort_keys=True, separators=(",", ":"),
    )



def _escape_annotation(value: str) -> str:
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def rejection_annotation(exc: BaseException) -> str:
    """Render a machine-readable rejection as a GitHub Actions annotation.

    Only the exception class and its (already sanitized) message are
    emitted, so callers can distinguish e.g. ``ClaimConflict`` from other
    failures without reading job logs.  It never carries payload or tokens.
    """

    record = json.dumps(
        {"error_class": type(exc).__name__, "message": str(exc)[:500]},
        sort_keys=True,
    )
    return f"::error title={REJECTION_ANNOTATION_TITLE}::{_escape_annotation(record)}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Apply one serialized execution-coordinator mutation")
    parser.add_argument("--operation", required=True)
    parser.add_argument("--payload-json", required=True)
    parser.add_argument("--idempotency-key", required=True)
    args = parser.parse_args(argv)
    try:
        payload = json.loads(args.payload_json)
        if not isinstance(payload, dict):
            raise ValueError("payload JSON must be an object")
        verified_actor_id = None
        if args.operation in ("release", "chat_claim", "chat_release", "fail", GENERATION_BOUND_CLAIM):
            from .chat_authority import authorize_internal_release_dispatch
            # A workflow-dispatch actor must independently be allowed to invoke
            # the serializer. GitHub comment text cannot grant Actions power.
            verified_actor_id = authorize_internal_release_dispatch(
                actor_id=os.environ.get("GITHUB_ACTOR_ID"),
                actor_login=os.environ.get("GITHUB_ACTOR"),
                devflow_path=os.environ.get("DEVFLOW_PATH", ""),
            )
        if args.operation in ("chat_claim", "chat_release"):
            from .chat_authority import verify_chat_origin
            verified_actor_id = verify_chat_origin(
                payload.get("source_comment_id"),
                command="pickup" if args.operation == "chat_claim" else "release",
                claim_id=payload.get("claim_id") if args.operation == "chat_release" else None,
                generation=payload.get("generation") if args.operation == "chat_release" else None,
                session=payload.get("session") if args.operation == "chat_release" else None,
                token=os.environ.get("GITHUB_TOKEN", ""),
                devflow_path=os.environ.get("DEVFLOW_PATH", ""),
            )
        result = apply_mutation(
            _build_store_from_env(),
            operation=args.operation,
            payload=payload,
            idempotency_key=args.idempotency_key,
            now=datetime.now(timezone.utc),
            verified_actor_id=verified_actor_id,
        )
    except (ValueError, GitHubApiError, RuntimeError) as exc:
        print(f"mutation failed: {exc}", file=sys.stderr)
        print(rejection_annotation(exc))
        return 2
    if args.operation == GENERATION_BOUND_CLAIM:
        # Only the serialized successful result can distinguish retained replay
        # from a fresh commit. Do not include raw payload or idempotency key.
        evidence = claim_replay_evidence(
            args.idempotency_key, result.claim_id, result.generation, result.replayed,
        )
        print(f"::notice title={CLAIM_REPLAY_ANNOTATION_TITLE}::{_escape_annotation(evidence)}")
    print(
        json.dumps(
            {
                "claim_id": result.claim_id,
                "generation": result.generation,
                "replayed": result.replayed,
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
