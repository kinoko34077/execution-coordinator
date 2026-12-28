from dataclasses import replace
from datetime import datetime, timezone
import copy
import json
import unittest
from unittest.mock import patch
from types import SimpleNamespace
import inspect
import re

from execution_coordinator.discovery import discover_claim_candidates
from execution_coordinator.initial_review import canonical_hash
from execution_coordinator import initial_review as initial
from execution_coordinator.ranking import candidate_fingerprint
from execution_coordinator.query import ClaimCandidate
from execution_coordinator.model import Role
from tests.test_discovery_v1_contract import CONTROL, _digest, _envelope, _block, _control_body, _doc, _Reader
from tests.control_trust_fixtures import verified_control

REPO = "kinoko34077/sample"
REF = "https://github.com/kinoko34077/devflow/issues/209#issuecomment-100"
OWNER = {"id":79015263,"login":"kinoko34077"}
NOW = datetime(2026, 12, 27, 18, 30, tzinfo=timezone.utc)
HEAD = "a"*40

class Reader(_Reader):
    def read_initial_control(self, repository, issue_number):
        return self.read_issue(repository, issue_number)
    def read_initial_receipt(self, comment_id):
        assert comment_id == 100
        return self.receipt
    def read_initial_repository(self, repository, branch):
        return self.repo, self.head
    def read_initial_conflict_sources(self, repository, number, repository_id):
        return self.comments, self.prs
    def read_initial_dependency(self, repository, number):
        return self.read_issue(repository, number)

def manual_body(block=None):
    return _control_body(block=block,repository=REPO).replace("AUDITED","WORK_ORDER_READY")+"\n## Priority\n\nP2\n"

def _fixture_digest(body, repository, control_ref):
    # Standalone CI test double: production imports the accepted shared
    # normalizer; cross-repository test uses the actual producer function.
    for stem in ("DEVFLOW_EXECUTION_CANDIDATES_V1","DEVFLOW_EXECUTION_PORTFOLIO_METADATA_V1"):
        body=re.sub(r"<!-- "+stem+r"_BEGIN -->.*?<!-- "+stem+r"_END -->","",body,flags=re.S)
    return _digest(re.sub(r"\n{3,}","\n\n",body).strip("\n"))

def _fixture_metadata(body):
    if "DEVFLOW_REPOSITORY_ISSUE_METADATA_V1_BEGIN" not in body:
        return None
    return SimpleNamespace(is_task=True,work_status="WORK_ORDER_READY",scope_ready=True,
                           requires_user_confirmation=False,external_wait=False,blocked_by=[],risk=None,
                           implementation_ref=None,next_action_tag=None,work_order_ref=None)

