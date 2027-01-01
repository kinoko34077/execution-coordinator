"""Persist DeepSeek pending requests in the existing public Issue #162."""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone

from scripts import deepseek_issue_gateway as gw

CANCEL_CMD = re.compile(r"^/deepseek cancel ([1-9]\d{0,18})$")
MAX_QUEUED_AGE = gw.MAX_REQUEST_AGE


def records(token: str) -> list[dict]:
    # GitHub's since filter is based on updated_at. A valid origin and
    # every later receipt for it must be within this interval. Retain a
    # one-second overlap for the inclusive 72-hour boundary and UTC rounding.
    floor = datetime.now(timezone.utc) - MAX_QUEUED_AGE - timedelta(seconds=1)
    return gw.read_comment_history(token, since=floor.strftime("%Y-%m-%dT%H:%M:%SZ"))


def parsed(row: dict) -> tuple[str, str] | None:
    user = row.get("user") or {}
    if user.get("login") != gw.OWNER or user.get("id") != 79015263:
        return None
    command = gw.parse_command(row.get("body"), row.get("created_at"))
    return command if command and command[0] in ("ask", "review") else None


fresh_request = gw.fresh_request

def digest(row: dict) -> str:
    return hashlib.sha256(row["body"].strip().encode("utf-8")).hexdigest()


def _queue_states(rows: list[dict]) -> dict[int, tuple[str, str | None]]:
    states: dict[int, tuple[str, str | None]] = {}
    priority = {"new": 0, "queued": 1, "cancelled": 2, "started": 3, "finished": 4}
    for row in rows:
        if (row.get("user") or {}).get("login") != "github-actions[bot]":
            continue
        body = row.get("body")
        if not isinstance(body, str):
            raise gw.Refused("invalid queue marker")
        receipt = gw.receipt_envelope(body)
        if receipt is None:
            continue
        kind, source, sha = receipt
        previous, queued = states.get(source, ("new", None))
        if kind == "queued":
            queued = sha
        states[source] = (kind if priority[kind] > priority[previous] else previous, queued)
    return states


def state(rows: list[dict], source: int) -> tuple[str, str | None]:
    return _queue_states(rows).get(source, ("new", None))

_SUCCESS_HEADER = re.compile(r"<!-- dsd-completion:v1 result=success sha=([0-9a-f]{64}) -->")
_NON_SUCCESS_HEADER = re.compile(r"<!-- dsd-nonsuccess:v1 result=(invalid|expired|review-unavailable|failed) sha=([0-9a-f]{64}) -->")
_NON_SUCCESS_HEADINGS = {"invalid": "### DeepSeek依頼無効", "expired": "### DeepSeek依頼期限切れ",
                         "review-unavailable": "### DeepSeekレビュー不可", "failed": "### DeepSeek実行失敗"}


def verified_terminal(rows: list[dict], source: int) -> tuple[int, int, str] | None:
    """Read a source-bound terminal from authenticated complete #162 history.

    The consumer owns reservation correlation and atomic one-use receipt save.
    Raw cancellation, legacy dsd, missing/ambiguous evidence never release a
    cycle. No writes, retries, model calls or scheduling are performed here.
    """
    if type(source) is not int or source <= 0 or any(not isinstance(row, dict) for row in rows):
        return None
    origins = [row for row in rows if row.get("id") == source]
    if len(origins) != 1:
        return None
    origin = origins[0]
    if not isinstance(origin.get("user"), dict):
        return None
    command = parsed(origin)
    if command is None:
        return None
    if not isinstance(origin.get("created_at"), str) or origin.get("created_at") != origin.get("updated_at"):
        return None
    expected = digest(origin)
    starts: list[int] = []
    terminals: list[tuple[int, str]] = []
    queues: list[int] = []
    for row in rows:
        user = row.get("user")
        if not isinstance(user, dict) or user.get("login") != "github-actions[bot]":
            continue
        try:
            envelope = gw.receipt_envelope(row.get("body"), source_scope=source)
        except gw.Refused:
            return None
        if envelope is None or envelope[1] != source:
            continue
        # Authoritative receipt identity, not arbitrary model text or a
        # caller-supplied claim that a job exited successfully.
        receipt_id = row.get("id")
        if (user.get("id") != 41898282 or type(receipt_id) is not int or receipt_id <= source
                or not isinstance(row.get("created_at"), str)
                or row.get("created_at") != row.get("updated_at")):
            return None
        kind, _, sha = envelope
        if kind == "cancelled":
            expected_cancel = (f"<!-- dsc:v1 id={source} -->\n### DeepSeek取り下げ完了\n\n"
                               f"依頼 #{source} を取り下げました。")
            if row["body"] != expected_cancel:
                return None
            terminals.append((receipt_id, "cancelled"))
        elif kind == "queued":
            queues.append(receipt_id)
            if len(queues) > 1 or sha != expected:
                return None
        elif kind == "started":
            starts.append(receipt_id)
        elif kind == "finished":
            # The marker is the generated second line, *before* the model
            # body. Never scan the remaining text for markers or conclusions.
            header = row["body"].split("\n", 3)
            if len(header) < 4:
                return None
            match = _SUCCESS_HEADER.fullmatch(header[1])
            heading = ("### DeepSeek応答（参考情報）" if command[0] == "ask"
                       else f"### DeepSeek参考レビュー — {command[1]}")
            if match is not None:
                if match.group(1) != expected or header[2] != heading:
                    return None
                terminals.append((receipt_id, "success"))
            else:
                failure = _NON_SUCCESS_HEADER.fullmatch(header[1])
                if failure is None or failure.group(2) != expected:
                    return None
                outcome = failure.group(1)
                if (header[2] != _NON_SUCCESS_HEADINGS[outcome]
                        or (outcome == "review-unavailable" and command[0] != "review")):
                    return None
                terminals.append((receipt_id, outcome))
    if len(terminals) != 1:
        return None
    terminal, outcome = terminals[0]
    if outcome in ("success", "failed"):
        if len(starts) != 1 or starts[0] >= terminal:
            return None
    elif starts:
        return None
    if outcome != "success" and queues and queues[0] >= (starts[0] if starts else terminal):
        return None
    return source, terminal, outcome


