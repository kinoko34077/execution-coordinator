"""Cross-repository SOURCE-ONLY conformance; run against the reviewed devflow checkout.

Usage: PYTHONPATH=src:. python -B tests/initial_review_contract_integration.py DEVFLOW_PATH
All Issue, receipt, HEAD and mutation inputs are offline fixtures; never publishes,
claims, calls GitHub or activates the disabled initial-review execution gate.
"""
from dataclasses import replace
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import sys

from execution_coordinator.discovery import DurableIssueSource, discover_claim_candidates
from tests.test_initial_review_binding import Reader, OWNER
from tests.test_discovery_v1_contract import _doc, _digest
from tests.control_trust_fixtures import verified_control


def main(devflow_path: str) -> None:
    path = Path(devflow_path).resolve()
    sys.path.insert(0, str(path))
    spec = importlib.util.spec_from_file_location("producer_initial_fixture", path / "tests/test_maintenance_initial_supply.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("reviewed producer fixture unavailable")
    producer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(producer)

    for name,n,cnum,machine,rid in (
        ("frequency-warp-vst",392,500,True,1416615773),
        ("reverb-time-remapping",48,1192,False,1473695609),
    ):
        f=producer.fixture(name,n,cnum,machine)
        review=f["review"]
        f["repository_snapshot"]["id"]=rid
        approval=None
        if not machine:
            approval={"id":2,"html_url":"https://github.com/kinoko34077/devflow/issues/209#issuecomment-2",
                      "issue_url":"https://api.github.com/repos/kinoko34077/devflow/issues/209","user":OWNER,
                      "created_at":"2026-12-27T17:59:00Z","updated_at":"2026-12-27T17:59:00Z","body":"legacy task reviewed"}
            review["admission_basis"]="LEGACY_REVIEWED"
            review["owner_approval_ref"]=approval["html_url"]
            review["owner_approval_body_sha256"]=_digest(approval["body"])
        body="<!-- devflow-initial-supply-review:v1 -->\n"+json.dumps({k:v for k,v in review.items() if k!="review_ref"})
        plan=producer.ms.prepare_initial_owner_supply(**f,review_body_sha256=_digest(body))
        assert plan["applied"] is False and plan["authority_granted"] is False
        repo=review["repository"]
        control=_doc("kinoko34077/devflow",cnum,plan["proposed_control_body"],title="[REPO] "+name)
        task=replace(_doc(repo,n,f["owner_issue"]["body"]),author_id=79015263,author_login="kinoko34077")
        reader=Reader({("kinoko34077/devflow",cnum):control,(repo,n):task})
        reader.receipt={"id":1,"html_url":review["review_ref"],"issue_url":"https://api.github.com/repos/kinoko34077/devflow/issues/209",
                        "user":OWNER,"body":body,"created_at":review["reviewed_at"],"updated_at":review["reviewed_at"]}
        reader.read_initial_receipt=lambda number: reader.receipt if number==1 else approval if number==2 else None
        reader.repo=f["repository_snapshot"]
        reader.head=review["head_sha"]
        reader.comments=[]
        reader.prs=[]
        source=DurableIssueSource("kinoko34077/devflow",cnum)
        now=datetime(2026,12,27,18,30,tzinfo=timezone.utc)
        def discover(attempt="consume-a"):
            return discover_claim_candidates([source],reader,now=now,consumer_attempt=attempt)
        observed=discover()
        assert len(observed.candidates)==1 and not observed.failures, observed
        assert not discover("publisher-a").candidates
        reader.comments=[{"id":3,"issue_url":f"https://api.github.com/repos/{repo}/issues/{n}","body":"new session",
                          "user":OWNER,"created_at":"2026-12-27T18:10:00Z","updated_at":"2026-12-27T18:10:00Z"}]
        assert not discover().candidates
        reader.comments=[]
        injected = ("\n<!-- DEVFLOW_REPOSITORY_PROJECTION_V1_BEGIN -->\n"
                    "## Next Action\n\n[HUMAN_GATE]\n"
                    "<!-- DEVFLOW_REPOSITORY_PROJECTION_V1_END -->\n")
        reader.documents[(source.repository,source.issue_number)] = verified_control(
            replace(control,body=control.body+injected))
        assert not discover().candidates
        # Simulate either half stripped by an incomplete writer/response.
        import re
        for stem,key in (("DEVFLOW_EXECUTION_CANDIDATES_V1","initial_review_binding"),
                         ("DEVFLOW_EXECUTION_PORTFOLIO_METADATA_V1","initial_publication_id")):
            pattern = r"(<!-- "+stem+r"_BEGIN -->\s*)(.*?)(\s*<!-- "+stem+r"_END -->)"
            def strip_half(match):
                projection = json.loads(match[2])
                projection["candidates" if key=="initial_review_binding" else "entries"][0].pop(key)
                return match[1]+json.dumps(projection)+match[3]
            partial,nsub = re.subn(pattern,strip_half,control.body,flags=re.S)
            assert nsub==1
            reader.documents[(source.repository,source.issue_number)] = verified_control(replace(control,body=partial))
            assert not discover().candidates and discover().failures
        print(f"{name}: exact producer/consumer binding PASS; same attempt, new comment, hidden gate, either half stripped HOLD; authority false")


if __name__ == "__main__":
    main(sys.argv[1])