def fixture():
    body = ("bounded task\n<!-- DEVFLOW_REPOSITORY_ISSUE_METADATA_V1_BEGIN -->\n"
            + json.dumps({"schema_version":1,"record_role":"TASK","type":"FEATURE",
                          "work_status":"WORK_ORDER_READY","scope_ready":True,
                          "requires_user_confirmation":False,"external_wait":False})
            + "\n<!-- DEVFLOW_REPOSITORY_ISSUE_METADATA_V1_END -->")
    task = replace(_doc(REPO,7,body), author_id=OWNER["id"], author_login=OWNER["login"])
    e = _envelope(task_number=7,task_body=body,entry_ref=task.html_url)
    e["task"] = REPO+"#7"
    e["conflict_keys"] = ["repo:"+REPO]
    receipt = {"repository":REPO,"control_ref":"kinoko34077/devflow#107","task_ref":e["task"],
               "owner_body_sha256":e["task_body_sha256"],"control_body_sha256":"sha256:"+"0"*64,"control_manual_sha256":initial.control_manual_sha256(manual_body(),REPO,"kinoko34077/devflow#107"),
               "work_class":"implementation","required_capabilities":["python"],"required_environment":["linux"],
               "conflict_keys":e["conflict_keys"],"dependency_ready":True,"conflict_clear":True,
               "human_gate":False,"reviewer_gate":False,"external_wait":False,"security_gate":False,
               "reviewed_at":"2026-12-27T18:00:00Z","reviewed_scope":"bounded test","risk":"LOW",
               "fee_boundary":"NO_ADDITIONAL_COST","branch":"main","head_sha":HEAD,
               "reviewer_attempt_id":"review-a","admission_basis":"MACHINE_TASK","owner_approval_ref":None,
               "owner_approval_body_sha256":None,"source_evidence":{"observed_at":"2026-12-27T18:00:00Z",
               "owner_comments_sha256":canonical_hash([]),"open_pull_requests_sha256":canonical_hash([]),"dependencies":[]},"scope_ready":True,"blocked":False,"requires_user_confirmation":False}
    raw = "<!-- devflow-initial-supply-review:v1 -->\n"+json.dumps(receipt)
    p = {"task":e["task"],"role":"implementer","work_class":"implementation","task_body_sha256":e["task_body_sha256"],
         "candidate_fingerprint":candidate_fingerprint(ClaimCandidate(e["task"],Role.IMPLEMENTER,task.html_url,tuple(e["conflict_keys"]))),
         "controller_urgency":None,"dependency_ready":True,"dependency_order":0,"readiness_class":"IMPLEMENT","ready_at":None,
         "required_capabilities":["python"],"required_environment":["linux"],"observed_at":"2026-12-27T18:01:00Z","fresh_until":"2026-12-27T19:00:00Z"}
    binding = {"task":e["task"],"role":"implementer","owner_body_sha256":e["task_body_sha256"],"review_ref":REF,
               "review_body_sha256":_digest(raw),"control_manual_sha256":receipt["control_manual_sha256"],"publisher_execution_attempt_id":"publish-a",
               "publication_id":canonical_hash({"repository":REPO,"control_ref":receipt["control_ref"],"admission":e,"work_class":"implementation",
                                                "required_capabilities":["python"],"required_environment":["linux"]}),
               "head_sha":HEAD,"branch":"main","fee_boundary":"NO_ADDITIONAL_COST","risk":"LOW","fresh_until":p["fresh_until"],
               "admission_sha256":canonical_hash(e),"portfolio_sha256":canonical_hash(p)}
    p["initial_publication_id"]=binding["publication_id"]
    binding["portfolio_sha256"]=canonical_hash(p)
    e["initial_review_binding"]=binding
    reader = Reader({(REPO,7):task})
    reader.receipt={"id":100,"html_url":REF,"issue_url":"https://api.github.com/repos/kinoko34077/devflow/issues/209","user":OWNER,
                    "created_at":"2026-12-27T18:01:00Z","updated_at":"2026-12-27T18:01:00Z","body":raw}
    reader.repo={"id":123,"full_name":REPO,"owner":OWNER,"private":False,"visibility":"public","archived":False,"disabled":False,"default_branch":"main"}
    reader.head=HEAD
    reader.comments=[]
    reader.prs=[]
    return reader,e,p

def control_for(reader,e,p):
    block = _block(candidates=[e],repository=REPO)
    portfolio={"schema_version":"execution-portfolio-metadata.v1","source_ref":"kinoko34077/devflow#107","repository":REPO,"entries":[p]}
    block+="\n<!-- DEVFLOW_EXECUTION_PORTFOLIO_METADATA_V1_BEGIN -->\n"+json.dumps(portfolio)+"\n<!-- DEVFLOW_EXECUTION_PORTFOLIO_METADATA_V1_END -->"
    control = _doc("kinoko34077/devflow",107,manual_body(block),title="[REPO] sample")
    reader.documents[(CONTROL.repository,CONTROL.issue_number)] = control
    return control

