import io
import json
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request

from execution_coordinator.actions_gateway import MutationOutcomeUnknown
from execution_coordinator.github_state import StateStoreError, _NoRedirectHandler
from execution_coordinator.initial_owner_gateway import (
    API, OWNER, OWNER_ID, REPO_URL, REPOSITORY, REPOSITORY_ID, build_initial_owner_gateway,
)
from execution_coordinator.model import GENERATION_BOUND_CLAIM


class Response(io.BytesIO):
    def __init__(self, body, url):
        super().__init__(json.dumps(body).encode())
        self.status = 200
        self.url = url

    def geturl(self):
        return self.url


class OwnerTransportTests(unittest.TestCase):
    def setUp(self):
        self.provider = Mock(return_value="test-only-not-a-credential")
        self.requests = []
        self.user = {"id": OWNER_ID, "login": OWNER}
        self.repo = {"id": REPOSITORY_ID, "full_name": REPOSITORY,
                     "default_branch": "main", "owner": self.user}
        self.dispatch_error = True
        self.redirect_user = False

    def open(self, request, timeout):
        url = request.full_url
        self.requests.append((request.get_method(), url))
        self.assertEqual(request.get_header("Authorization"), "Bearer test-only-not-a-credential")
        if url == f"{API}/user":
            return Response(self.user, f"{API}/other" if self.redirect_user else url)
        if url == REPO_URL:
            return Response(self.repo, url)
        if url.endswith("/dispatches"):
            self.assertEqual(json.loads(request.data)["ref"], "main")
            raise HTTPError(url, 307 if self.dispatch_error else 502, "failure", {}, None)
        raise AssertionError("unexpected route")

    def build(self):
        with patch("execution_coordinator.initial_owner_gateway.build_opener", return_value=Mock(open=self.open)) as opener:
            result = build_initial_owner_gateway(enabled=True, credential_provider=self.provider)
            self.assertIsInstance(opener.call_args.args[1], _NoRedirectHandler)
            self.assertEqual(opener.call_args.args[0].proxies, {})
            return result

    def test_disabled_before_credential_use(self):
        with self.assertRaises(ValueError):
            build_initial_owner_gateway(credential_provider=self.provider)
        self.provider.assert_not_called()

    def test_wrong_owner_repo_and_redirect_fail_closed(self):
        for kind in ("owner", "repo", "redirect"):
            with self.subTest(kind=kind):
                self.user = {"id": OWNER_ID + (kind == "owner"), "login": OWNER}
                self.repo = {"id": REPOSITORY_ID + (kind == "repo"), "full_name": REPOSITORY,
                             "default_branch": "main", "owner": self.user}
                self.redirect_user = kind == "redirect"
                with self.assertRaisesRegex(StateStoreError, "admission failed"):
                    self.build()
        self.assertTrue(all(m == "GET" for m, _ in self.requests))

    def test_user_numeric_identity_and_checked_target_allowlist(self):
        self.user={"id":str(OWNER_ID),"login":OWNER}
        self.repo["owner"]={"id":OWNER_ID,"login":OWNER}
        with self.assertRaisesRegex(StateStoreError,"admission failed"):
            self.build()
        self.user={"id":OWNER_ID,"login":OWNER}
        gateway=self.build()
        before=list(self.requests)
        for method,url in (("GET",f"{API}/repos/{OWNER}/other/issues/3"),
                           ("GET",f"{REPO_URL}/issues/4"),
                           ("POST",f"{REPO_URL}/issues/3"),
                           ("POST",f"{REPO_URL}/actions/workflows/other.yml/dispatches")):
            with self.subTest(method=method,url=url), self.assertRaises(StateStoreError):
                gateway._gateway._opener(Request(url,method=method),timeout=20)
        self.assertEqual(self.requests,before)

    def test_only_one_post_on_redirect_or_ambiguous_failure(self):
        for operation, payload in (
            (GENERATION_BOUND_CLAIM, {"task": f"{OWNER}/example#1", "role": "implementer", "worker_id": "manual",
                                      "base_sha": "a" * 40, "expected_previous_generation": 0}),
            ("acknowledge", {"claim_id": "id", "generation": 1}),
            ("release", {"claim_id": "id", "generation": 1}),
        ):
            with self.subTest(operation=operation):
                self.requests.clear()
                gateway = self.build()
                with self.assertRaisesRegex(MutationOutcomeUnknown, "outcome unknown") as failure:
                    gateway.mutate(operation=operation, payload=payload, idempotency_key="test")
                self.assertIsNone(failure.exception.__cause__)
                self.assertEqual(sum(m == "POST" for m, _ in self.requests), 1)
                self.assertIsNone(gateway.last_run_id)

    def test_disallowed_operation_no_post(self):
        gateway = self.build()
        for operation in ("claim", "expire", "takeover", "renew", "chat_release"):
            with self.assertRaises(ValueError):
                gateway.mutate(operation=operation, payload={}, idempotency_key="test")
        self.assertTrue(all(m == "GET" for m, _ in self.requests))

    def test_real_gateway_success_and_historical_recovery(self):
        from test_actions_gateway import _FakeActions
        fake = _FakeActions(pending_polls=0)
        payload = {"task": f"{OWNER}/example#1", "role": "implementer", "worker_id": "manual",
                   "base_sha": "a" * 40, "expected_previous_generation": 0}
        original_open = self.open
        state_reads=[]
        wrong_state_url=False
        def mock_transport(request, timeout):
            url = request.full_url
            if url in (f"{API}/user", REPO_URL):
                return original_open(request, timeout)
            if url == f"{REPO_URL}/issues/3":
                state_reads.append(request.get_method())
                self.assertEqual(request.get_header("Authorization"),"Bearer test-only-not-a-credential")
                return Response({"body": fake.store.body, "number": 3,
                    "html_url": f"https://github.com/{REPOSITORY}/issues/3", "repository_url": REPO_URL},
                    f"{REPO_URL}/issues/4" if wrong_state_url else url)
            raw = fake(request, timeout).read()
            return Response(json.loads(raw), url)
        self.open = mock_transport
        with patch("test_actions_gateway.REPO", REPO_URL):
            gateway = self.build()
            result = gateway.mutate(operation=GENERATION_BOUND_CLAIM, payload=payload, idempotency_key="claim")
            self.assertFalse(result.replayed)
            self.assertEqual(result.generation, 1)
            recovery = gateway.observe_generation_bound_claim(payload=payload, idempotency_key="claim", run_id=101)
            self.assertTrue(recovery.non_authorizing)
            self.assertEqual(recovery.record_claim_id, result.claim_id)
            self.assertFalse(recovery.run_replayed)
            self.assertEqual(sum(m == "POST" for m, _, _ in fake.requests), 1)
            self.assertTrue(state_reads and all(method=="GET" for method in state_reads))
            wrong_state_url=True
            with self.assertRaisesRegex(MutationOutcomeUnknown,"recovery observation unknown"):
                gateway.observe_generation_bound_claim(payload=payload,idempotency_key="claim")
            self.assertEqual(sum(m == "POST" for m, _, _ in fake.requests), 1)