def successful_completion(rows: list[dict], source: int) -> tuple[int, int] | None:
    """Compatibility projection: only verified successes count as completion."""
    terminal = verified_terminal(rows, source)
    return terminal[:2] if terminal is not None and terminal[2] == "success" else None


def _non_success_reply(original: dict, outcome: str, detail: str) -> str:
    """A generated digest-bound failure marker, separate from success."""
    return (f"<!-- dsd:v1 id={original['id']} -->\n"
            f"<!-- dsd-nonsuccess:v1 result={outcome} sha={digest(original)} -->\n"
            f"{_NON_SUCCESS_HEADINGS[outcome]}\n\n{detail}")


def cancellation_target(event: dict, actor: str) -> int | None:
    comment = event.get("comment") or {}
    body = comment.get("body")
    if not isinstance(body, str):
        return None
    m = CANCEL_CMD.fullmatch(body.strip())
    if not m:
        return None
    # Reuse the owning account numeric-ID and sender admission.
    virtual = {**event, "comment": {**comment, "body": "/deepseek status"}}
    if gw.admission(virtual, actor) != ("status", ""):
        return None
    return int(m.group(1))


def cancel_reply(source: int, rows: list[dict]) -> str:
    original = next((x for x in rows if x.get("id") == source), None)
    if original is None or parsed(original) is None:
        return "### DeepSeek取り下げ不可\n\n有効期間内の該当依頼はありません。"
    if not fresh_request(original):
        return f"### DeepSeek取り下げ不可\n\n依頼 #{source} は期限切れです。"
    current, _ = state(rows, source)
    if current == "started":
        return f"### DeepSeek取り下げ不可\n\n依頼 #{source} は実行開始済みです。"
    if current == "finished":
        return f"### DeepSeek取り下げ不可\n\n依頼 #{source} は完了済みです。"
    if current == "cancelled":
        return f"### DeepSeek取り下げ済み\n\n依頼 #{source} は既に取消済みです。"
    return (f"<!-- dsc:v1 id={source} -->\n### DeepSeek取り下げ完了\n\n"
            f"依頼 #{source} を取り下げました。")


def queue_reply(original: dict, rows: list[dict]) -> str:
    source = original.get("id")
    if type(source) is not int or source <= 0 or parsed(original) is None:
        raise gw.Refused("invalid request origin")
    if not fresh_request(original):
        return f"### DeepSeek依頼期限切れ\n\n依頼 #{source} は実行しません。"
    current, _ = state(rows, source)
    if current != "new":
        return f"### DeepSeek重複受付拒否\n\n依頼 #{source} は {current} です。"
    pending = sum(state(rows, row["id"])[0] == "queued"
                  for row in rows if type(row.get("id")) is int and parsed(row) and fresh_request(row))
    if pending >= 100:
        raise gw.Refused("pending queue is full")
    return (f"<!-- dsq:v1 id={source} sha={digest(original)} -->\n"
            f"### DeepSeek自動延期\n\n依頼 #{source} を保存しました。"
            " オフピーク時にGitHub Actionsが順次実行します。\n\n"
            f"取り下げ: `/deepseek cancel {source}`")


