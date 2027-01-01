"""Mock-only regression tests for the DeepSeek deferred queue."""
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from scripts import deepseek_queue as q


def origin(source=101, body="/deepseek ask hello"):
    return {"id": source, "body": body, "created_at": datetime.now(timezone.utc).isoformat(), "user": {"id": 79015263, "login": "kinoko34077"}}


def bot(body, source=800):
    return {"id": source, "body": body, "user": {"login": "github-actions[bot]"}}


def queued(row):
    return bot(f"<!-- dsq:v1 id={row['id']} sha={q.digest(row)} -->\n### DeepSeek自動延期")


def webhook(row, actor="kinoko34077"):
    return {
        "action": "created",
        "issue": {"number": 162, "user": {"id": 79015263}},
        "sender": {"login": actor},
        "comment": row,
    }


class TargetedWakeTests(unittest.TestCase):
    def event(self):
        return {"ref": "main", "sender": {"login": "kinoko34077", "id": 79015263},
                "repository": {"full_name": "kinoko34077/execution-coordinator",
                               "private": False, "default_branch": "main",
                               "owner": {"id": 79015263}},
                "inputs": {"source_comment_id": "101"}}

    def env(self):
        return dict(actor="kinoko34077", actor_id="79015263",
                    triggering_actor="kinoko34077", ref="refs/heads/main", run_attempt="1")

    def test_exact_manual_event_only(self):
        self.assertEqual(q.dispatch_source(self.event(), **self.env()), 101)
        for k, v in (("actor", "bot"), ("actor_id", "99"), ("triggering_actor", "other"),
                     ("ref", "refs/heads/other"), ("run_attempt", "2")):
            self.assertIsNone(q.dispatch_source(self.event(), **{**self.env(), k: v}))
        for k, v in (("sender", {"login": "kinoko34077", "id": 99}),
                     ("ref", "other"), ("inputs", {"source_comment_id": "101", "prompt": "x"}),
                     ("inputs", {"source_comment_id": 101}), ("inputs", {"source_comment_id": "0"}),
                     ("repository", {**self.event()["repository"], "private": True}),
                     ("repository", {**self.event()["repository"], "full_name": "other/repo"})):
            self.assertIsNone(q.dispatch_source({**self.event(), k: v}, **self.env()))

    def test_main_dispatch_exact_existing_source_or_no_read(self):
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as event:
            json.dump(self.event(), event); event.flush()
            env = {"GITHUB_TOKEN": "fixture", "DEEPSEEK_API_KEY": "fixture",
                   "DEEPSEEK_ENABLED": "true", "GITHUB_EVENT_NAME": "workflow_dispatch",
                   "GITHUB_EVENT_PATH": event.name, "GITHUB_ACTOR": "kinoko34077",
                   "GITHUB_ACTOR_ID": "79015263", "GITHUB_TRIGGERING_ACTOR": "kinoko34077",
                   "GITHUB_REF": "refs/heads/main", "GITHUB_RUN_ATTEMPT": "1"}
            with patch.dict(os.environ, env), patch.object(q, "records", return_value=[]) as read, \
                 patch.object(q, "scheduled_once", return_value=None) as wake, \
                 patch.object(q.gw, "publish") as publish, patch.object(q.gw, "deepseek_complete") as model:
                self.assertEqual(q.main(), 0)
                read.assert_called_once_with("fixture")
                wake.assert_called_once_with("fixture", "fixture", [], expected_source=101)
                with patch.dict(os.environ, {"GITHUB_RUN_ATTEMPT": "2"}):
                    self.assertEqual(q.main(), 0)
                read.assert_called_once(); wake.assert_called_once()
                publish.assert_not_called(); model.assert_not_called()

    def test_targeted_wake_never_consumes_other_origin(self):
        row, other = origin(), origin(102)
        with patch.dict(os.environ, {"DEEPSEEK_ENABLED": "true"}), \
             patch.object(q.gw, "offpeak_allowed", return_value=True), \
             patch.object(q, "run_one", return_value="reply") as run:
            self.assertIsNone(q.scheduled_once("t", "k", [row], expected_source=101))
            self.assertIsNone(q.scheduled_once("t", "k", [other, queued(other)], expected_source=101))
            self.assertIsNone(q.scheduled_once("t", "k", [row, queued(row), other, queued(other)], expected_source=102))
            run.assert_not_called()
            self.assertEqual(q.scheduled_once("t", "k", [row, queued(row), other, queued(other)], expected_source=101), "reply")
            run.assert_called_once()

    def test_targeted_cancelled_started_finished_expired_never_fallback(self):
        row, other = origin(), origin(102)
        stale = {**row, "created_at": (datetime.now(timezone.utc)-q.MAX_QUEUED_AGE-timedelta(seconds=1)).isoformat()}
        with patch.dict(os.environ, {"DEEPSEEK_ENABLED": "true"}), \
             patch.object(q.gw, "offpeak_allowed", return_value=True), patch.object(q, "run_one") as run:
            for receipt in ("<!-- dsc:v1 id=101 -->", "### DeepSeek実行受付\n\nGitHub comment #101", "<!-- dsd:v1 id=101 -->"):
                rows = [row, queued(row), bot(receipt), other, queued(other)]
                self.assertIsNone(q.scheduled_once("t", "k", rows, expected_source=101))
            self.assertIsNone(q.scheduled_once("t", "k", [stale, queued(stale), other, queued(other)], expected_source=101))
            run.assert_not_called()

    def test_targeted_wake_holds_current_owner_raw_cancel_before_receipt(self):
        row, other = origin(), origin(102)
        pending = [row, queued(row), other, queued(other)]
        cancel = origin(202, "/deepseek cancel 101")
        with patch.dict(os.environ, {"DEEPSEEK_ENABLED": "true"}), \
             patch.object(q.gw, "offpeak_allowed", return_value=True) as offpeak, \
             patch.object(q, "run_one", return_value="reply") as run:
            # The existing issue_comment event still owns the actual cancel receipt.
            self.assertIsNone(q.scheduled_once("t", "k", pending + [cancel], expected_source=101))
            run.assert_not_called(); offpeak.assert_not_called()
            self.assertEqual(q.state(pending + [cancel], 101)[0], "queued")
            # IDs need not be chronological. A same/later observed timestamp is enough.
            self.assertIsNone(q.scheduled_once("t", "k", pending + [{**cancel, "id": 100}], expected_source=101))
            self.assertIsNone(q.scheduled_once("t", "k", pending + [{**cancel, "created_at": row["created_at"]}], expected_source=101))
            run.assert_not_called(); offpeak.assert_not_called()
            for unrelated in ({**cancel, "user": {"login": "kinoko34077", "id": 99}},
                              {**cancel, "body": "/deepseek cancel 102"},
                              {**cancel, "body": "edited away"},
                              {**cancel, "created_at": (datetime.fromisoformat(row["created_at"])-timedelta(seconds=1)).isoformat()},
                              {**cancel, "created_at": (datetime.now(timezone.utc)-q.MAX_QUEUED_AGE-timedelta(seconds=1)).isoformat()},
                              {**cancel, "created_at": (datetime.now(timezone.utc)+timedelta(days=1)).isoformat()}):
                self.assertEqual(q.scheduled_once("t", "k", pending + [unrelated], expected_source=101), "reply")
            # No raw comment (deleted or never present) confers no cancellation proof.
            self.assertEqual(q.scheduled_once("t", "k", pending, expected_source=101), "reply")
            self.assertEqual(run.call_count, 7)

    def test_natural_schedule_holds_raw_cancel_then_advances_on_receipt(self):
        row, other = origin(), origin(102)
        pending = [row, queued(row), other, queued(other)]
        cancel = origin(202, "/deepseek cancel 101")
        with patch.dict(os.environ, {"DEEPSEEK_ENABLED": "true"}), \
             patch.object(q.gw, "offpeak_allowed", return_value=True) as offpeak, \
             patch.object(q, "run_one", return_value="reply") as run:
            self.assertIsNone(q.scheduled_once("t", "k", pending + [cancel]))
            run.assert_not_called(); offpeak.assert_not_called()
            self.assertEqual(q.state(pending + [cancel], 101)[0], "queued")
            # Existing cancellation event publishes the receipt; only then may
            # ordinary FIFO advance. A targeted wake never substitutes a source.
            receipt = bot("<!-- dsc:v1 id=101 -->")
            completed = pending + [cancel, receipt]
            self.assertIsNone(q.scheduled_once("t", "k", completed, expected_source=101))
            self.assertEqual(q.scheduled_once("t", "k", completed), "reply")
            run.assert_called_once_with(other, "t", "k", completed)

    def test_delayed_ask_event_holds_owner_raw_cancel_before_queue_or_start(self):
        row = origin()
        cancel = origin(202, "/deepseek cancel 101")
        with patch.dict(os.environ, {"DEEPSEEK_ENABLED": "true"}), \
             patch.object(q, "records", return_value=[row, cancel]), \
             patch.object(q.gw, "offpeak_allowed") as offpeak, \
             patch.object(q, "run_one") as run, patch.object(q, "queue_reply") as queue:
            self.assertIsNone(q.issue_event(webhook(row), "kinoko34077", "t", "k"))
            offpeak.assert_not_called(); run.assert_not_called(); queue.assert_not_called()
        unrelated = {**cancel, "user": {"login": "kinoko34077", "id": 99}}
        with patch.dict(os.environ, {"DEEPSEEK_ENABLED": "true"}), \
             patch.object(q, "records", return_value=[row, unrelated]), \
             patch.object(q.gw, "offpeak_allowed", return_value=True), \
             patch.object(q, "run_one", return_value="reply") as run:
            self.assertEqual(q.issue_event(webhook(row), "kinoko34077", "t", "k"), "reply")
            run.assert_called_once()

    def test_targeted_edited_pending_does_not_send(self):
        row = origin()
        edited = {**row, "body": "/deepseek ask different"}
        with patch.dict(os.environ, {"DEEPSEEK_ENABLED": "true"}), \
             patch.object(q.gw, "offpeak_allowed", return_value=True), \
             patch.object(q.gw, "deepseek_complete") as model, patch.object(q.gw, "admission_replay") as budget:
            reply = q.scheduled_once("t", "k", [edited, queued(row)], expected_source=101)
            self.assertIn("依頼無効", reply)
            model.assert_not_called(); budget.assert_not_called()

    def test_targeted_peak_off_missing_key_never_runs(self):
        row = origin(); rows = [row, queued(row)]
        with patch.object(q, "run_one") as run, patch.object(q.gw, "offpeak_allowed", return_value=False):
            self.assertIsNone(q.scheduled_once("t", "k", rows, expected_source=101))
            self.assertIsNone(q.scheduled_once("t", "", rows, expected_source=101))
            with patch.dict(os.environ, {"DEEPSEEK_ENABLED": "false"}):
                self.assertIsNone(q.scheduled_once("t", "k", rows, expected_source=101))
            run.assert_not_called()


