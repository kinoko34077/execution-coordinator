"""Caller-owned initial manual attempt retention and historical read-only recovery.

No directory creation, issuer, live authority, dispatch, retry or production caller.
The protected caller must establish its directory, principal and original identity.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat

from .actions_gateway import ClaimLifecycleObservation, ClaimRecoveryObservation
from .exact_claim_recovery import ClaimRecoveryReader
from .github_state import _validate_updated_at
from .initial_review import _ATTEMPT, _BINDING_FIELDS, _DIGEST, _REF, canonical_hash
from .model import GENERATION_BOUND_CLAIM, Role
from .mutate import validate_generation_bound_operation
from .query import ClaimCandidate
from .ranking import candidate_fingerprint

_SCHEMA = "initial-manual-claim-attempt.v1"
_MAX_BYTES = 128 * 1024


@dataclass(frozen=True, slots=True)
class InitialManualClaimAttempt:
    """Immutable original input; not a receipt, retry token or execution fence."""

    source_binding_json: str
    payload_json: str
    claim_key: str
    acknowledge_key: str


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate retained attempt field")
        result[key] = value
    return result


def _json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _object(value: str) -> dict:
    if type(value) is not str or len(value.encode()) > _MAX_BYTES:
        raise ValueError("invalid retained attempt input")
    decoded = json.loads(value, object_pairs_hook=_pairs)
    if type(decoded) is not dict or _json(decoded) != value:
        raise ValueError("noncanonical retained attempt object")
    return decoded


def _filename(consumer_attempt: str) -> str:
    if type(consumer_attempt) is not str or _ATTEMPT.fullmatch(consumer_attempt) is None:
        raise ValueError("invalid original consumer attempt")
    return hashlib.sha256(consumer_attempt.encode()).hexdigest() + ".json"


def _validated(attempt: InitialManualClaimAttempt, consumer_attempt: str) -> dict:
    _filename(consumer_attempt)
    if not isinstance(attempt, InitialManualClaimAttempt):
        raise ValueError("original initial manual attempt required")
    source = _object(attempt.source_binding_json)
    payload = _object(attempt.payload_json)
    if set(source) != {"control_ref", "control_body_sha256", "control_updated_at",
                       "candidate_fingerprint", "consumer_attempt",
                       "initial_review_binding_sha256", "initial_review_binding"}:
        raise ValueError("original initial source fields unknown")
    validate_generation_bound_operation(GENERATION_BOUND_CLAIM, payload)
    if set(payload) != {"task", "role", "worker_id", "conflict_keys", "base_sha",
                        "branch", "expected_previous_generation"}:
        raise ValueError("original initial payload fields unknown")
    repository, number = payload["task"].rsplit("#", 1)
    binding = source["initial_review_binding"]
    worker = payload["worker_id"]
    if (type(binding) is not dict or set(binding) != _BINDING_FIELDS
            or source["consumer_attempt"] != consumer_attempt
            or not isinstance(source["control_ref"], str)
            or re.fullmatch(r"kinoko34077/devflow#[1-9][0-9]*", source["control_ref"]) is None
            or not isinstance(source["control_body_sha256"], str)
            or re.fullmatch(r"[0-9a-f]{64}", source["control_body_sha256"]) is None
            or canonical_hash(binding) != source["initial_review_binding_sha256"]
            or repository.split("/", 1)[0] != "kinoko34077"
            or binding["task"] != payload["task"] or binding["role"] != payload["role"]
            or binding["head_sha"] != payload["base_sha"]
            or not isinstance(binding["review_ref"], str) or _REF.fullmatch(binding["review_ref"]) is None
            or not isinstance(binding["review_body_sha256"], str)
            or _DIGEST.fullmatch(binding["review_body_sha256"]) is None
            or not isinstance(binding["publisher_execution_attempt_id"], str)
            or _ATTEMPT.fullmatch(binding["publisher_execution_attempt_id"]) is None
            or binding["publisher_execution_attempt_id"] == consumer_attempt
            or type(worker) is not str or not worker.strip()
            or payload["branch"] is not None or payload["conflict_keys"] != ["repo:" + repository]
            or attempt.claim_key != consumer_attempt + ":claim"
            or attempt.acknowledge_key != consumer_attempt + ":ack"):
        raise ValueError("original initial source/receipt/payload identity mismatch")
    _validate_updated_at(source["control_updated_at"])
    candidate = ClaimCandidate(payload["task"], Role.IMPLEMENTER,
                               f"https://github.com/{repository}/issues/{number}",
                               tuple(payload["conflict_keys"]))
    if candidate_fingerprint(candidate) != source["candidate_fingerprint"]:
        raise ValueError("original initial candidate fingerprint mismatch")
    return payload


@contextmanager
def _private_directory(directory: Path):
    # No symlink component and no creation/chmod. Keep a stable dirfd across
    # exclusive write, publication, fsync and readback; host owns ancestry.
    if not directory.is_absolute() or ".." in directory.parts:
        raise ValueError("absolute existing caller directory required")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in directory.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("private caller directory required")
        yield fd
    finally:
        os.close(fd)


def _record(attempt: InitialManualClaimAttempt, consumer_attempt: str) -> tuple[bytes, str]:
    _validated(attempt, consumer_attempt)
    fields = {"schema": _SCHEMA, "consumer_attempt": consumer_attempt,
              "source_binding_json": attempt.source_binding_json, "payload_json": attempt.payload_json,
              "claim_key": attempt.claim_key, "acknowledge_key": attempt.acknowledge_key}
    digest = canonical_hash(fields)
    raw = (_json({**fields, "digest": digest}) + "\n").encode()
    if len(raw) > _MAX_BYTES:
        raise ValueError("retained attempt too large")
    return raw, digest


def _read_at(directory_fd: int, consumer_attempt: str) -> tuple[InitialManualClaimAttempt, str]:
    fd = os.open(_filename(consumer_attempt), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                 dir_fd=directory_fd)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
                or not 0 < info.st_size <= _MAX_BYTES):
            raise ValueError("private immutable retained file required")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(_MAX_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) != info.st_size or not raw.endswith(b"\n"):
        raise ValueError("retained attempt size or format invalid")
    row = _object(raw[:-1].decode())
    if set(row) != {"schema", "consumer_attempt", "digest", "source_binding_json",
                    "payload_json", "claim_key", "acknowledge_key"}:
        raise ValueError("retained attempt schema mismatch")
    attempt = InitialManualClaimAttempt(*(row[key] for key in
        ("source_binding_json", "payload_json", "claim_key", "acknowledge_key")))
    expected_raw, digest = _record(attempt, consumer_attempt)
    if expected_raw != raw:
        raise ValueError("retained attempt identity/digest mismatch")
    return attempt, digest


def retain_initial_manual_attempt(directory: Path, attempt: InitialManualClaimAttempt) -> str:
    """Exclusive durable capture, duplicate (even identical) raises, never retries."""
    if not isinstance(attempt, InitialManualClaimAttempt):
        raise ValueError("original initial manual attempt required")
    consumer_attempt = _object(attempt.source_binding_json).get("consumer_attempt")
    raw, digest = _record(attempt, consumer_attempt)
    name = _filename(consumer_attempt)
    # Same-directory exclusive temp + file fsync + atomic no-overwrite link,
    # following the existing devflow local receipt primitive. dirfd avoids
    # path substitution and the parent directory is fsynced before readback.
    with _private_directory(directory) as parent:
        tmp = ".initial-" + secrets.token_hex(16)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                # Restrictive caller umask must not leave a published unreadable
                # record. The exclusively-created temporary inode is private.
                os.fchmod(stream.fileno(), 0o600)
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.link(tmp, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
        finally:
            os.unlink(tmp, dir_fd=parent)
        os.fsync(parent)
        if _read_at(parent, consumer_attempt) != (attempt, digest):
            raise ValueError("durable retained attempt readback differed")
    return digest


def load_initial_manual_attempt(directory: Path, consumer_attempt: str) -> tuple[InitialManualClaimAttempt, str]:
    """Load exact local evidence; absence/corruption remains HOLD, not permission."""
    with _private_directory(directory) as parent:
        return _read_at(parent, consumer_attempt)


def observe_initial_manual_claim_recovery(
    directory: Path, consumer_attempt: str, *, expected_digest: str,
    reader: ClaimRecoveryReader, run_id: int | None = None,
) -> ClaimRecoveryObservation:
    """Only observe existing records; never reconstruct a session or dispatch."""
    if (type(expected_digest) is not str or _DIGEST.fullmatch(expected_digest) is None
            or (run_id is not None and (type(run_id) is not int or run_id < 1))):
        raise ValueError("invalid original recovery identity")
    attempt, digest = load_initial_manual_attempt(directory, consumer_attempt)
    if digest != expected_digest:
        raise ValueError("retained original digest mismatch")
    payload = _validated(attempt, consumer_attempt)
    retained = reader.observe_generation_bound_claim(
        payload=payload, idempotency_key=attempt.claim_key, run_id=run_id,
        lifecycle_keys=(attempt.acknowledge_key, consumer_attempt + ":release"),
    )
    if (not isinstance(retained, ClaimRecoveryObservation)
            or retained.non_authorizing is not True
            or not isinstance(retained.lifecycle, ClaimLifecycleObservation)
            or retained.lifecycle.non_authorizing is not True
            or type(retained.record_generation) is not int
            or retained.record_generation != payload["expected_previous_generation"] + 1
            or retained.observed_run_id != run_id
            or (run_id is None and retained.run_replayed is not None)
            or (run_id is not None and type(retained.run_replayed) is not bool)):
        raise ValueError("invalid historical initial claim observation")
    return retained