class InitialReviewTests(unittest.TestCase):
    def setUp(self):
        # Minimal mock seams only when Verify runs without devflow checkout.
        # The production missing-contract condition is tested fail-closed.
        try:
            from tools.maintenance_supply import control_manual_sha256 as shared
            from tools.repository_projection import parse_issue_metadata
            available = len(inspect.signature(shared).parameters) == 3
        except (ImportError, AttributeError):
            available=False
        if not available:
            for target, func in (("control_manual_sha256",_fixture_digest),("_parse_task_metadata",_fixture_metadata)):
                mock=patch.object(initial,target,side_effect=func)
                mock.start(); self.addCleanup(mock.stop)

    def test_canonical_contract_unavailable_holds(self):
        r,e,p=fixture();control_for(r,e,p)
        with patch.object(initial,"control_manual_sha256",side_effect=ValueError("canonical contract unavailable")):
            result=discover_claim_candidates([CONTROL],r,now=NOW,consumer_attempt="consume-a")
        self.assertEqual(result.candidates,())
        self.assertTrue(result.failures)

    def test_valid_different_attempt(self):
        r,e,p=fixture()
        control_for(r,e,p)
        result=discover_claim_candidates([CONTROL],r,now=NOW,consumer_attempt="consume-a")
        self.assertEqual(result.failures,())
        self.assertEqual(len(result.candidates),1)
        self.assertEqual(result.candidates[0].initial_review_binding_sha256,canonical_hash(e["initial_review_binding"]))
    def test_fail_closed_variants(self):
        for bad in ("missing_attempt","same_attempt","same_review","edited","head","owner","portfolio","admission","receipt","partial","stale","new_comment","changed_pr","manual_gate","machine_missing","missing_binding","missing_reciprocal","wrong_reciprocal"):
            with self.subTest(bad=bad):
                r,e,p=fixture()
                attempt="consume-a"
                now=NOW
                if bad=="missing_binding": e.pop("initial_review_binding")
                if bad=="missing_reciprocal": p.pop("initial_publication_id")
                if bad=="wrong_reciprocal": p["initial_publication_id"]="sha256:"+"b"*64
                if bad=="missing_attempt": attempt=None
                if bad=="same_attempt": attempt="publish-a"
                if bad=="same_review": attempt="review-a"
                if bad=="edited": r.receipt["updated_at"]="2026-12-27T18:02:00Z"
                if bad=="head": r.head="b"*40
                if bad=="owner": r.repo["owner"]={"id":5,"login":"kinoko34077"}
                if bad=="portfolio": p["required_capabilities"]=[]
                if bad=="admission": e["scope_ready"]=False
                if bad=="receipt": r.receipt["body"]+=" "
                if bad=="partial": e["initial_review_binding"].pop("head_sha")
                if bad=="stale": now=NOW.replace(hour=20)
                if bad=="new_comment":
                    r.comments=[{"id":5,"issue_url":f"https://api.github.com/repos/{REPO}/issues/7","user":OWNER,"body":"new session","created_at":"2026-12-27T18:10:00Z","updated_at":"2026-12-27T18:10:00Z"}]
                if bad=="changed_pr":
                    r.prs=[{"number":5,"user":OWNER,"state":"open","draft":False,"title":"new PR","body":None,"created_at":"2026-12-27T18:10:00Z","updated_at":"2026-12-27T18:10:00Z","head":{"sha":"b"*40},"base":{"sha":HEAD,"repo":{"full_name":REPO}}}]
                if bad=="machine_missing":
                    old=r.documents[(REPO,7)]; r.documents[(REPO,7)]=replace(old,body="bounded task")
                c=control_for(r,e,p)
                if bad=="manual_gate":
                    r.documents[(CONTROL.repository,CONTROL.issue_number)] = verified_control(replace(c,body=c.body.replace("WORK_ORDER_READY","BLOCKED")))
                result=discover_claim_candidates([CONTROL],r,now=now,consumer_attempt=attempt)
                self.assertEqual(result.candidates,())
                self.assertTrue(result.failures)

    def test_initial_receipt_and_live_source_checks_fail_at_their_own_boundary(self):
        # Recompute the receipt digest for intentional semantic changes so a
        # negative case cannot pass merely due to an unrelated hash mismatch.
        marker = "<!-- devflow-initial-supply-review:v1 -->\n"
        def update_receipt(reader, envelope, **changes):
            receipt = json.loads(reader.receipt["body"][len(marker):])
            receipt.update(changes)
            reader.receipt["body"] = marker + json.dumps(receipt)
            envelope["initial_review_binding"]["review_body_sha256"] = _digest(reader.receipt["body"])

        for case, reason in (
            ("receipt_actor", "receipt identity or edit"),
            ("control_second_read", "Control changed"),
            ("wrong_branch", "repository/HEAD changed"),
            ("conflict_scope", "conflict scope mismatch"),
            ("receipt_window", "receipt freshness"),
            ("legacy_on_machine", "legacy fallback forbidden for machine TASK"),
            ("legacy_self_approval", "legacy provenance unavailable"),
            ("dependency_changed", "dependency source changed"),
        ):
            with self.subTest(case=case):
                r,e,p=fixture()
                if case == "receipt_actor":
                    r.receipt["user"] = {"id": 5, "login": "kinoko34077"}
                elif case == "wrong_branch":
                    r.repo["default_branch"] = "other"
                elif case == "conflict_scope":
                    update_receipt(r,e,conflict_keys=["repo:kinoko34077/other"])
                elif case == "receipt_window":
                    r.receipt["created_at"] = r.receipt["updated_at"] = "2026-12-27T18:06:00Z"
                elif case == "legacy_on_machine":
                    update_receipt(r,e,admission_basis="LEGACY_REVIEWED")
                elif case == "legacy_self_approval":
                    task=replace(r.documents[(REPO,7)],body="bounded legacy task")
                    r.documents[(REPO,7)] = task
                    digest=_digest(task.body)
                    binding=e["initial_review_binding"]
                    e["task_body_sha256"]=p["task_body_sha256"]=binding["owner_body_sha256"]=digest
                    admission={k:v for k,v in e.items() if k!="initial_review_binding"}
                    binding["admission_sha256"]=canonical_hash(admission)
                    binding["publication_id"]=canonical_hash({"repository":REPO,
                        "control_ref":"kinoko34077/devflow#107","admission":admission,
                        "work_class":"implementation","required_capabilities":["python"],
                        "required_environment":["linux"]})
                    p["initial_publication_id"]=binding["publication_id"]
                    binding["portfolio_sha256"]=canonical_hash(p)
                    update_receipt(r,e,owner_body_sha256=digest,admission_basis="LEGACY_REVIEWED",
                                   owner_approval_ref=REF,owner_approval_body_sha256="sha256:"+"a"*64)
                elif case == "dependency_changed":
                    dep = replace(_doc(REPO,8,"approved dependency",state="closed"),
                                  author_id=OWNER["id"],author_login=OWNER["login"])
                    r.documents[(REPO,8)] = dep
                    receipt = json.loads(r.receipt["body"][len(marker):])
                    evidence = copy.deepcopy(receipt["source_evidence"])
                    evidence["dependencies"] = [{"repository":REPO,"number":8,
                        "body_sha256":_digest(dep.body),"state":"closed"}]
                    update_receipt(r,e,source_evidence=evidence)
                    control_for(r,e,p)
                    accepted=discover_claim_candidates([CONTROL],r,now=NOW,consumer_attempt="consume-a")
                    self.assertEqual((), accepted.failures)
                    self.assertEqual(1,len(accepted.candidates))
                    r.documents[(REPO,8)] = replace(dep,state="open")
                control=control_for(r,e,p)
                if case == "control_second_read":
                    r.read_initial_control = lambda *_: replace(control,updated_at="2026-12-27T18:02:00Z")
                result=discover_claim_candidates([CONTROL],r,now=NOW,consumer_attempt="consume-a")
                self.assertEqual((),result.candidates)
                self.assertEqual(1,len(result.failures))
                self.assertIn(reason,result.failures[0].reason)

    def test_actual_entry_hold_and_mock_only_generation_bound_claim(self):
        from unittest.mock import patch
        from execution_coordinator.bootstrap_pickup import execute_selection, SelectionChanged
        from execution_coordinator.query import get_state
        from tests.test_bootstrap_pickup import _Gateway, _Store
        r,e,p=fixture(); control_for(r,e,p)
        candidate = discover_claim_candidates([CONTROL],r,now=NOW,consumer_attempt="consume-a").candidates[0]
        result={"disposition":"CLAIM_AND_WORK","claim_required":True,"task_ref":candidate.task,
                "role":"implementer","claim_candidate_fingerprint":candidate_fingerprint(candidate),
                "coordinator_worker_id":"claude:s1"}
        gateway=_Gateway(_Store())
        args=dict(claim_key="consume-a:claim",acknowledge_key="consume-a:ack",
                  base_sha=HEAD,reject_replay=True,expected_previous_generation=0,
                  initial_expected_candidate=candidate,initial_reobserve=lambda:candidate,
                  before_claim_dispatch=lambda payload: None)
        with self.assertRaises(SelectionChanged):
            execute_selection(result,[candidate],gateway,**args)
        self.assertEqual(gateway.calls,[])
        # Mock-only staged gate test: direct and downgrade/reobservation failures
        # must return without any runtime effect.
        with patch("execution_coordinator.bootstrap_pickup.INITIAL_REVIEW_EXECUTION_ACCEPTED",True):
            unbound=replace(candidate,initial_review_binding_sha256=None,initial_consumer_attempt=None,initial_head_sha=None)
            for live,expected,callback in ((unbound,candidate,lambda:candidate),
                                            (candidate,None,lambda:candidate),
                                            (candidate,candidate,lambda:unbound)):
                with self.assertRaises(SelectionChanged):
                    execute_selection(result,[live],gateway,**{**args,"initial_expected_candidate":expected,"initial_reobserve":callback})
            self.assertEqual(gateway.calls,[])
            with self.assertRaises(SelectionChanged):
                execute_selection(result,[candidate],gateway,**args)
            self.assertEqual(gateway.calls,[])
            with self.assertRaises(SelectionChanged):
                execute_selection(result,[candidate],gateway,claim_key="consume-a:claim",acknowledge_key="consume-a:ack")
            self.assertEqual(gateway.calls,[])

    def test_initial_manual_adapter_retained_preflight_and_holds(self):
        from execution_coordinator.bootstrap_pickup import _execute_initial_manual_selection, SelectionChanged
        from execution_coordinator.github_state import IssueBodyRead
        from execution_coordinator.initial_claim_recovery import retain_initial_manual_attempt, load_initial_manual_attempt
        from pathlib import Path
        import tempfile
        from execution_coordinator.query import get_state
        from execution_coordinator.snapshot import render_issue_body
        from tests.test_bootstrap_pickup import _Gateway, _Store
        class Store(_Store):
            timestamp = "2026-12-27T18:25:00Z"
            def load_body_with_metadata(self):
                return IssueBodyRead(self.body,self.timestamp)
        for mode in ("gate","success","receipt","head","control","generation","future","missing",
                     "retention_failure","stale_reader","replay","capture_missing","attempt_identity","control_metadata_missing"):
            with self.subTest(mode=mode):
                r,e,p=fixture();control=control_for(r,e,p)
                r.documents[(CONTROL.repository,CONTROL.issue_number)]=verified_control(replace(control,updated_at="2026-12-27T18:20:00Z"))
                candidate=discover_claim_candidates([CONTROL],r,now=NOW,consumer_attempt="consume-a").candidates[0]
                result={"disposition":"CLAIM_AND_WORK","claim_required":True,"task_ref":candidate.task,
                        "target_repository":REPO,"action":"IMPLEMENT","role":"implementer",
                        "claim_candidate_fingerprint":candidate_fingerprint(candidate),"coordinator_worker_id":"claude:s1"}
                request={"worker_system":"claude","worker_session_id":"s1","execution_attempt_id":"consume-a",
                         "target_repository":REPO}
                store=Store()
                gateway=_Gateway(store)
                captures=[];observations=[]
                temporary=tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
                directory=Path(temporary.name)
                def source():
                    reader=copy.deepcopy(r) if mode!="stale_reader" else r
                    observations.append(reader)
                    return reader.read_issue(CONTROL.repository,CONTROL.issue_number),reader
                def capture(value):
                    captures.append(value)
                    if mode=="success": retain_initial_manual_attempt(directory,value)
                    if mode=="receipt": r.receipt["body"]+=" changed"
                    if mode=="head": r.head="b"*40
                    if mode=="control": r.documents[(CONTROL.repository,CONTROL.issue_number)]=verified_control(replace(
                        r.documents[(CONTROL.repository,CONTROL.issue_number)],updated_at="2026-12-27T18:29:00Z"))
                    if mode=="generation":
                        state=get_state(store)
                        store.body=render_issue_body(store.body,state.with_maps(generations={candidate.task+"|implementer":1}))
                    if mode=="retention_failure": raise OSError("retention failed")
                def classify(_request,evidence):
                    self.assertTrue(evidence["agents_md_read"])
                    return result
                tools=SimpleNamespace(chat_worker_bootstrap=SimpleNamespace(classify=classify,validate_result=lambda _:None))
                if mode=="future": store.timestamp="2026-12-27T18:31:00Z"
                if mode=="attempt_identity": request["execution_attempt_id"]="wrong"
                if mode=="control_metadata_missing": r.documents[(CONTROL.repository,CONTROL.issue_number)]=verified_control(replace(control,updated_at=""))
                if mode=="missing": store.load_body_with_metadata=None
                if mode=="replay":
                    from execution_coordinator.agent import AgentSession
                    existing=AgentSession(gateway,task=candidate.task,role=candidate.role,worker_id="claude:s1",
                                          conflict_keys=candidate.conflict_keys,base_sha=HEAD,expected_previous_generation=0)
                    existing.claim(idempotency_key="consume-a:claim");existing.acknowledge(idempotency_key="consume-a:ack")
                    existing.release(idempotency_key="other:release")
                    gateway.calls.clear()
                with patch("execution_coordinator.bootstrap_pickup.INITIAL_REVIEW_EXECUTION_ACCEPTED",mode!="gate"):
                    kwargs=dict(request=request,agents_md_read=True,source=CONTROL,fresh_source=source,state_reader=store,
                                devflow_tools=tools,clock=lambda:NOW,capture_claim_attempt=None if mode=="capture_missing" else capture)
                    if mode=="success":
                        session=_execute_initial_manual_selection(result,candidate,gateway,**kwargs)
                        self.assertTrue(session.claim_id)
                        self.assertEqual(gateway.calls,["claim_generation_bound","acknowledge"])
                        self.assertEqual(len(captures),1)
                        self.assertEqual(len(observations),3)
                        row=captures[0]
                        self.assertEqual(load_initial_manual_attempt(directory,"consume-a")[0],row)
                        self.assertEqual(json.loads(row.source_binding_json)["initial_review_binding"]["review_ref"],REF)
                        self.assertEqual(json.loads(row.payload_json)["expected_previous_generation"],0)
                        self.assertEqual((row.claim_key,row.acknowledge_key),("consume-a:claim","consume-a:ack"))
                    else:
                        with self.assertRaises((SelectionChanged,RuntimeError,OSError,ValueError)):
                            _execute_initial_manual_selection(result,candidate,gateway,**kwargs)
                        self.assertEqual(gateway.calls,[])

    def test_initial_execution_gate_default_false(self):
        from execution_coordinator.bootstrap_pickup import INITIAL_REVIEW_EXECUTION_ACCEPTED
        self.assertIs(INITIAL_REVIEW_EXECUTION_ACCEPTED,False)

    def test_exact_selection_bound_match_cannot_downgrade_to_unbound_live(self):
        from execution_coordinator.bootstrap_pickup import SelectionChanged
        from tests.test_exact_lifecycle import ExactLifecycleTests
        x=ExactLifecycleTests(); x.setUp()
        bound=replace(x.match.candidate,initial_review_binding_sha256="sha256:"+"a"*64,
                      initial_consumer_attempt="consume-a",initial_head_sha=HEAD)
        self.assertEqual(candidate_fingerprint(bound),candidate_fingerprint(x.match.candidate))
        with self.assertRaises(SelectionChanged):
            x.execute(match=replace(x.match,candidate=bound))
        self.assertEqual(x.gateway.calls,[])

    def test_bounded_numeric_alias_pagination_and_no_redirect(self):
        from execution_coordinator.discovery import GitHubIssueReader
        from execution_coordinator.github_state import GitHubApiError
        from urllib.parse import urlsplit
        class Response:
            status=200
            def __init__(self,payload,link=""):
                self.payload=payload;self.headers={"Link":link}
            def __enter__(self): return self
            def __exit__(self,*args): return False
            def read(self): return json.dumps(self.payload).encode()
            def geturl(self): return self.url
        for bad in (None,"wrong_id","wrong_page","too_many"):
            calls=[]
            def opener(request,timeout):
                calls.append(request.full_url)
                url=urlsplit(request.full_url)
                if url.path.endswith("/pulls"):
                    response = Response([]); response.url = request.full_url; return response
                page=int(url.query.split("&page=")[-1]) if "&page=" in url.query else 1
                if page==1 or bad=="too_many":
                    rid=999 if bad=="wrong_id" else 123
                    nxt=page+2 if bad=="wrong_page" else page+1
                    response = Response([{"page":page}]*100,
                        f'<https://api.github.com/repositories/{rid}/issues/7/comments?per_page=100&page={nxt}>; rel="next"')
                else: response = Response([{"page":page}])
                response.url = request.full_url
                return response
            reader=GitHubIssueReader(token="",opener=opener)
            if bad:
                with self.assertRaises(GitHubApiError):
                    reader.read_initial_conflict_sources(REPO,7,123)
                self.assertTrue(all("/repos/kinoko34077/sample/" in x for x in calls))
            else:
                comments,prs=reader.read_initial_conflict_sources(REPO,7,123)
                self.assertEqual(comments,[{"page":1}]*100+[{"page":2}])
                self.assertEqual(prs,[])

    def test_actual_initial_read_transport_rejects_redirect_and_redacts_errors(self):
        from email.message import Message
        from io import BytesIO
        from urllib.error import URLError
        from urllib.request import HTTPSHandler, build_opener
        from urllib.response import addinfourl
        from execution_coordinator.discovery import GitHubIssueReader
        from execution_coordinator.github_state import GitHubApiError, _NoRedirectHandler

        # urllib's real redirect/error dispatch, with a deterministic HTTPS
        # fixture instead of any network or actual credential.
        calls=[]
        secret="fixture-secret-not-a-real-token"
        class RedirectingHTTPS(HTTPSHandler):
            def https_open(self, request):
                calls.append(request.full_url)
                headers=Message()
                headers["Location"]="https://foreign.invalid/redirect"
                response=addinfourl(BytesIO(b"unexpected"),headers,request.full_url,302)
                response.msg="fixture redirect"
                return response

        def verified_builder(*handlers):
            self.assertEqual(len(handlers),1)
            self.assertIsInstance(handlers[0],_NoRedirectHandler)
            return build_opener(*handlers,RedirectingHTTPS())
        with patch("execution_coordinator.discovery.build_opener",side_effect=verified_builder):
            reader=GitHubIssueReader(token=secret)
            with self.assertRaises(GitHubApiError) as caught:
                reader.read_initial_receipt(100)
            self.assertIsNone(caught.exception.__cause__)
            self.assertNotIn(secret,str(caught.exception))
            self.assertEqual(calls,["https://api.github.com/repos/kinoko34077/devflow/issues/comments/100"])

        # Injected transport still must report the original exact response URL.
        class Response:
            status=200
            headers={}
            def __enter__(self):return self
            def __exit__(self,*args):return False
            def geturl(self):return "https://foreign.invalid/redirect"
            def read(self):raise AssertionError("foreign response must not be read")
        with self.assertRaises(GitHubApiError):
            GitHubIssueReader(token=secret,opener=lambda *a,**kw:Response()).read_initial_receipt(100)
        def fail(*args,**kwargs):
            raise URLError(secret)
        with self.assertRaises(GitHubApiError) as caught:
            GitHubIssueReader(token=secret,opener=fail).read_initial_receipt(100)
        self.assertIsNone(caught.exception.__cause__)
        self.assertNotIn(secret,str(caught.exception))
        with self.assertRaises(GitHubApiError):
            GitHubIssueReader(token=secret,api_base_url="https://foreign.invalid",
                              opener=lambda *a,**kw:self.fail("must not send")).read_initial_receipt(100)