def run_one(original: dict, token: str, key: str, rows: list[dict]) -> str | None:
    source = original.get("id")
    info = parsed(original)
    if type(source) is not int or info is None:
        raise gw.Refused("invalid request")
    current, saved = state(rows, source)
    if current in ("started", "cancelled", "finished"):
        return None
    if current == "queued" and saved != digest(original):
        return _non_success_reply(original, "invalid", f"依頼 #{source} は予約後に編集されました。")
    if not fresh_request(original):
        return _non_success_reply(original, "expired", f"依頼 #{source} は72時間の有効期限を超えたため実行しません。")
    if not gw.gate_enabled(os.environ.get("DEEPSEEK_ENABLED", "true")):
        return None
    if not gw.offpeak_allowed() or not key:
        return None
    mode, arg = info
    if mode == "review":
        try:
            prompt, head, label = gw.review_prompt(arg, token)
        except gw.Refused as exc:
            return _non_success_reply(original, "review-unavailable", str(exc))
    else:
        prompt, head, label = arg, None, None
    gw.admission_replay(token, source, history=rows)
    # The preparation and budget read can themselves cross the expiry.
    if not fresh_request(original):
        return _non_success_reply(original, "expired", f"依頼 #{source} は実行しません。")
    # Check off-peak and OFF again immediately before the irreversible reservation.
    # The DeepSeek transport repeats this check before its HTTPS request.
    gw.policy_check(os.environ.get("DEEPSEEK_ENABLED", "true"))
    # Persist the one-use reservation before any model request; a rerun never re-bills.
    gw.publish(f"### DeepSeek実行受付\n\nGitHub comment #{source}\n\n"
               "この依頼は再実行しません。", token)
    try:
        # A public PR may change during patch preparation or reservation.
        # No charge on a rejected pre-send check; the reservation remains one-use.
        if head is not None and not gw.still_current(arg, head, token):
            raise gw.Refused("PR no longer public/open/current; no model request")
        text, usage = gw.deepseek_complete(prompt, key, review=(mode == "review"))
        if head is not None:
            if not gw.still_current(arg, head, token):
                raise gw.Refused("PR head changed; review output discarded")
            output = (f"### DeepSeek参考レビュー — {label}\nReviewed head: `{head}`"
                      f"\n\n{text}\n\n正式GitHub Reviewではありません。")
        else:
            output = f"### DeepSeek応答（参考情報）\n\n{text}"
        return (f"<!-- dsd:v1 id={source} -->\n"
                f"<!-- dsd-completion:v1 result=success sha={digest(original)} -->\n"
                f"{output}\n\n"
                f"依頼 #{source}; 使用トークン: {usage}")
    except gw.Refused as exc:
        return _non_success_reply(original, "failed",
            f"依頼 #{source}: {gw.failure_details(exc, review_ref=arg if head is not None else None, head=head, gh_token=token)}。自動再試行はしません。")


def observed_cancel_intent(rows: list[dict], origin: dict) -> bool:
    """Hold a targeted wake if a current owner cancel command awaits its event."""
    source = origin["id"]
    submitted = datetime.fromisoformat(origin["created_at"].replace("Z", "+00:00"))
    for row in rows:
        actor = row.get("user") or {}
        body = row.get("body")
        cancel_id = row.get("id")
        if (actor.get("login") != gw.OWNER or type(actor.get("id")) is not int
                or actor["id"] != 79015263 or type(cancel_id) is not int or cancel_id <= 0
                or not isinstance(body, str) or not fresh_request(row)):
            continue
        if datetime.fromisoformat(row["created_at"].replace("Z", "+00:00")) < submitted:
            continue
        match = CANCEL_CMD.fullmatch(body.strip())
        if match and int(match.group(1)) == source:
            return True
    return False


def scheduled_once(token: str, key: str, rows: list[dict], *, expected_source: int | None = None) -> str | None:
    if not key or not gw.gate_enabled(os.environ.get("DEEPSEEK_ENABLED", "true")):
        return None
    candidates = sorted(
        (r for r in rows if type(r.get("id")) is int and parsed(r) and fresh_request(r)),
        key=lambda r: r["id"],
    )
    states = _queue_states(rows) if candidates else {}
    for row in candidates:
        if states.get(row["id"], ("new", None))[0] == "queued":
            # A targeted wake cannot skip a predecessor or consume a different request.
            if expected_source is not None and row["id"] != expected_source:
                return None
            # A current owner cancellation must inhibit every start path while
            # the existing cancel event owns receipt publication. Preserve FIFO.
            if observed_cancel_intent(rows, row):
                return None
            if not gw.offpeak_allowed():
                return None
            return run_one(row, token, key, rows)
    return None


