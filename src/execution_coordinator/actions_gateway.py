from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import datetime
from http.client import HTTPException
from typing import Callable, TypeVar
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from .engine import CoordinationError
from .github_state import GitHubApiError, StateStoreError
from .model import (
    GENERATION_BOUND_CLAIM, CoordinatorState, ExecutionState, IdempotencyRecord,
    MutationResult, Role,
)
from .mutate import (
    CLAIM_REPLAY_ANNOTATION_TITLE, REJECTION_ANNOTATION_TITLE, claim_replay_evidence,
    validate_generation_bound_operation, _apply_to_state,
)
from .snapshot import SnapshotError, parse_issue_body


_Observation = TypeVar("_Observation")


class MutationRunRejected(CoordinationError):
    """The serialized mutation run concluded without committing authority.

    A failed or cancelled run makes no authority change (see #33), so it is a
    rejection of this mutation, never a success.  ``error_class`` carries the
    typed engine rejection (e.g. ``ClaimConflict``) when the run published
    one; it is ``None`` when no typed reason could be read back.
    """

    def __init__(self, message: str, *, error_class: str | None = None) -> None:
        super().__init__(message)
        self.error_class = error_class


class MutationOutcomeUnknown(RuntimeError):
    """The mutation outcome could not be established within the bound.

    This is deliberately not a ``CoordinationError``: ``AgentSession`` treats
    it as ambiguous and fences instead of assuming either outcome.
    """


@dataclass(frozen=True, slots=True)
class ClaimLifecycleObservation:
    """One historical snapshot read, not proof of current usable authority."""

    observed_boundary_generation: int
    observed_claim_state: str | None
    observed_lease_until: datetime | None
    acknowledge_record_status: str
    release_record_status: str
    non_authorizing: bool = field(default=True, init=False)


@dataclass(frozen=True, slots=True)
class ClaimRecoveryObservation:
    """Historical record observation, never live authority or retry permission."""

    record_claim_id: str
    record_generation: int
    observed_run_id: int | None
    run_replayed: bool | None
    lifecycle: ClaimLifecycleObservation | None = None
    non_authorizing: bool = field(default=True, init=False)