class QueueAdmissionTests(unittest.TestCase):
    def test_new_multiline_eligibility_prevents_delayed_replay(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        stamp = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        cutoff = now - timedelta(minutes=10)
        body = "/deepseek ask 調査\n根拠🙂"
        old = {**origin(body=body), "created_at": stamp(cutoff - timedelta(seconds=1))}
        equal = {**origin(body=body), "created_at": stamp(cutoff)}
        new = {**origin(source=102, body=body), "created_at": stamp(cutoff + timedelta(seconds=1))}
        # All would be fresh, owner-authenticated under the proposed broad parser.
        self.assertTrue(all(q.fresh_request(row, now) for row in (old, equal, new)))
        with patch.dict(os.environ, {"DEEPSEEK_MULTILINE_ASK_AFTER": stamp(cutoff), "DEEPSEEK_ENABLED": "true"}), \
             patch.object(q, "records") as read, patch.object(q.gw, "offpeak_allowed") as offpeak, \
             patch.object(q.gw, "deepseek_complete") as model:
            for row in (old, equal):
                self.assertIsNone(q.gw.admission(webhook(row), q.gw.OWNER))
                self.assertIsNone(q.parsed(row))
                self.assertIsNone(q.issue_event(webhook(row), q.gw.OWNER, "fixture", "key"))
                # A stale matching receipt (or forged marker) must not resurrect it.
                self.assertIsNone(q.scheduled_once("fixture", "key", [row, queued(row)]))
            # Even with an eligible new ask, schedule alone cannot start a new origin.
            self.assertEqual(q.parsed(new), ("ask", "調査\n根拠🙂"))
            self.assertIsNone(q.scheduled_once("fixture", "key", [new]))
            read.assert_not_called()
            offpeak.assert_not_called()
            model.assert_not_called()

    def test_new_multiline_event_queue_and_drain_exactly_once(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        stamp = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        row = {**origin(body="/deepseek ask 調査\r\n確認"), "created_at": stamp(now - timedelta(minutes=1))}
        cutoff = stamp(now - timedelta(minutes=2))
        with patch.dict(os.environ, {"DEEPSEEK_MULTILINE_ASK_AFTER": cutoff, "DEEPSEEK_ENABLED": "true"}), \
             patch.object(q, "records", return_value=[row]), \
             patch.object(q.gw, "offpeak_allowed", return_value=False), \
             patch.object(q.gw, "deepseek_complete") as model:
            receipt = q.issue_event(webhook(row), q.gw.OWNER, "fixture", "key")
            self.assertTrue(receipt.startswith("<!-- dsq:v1 id=101 sha="))
            model.assert_not_called()
        with patch.dict(os.environ, {"DEEPSEEK_MULTILINE_ASK_AFTER": cutoff, "DEEPSEEK_ENABLED": "true"}), \
             patch.object(q.gw, "offpeak_allowed", return_value=True), \
             patch.object(q.gw, "admission_replay"), patch.object(q.gw, "publish") as publisher, \
             patch.object(q.gw, "deepseek_complete", return_value=("mock reply", {})) as model:
            rows = [row, bot(receipt)]
            # Normalized body includes exact inner CR/LF, not rewritten text.
            reply = q.scheduled_once("fixture", "key", rows)
            model.assert_called_once_with("調査\r\n確認", "key", review=False)
            publisher.assert_called_once()
            self.assertTrue(reply.startswith("<!-- dsd:v1 id=101 -->"))
            self.assertIsNone(q.scheduled_once("fixture", "key", rows + [bot(reply, source=801)]))
            model.assert_called_once()

    def test_legacy_queue_reservation_survives_unset_and_invalid_cutover(self):
        row = origin(body="/deepseek ask hello")
        for setting in ("", "invalid"):
            with patch.dict(os.environ, {"DEEPSEEK_MULTILINE_ASK_AFTER": setting, "DEEPSEEK_ENABLED": "true"}), \
                 patch.object(q.gw, "offpeak_allowed", return_value=True), patch.object(q, "run_one") as run_one:
                q.scheduled_once("fixture", "key", [row, queued(row)])
                run_one.assert_called_once()

    def test_queue_on_peak(self):
        row = origin()
        with patch.object(q.gw, "offpeak_allowed", return_value=False), patch.object(q, "records", return_value=[row]):
            reply = q.issue_event(webhook(row), "kinoko34077", "t", "k")
        self.assertIn("dsq:v1 id=101", reply)
        self.assertIn("/deepseek cancel 101", reply)

    def test_cancel_pending(self):
        row = origin()
        rows = [row, queued(row)]
        event = webhook(origin(202, "/deepseek cancel 101"))
        with patch.object(q, "records", return_value=rows):
            reply = q.issue_event(event, "kinoko34077", "t", "k")
        self.assertIn("dsc:v1 id=101", reply)
        self.assertEqual(q.state(rows + [bot(reply)], 101)[0], "cancelled")

    def test_cancel_is_owner_only(self):
        event = webhook(origin(202, "/deepseek cancel 101"))
        event["comment"]["user"]["id"] = 10
        self.assertIsNone(q.cancellation_target(event, "kinoko34077"))

    def test_started_cannot_cancel(self):
        row = origin()
        reply = q.cancel_reply(101, [row, queued(row), bot("### DeepSeek実行受付\n\nGitHub comment #101")])
        self.assertIn("取り下げ不可", reply)
        self.assertNotIn("dsc:v1", reply)

    def test_duplicate_queue_refused(self):
        row = origin()
        self.assertIn("重複", q.queue_reply(row, [row, queued(row)]))

    def test_edited_request_not_executed(self):
        row = origin(body="/deepseek ask edited")
        previous = origin(body="/deepseek ask previous")
        reply = q.run_one(row, "token", "key", [row, queued(previous)])
        self.assertIn("依頼無効", reply)


    def test_cancelled_queue_not_drained(self):
        row = origin()
        rows = [row, queued(row), bot("<!-- dsc:v1 id=101 -->")]
        with patch.object(q.gw, "offpeak_allowed", return_value=True), patch.object(q, "run_one") as runner:
            self.assertIsNone(q.scheduled_once("t", "k", rows))
            runner.assert_not_called()

    def test_paused_queue_not_drained(self):
        row = origin()
        with patch.dict(os.environ, {"DEEPSEEK_ENABLED": "false"}), patch.object(q, "run_one") as runner:
            self.assertIsNone(q.scheduled_once("t", "k", [row, queued(row)]))
            runner.assert_not_called()

    def test_peak_schedule_not_executed(self):
        row = origin()
        with patch.object(q.gw, "offpeak_allowed", return_value=False), patch.object(q, "run_one") as runner:
            self.assertIsNone(q.scheduled_once("t", "k", [row, queued(row)]))
            runner.assert_not_called()

    def test_offpeak_drains_one_queue_without_real_network(self):
        row = origin()
        rows = [row, queued(row)]
        with patch.dict(os.environ, {"DEEPSEEK_ENABLED": "true"}), \
             patch.object(q.gw, "offpeak_allowed", return_value=True), \
             patch.object(q.gw, "admission_replay"), \
             patch.object(q.gw, "deepseek_complete", return_value=("mock answer", {"total_tokens": 4})) as model, \
             patch.object(q.gw, "publish") as publisher:
            reply = q.scheduled_once("t", "k", rows)
        self.assertIn("mock answer", reply)
        self.assertIn("dsd:v1 id=101", reply)
        self.assertEqual(model.call_count, 1)
        publisher.assert_called_once()

    def test_success_projection_distinct_from_one_use_terminal(self):
        row = origin()
        row["updated_at"] = row["created_at"]
        stamp = row["created_at"]
        def receipt(body, source):
            return {"id": source, "body": body, "created_at": stamp,
                    "updated_at": stamp,
                    "user": {"id": 41898282, "login": "github-actions[bot]"}}
        started = receipt("### DeepSeek実行受付\n\nGitHub comment #101", 801)
        with patch.object(q.gw, "offpeak_allowed", return_value=True), \
             patch.object(q.gw, "admission_replay"), \
             patch.object(q.gw, "policy_check"), \
             patch.object(q.gw, "deepseek_complete", return_value=("real answer", {"total_tokens": 4})), \
             patch.object(q.gw, "publish"):
            reply = q.run_one(row, "t", "k", [row])
        finished = receipt(reply, 802)
        self.assertEqual(q.state([row, started, finished], 101)[0], "finished")
        self.assertEqual(q.successful_completion([row, started, finished], 101), (101, 802))
        self.assertEqual(q.successful_completion([finished, row, started], 101), (101, 802))
        self.assertIsNone(q.successful_completion([row, started, finished, finished], 101))
        self.assertIsNone(q.successful_completion([row, started, finished, {**finished, "id": 803}], 101))
        self.assertIsNone(q.successful_completion([row, finished], 101))
        self.assertIsNone(q.successful_completion([row, started], 101))
        self.assertIsNone(q.successful_completion([row, started, finished], 202))
        self.assertIsNone(q.successful_completion([row, started, started, finished], 101))
        self.assertIsNone(q.successful_completion([row, started, None, finished], 101))
        self.assertIsNone(q.successful_completion([row, started, {**finished, "user": {"id": 999, "login": "github-actions[bot]"}}], 101))
        self.assertIsNone(q.successful_completion([row, started, {**finished, "updated_at": "edited"}], 101))
        changed = {**row, "body": "/deepseek ask changed"}
        self.assertIsNone(q.successful_completion([changed, started, finished], 101))
        marker = reply.splitlines()[1]
        for body in (
            "<!-- dsd:v1 id=101 -->\n### DeepSeek応答（参考情報）\n\n" + marker,
            "<!-- dsd:v1 id=101 -->\n### DeepSeek実行失敗\n\n" + marker,
            "<!-- dsd:v1 id=101 -->\n" + marker + "\n" + marker + "\n### DeepSeek応答（参考情報）",
            reply.replace(marker, marker.replace("success", "unknown")),
            reply.replace(marker, marker.replace(q.digest(row), "0" * 64)),
            reply.replace("### DeepSeek応答（参考情報）", "### DeepSeek依頼無効"),
        ):
            with self.subTest(body=body):
                terminal = receipt(body, 802)
                self.assertEqual(q.state([row, started, terminal], 101)[0], "finished")
                self.assertIsNone(q.successful_completion([row, started, terminal], 101))
        for malformed in (
            "<!-- dsq:v1 id=202 sha=bad -->",
            "<!-- dsd:v1 id=202 --> trailing",
            "### DeepSeek実行受付\n\nGitHub comment #202 trailing",
        ):
            with self.subTest(unrelated_malformed=malformed):
                other = receipt(malformed, 803)
                self.assertEqual(q.successful_completion([row, started, finished, other], 101), (101, 802))
                # Existing admission semantics intentionally remain strict.
                with self.assertRaises(q.gw.Refused):
                    q.state([row, started, finished, other], 101)
                same = receipt(malformed.replace("202", "101"), 803)
                self.assertIsNone(q.successful_completion([row, started, finished, same], 101))
        for malformed in ("<!-- dsd:v1 id=202oops -->", "<!-- dsq:v1 id=unknown sha=bad -->",
                          "### DeepSeek実行受付\n\nGitHub comment #202oops"):
            self.assertIsNone(q.successful_completion([row, started, finished, receipt(malformed, 803)], 101))
        cancelled = receipt("<!-- dsc:v1 id=101 -->", 803)
        self.assertIsNone(q.successful_completion([row, started, finished, cancelled], 101))

    def test_verified_nonsuccess_terminal_requires_exact_source_and_phase(self):
        row = origin()
        row["updated_at"] = stamp = row["created_at"]
        def receipt(body, ident):
            return {"id": ident, "body": body, "created_at": stamp,
                    "updated_at": stamp,
                    "user": {"id": 41898282, "login": "github-actions[bot]"}}
        started = receipt("### DeepSeek実行受付\n\nGitHub comment #101", 801)
        with patch.object(q.gw, "offpeak_allowed", return_value=True), \
             patch.object(q.gw, "policy_check"), patch.object(q.gw, "admission_replay"), \
             patch.object(q.gw, "deepseek_complete", side_effect=q.gw.Refused("offline fixture")), \
             patch.object(q.gw, "publish") as pub:
            reply = q.run_one(row, "t", "k", [row])
        pub.assert_called_once()
        failed = receipt(reply, 802)
        rows = [row, started, failed]
        self.assertEqual(q.verified_terminal(rows, 101), (101, 802, "failed"))
        self.assertIsNone(q.successful_completion(rows, 101))
        self.assertIsNone(q.verified_terminal([row, failed], 101))
        self.assertIsNone(q.verified_terminal([row, started], 101))
        for wrong in ({**failed, "id": 800}, {**failed, "updated_at": "edited"},
                      {**failed, "user": {"id": 999, "login": "github-actions[bot]"}},
                      {**failed, "body": reply.replace(q.digest(row), "0"*64)},
                      {**failed, "body": reply.replace("### DeepSeek実行失敗", "### DeepSeek依頼期限切れ")},
                      {**failed, "body": "<!-- dsd:v1 id=101 -->\n### DeepSeek実行失敗\n\n" + reply.splitlines()[1]}):
            self.assertIsNone(q.verified_terminal([row, started, wrong], 101))
        self.assertIsNone(q.verified_terminal(rows + [failed], 101))

    def test_verified_cancellation_and_prestart_terminals(self):
        row = origin()
        row["updated_at"] = stamp = row["created_at"]
        def receipt(body, ident):
            return {"id": ident, "body": body, "created_at": stamp,
                    "updated_at": stamp,
                    "user": {"id": 41898282, "login": "github-actions[bot]"}}
        cancel = origin(202, "/deepseek cancel 101")
        queued_row = receipt(queued(row)["body"], 700)
        started = receipt("### DeepSeek実行受付\n\nGitHub comment #101", 801)
        pending = [row, queued_row, cancel]
        self.assertIsNone(q.verified_terminal(pending, 101))
        cancelled = receipt(q.cancel_reply(101, pending), 802)
        self.assertEqual(q.verified_terminal(pending + [cancelled], 101), (101, 802, "cancelled"))
        self.assertIsNone(q.successful_completion(pending + [cancelled], 101))
        self.assertIsNone(q.verified_terminal(pending + [started, cancelled], 101))
        self.assertIsNone(q.verified_terminal(pending + [{**cancelled, "body": "<!-- dsc:v1 id=101 -->"}], 101))
        with patch.object(q, "fresh_request", return_value=False), patch.object(q.gw, "publish") as pub:
            expired = receipt(q.run_one(row, "t", "k", [row]), 803)
        pub.assert_not_called()
        self.assertEqual(q.verified_terminal([row, expired], 101), (101, 803, "expired"))
        self.assertIsNone(q.verified_terminal([row, started, expired], 101))
        self.assertIsNone(q.verified_terminal([row, expired, cancelled], 101))
        self.assertIsNone(q.verified_terminal([row, expired, {**queued_row, "id": 804}], 101))

    def test_review_success_only_after_exact_head_recheck(self):
        ref = "kinoko34077/devflow#17"
        head = "a" * 40
        row = origin(body="/deepseek review " + ref)
        row["updated_at"] = stamp = row["created_at"]
        def receipt(body, source):
            return {"id": source, "body": body, "created_at": stamp,
                    "updated_at": stamp,
                    "user": {"id": 41898282, "login": "github-actions[bot]"}}
        started = receipt("### DeepSeek実行受付\n\nGitHub comment #101", 801)
        for current in (True, False):
            with self.subTest(current=current), \
                 patch.object(q.gw, "offpeak_allowed", return_value=True), \
                 patch.object(q.gw, "policy_check"), patch.object(q.gw, "admission_replay"), \
                 patch.object(q.gw, "review_prompt", return_value=("prompt", head, ref)), \
                 patch.object(q.gw, "still_current", side_effect=[True, current]), \
                 patch.object(q.gw, "deepseek_complete", return_value=("answer", {"total_tokens": 4})), \
                 patch.object(q.gw, "publish"):
                reply = q.run_one(row, "t", "k", [row])
                final = receipt(reply, 802)
                self.assertEqual(q.successful_completion([row, started, final], 101),
                                 (101, 802) if current else None)
                self.assertEqual(q.state([row, started, final], 101)[0], "finished")

    def test_full_long_reply_keeps_receipt_and_never_replays(self):
        row = origin()
        rows = [row, queued(row)]
        answer = "長" * q.gw.MAX_OUTPUT
        with patch.dict(os.environ, {"DEEPSEEK_ENABLED": "true"}), \
             patch.object(q.gw, "offpeak_allowed", return_value=True), \
             patch.object(q.gw, "admission_replay"), \
             patch.object(q.gw, "deepseek_complete", return_value=(answer, {"completion_tokens": 8192})) as model, \
             patch.object(q.gw, "request_json") as transport:
            reply = q.scheduled_once("fixture", "key", rows)
            self.assertTrue(reply.startswith("<!-- dsd:v1 id=101 -->"))
            self.assertIn(answer, reply)
            q.gw.publish(reply, "fixture")
            self.assertEqual(transport.call_args.kwargs["data"]["body"], reply)
            self.assertIsNone(q.scheduled_once("fixture", "key", rows + [bot(reply, source=801)]))
            model.assert_called_once()

    def test_length_partial_is_terminal_reference_and_never_replayed(self):
        row = origin()
        rows = [row, queued(row)]
        err = q.gw.IncompleteModelOutput("length", {"completion_tokens":600}, "partial")
        with patch.dict(os.environ, {"DEEPSEEK_ENABLED":"true"}), \
             patch.object(q.gw, "offpeak_allowed", return_value=True), \
             patch.object(q.gw, "admission_replay"), \
             patch.object(q.gw, "deepseek_complete", side_effect=err) as model, \
             patch.object(q.gw, "publish") as publisher:
            reply = q.scheduled_once("t","k",rows)
            self.assertIn("dsd:v1 id=101",reply)
            self.assertIn("部分応答（未完了",reply)
            self.assertIn("finish_reason=length",reply)
            self.assertNotIn("dsd-completion:v1",reply)
            self.assertIn("completion_tokens",reply)
            self.assertNotIn("### DeepSeek応答（参考情報）",reply)
            self.assertIsNone(q.scheduled_once("t","k",rows + [bot(reply, source=801)]))
            model.assert_called_once()
            publisher.assert_called_once()

    def test_partial_review_rechecks_pinned_head_and_retains_context(self):
        ref = "kinoko34077/devflow#17"
        head = "a" * 40
        for current in (True, False, q.gw.Refused("unavailable")):
            with self.subTest(current=current):
                row = origin(body="/deepseek review " + ref)
                err = q.gw.IncompleteModelOutput("length", {"completion_tokens":1100}, "partial review text")
                args = {"side_effect":[True,current]}
                with patch.dict(os.environ, {"DEEPSEEK_ENABLED":"true"}), \
                     patch.object(q.gw, "offpeak_allowed", return_value=True), \
                     patch.object(q.gw, "admission_replay"), \
                     patch.object(q.gw, "review_prompt", return_value=("prompt",head,ref)), \
                     patch.object(q.gw, "deepseek_complete", side_effect=err) as model, \
                     patch.object(q.gw, "still_current", **args) as check, \
                     patch.object(q.gw, "publish"):
                    reply = q.run_one(row,"t","k",[row,queued(row)])
                    self.assertIn(head,reply)
                    self.assertIn(ref,reply)
                    self.assertIn("completion_tokens",reply)
                    self.assertEqual("partial review text" in reply,current is True)
                    self.assertIn("dsd:v1 id=101",reply)
                    self.assertEqual(check.call_count, 2)
                    check.assert_called_with(ref,head,"t")
                    model.assert_called_once()

    def test_review_changed_target_never_sends_model(self):
        ref = "kinoko34077/devflow#17"
        row = origin(body="/deepseek review " + ref)
        for outcome in (False, q.gw.Refused("unavailable")):
            args = {"side_effect":outcome} if isinstance(outcome, Exception) else {"return_value":outcome}
            with self.subTest(outcome=outcome), patch.object(q.gw,"offpeak_allowed",return_value=True), \
                 patch.object(q.gw,"admission_replay"), patch.object(q.gw,"publish") as publisher, \
                 patch.object(q.gw,"review_prompt",return_value=("prompt","a"*40,ref)), \
                 patch.object(q.gw,"still_current",**args), patch.object(q.gw,"deepseek_complete") as model:
                reply = q.run_one(row,"t","k",[row,queued(row)])
                self.assertIn("dsd:v1 id=101",reply)
                model.assert_not_called()
                publisher.assert_called_once()

    def test_started_request_never_replayed(self):
        row = origin()
        rows = [row, queued(row), bot("### DeepSeek実行受付\n\nGitHub comment #101")]
        with patch.object(q.gw, "offpeak_allowed", return_value=True), patch.object(q.gw, "deepseek_complete") as model:
            self.assertIsNone(q.scheduled_once("t", "k", rows))
            model.assert_not_called()

    def test_off_switch_rejects_new_request_but_preserves_old_queue(self):
        row = origin()
        with patch.dict(os.environ, {"DEEPSEEK_ENABLED": "false"}), patch.object(q, "records") as reader, \
             patch.object(q.gw, "deepseek_complete") as model:
            reply = q.issue_event(webhook(row), "kinoko34077", "t", "k")
            reader.assert_not_called()
        self.assertIn("停止中", reply)
        self.assertNotIn("dsq:v1", reply)
        model.assert_not_called()

    def test_missing_key_rejects_new_request(self):
        row = origin()
        with patch.dict(os.environ, {"DEEPSEEK_ENABLED": "true"}), patch.object(q, "records") as reader, \
             patch.object(q.gw, "deepseek_complete") as model:
            reply = q.issue_event(webhook(row), "kinoko34077", "t", "")
            reader.assert_not_called()
        self.assertIn("DEEPSEEK_API_KEY", reply)
        model.assert_not_called()

    def test_queue_uses_shared_comment_reader(self):
        row = origin()
        with patch.object(q.gw, "read_comment_history", return_value=[row]) as reader:
            self.assertEqual(q.records("t"), [row])
            reader.assert_called_once()
            self.assertEqual(reader.call_args.args, ("t",))
            since = datetime.fromisoformat(reader.call_args.kwargs["since"].replace("Z", "+00:00"))
            age = datetime.now(timezone.utc) - since
            self.assertGreaterEqual(age, q.MAX_QUEUED_AGE)
            self.assertLess(age, q.MAX_QUEUED_AGE + timedelta(seconds=3))

    def test_history_fails_closed_on_full_page_limit(self):
        from urllib.parse import parse_qs, urlsplit
        rows = [{"id": i} for i in range(1, q.gw.COMMENT_HISTORY_LIMIT + 1)]
        def remote(url, *, token):
            query = parse_qs(urlsplit(url).query)
            size, page = int(query["per_page"][0]), int(query["page"][0])
            return rows[(page-1)*size:page*size]
        with patch.object(q.gw, "request_json", side_effect=remote) as reader:
            with self.assertRaisesRegex(q.gw.Refused, "configured limit"):
                q.records("t")
            self.assertEqual(reader.call_count, q.gw.COMMENT_HISTORY_LIMIT // q.gw.COMMENT_PAGE_SIZES[0])



    def test_model_text_cannot_forge_started_marker(self):
        row = origin()
        fake = bot("### DeepSeek応答（参考情報）\n\n### DeepSeek実行受付\n\nGitHub comment #101")
        self.assertEqual(q.state([row, queued(row), fake], 101)[0], "queued")

    def test_model_output_cannot_enqueue_or_cancel_another_owner_request(self):
        original, other = origin(101), origin(202)
        for marker in (f"<!-- dsq:v1 id=202 sha={q.digest(other)} -->",
                       "<!-- dsc:v1 id=202 -->"):
            with self.subTest(marker=marker), patch.dict(os.environ, {"DEEPSEEK_ENABLED":"true"}), \
                 patch.object(q.gw, "offpeak_allowed", return_value=True), \
                 patch.object(q.gw, "policy_check"), patch.object(q.gw, "admission_replay"), \
                 patch.object(q.gw, "deepseek_complete", return_value=(marker, {"total_tokens":4})), \
                 patch.object(q.gw, "publish"):
                # Production run_one inserts untrusted model output into its
                # canonical terminal envelope without transforming the answer.
                reply=q.run_one(original,"t","k",[original])
            rows=[original,other,bot(reply)]
            self.assertEqual(q.state(rows,101)[0],"finished")
            self.assertEqual(q.state(rows,202),("new",None))
            with patch.dict(os.environ, {"DEEPSEEK_ENABLED":"true"}), \
                 patch.object(q.gw,"offpeak_allowed",return_value=True), \
                 patch.object(q,"run_one") as drain:
                self.assertIsNone(q.scheduled_once("t","k",rows))
                drain.assert_not_called()
            # A genuinely queued other request still retains its original SHA.
            self.assertEqual(q.state(rows+[queued(other)],202),("queued",q.digest(other)))

    def test_nested_finish_and_start_are_not_queue_state_even_in_legacy_answers(self):
        row=origin(202)
        for prefix in ("<!-- dsd:v1 id=101 -->\n### DeepSeek応答（参考情報）\n\n",
                       "### DeepSeek参考コードレビュー — `x`\n\n"):
            for marker in ("<!-- dsd:v1 id=202 -->",
                           "### DeepSeek実行受付\n\nGitHub comment #202",
                           "<!-- dsc:v1 id=202 -->"):
                with self.subTest(prefix=prefix,marker=marker):
                    rows=[row,queued(row),bot(prefix+marker)]
                    self.assertEqual(q.state(rows,202),("queued",q.digest(row)))

    def test_normal_markers_preserve_original_precedence_and_replay(self):
        row=origin()
        qrow=queued(row)
        cancelled=bot("<!-- dsc:v1 id=101 -->\n### DeepSeek取り下げ完了")
        started=bot("### DeepSeek実行受付\n\nGitHub comment #101\n\nこの依頼は再実行しません。")
        finished=bot("<!-- dsd:v1 id=101 -->\n### DeepSeek実行失敗")
        for items,expected in (([qrow],"queued"),([cancelled,qrow],"cancelled"),
                               ([started,qrow,cancelled],"started"),
                               ([finished,cancelled,qrow,started],"finished")):
            for ordered in (items,list(reversed(items))):
                with self.subTest(expected=expected,ordered=ordered):
                    self.assertEqual(q.state([row]+ordered,101),(expected,q.digest(row)))
        # A marker authored by the owner is not a bot receipt.
        self.assertEqual(q.state([row,origin(900,finished["body"])],101),("new",None))

    def test_malformed_generated_header_holds_not_reclassifies(self):
        row=origin()
        for malformed in ("<!-- dsq:v1 id=101 sha=bad -->",
                          "<!-- dsc:v1 id=101 --> trailing",
                          "### DeepSeek実行受付\n\nGitHub comment #101oops"):
            with self.subTest(malformed=malformed), self.assertRaises(q.gw.Refused):
                q.state([row,bot(malformed)],101)

    def test_invalid_bot_body_holds_but_empty_text_is_not_marker(self):
        row=origin()
        missing=bot("")
        del missing["body"]
        for malformed in (missing, *(bot(value) for value in (None,False,0,[],{}))):
            with self.subTest(malformed=malformed), self.assertRaisesRegex(q.gw.Refused,"invalid queue marker"):
                q.state([row,malformed],101)
        self.assertEqual(q.state([row,bot("")],101),("new",None))

    def test_stale_request_expires_without_model_call(self):
        row = origin()
        row["created_at"] = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
        rows = [row, queued(row)]
        with patch.object(q.gw, "deepseek_complete") as model:
            reply = q.run_one(row, "t", "k", rows)
        self.assertIn("期限切れ", reply)
        model.assert_not_called()

    def test_old_event_rejected_before_history_and_pricing(self):
        row = origin()
        row["created_at"] = (datetime.now(timezone.utc) - timedelta(days=4)).isoformat()
        with patch.object(q, "records") as reader, patch.object(q.gw, "offpeak_allowed") as timing:
            reply = q.issue_event(webhook(row), "kinoko34077", "t", "k")
        self.assertIn("期限切れ", reply)
        reader.assert_not_called()
        timing.assert_not_called()

    def test_delayed_event_refuses_changed_or_deleted_origin(self):
        row = origin()
        for rows in ([], [{**row, "body": "/deepseek ask changed"}],
                     [{**row, "created_at": "2020-01-01T00:00:00Z"}]):
            with self.subTest(rows=rows), patch.object(q, "records", return_value=rows), \
                 patch.object(q.gw, "offpeak_allowed") as timing, patch.object(q.gw, "publish") as publisher:
                reply = q.issue_event(webhook(row), "kinoko34077", "t", "k")
                self.assertIn("依頼無効", reply)
                timing.assert_not_called()
                publisher.assert_not_called()

    def test_scheduled_scan_parses_each_receipt_once(self):
        requests = [origin(101), origin(102), origin(103)]
        receipts = [bot("<!-- dsd:v1 id=101 -->"),
                    bot("### DeepSeek実行受付\n\nGitHub comment #102\n\n"),
                    bot("<!-- dsc:v1 id=103 -->")]
        rows = requests + receipts
        with patch.dict(os.environ, {"DEEPSEEK_ENABLED": "true"}), \
             patch.object(q.gw, "receipt_envelope", wraps=q.gw.receipt_envelope) as parse, \
             patch.object(q.gw, "offpeak_allowed") as timing, \
             patch.object(q, "run_one") as run:
            self.assertIsNone(q.scheduled_once("t", "k", rows))
            self.assertEqual(parse.call_count, len(receipts))
            timing.assert_not_called()
            run.assert_not_called()

    def test_scheduled_index_strict_and_selects_first_eligible(self):
        first, second, later = origin(101), origin(102), origin(103)
        rows = [later, first, second, queued(later), queued(second),
                queued(first), bot("<!-- dsd:v1 id=101 -->")]
        with patch.dict(os.environ, {"DEEPSEEK_ENABLED": "true"}), \
             patch.object(q.gw, "offpeak_allowed", return_value=True), \
             patch.object(q, "run_one", return_value="selected") as run:
            self.assertEqual(q.scheduled_once("t", "k", rows), "selected")
            run.assert_called_once_with(second, "t", "k", rows)
            run.reset_mock()
            with self.assertRaises(q.gw.Refused):
                q.scheduled_once("t", "k", rows + [bot("<!-- dsd:v1 id=999 invalid -->")])
            run.assert_not_called()

    def test_empty_or_expired_queue_skips_pricing(self):
        row = origin()
        row["created_at"] = (datetime.now(timezone.utc) - timedelta(days=4)).isoformat()
        for rows in ([], [row, queued(row)]):
            with patch.object(q.gw, "offpeak_allowed") as timing:
                self.assertIsNone(q.scheduled_once("t", "k", rows))
                timing.assert_not_called()

    def test_expiry_during_preparation_never_reserves(self):
        row = origin()
        with patch.object(q, "fresh_request", side_effect=[True, False]), \
             patch.object(q.gw, "offpeak_allowed", return_value=True), \
             patch.object(q.gw, "admission_replay"), patch.object(q.gw, "publish") as publisher, \
             patch.object(q.gw, "deepseek_complete") as model:
            reply = q.run_one(row, "t", "k", [row])
        self.assertIn("期限切れ", reply)
        publisher.assert_not_called()
        model.assert_not_called()

    def test_rolling_window_includes_exact_expiry_boundary(self):
        now = datetime(2026,12,6,12,0,0,123456,tzinfo=timezone.utc)
        with patch.object(q, "datetime") as clock, patch.object(q.gw, "read_comment_history", return_value=[]) as reader:
            clock.now.return_value = now
            q.records("t")
        self.assertEqual(reader.call_args.kwargs["since"], "2026-12-03T11:59:59Z")
        row = origin()
        row["created_at"] = (now - q.MAX_QUEUED_AGE).isoformat()
        self.assertTrue(q.fresh_request(row, now))
        self.assertFalse(q.fresh_request(row, now + timedelta(microseconds=1)))

    def test_expired_origin_cannot_queue_or_cancel(self):
        row = origin()
        row["created_at"] = (datetime.now(timezone.utc)-timedelta(days=4)).isoformat()
        self.assertIn("期限切れ", q.queue_reply(row, [row]))
        self.assertIn("期限切れ", q.cancel_reply(row["id"], [row, queued(row)]))

    def test_expired_pending_does_not_fill_capacity(self):
        old = [origin(i+200) for i in range(100)]
        for row in old:
            row["created_at"] = (datetime.now(timezone.utc)-timedelta(days=4)).isoformat()
        row = origin()
        rows = [row] + old + [queued(x) for x in old]
        self.assertIn("dsq:v1 id=101", q.queue_reply(row, rows))

    def test_unknown_creation_time_is_not_executed(self):
        row = origin()
        row.pop("created_at")
        self.assertFalse(q.fresh_request(row))


if __name__ == "__main__":
    unittest.main()
