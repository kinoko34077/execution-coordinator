"""Opt-in source only: owner credential use inside an approved protected caller.

No credential lookup, CLI, env, persistence, worker export or runtime wiring.
The caller must establish its own identity, retention and fencing before enablement.
"""
from __future__ import annotations

import json
import re
from typing import Callable
from urllib.request import ProxyHandler, Request, build_opener

from .actions_gateway import ActionsMutationGateway, MutationOutcomeUnknown
from .github_state import GitHubStateStore, StateStoreError, _NoRedirectHandler
from .model import GENERATION_BOUND_CLAIM
from .mutate import validate_generation_bound_operation
from .snapshot import parse_issue_body

OWNER = "kinoko34077"
OWNER_ID = 79015263
REPOSITORY = f"{OWNER}/execution-coordinator"
REPOSITORY_ID = 1389535500
API = "https://api.github.com"
REPO_URL = f"{API}/repos/{REPOSITORY}"
_DISPATCH = f"{REPO_URL}/actions/workflows/mutate-state.yml/dispatches"
_READ = re.compile(re.escape(REPO_URL) + r"/(?:actions/runs/[1-9][0-9]*(?:/jobs|/attempts/1/jobs\?per_page=100)?|check-runs/[1-9][0-9]*/annotations(?:\?per_page=100)?)")


class InitialOwnerGateway:
    """Limit the initial manual lane to exact Claim lifecycle and recovery.

    This is not a worker authority or a durable retry controller. The protected
    caller owns the retained request and tuple, and fences on UNKNOWN.
    """

    def __init__(self, gateway: ActionsMutationGateway) -> None:
        self._gateway = gateway

    @property
    def last_run_id(self):
        return self._gateway.last_run_id

    def mutate(self, *, operation, payload, idempotency_key):
        if type(payload) is not dict or type(idempotency_key) is not str or not idempotency_key.strip():
            raise ValueError("invalid initial manual mutation")
        if operation == GENERATION_BOUND_CLAIM:
            validate_generation_bound_operation(operation, payload)
            if not payload["task"].startswith(f"{OWNER}/"):
                raise ValueError("initial manual task must belong to owner")
        elif operation in ("acknowledge", "release"):
            if (set(payload) != {"claim_id", "generation"}
                    or type(payload["claim_id"]) is not str or not payload["claim_id"]
                    or type(payload["generation"]) is not int or payload["generation"] < 1):
                raise ValueError("invalid exact lifecycle tuple")
        else:
            raise ValueError("operation is outside initial manual lane")
        self._gateway.last_run_id = None
        try:
            return self._gateway.mutate(operation=operation, payload=payload, idempotency_key=idempotency_key)
        except Exception:
            # Even failed ACK/release readback may follow a committed mutation.
            # Do not expose native credential-bearing transport exceptions.
            raise MutationOutcomeUnknown("initial manual mutation outcome unknown") from None

    def observe_generation_bound_claim(self, *, payload, idempotency_key, run_id=None, lifecycle_keys=None):
        validate_generation_bound_operation(GENERATION_BOUND_CLAIM, payload)
        if not payload["task"].startswith(f"{OWNER}/"):
            raise ValueError("initial manual task must belong to owner")
        try:
            return self._gateway.observe_generation_bound_claim(payload=payload, idempotency_key=idempotency_key,
                run_id=run_id, lifecycle_keys=lifecycle_keys)
        except Exception:
            raise MutationOutcomeUnknown("initial manual recovery observation unknown") from None


def build_initial_owner_gateway(*, credential_provider: Callable[[], str], enabled: bool = False) -> InitialOwnerGateway:
    """Source-only protected-caller injection. Default fails before credential use.

    The same local in-memory credential proves identity and drives existing
    gateway/state-reader calls. No environment, CLI or storage is consulted.
    A protected caller must not retain or export this object outside its attempt.
    Direct HTTPS only: environment/system proxy configuration is deliberately
    ignored. A host that requires a proxy is not admitted by this transport.
    """
    if enabled is not True:
        raise ValueError("initial owner transport is disabled")
    raw_open = build_opener(ProxyHandler({}), _NoRedirectHandler()).open

    def checked_open(request, timeout):
        method, url = request.get_method(), request.full_url
        allowed = ((method == "GET" and (url in (f"{API}/user", REPO_URL, f"{REPO_URL}/issues/3") or _READ.fullmatch(url)))
                   or (method == "POST" and url == _DISPATCH))
        if not allowed:
            raise StateStoreError("initial owner transport target rejected")
        response = raw_open(request, timeout=timeout)
        if response.geturl() != url or not 200 <= response.status < 300:
            response.close()
            raise StateStoreError("initial owner transport response identity rejected")
        return response

    try:
        token = credential_provider()
        if type(token) is not str or not token or any(ord(c) <= 32 or ord(c) >= 127 for c in token):
            raise ValueError("invalid protected credential")
        def read_identity(url):
            request = Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                                            "X-GitHub-Api-Version": "2022-11-28"}, method="GET")
            with checked_open(request, timeout=20) as response:
                return json.load(response)

        user, repo = read_identity(f"{API}/user"), read_identity(REPO_URL)
        owner = repo.get("owner", {})
        if not (type(user.get("id")) is int and user["id"] == OWNER_ID and user.get("login") == OWNER
                and type(repo.get("id")) is int and repo["id"] == REPOSITORY_ID
                and repo.get("full_name") == REPOSITORY and repo.get("default_branch") == "main"
                and type(owner.get("id")) is int and owner["id"] == OWNER_ID and owner.get("login") == OWNER):
            raise ValueError("protected owner or coordinator identity mismatch")
        state = GitHubStateStore(token=token, repository=REPOSITORY, issue_number=3)
        # Reuse the same checked transport for the existing authoritative read.
        state._opener = checked_open
        def read_state():
            body = state.load_body()
            parse_issue_body(body, require_persisted_snapshot=True)
            return body
        return InitialOwnerGateway(ActionsMutationGateway(token=token, repository=REPOSITORY,
            state_reader=read_state, opener=checked_open, workflow="mutate-state.yml", ref="main"))
    except Exception:
        raise StateStoreError("initial owner transport admission failed") from None