def dispatch_source(event: dict, *, actor: str, actor_id: str, triggering_actor: str,
                    ref: str, run_attempt: str) -> int | None:
    """Owner-only targeted wake of the same hosted queue, not a fresh command."""
    if (actor != gw.OWNER or actor_id != "79015263" or triggering_actor != gw.OWNER
            or ref != "refs/heads/main" or run_attempt != "1"
            or event.get("ref") not in ("main", "refs/heads/main")):
        return None
    sender = event.get("sender") or {}
    repo = event.get("repository") or {}
    if (sender.get("login") != gw.OWNER or type(sender.get("id")) is not int
            or sender["id"] != 79015263 or repo.get("full_name") != "kinoko34077/execution-coordinator"
            or repo.get("private") is not False or repo.get("default_branch") != "main"
            or (repo.get("owner") or {}).get("id") != 79015263):
        return None
    inputs = event.get("inputs")
    if not isinstance(inputs, dict) or set(inputs) != {"source_comment_id"}:
        return None
    raw = inputs["source_comment_id"]
    if not isinstance(raw, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", raw):
        return None
    return int(raw)


def issue_event(event: dict, actor: str, token: str, key: str) -> str | None:
    cancellation = cancellation_target(event, actor)
    accepted = gw.admission(event, actor)
    if cancellation is None and accepted is None:
        return None
    if accepted and accepted[0] == "status":
        return gw.run(event, actor, token, key)
    if cancellation is not None:
        return cancel_reply(cancellation, records(token))
    if accepted is None or accepted[0] not in ("ask", "review"):
        return None
    # OFF stops new admissions, while preserving requests previously queued.
    if not gw.gate_enabled(os.environ.get("DEEPSEEK_ENABLED", "true")):
        return "### DeepSeek停止中\n\n新規受付は停止中です。既存の予約は保持します。"
    if not key:
        return "### DeepSeek未設定\n\nDEEPSEEK_API_KEY を登録してから依頼してください。"
    original = event["comment"]
    if not fresh_request(original):
        return "### DeepSeek依頼期限切れ\n\n有効期間外のイベントは実行しません。"
    rows = records(token)
    # A delayed webhook is not authority to send an edited or deleted prompt.
    source = original.get("id")
    current = next((row for row in rows if row.get("id") == source), None)
    if (type(source) is not int or source <= 0 or current is None
            or parsed(current) != accepted or not fresh_request(current)
            or current.get("created_at") != original.get("created_at")
            or digest(current) != digest(original)):
        return "### DeepSeek依頼無効\n\n現在の原文と受付イベントが一致しません。"
    if observed_cancel_intent(rows, current):
        return None
    if not gw.offpeak_allowed():
        return queue_reply(current, rows)
    return run_one(current, token, key, rows)


def main() -> int:
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        print("GitHub token missing")
        return 1
    try:
        key = os.environ.get("DEEPSEEK_API_KEY", "")
        if os.environ.get("GITHUB_EVENT_NAME") == "schedule":
            if not key or not gw.gate_enabled(os.environ.get("DEEPSEEK_ENABLED", "true")):
                return 0
            # Only an existing, live pending request needs a pricing decision.
            reply = scheduled_once(token, key, records(token))
        elif os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
            with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as stream:
                event = json.load(stream)
            source = dispatch_source(event, actor=os.environ.get("GITHUB_ACTOR", ""),
                                     actor_id=os.environ.get("GITHUB_ACTOR_ID", ""),
                                     triggering_actor=os.environ.get("GITHUB_TRIGGERING_ACTOR", ""),
                                     ref=os.environ.get("GITHUB_REF", ""),
                                     run_attempt=os.environ.get("GITHUB_RUN_ATTEMPT", ""))
            if source is None or not key or not gw.gate_enabled(os.environ.get("DEEPSEEK_ENABLED", "true")):
                return 0
            reply = scheduled_once(token, key, records(token), expected_source=source)
        elif os.environ.get("GITHUB_EVENT_NAME") == "issue_comment":
            with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as stream:
                event = json.load(stream)
            reply = issue_event(event, os.environ.get("GITHUB_ACTOR", ""), token, key)
        else:
            return 0
        if reply is not None:
            gw.publish(reply, token)
        print("DeepSeek queue cycle complete; no private content logged.")
        return 0
    except gw.Refused as exc:
        print("DeepSeek queue held: " + str(exc))
        return 0
    except Exception:
        print("DeepSeek queue error; no input, output or secret logged.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
