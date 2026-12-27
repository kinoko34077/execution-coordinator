"""Initial admission evidence is an extension of the canonical Control, never a new authority."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone

_BINDING_FIELDS = {
    "task", "role", "owner_body_sha256", "review_ref", "review_body_sha256", "control_manual_sha256",
    "publisher_execution_attempt_id", "publication_id", "head_sha", "branch",
    "fee_boundary", "risk", "fresh_until", "admission_sha256", "portfolio_sha256",
}
_RECEIPT_FIELDS = {
    "repository", "control_ref", "task_ref", "owner_body_sha256", "control_body_sha256", "control_manual_sha256",
    "work_class", "required_capabilities", "required_environment", "conflict_keys",
    "dependency_ready", "conflict_clear", "human_gate", "reviewer_gate",
    "external_wait", "security_gate", "reviewed_at", "reviewed_scope", "risk",
    "fee_boundary", "branch", "head_sha", "reviewer_attempt_id", "admission_basis",
    "owner_approval_ref", "owner_approval_body_sha256", "source_evidence", "scope_ready", "blocked", "requires_user_confirmation",
}
_REF = re.compile(r"https://github\.com/kinoko34077/devflow/issues/209#issuecomment-([1-9][0-9]*)")
_ATTEMPT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_SHA = re.compile(r"[0-9a-f]{40}")
_TAG = re.compile(r"[a-z0-9][a-z0-9_.:/-]{0,63}")


def _require(condition, reason):
    if not condition:
        raise ValueError("initial review: " + reason)


def _digest_text(body):
    return "sha256:" + hashlib.sha256(body.replace("\r\n", "\n").replace("\r", "\n").encode()).hexdigest()


def canonical_hash(value):
    return "sha256:" + hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def control_manual_sha256(body, repository, control_ref):
    # The publisher owns this protocol. An older/missing pinned devflow
    # contract is not permission to guess its normalization semantics.
    try:
        from tools.maintenance_supply import control_manual_sha256 as shared
        return shared(body, repository, control_ref)
    except (ImportError, TypeError, ValueError, AttributeError) as exc:
        raise ValueError("initial review: canonical Control manual digest unavailable") from exc


def _parse_task_metadata(body):
    try:
        from tools.repository_projection import parse_issue_metadata
        return parse_issue_metadata(body)
    except (ImportError, ValueError, TypeError) as exc:
        raise ValueError("initial review: canonical task metadata unavailable") from exc


def _time(value):
    _require(isinstance(value, str) and value.endswith("Z"), "timestamp missing")
    return datetime.fromisoformat(value[:-1] + "+00:00")


def _pairs(pairs):
    result = {}
    for k, v in pairs:
        _require(k not in result, "duplicate JSON field")
        result[k] = v
    return result


def _tags(value):
    return isinstance(value, list) and bool(value) and all(
        isinstance(x, str) and _TAG.fullmatch(x) for x in value
    ) and len(value) == len(set(value))


def _owner(user):
    return (isinstance(user, dict) and type(user.get("id")) is int
            and user["id"] == 79015263 and user.get("login") == "kinoko34077")


def validate_initial_pairing(raw_candidates, control):
    """Reject either half of an initial publication surviving alone.

    The ordinary candidate path deliberately has no initial marker. Parse a
    present portfolio companion even for ordinary discovery so that omission
    of the candidate binding cannot silently elect the ordinary Claim path.
    """
    from .portfolio_metadata import _json_block, PORTFOLIO_MARKER_BEGIN, PORTFOLIO_MARKER_END
    p = _json_block(control.body, PORTFOLIO_MARKER_BEGIN, PORTFOLIO_MARKER_END, "portfolio")
    bound = [item for item in raw_candidates if "initial_review_binding" in item]
    entries = p.get("entries") if isinstance(p, dict) else None
    reciprocal = [entry for entry in entries if isinstance(entry, dict)
                  and "initial_publication_id" in entry] if isinstance(entries, list) else []
    if not bound and not reciprocal:
        # An origin key outside the one exact entry is not ordinary metadata.
        _require(p is None or '"initial_publication_id"' not in json.dumps(p),
                 "initial publication origin malformed")
        return
    _require(len(raw_candidates) == len(bound) == len(reciprocal) == 1
             and isinstance(entries, list) and len(entries) == 1, "initial publication pairing incomplete")
    raw, entry = bound[0], reciprocal[0]
    binding = raw["initial_review_binding"]
    publication = entry["initial_publication_id"]
    _require(isinstance(binding, dict) and isinstance(publication, str)
             and _DIGEST.fullmatch(publication) and publication == binding.get("publication_id")
             and entry.get("task") == raw.get("task") and entry.get("role") == "implementer",
             "initial publication pairing mismatch")


def validate_initial_review(raw, control, task, reader, *, now, consumer_attempt):
    """Validate live receipt, owner, repository and Head; fail closed absent a consumer attempt."""
    binding = raw.get("initial_review_binding")
    if "initial_review_binding" not in raw:
        return None
    _require(isinstance(binding, dict) and set(binding) == _BINDING_FIELDS, "binding malformed")
    _require(isinstance(consumer_attempt, str) and _ATTEMPT.fullmatch(consumer_attempt), "consumer attempt unavailable")
    _require(isinstance(now, datetime) and now.utcoffset() == timedelta(0), "current UTC unavailable")
    publisher = binding["publisher_execution_attempt_id"]
    _require(isinstance(publisher, str) and _ATTEMPT.fullmatch(publisher) and publisher != consumer_attempt, "publisher/consumer attempt conflict")
    _require(isinstance(binding["publication_id"], str) and _DIGEST.fullmatch(binding["publication_id"]), "publication id missing")
    for key in ("owner_body_sha256", "review_body_sha256", "admission_sha256", "portfolio_sha256"):
        _require(isinstance(binding[key], str) and _DIGEST.fullmatch(binding[key]), "digest malformed")
    _require(binding["admission_sha256"] == canonical_hash({k:v for k,v in raw.items() if k != "initial_review_binding"}), "admission digest mismatch")
    _require(binding["task"] == raw["task"] and binding["role"] == "implementer"
             and raw["roles"] == [{"role":"implementer", "next_action_tag":"IMPLEMENT"}]
             and binding["owner_body_sha256"] == raw["task_body_sha256"], "task/role mismatch")
    _require(raw["task_work_status"] == "READY_FOR_IMPLEMENTATION" and raw["scope_ready"] is True
             and raw["blocked"] is False and raw["requires_user_confirmation"] is False, "admission not eligible")
    _require(task.author_id == 79015263 and task.author_login == "kinoko34077", "owner issue not numeric owner")
    _require(binding["risk"] in ("LOW", "MEDIUM") and binding["fee_boundary"] == "NO_ADDITIONAL_COST", "risk or fee unresolved")
    _require(isinstance(binding["head_sha"], str) and _SHA.fullmatch(binding["head_sha"]), "HEAD malformed")
    expiry = _time(binding["fresh_until"])
    _require(now < expiry, "review expired")
    ref = _REF.fullmatch(binding["review_ref"]) if isinstance(binding["review_ref"], str) else None
    _require(ref is not None, "receipt ref malformed")
    try:
        live_control = reader.read_initial_control(control.repository, control.number)
        receipt = reader.read_initial_receipt(int(ref.group(1)))
        repo, head = reader.read_initial_repository(task.repository, binding["branch"])
    except (AttributeError, OSError, TypeError) as exc:
        raise ValueError("initial review: live source unavailable") from exc
    _require(live_control is not None, "Control unavailable")
    _require(live_control.body == control.body and live_control.updated_at == control.updated_at
             and live_control.repository == control.repository and live_control.number == control.number
             and live_control.state == control.state and live_control.html_url == control.html_url
             and live_control.title == control.title and live_control.author_id == control.author_id
             and live_control.author_login == control.author_login and not live_control.is_pull_request, "Control changed")
    _require(isinstance(repo, dict) and repo.get("full_name") == task.repository and _owner(repo.get("owner"))
             and repo.get("private") is False and repo.get("visibility") == "public"
             and repo.get("archived") is False and repo.get("disabled") is False
             and type(repo.get("id")) is int and repo["id"] > 0
             and repo.get("default_branch") == binding["branch"] and head == binding["head_sha"], "repository/HEAD changed")
    _require(isinstance(receipt, dict) and type(receipt.get("id")) is int and receipt["id"] == int(ref.group(1))
             and receipt.get("html_url") == binding["review_ref"] and _owner(receipt.get("user"))
             and receipt.get("issue_url") == "https://api.github.com/repos/kinoko34077/devflow/issues/209"
             and receipt.get("created_at") == receipt.get("updated_at"), "receipt identity or edit")
    body = receipt.get("body")
    marker = "<!-- devflow-initial-supply-review:v1 -->\n"
    _require(isinstance(body, str) and body.startswith(marker) and _digest_text(body) == binding["review_body_sha256"], "receipt body mismatch")
    r = json.loads(body[len(marker):], object_pairs_hook=_pairs)
    _require(isinstance(r, dict) and set(r) == _RECEIPT_FIELDS, "receipt fields unknown")
    created = _time(receipt.get("created_at"))
    reviewed = _time(r["reviewed_at"])
    _require(reviewed <= created <= now and created-reviewed <= timedelta(minutes=5)
             and expiry <= reviewed+timedelta(hours=1), "receipt freshness")
    for field in ("risk", "fee_boundary", "head_sha", "branch", "owner_body_sha256", "control_manual_sha256"):
        _require(r[field] == binding[field], "receipt binding mismatch")
    _require(binding["control_manual_sha256"] == control_manual_sha256(control.body, task.repository, f"{control.repository}#{control.number}"), "manual Control meaning changed")
    from .discovery import _sections, _strip_code_value
    sections = _sections(control.body)
    status = sections.get("work status", [])
    _require(len(status)==1 and _strip_code_value(status[0]) in ("WORK_ORDER_READY","READY_FOR_IMPLEMENTATION"), "Control work status no longer runnable")
    _require(r["repository"] == task.repository and r["task_ref"] == raw["task"]
             and r["control_ref"] == f"{control.repository}#{control.number}", "receipt target mismatch")
    _require(isinstance(r["reviewer_attempt_id"], str) and _ATTEMPT.fullmatch(r["reviewer_attempt_id"])
             and r["reviewer_attempt_id"] not in (publisher, consumer_attempt), "review/consume/publish attempt conflict")
    _require(isinstance(r["reviewed_scope"], str) and 1 <= len(r["reviewed_scope"].strip()) <= 2000
             and r["work_class"] == "implementation"
             and r["admission_basis"] in ("MACHINE_TASK", "LEGACY_REVIEWED")
             and isinstance(r["control_body_sha256"], str) and _DIGEST.fullmatch(r["control_body_sha256"]), "scope or basis invalid")
    metadata = _parse_task_metadata(task.body)
    if r["admission_basis"] == "MACHINE_TASK":
        _require(metadata is not None and metadata.is_task
                 and metadata.work_status in ("WORK_ORDER_READY","READY_FOR_IMPLEMENTATION")
                 and metadata.scope_ready is True and not metadata.requires_user_confirmation
                 and not metadata.external_wait and not metadata.blocked_by
                 and metadata.risk not in ("HIGH","CRITICAL")
                 and (metadata.risk is None or metadata.risk == r["risk"])
                 and metadata.implementation_ref is None and metadata.next_action_tag in (None,"IMPLEMENT")
                 and not metadata.work_order_ref, "machine task metadata not eligible")
        _require(r["owner_approval_ref"] is None and r["owner_approval_body_sha256"] is None, "machine basis approval must be null")
    else:
        _require(metadata is None, "legacy fallback forbidden for machine TASK")
        prior = _REF.fullmatch(r["owner_approval_ref"]) if isinstance(r["owner_approval_ref"], str) else None
        _require(prior is not None and r["owner_approval_ref"] != binding["review_ref"]
                 and isinstance(r["owner_approval_body_sha256"], str) and _DIGEST.fullmatch(r["owner_approval_body_sha256"]), "legacy provenance unavailable")
        approval = reader.read_initial_receipt(int(prior.group(1)))
        _require(isinstance(approval, dict) and approval.get("id") == int(prior.group(1))
                 and approval.get("html_url") == r["owner_approval_ref"] and _owner(approval.get("user"))
                 and approval.get("issue_url") == "https://api.github.com/repos/kinoko34077/devflow/issues/209"
                 and approval.get("created_at") == approval.get("updated_at")
                 and _time(approval.get("created_at")) <= reviewed
                 and isinstance(approval.get("body"), str) and bool(approval["body"].strip()) and _digest_text(approval["body"]) == r["owner_approval_body_sha256"], "legacy provenance mismatch")
    for k in ("human_gate", "reviewer_gate", "external_wait", "security_gate", "blocked", "requires_user_confirmation"):
        _require(r[k] is False, "gate active or unknown")
    for k in ("scope_ready", "dependency_ready", "conflict_clear"):
        _require(r[k] is True, "scope/dependency/conflict unknown")
    _require(r["conflict_keys"] == raw.get("conflict_keys") == ["repo:" + task.repository], "conflict scope mismatch")
    _require(_tags(r["required_capabilities"]) and _tags(r["required_environment"]), "requirements missing")
    from .portfolio_metadata import _json_block, PORTFOLIO_MARKER_BEGIN, PORTFOLIO_MARKER_END, PORTFOLIO_SCHEMA_VERSION
    p = _json_block(control.body, PORTFOLIO_MARKER_BEGIN, PORTFOLIO_MARKER_END, "portfolio")
    _require(isinstance(p, dict) and set(p) == {"schema_version","source_ref","repository","entries"}
             and p["schema_version"] == PORTFOLIO_SCHEMA_VERSION
             and p["source_ref"] == r["control_ref"] and p["repository"] == task.repository
             and isinstance(p["entries"], list) and len(p["entries"]) == 1, "portfolio unavailable")
    e = p["entries"][0]
    _require(isinstance(e, dict) and canonical_hash(e) == binding["portfolio_sha256"]
             and e.get("initial_publication_id") == binding["publication_id"]
             and e.get("task") == raw["task"] and e.get("role") == "implementer"
             and e.get("task_body_sha256") == binding["owner_body_sha256"]
             and e.get("fresh_until") == binding["fresh_until"]
             and e.get("dependency_ready") is True and e.get("work_class") == r["work_class"]
             and _tags(e.get("required_capabilities")) and _tags(e.get("required_environment"))
             and set(e["required_capabilities"]) == set(r["required_capabilities"])
             and set(e["required_environment"]) == set(r["required_environment"]), "portfolio binding mismatch")
    logical = {"repository": task.repository, "control_ref": r["control_ref"],
               "admission": {k:v for k,v in raw.items() if k != "initial_review_binding"},
               "work_class": r["work_class"], "required_capabilities": e["required_capabilities"],
               "required_environment": e["required_environment"]}
    _require(binding["publication_id"] == canonical_hash(logical), "publication identity changed")
    evidence = r["source_evidence"]
    _require(isinstance(evidence, dict) and set(evidence) == {"observed_at", "owner_comments_sha256", "open_pull_requests_sha256", "dependencies"}, "reviewed source evidence missing")
    observed = _time(evidence["observed_at"])
    _require(timedelta(0) <= reviewed - observed <= timedelta(minutes=5), "reviewed source observation stale")
    deps = evidence["dependencies"]
    _require(isinstance(deps, list) and len(deps) <= 100, "dependency scope malformed")
    seen = set()
    for dep in deps:
        _require(isinstance(dep, dict) and set(dep) == {"repository","number","body_sha256","state"}, "dependency evidence malformed")
        _require(isinstance(dep["repository"], str) and re.fullmatch(r"kinoko34077/[A-Za-z0-9_.-]+",dep["repository"])
                 and type(dep["number"]) is int and dep["number"] > 0
                 and isinstance(dep["body_sha256"], str) and _DIGEST.fullmatch(dep["body_sha256"])
                 and dep["state"] in ("open", "closed"), "dependency identity malformed")
        key=(dep["repository"],dep["number"])
        _require(key not in seen and key != (task.repository,task.number), "duplicate/self dependency")
        seen.add(key)
        try:
            dependency=reader.read_initial_dependency(*key)
        except (AttributeError, TypeError, OSError) as exc:
            raise ValueError("initial review: dependency read unavailable") from exc
        _require(dependency.repository == key[0] and dependency.number == key[1] and not dependency.is_pull_request
                 and dependency.author_id == 79015263 and dependency.author_login == "kinoko34077"
                 and dependency.state == dep["state"] and _digest_text(dependency.body) == dep["body_sha256"], "dependency source changed")
    try:
        comments, prs = reader.read_initial_conflict_sources(task.repository, task.number, repo["id"])
    except (AttributeError, TypeError, OSError) as exc:
        raise ValueError("initial review: conflict source read unavailable") from exc
    comments_sha, prs_sha = conflict_source_hashes(task.repository,task.number,comments,prs)
    _require(evidence["owner_comments_sha256"] == comments_sha and evidence["open_pull_requests_sha256"] == prs_sha,
             "reviewed owner comments or open PRs changed")
    return canonical_hash(binding)


def _source_timestamp(value):
    return (isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z",value)
            and _time(value) is not None)


def conflict_source_hashes(repository, number, comments, prs):
    """Hash bounded source observations; no inference of task readiness or session state."""
    _require(isinstance(comments,list) and len(comments)<=500 and isinstance(prs,list) and len(prs)<=100,"conflict source completeness unknown")
    comment_rows=[]
    for item in comments:
        _require(isinstance(item,dict) and type(item.get("id")) is int and item["id"]>0
                 and item.get("issue_url")==f"https://api.github.com/repos/{repository}/issues/{number}"
                 and isinstance(item.get("user"),dict) and type(item["user"].get("id")) is int and item["user"]["id"]>0
                 and isinstance(item.get("body"),str)
                 and _source_timestamp(item.get("created_at")) and _source_timestamp(item.get("updated_at")), "owner comment identity invalid")
        comment_rows.append({"id":item["id"],"user_id":item["user"]["id"],"created_at":item["created_at"],
                             "updated_at":item["updated_at"],"body":item["body"]})
    pr_rows=[]
    for item in prs:
        _require(isinstance(item,dict) and type(item.get("number")) is int and item["number"]>0
                 and isinstance(item.get("user"),dict) and type(item["user"].get("id")) is int and item["user"]["id"]>0
                 and item.get("state")=="open" and type(item.get("draft")) is bool
                 and isinstance(item.get("title"),str) and bool(item["title"].strip())
                 and "body" in item and (item["body"] is None or isinstance(item["body"],str))
                 and _source_timestamp(item.get("created_at")) and _source_timestamp(item.get("updated_at"))
                 and isinstance(item.get("head"),dict) and isinstance(item["head"].get("sha"),str) and _SHA.fullmatch(item["head"]["sha"])
                 and isinstance(item.get("base"),dict) and isinstance(item["base"].get("repo"),dict)
                 and item["base"]["repo"].get("full_name")==repository
                 and isinstance(item["base"].get("sha"),str) and _SHA.fullmatch(item["base"]["sha"]), "open PR identity invalid")
        pr_rows.append({"number":item["number"],"user_id":item["user"]["id"],"created_at":item["created_at"],"updated_at":item["updated_at"],
                        "state":item["state"],"draft":item["draft"],"head_sha":item["head"]["sha"],"base_sha":item["base"]["sha"],"title":item["title"],"body":item["body"]})
    _require(len({x["id"] for x in comment_rows})==len(comment_rows)
             and len({x["number"] for x in pr_rows})==len(pr_rows),"duplicate conflict source")
    return canonical_hash(sorted(comment_rows,key=lambda x:x["id"])), canonical_hash(sorted(pr_rows,key=lambda x:x["number"]))