class ActionsMutationGateway:
    """Real ``MutationGateway`` over the serialized ``mutate-state.yml`` lane.

    One ``mutate`` call dispatches exactly one workflow run, waits for that
    run to complete, and reads the committed result back from the idempotency
    record in the validated runtime state snapshot.  Only a successful run
    whose idempotency record is present is reported as a mutation result.
    """

    def __init__(
        self,
        *,
        token: str,
        repository: str,
        state_reader: Callable[[], str],
        workflow: str = "mutate-state.yml",
        ref: str = "main",
        api_base_url: str = "https://api.github.com",
        poll_interval_seconds: float = 3.0,
        timeout_seconds: float = 300.0,
        request_timeout_seconds: float = 20.0,
        opener=urlopen,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if not token:
            raise ValueError("token is required to dispatch mutations")
        if repository.count("/") != 1:
            raise ValueError("repository must be owner/name")
        owner, name = repository.split("/", 1)
        base = api_base_url.rstrip("/")
        self._repo_url = f"{base}/repos/{quote(owner, safe='')}/{quote(name, safe='')}"
        self._dispatch_url = (
            f"{self._repo_url}/actions/workflows/{quote(workflow, safe='')}/dispatches"
        )
        self._token = token
        self._ref = ref
        self._state_reader = state_reader
        self._poll_interval = poll_interval_seconds
        self._timeout = timeout_seconds
        self._request_timeout = request_timeout_seconds
        self._opener = opener
        self._sleep = sleep
        self._monotonic = monotonic
        self.last_run_id: int | None = None

    def _request(self, method: str, url: str, payload: dict[str, object] | None = None) -> object:
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self._token}",
            "User-Agent": "execution-coordinator/0.1",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener(request, timeout=self._request_timeout) as response:
                raw = response.read()
        except HTTPError as exc:
            raise GitHubApiError(f"GitHub API {method} failed with HTTP {exc.code}") from exc
        except URLError as exc:
            raise GitHubApiError(f"GitHub API {method} transport failure") from exc
        if not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise GitHubApiError("GitHub API returned invalid JSON") from exc

    def _dispatch(self, operation: str, payload: dict[str, object], idempotency_key: str) -> int:
        response = self._request(
            "POST",
            self._dispatch_url,
            {
                "ref": self._ref,
                "inputs": {
                    "operation": operation,
                    "payload_json": json.dumps(payload, sort_keys=True),
                    "idempotency_key": idempotency_key,
                },
                "return_run_details": True,
            },
        )
        run_id = response.get("workflow_run_id") if isinstance(response, dict) else None
        if type(run_id) is not int or run_id < 1:
            # Dispatch was accepted but its run cannot be identified; the
            # mutation may still commit, so the outcome is unknown.
            raise MutationOutcomeUnknown("dispatch did not return a workflow run id")
        return run_id

    def _observe(
        self,
        read: Callable[[], _Observation],
        *,
        deadline: float,
        run_id: int | None,
        phase: str,
    ) -> _Observation:
        """Retry only read-side 404 within the existing observation budget.

        Once dispatch is accepted, a read failure says nothing about whether
        the mutation committed. Never dispatch again from this path. An
        authority-identity failure or other HTTP error is not retried.
        """
        while True:
            try:
                return read()
            except GitHubApiError as exc:
                cause = exc.__cause__
                remaining = deadline - self._monotonic()
                if (
                    isinstance(exc, StateStoreError)
                    or not isinstance(cause, HTTPError)
                    or cause.code != 404
                    or remaining <= 0
                ):
                    raise MutationOutcomeUnknown(
                        f"run {run_id} {phase} unavailable: {exc}"
                    ) from exc
                self._sleep(min(self._poll_interval, remaining))
            except (OSError, HTTPException) as exc:
                # Socket/read failures may escape urllib's URLError wrapper.
                # Once dispatched, their outcome is ambiguous, never replay.
                raise MutationOutcomeUnknown(
                    f"run {run_id} {phase} transport failure: {type(exc).__name__}"
                ) from exc

    def _wait_for_conclusion(
        self, run_id: int, *, deadline: float, require_initial_attempt: bool = False,
    ) -> str:
        url = f"{self._repo_url}/actions/runs/{run_id}"
        while True:
            run = self._observe(
                lambda: self._request("GET", url),
                deadline=deadline,
                run_id=run_id,
                phase="workflow observation",
            )
            if not isinstance(run, dict) or run.get("id") != run_id:
                raise MutationOutcomeUnknown(f"run {run_id} readback did not match")
            if require_initial_attempt and (
                type(run.get("run_attempt")) is not int or run["run_attempt"] != 1
            ):
                raise MutationOutcomeUnknown(f"run {run_id} initial attempt not proven")
            if run.get("status") == "completed":
                conclusion = run.get("conclusion")
                return conclusion if isinstance(conclusion, str) else "unknown"
            if self._monotonic() >= deadline:
                raise MutationOutcomeUnknown(
                    f"run {run_id} did not complete within {self._timeout:.0f}s"
                )
            self._sleep(min(self._poll_interval, max(0.0, deadline - self._monotonic())))

    def _rejection_reason(self, run_id: int) -> tuple[str, str] | None:
        """Best-effort read of the typed rejection annotation of a failed run.

        Any read problem yields ``None``: the run is still a rejection, only
        without a typed reason.
        """

        try:
            jobs = self._request("GET", f"{self._repo_url}/actions/runs/{run_id}/jobs")
            for job in (jobs or {}).get("jobs", []) if isinstance(jobs, dict) else []:
                job_id = job.get("id") if isinstance(job, dict) else None
                if type(job_id) is not int:
                    continue
                annotations = self._request(
                    "GET", f"{self._repo_url}/check-runs/{job_id}/annotations"
                )
                for annotation in annotations if isinstance(annotations, list) else []:
                    if not isinstance(annotation, dict):
                        continue
                    if annotation.get("title") != REJECTION_ANNOTATION_TITLE:
                        continue
                    record = json.loads(annotation.get("message") or "")
                    error_class = record.get("error_class")
                    message = record.get("message")
                    if isinstance(error_class, str) and isinstance(message, str):
                        return error_class, message
        except (GitHubApiError, OSError, HTTPException, ValueError, AttributeError, TypeError):
            return None
        return None

    def _claim_replayed(
        self, run_id: int, *, deadline: float, idempotency_key: str,
        record: IdempotencyRecord,
    ) -> bool:
        """Read the exact initial mutation job's bounded replay evidence."""
        def read(suffix: str) -> object:
            return self._observe(
                lambda: self._request("GET", f"{self._repo_url}/{suffix}"),
                deadline=deadline, run_id=run_id, phase="claim replay evidence",
            )

        def unknown() -> MutationOutcomeUnknown:
            return MutationOutcomeUnknown(f"run {run_id} claim replay evidence unavailable or inconsistent")

        if type(record.claim_id) is not str or type(record.generation) is not int:
            raise unknown()
        jobs = read(f"actions/runs/{run_id}/attempts/1/jobs?per_page=100")
        if not isinstance(jobs, dict) or jobs.get("total_count") != 1:
            raise unknown()
        items = jobs.get("jobs")
        if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
            raise unknown()
        job = items[0]
        job_id = job.get("id")
        if (type(job_id) is not int or job_id < 1
                or type(job.get("run_id")) is not int or job["run_id"] != run_id
                # The attempt-specific endpoint supplies the scope. The
                # documented job representation may omit run_attempt.
                or ("run_attempt" in job and
                    (type(job["run_attempt"]) is not int or job["run_attempt"] != 1))
                or job.get("name") != "mutate" or job.get("status") != "completed"
                or job.get("conclusion") != "success"
                or job.get("check_run_url") != f"{self._repo_url}/check-runs/{job_id}"):
            raise unknown()
        annotations = read(f"check-runs/{job_id}/annotations?per_page=100")
        # A full page is ambiguous: do not accept a possibly truncated set.
        if not isinstance(annotations, list) or len(annotations) >= 100:
            raise unknown()
        matched = [item for item in annotations if isinstance(item, dict)
                   and item.get("title") == CLAIM_REPLAY_ANNOTATION_TITLE]
        if len(matched) != 1 or matched[0].get("annotation_level") != "notice":
            raise unknown()
        # Compare canonical representations instead of accepting coerced or
        # duplicate JSON keys. Bind evidence to the committed state record.
        for replayed in (False, True):
            if matched[0].get("message") == claim_replay_evidence(
                idempotency_key, record.claim_id, record.generation, replayed,
            ):
                return replayed
        raise unknown()

    @staticmethod
    def _observe_claim_lifecycle(
        state: CoordinatorState, *, payload: dict[str, object],
        claim_record: IdempotencyRecord, observed_boundary_generation: int,
        lifecycle_keys: tuple[str, str],
    ) -> ClaimLifecycleObservation:
        """Inspect related retained records in the same validated snapshot."""
        claim_id, generation = claim_record.claim_id, claim_record.generation
        current = state.claims.get(claim_id)

        def unknown() -> MutationOutcomeUnknown:
            return MutationOutcomeUnknown("claim lifecycle evidence inconsistent")

        if current is not None and (
            current.generation != generation or current.task != payload["task"]
            or current.role is not Role.IMPLEMENTER
            or current.worker_id != payload["worker_id"]
            or current.base_sha != payload["base_sha"]
            or current.branch != payload.get("branch")
            or current.conflict_keys != tuple(sorted(set(
                str(key) for key in payload.get("conflict_keys", []))))
            or current.claim_source != "internal" or current.pickup_actor_id is not None
            or observed_boundary_generation != generation
        ):
            raise unknown()

        statuses = []
        for operation, key in zip(("acknowledge", "release"), lifecycle_keys):
            record = state.idempotency.get(key)
            if record is None:
                # Bounded record eviction means absence never proves non-commit.
                statuses.append("NOT_OBSERVED")
                continue
            if (record.claim_id != claim_id or type(record.generation) is not int
                    or record.generation != generation):
                raise unknown()
            if operation == "acknowledge":
                if record.events or (current is not None
                                     and current.state is ExecutionState.CLAIMED):
                    raise unknown()
            else:
                if len(record.events) != 1 or current is not None:
                    raise unknown()
                event = record.events[0]
                if (event.kind != "RELEASED" or event.claim_id != claim_id
                        or event.task != payload["task"] or event.role is not Role.IMPLEMENTER
                        or type(event.generation) is not int or event.generation != generation
                        or event.reason is not None):
                    raise unknown()
            try:
                # Existing pure engine fingerprint/replay check. A retained
                # key is mandatory; no save, mutation dispatch or reconstruction.
                replay = _apply_to_state(
                    state, operation=operation,
                    payload={"claim_id": claim_id, "generation": generation},
                    idempotency_key=key, now=claim_record.events[0].at,
                )
            except (ValueError, TypeError, CoordinationError) as exc:
                raise unknown() from exc
            if replay.replayed is not True or replay.state is not state:
                raise unknown()
            statuses.append("MATCHED_RETAINED_RECORD")

        return ClaimLifecycleObservation(
            observed_boundary_generation,
            current.state.value if current is not None else None,
            current.lease_until if current is not None else None,
            statuses[0], statuses[1],
        )

    def observe_generation_bound_claim(
        self, *, payload: dict[str, object], idempotency_key: str,
        run_id: int | None = None,
        lifecycle_keys: tuple[str, str] | None = None,
    ) -> ClaimRecoveryObservation:
        """Read the original attempt's retained record and optional run notice.

        An independently authorized caller must supply the original unchanged
        payload/key and (if known) the dispatch's own run ID. No search for a
        missing run, no POST, no local session reconstruction, no state write.
        A matching historical record is not proof of live ownership, external
        effects, source freshness, or permission to retry/release. When the
        caller supplies its original ACK/release keys, correlate their retained
        records and current Claim in this same snapshot, without new reads.
        """
        if (type(payload) is not dict or type(idempotency_key) is not str
                or not idempotency_key.strip()
                or (run_id is not None and (type(run_id) is not int or run_id < 1))):
            raise ValueError("invalid generation-bound claim observation input")
        validate_generation_bound_operation(GENERATION_BOUND_CLAIM, payload)
        if lifecycle_keys is not None and (
            type(lifecycle_keys) is not tuple or len(lifecycle_keys) != 2
            or any(type(key) is not str or not key.strip() for key in lifecycle_keys)
            or len({idempotency_key, *lifecycle_keys}) != 3
        ):
            raise ValueError("invalid claim lifecycle observation keys")
        deadline = self._monotonic() + self._timeout
        if run_id is not None and self._wait_for_conclusion(
            run_id, deadline=deadline, require_initial_attempt=True,
        ) != "success":
            raise MutationOutcomeUnknown("generation-bound claim run success not proven")

        try:
            state = parse_issue_body(self._observe(
                self._state_reader, deadline=deadline, run_id=run_id,
                phase="claim recovery snapshot",
            ), require_persisted_snapshot=True)
        except SnapshotError as exc:
            raise MutationOutcomeUnknown("claim recovery snapshot invalid") from exc

        def unknown() -> MutationOutcomeUnknown:
            return MutationOutcomeUnknown("matching retained claim record not established")

        record = state.idempotency.get(idempotency_key)
        generation = payload["expected_previous_generation"] + 1
        boundary = f"{payload['task']}|implementer"
        if (record is None or type(record.claim_id) is not str
                or not record.claim_id or type(record.generation) is not int
                or record.generation != generation or len(record.events) != 1
                or state.generations.get(boundary, 0) < generation
                or any(key.casefold() == boundary.casefold() and key != boundary
                       for key in state.generations)):
            raise unknown()
        event = record.events[0]
        if (event.kind != "CLAIMED" or event.claim_id != record.claim_id
                or event.task != payload["task"] or event.role is not Role.IMPLEMENTER
                or type(event.generation) is not int or event.generation != generation):
            raise unknown()
        # The pure engine checks the *same* normalized request fingerprint as
        # the writer. Only call it with the existing retained key; this is a
        # replay lookup, not a new state transition or a serialized mutation.
        try:
            replay = _apply_to_state(
                state, operation=GENERATION_BOUND_CLAIM, payload=payload,
                idempotency_key=idempotency_key, now=event.at,
            )
        except (ValueError, TypeError, CoordinationError) as exc:
            raise unknown() from exc
        if replay.replayed is not True or replay.state is not state:
            raise unknown()
        run_replayed = self._claim_replayed(
            run_id, deadline=deadline, idempotency_key=idempotency_key, record=record,
        ) if run_id is not None else None
        lifecycle = self._observe_claim_lifecycle(
            state, payload=payload, claim_record=record,
            observed_boundary_generation=state.generations[boundary],
            lifecycle_keys=lifecycle_keys,
        ) if lifecycle_keys is not None else None
        return ClaimRecoveryObservation(
            record.claim_id, generation, run_id, run_replayed, lifecycle,
        )

    def mutate(
        self,
        *,
        operation: str,
        payload: dict[str, object],
        idempotency_key: str,
    ) -> MutationResult:
        exact_claim = validate_generation_bound_operation(operation, payload)
        if exact_claim:
            # A lost dispatch response has no trustworthy run identity. Never
            # attribute this attempt to an earlier mutation's known run.
            self.last_run_id = None
        try:
            run_id = self._dispatch(operation, payload, idempotency_key)
        except (GitHubApiError, OSError, HTTPException) as exc:
            if exact_claim:
                raise MutationOutcomeUnknown(
                    "generation-bound claim dispatch outcome unknown"
                ) from exc
            raise
        self.last_run_id = run_id
        deadline = self._monotonic() + self._timeout
        conclusion = self._wait_for_conclusion(
            run_id, deadline=deadline, require_initial_attempt=exact_claim,
        )
        try:
            state = parse_issue_body(self._observe(
                self._state_reader,
                deadline=deadline,
                run_id=run_id,
                phase="authoritative snapshot readback",
            ), require_persisted_snapshot=exact_claim)
        except SnapshotError as exc:
            raise MutationOutcomeUnknown(
                f"run {run_id} authoritative snapshot could not be validated"
            ) from exc
        record = state.idempotency.get(idempotency_key)
        if conclusion != "success":
            if record is not None:
                # A committed record contradicts a non-success conclusion.
                raise MutationOutcomeUnknown(
                    f"run {run_id} concluded {conclusion} but its idempotency record exists"
                )
            if exact_claim:
                # A failed/cancelled run and absent *bounded* record do not
                # establish that the serialized save never committed. The
                # generic error annotation does not prove pre-commit failure.
                raise MutationOutcomeUnknown(
                    f"run {run_id} concluded {conclusion}; "
                    "generation-bound claim non-commit not proven"
                )
            reason = self._rejection_reason(run_id) if conclusion == "failure" else None
            if reason is None:
                raise MutationRunRejected(
                    f"serialized mutation run {run_id} concluded {conclusion}"
                )
            error_class, detail = reason
            raise MutationRunRejected(
                f"serialized mutation run {run_id} rejected: {error_class}: {detail}",
                error_class=error_class,
            )
        if record is None:
            raise MutationOutcomeUnknown(
                f"run {run_id} succeeded but no idempotency record was committed"
            )
        # A successful serialized run has checked the request fingerprint
        # and verified actor. Independently fence the explicit claim tuple
        # and terminal release evidence at readback; a key alone is not enough.
        if "claim_id" in payload and (
            record.claim_id != payload["claim_id"]
            or record.generation != payload.get("generation")
        ):
            raise MutationOutcomeUnknown(
                f"run {run_id} committed record did not match requested claim authority"
            )
        if operation in ("release", "chat_release") and (
            record.claim_id in state.claims
            or not any(
                event.kind == "RELEASED"
                and event.claim_id == record.claim_id
                and event.generation == record.generation
                for event in record.events
            )
        ):
            raise MutationOutcomeUnknown(
                f"run {run_id} committed record did not prove release"
            )
        # Exact selection must not confuse a successful replay with a fresh
        # Claim. A legacy writer without this evidence is unknown, not fresh.
        replayed = self._claim_replayed(
            run_id, deadline=deadline, idempotency_key=idempotency_key, record=record,
        ) if exact_claim else False
        return MutationResult(
            state=state,
            claim_id=record.claim_id,
            generation=record.generation,
            replayed=replayed,
            events=record.events,
            metadata={"workflow_run_id": run_id},
        )
