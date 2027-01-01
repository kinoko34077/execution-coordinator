"""No-network tests for DeepSeek Issue gateway and paid-request admission."""
import os
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from scripts import deepseek_issue_gateway as gw
from kinotch_time_policy.calendar import HolidayCalendar
from kinotch_time_policy.deepseek_pricing import DeepSeekPricingCalendar
from kinotch_time_policy.evidence import _attach
from kinotch_time_policy.runtime import DeepSeekTimePolicy


def event(command="/deepseek status", actor="kinoko34077"):
    return {
        "action": "created",
        "issue": {"number": 162, "user": {"id": 79015263}},
        "comment": {"id": 42, "body": command, "created_at": datetime.now(timezone.utc).isoformat(), "user": {"login": actor, "id": 79015263 if actor == "kinoko34077" else 0}},
        "sender": {"login": actor},
    }


class DeepSeekPolicyTests(unittest.TestCase):
    def check(self, instant):
        # Test-only authoritative observation, no public or paid transport.
        evidence = DeepSeekPricingCalendar(
            "https://api-docs.deepseek.com/quick_start/pricing/",
            instant-timedelta(days=1), instant+timedelta(days=1), holiday_terms_matched=True)
        _attach(evidence, "pricing-terms", evidence._evidence_key())
        class CurrentPrice:
            def refresh(self):
                return True
            def current(self):
                return evidence
        policy = DeepSeekTimePolicy(now=lambda: instant, pricing=CurrentPrice(),
                                    holidays=HolidayCalendar(now=lambda: instant))
        with patch.object(gw, "_TIME_POLICY", policy):
            return gw.offpeak_allowed()

    def clock(self, day, hour, minute=0):
        # 2026-11-02 is Monday in UTC.
        return datetime(2026, 11, 2 + day, hour, minute, tzinfo=timezone.utc)

    def test_peak_monday_utc(self):
        for hour, minute in [(0,45),(0,58),(1,0),(3,59),(5,45),(5,58),(6,0),(9,59)]:
            with self.subTest(hour=hour, minute=minute):
                self.assertFalse(self.check(self.clock(0,hour,minute)))

    def test_allowed_weekday_utc(self):
        for hour, minute in [(0,44),(4,0),(5,44),(10,0),(23,59)]:
            with self.subTest(hour=hour,minute=minute):
                self.assertTrue(self.check(self.clock(0,hour,minute)))

    def test_offpeak_weekends(self):
        self.assertTrue(self.check(self.clock(5,2)))
        self.assertTrue(self.check(self.clock(6,7)))

    def test_utc_conversion(self):
        self.assertFalse(self.check(self.clock(0,1).astimezone(timezone(timedelta(hours=9)))))
        self.assertTrue(self.check(self.clock(0,10).astimezone(timezone(timedelta(hours=9)))))

    def test_enabled_flag_default_controls(self):
        self.assertTrue(gw.gate_enabled("true"))
        self.assertTrue(gw.gate_enabled(" TRUE "))
        for flag in ("false","off","0","","unexpected"):
            self.assertFalse(gw.gate_enabled(flag))

    def test_disabled_gate_never_reaches_model(self):
        with patch.dict(os.environ, {"DEEPSEEK_ENABLED":"false"}), patch.object(gw, "request_json") as remote:
            with self.assertRaises(gw.Refused):
                gw.deepseek_complete("test", "fake-key", review=False)
            remote.assert_not_called()

    def test_peak_gate_never_reaches_model(self):
        with patch.dict(os.environ, {"DEEPSEEK_ENABLED":"true"}), patch.object(gw,"offpeak_allowed",return_value=False), patch.object(gw, "request_json") as remote:
            with self.assertRaises(gw.Refused):
                gw.deepseek_complete("test", "fake-key", review=False)
            remote.assert_not_called()

    def test_missing_secret_never_reaches_model(self):
        with patch.dict(os.environ, {"DEEPSEEK_ENABLED":"true"}), patch.object(gw,"offpeak_allowed",return_value=True), patch.object(gw,"require_prepaid_balance",return_value=("USD",Decimal("0.33"))), patch.object(gw._TIME_POLICY,"current_flash_cost_bound",return_value=("USD",Decimal("0.33"))), patch.object(gw, "request_json") as remote:
            with self.assertRaises(gw.Refused):
                gw.deepseek_complete("test", "", review=True)
            remote.assert_not_called()

    def test_valid_request_is_bounded_and_tools_disabled(self):
        response={"choices":[{"finish_reason":"stop","message":{"content":"done @mention"}}],"usage":{"total_tokens":12,"prompt_tokens":10,"completion_tokens":2}}
        with patch.dict(os.environ, {"DEEPSEEK_ENABLED":"true"}), patch.object(gw,"offpeak_allowed",return_value=True), patch.object(gw,"require_prepaid_balance",return_value=("USD",Decimal("0.33"))), patch.object(gw._TIME_POLICY,"current_flash_cost_bound",return_value=("USD",Decimal("0.33"))), patch.object(gw,"request_json",return_value=response) as remote:
            answer, usage = gw.deepseek_complete("test", "fake-key", review=False)
            self.assertIn("@\u200bmention",answer)
            self.assertEqual(usage["total_tokens"],12)
            payload=remote.call_args.kwargs["data"]
            self.assertEqual(payload["model"],"deepseek-flash")
            self.assertEqual(payload["reasoning_effort"],"none")
            self.assertNotIn("tools",payload)
            self.assertEqual(payload["max_tokens"],8192)

    def test_long_answer_retained_ask_and_review_without_low_token_cap(self):
        raw = ("長い回答 @" + "<!-- example -->") * 1800
        expected = raw.replace("@", "@\u200b").replace("<!--", "&lt;!--")
        self.assertGreater(len(expected), 18000)
        response = {"choices": [{"finish_reason": "stop", "message": {"content": raw}}]}
        for review in (False, True):
            with self.subTest(review=review), patch.object(gw, "policy_check"), patch.object(gw,"require_prepaid_balance",return_value=("USD",Decimal("0.33"))), patch.object(gw._TIME_POLICY,"current_flash_cost_bound",return_value=("USD",Decimal("0.33"))), patch.object(gw, "request_json", return_value=response) as remote:
                self.assertEqual(gw.deepseek_complete("test", "fixture", review=review)[0], expected)
                self.assertEqual(remote.call_args.kwargs["data"]["max_tokens"], 8192)

    def test_sanitized_length_and_publish_no_truncation(self):
        raw = "@" * (gw.MAX_OUTPUT // 2)
        self.assertEqual(len(gw.safe_model_text(raw)), gw.MAX_OUTPUT)
        self.assertIsNone(gw.safe_model_text(raw + "@"))
        body = "receipt\n" + "a" * gw.MAX_OUTPUT
        with patch.object(gw, "request_json") as remote:
            gw.publish(body, "fixture")
            remote.assert_called_once_with(gw.COMMENTS_URL, token="fixture", data={"body": body})
            remote.reset_mock()
            with self.assertRaises(gw.Refused):
                gw.publish("x" * (gw.COMMENT_BODY_LIMIT + 1), "fixture")
            remote.assert_not_called()

    def test_nonterminal_response_is_never_passed_off_as_review(self):
        with patch.dict(os.environ, {"DEEPSEEK_ENABLED":"true"}), patch.object(gw,"offpeak_allowed",return_value=True), patch.object(gw,"require_prepaid_balance",return_value=("USD",Decimal("0.33"))), patch.object(gw._TIME_POLICY,"current_flash_cost_bound",return_value=("USD",Decimal("0.33"))), patch.object(gw,"request_json",return_value={"choices":[{"finish_reason":"length","message":{"content":"partial"}}]}):
            with self.assertRaises(gw.Refused):
                gw.deepseek_complete("test", "fake-key", review=True)

    def test_incomplete_reasons_and_usage_are_preserved_without_exposing_filtered_content(self):
        for reason in ("length", "content_filter", "aborted", "insufficient_system_resource", "tool_calls", "malicious\n<!-- bad -->", None):
            with self.subTest(reason=reason):
                response={"choices":[{"finish_reason":reason,"message":{"content":"partial @example <!-- fake -->"}}],
                          "usage":{"completion_tokens":600,"total_tokens":999,"prompt_tokens":True,"extra":"secret"}}
                with patch.dict(os.environ, {"DEEPSEEK_ENABLED":"true"}), patch.object(gw,"offpeak_allowed",return_value=True), patch.object(gw,"require_prepaid_balance",return_value=("USD",Decimal("0.33"))), patch.object(gw._TIME_POLICY,"current_flash_cost_bound",return_value=("USD",Decimal("0.33"))), patch.object(gw,"request_json",return_value=response) as remote:
                    with self.assertRaises(gw.IncompleteModelOutput) as caught:
                        gw.deepseek_complete("test", "fake-key", review=False)
                detail=gw.failure_details(caught.exception)
                self.assertEqual(remote.call_count,1)
                self.assertIn("completion_tokens",detail)
                self.assertNotIn("secret",detail)
                self.assertNotIn("prompt_tokens",detail)
                self.assertNotIn("<!--",detail)
                self.assertNotIn("partial",str(caught.exception))
                if reason == "length":
                    self.assertIn("部分応答（未完了",detail)
                    self.assertIn("@\u200bexample",detail)
                else:
                    self.assertNotIn("partial",detail)
                if reason not in ("length","content_filter","aborted","insufficient_system_resource","tool_calls"):
                    self.assertIn("finish_reason=unknown",detail)


class PrepaidBalanceTests(unittest.TestCase):
    def test_actual_model_entry_reads_balance_once_then_post(self):
        response={"choices":[{"finish_reason":"stop","message":{"content":"done"}}]}
        balance={"is_available":True,"balance_infos":[{"currency":"USD","total_balance":"1.98"}]}
        with patch.object(gw,"policy_check") as gate, patch.object(gw._TIME_POLICY,"current_flash_cost_bound",return_value=("USD",Decimal("0.3244032"))) as bound, patch.object(gw,"request_json",side_effect=[balance,response]) as remote:
            self.assertEqual(gw.deepseek_complete("test","fixture",review=False)[0],"done")
        self.assertEqual(gate.call_count,2)
        self.assertEqual([c.args for c in bound.call_args_list],[(gw.MODEL_OUTPUT_TOKENS,),(gw.MODEL_OUTPUT_TOKENS,"USD")])
        self.assertEqual(remote.call_args_list[0].args,(gw.DEEPSEEK_BALANCE,))
        self.assertEqual(remote.call_args_list[0].kwargs,{"token":"fixture"})
        self.assertEqual(remote.call_args_list[1].args,(gw.DEEPSEEK,))
        self.assertEqual(remote.call_args_list[1].kwargs["data"]["max_tokens"],8192)

    def test_insufficient_unknown_or_ambiguous_balance_never_posts(self):
        valid={"currency":"USD","total_balance":"1.98"}
        for reply in (None, {}, {"is_available":False,"balance_infos":[valid]},
                      {"is_available":1,"balance_infos":[valid]},
                      {"is_available":True,"balance_infos":[{"currency":"USD","total_balance":"0.32"}]},
                      {"is_available":True,"balance_infos":[{"currency":"CNY","total_balance":"100.00"}]},
                      {"is_available":True,"balance_infos":[valid,valid]},
                      *({"is_available":True,"balance_infos":[{"currency":"USD","total_balance":value}]} for value in (None,"NaN","Infinity","-1","1e9",1.98))):
            with self.subTest(reply=reply), patch.object(gw,"policy_check"), patch.object(gw._TIME_POLICY,"current_flash_cost_bound",return_value=("USD",Decimal("0.3244032"))), patch.object(gw,"request_json",return_value=reply) as remote:
                with self.assertRaises(gw.Refused):
                    gw.deepseek_complete("test","fixture",review=False)
                remote.assert_called_once_with(gw.DEEPSEEK_BALANCE,token="fixture")

    def test_missing_cost_terms_or_balance_transport_failure_never_posts(self):
        balance={"is_available":True,"balance_infos":[{"currency":"USD","total_balance":"1.98"}]}
        with patch.object(gw,"policy_check"), patch.object(gw._TIME_POLICY,"current_flash_cost_bound",return_value=None), patch.object(gw,"request_json",return_value=balance) as remote:
            with self.assertRaisesRegex(gw.Refused,"cost bound unavailable"):
                gw.deepseek_complete("test","fixture",review=False)
            remote.assert_called_once_with(gw.DEEPSEEK_BALANCE,token="fixture")
        with patch.object(gw,"policy_check"), patch.object(gw._TIME_POLICY,"current_flash_cost_bound",return_value=("USD",Decimal("0.3244032"))), patch.object(gw,"request_json",side_effect=gw.Refused("remote HTTP 402")) as remote:
            with self.assertRaisesRegex(gw.Refused,"HTTP 402"):
                gw.deepseek_complete("test","fixture",review=False)
            remote.assert_called_once_with(gw.DEEPSEEK_BALANCE,token="fixture")

    def test_timing_rechecked_after_balance_before_post(self):
        balance={"is_available":True,"balance_infos":[{"currency":"USD","total_balance":"1.98"}]}
        with patch.object(gw,"policy_check",side_effect=[None,gw.Refused("window closed")]), patch.object(gw._TIME_POLICY,"current_flash_cost_bound",return_value=("USD",Decimal("0.3244032"))), patch.object(gw,"request_json",return_value=balance) as remote:
            with self.assertRaisesRegex(gw.Refused,"window closed"):
                gw.deepseek_complete("test","fixture",review=False)
            remote.assert_called_once_with(gw.DEEPSEEK_BALANCE,token="fixture")

    def test_actual_balance_currency_selects_verified_alternate_only_when_needed(self):
        balance={"is_available":True,"balance_infos":[{"currency":"USD","total_balance":"1.98"}]}
        response={"choices":[{"finish_reason":"stop","message":{"content":"done"}}]}
        with patch.object(gw,"policy_check"), patch.object(gw._TIME_POLICY,"current_flash_cost_bound",side_effect=[("CNY",Decimal("2.2")),("USD",Decimal("0.33")),("USD",Decimal("0.33"))]) as cost, patch.object(gw,"request_json",side_effect=[balance,response]) as remote:
            self.assertEqual(gw.deepseek_complete("test","fixture",review=False)[0],"done")
        self.assertEqual(cost.call_args_list[1].args,(8192,"USD"))
        self.assertEqual(cost.call_args_list[1].kwargs,{"acquire_currency":True})
        self.assertEqual(cost.call_args_list[2].kwargs,{})
        self.assertEqual([c.args for c in remote.call_args_list],[(gw.DEEPSEEK_BALANCE,),(gw.DEEPSEEK,)])

    def test_price_evidence_change_after_balance_never_posts(self):
        balance={"is_available":True,"balance_infos":[{"currency":"USD","total_balance":"1.98"}]}
        with patch.object(gw,"policy_check"), patch.object(gw._TIME_POLICY,"current_flash_cost_bound",side_effect=[("USD",Decimal("0.33")),("USD",Decimal("0.34"))]), patch.object(gw,"request_json",return_value=balance) as remote:
            with self.assertRaisesRegex(gw.Refused,"cost bound changed"):
                gw.deepseek_complete("test","fixture",review=False)
            remote.assert_called_once_with(gw.DEEPSEEK_BALANCE,token="fixture")



class DeepSeekAdmissionTests(unittest.TestCase):
    def test_exact_comment_only(self):
        self.assertEqual(gw.admission(event(), "kinoko34077"), ("status", ""))
        self.assertEqual(gw.admission(event("/deepseek ask hello"),"kinoko34077"), ("ask", "hello"))
        self.assertEqual(gw.admission(event("/deepseek review kinoko34077/devflow#12"), "kinoko34077"), ("review","kinoko34077/devflow#12"))
        via_connector=event()
        via_connector["sender"]["login"]=gw.BOT
        self.assertEqual(gw.admission(via_connector,gw.BOT),("status",""))

    def test_reject_untrusted_and_invalid_scope(self):
        for text in ("bad", "/deepseek status extra","/deepseek ask","/deepseek review other/repo#1","/deepseek review kinoko34077/devflow#0","/deepseek ask abc\nmalicious"):
            with self.subTest(text=text):
                self.assertIsNone(gw.admission(event(text), "kinoko34077"))
        self.assertIsNone(gw.admission(event(actor="attacker"), "attacker"))
        self.assertIsNone(gw.admission(event(actor="kinoko34077"), "attacker"))

    def test_multiline_cutover_is_only_for_new_syntax(self):
        cutoff = "2026-12-28T14:00:00Z"
        old = "2026-12-28T13:59:59Z"
        new = "2026-12-28T14:00:01Z"
        text = "/deepseek ask x\ny"
        for setting in ("", "not-a-time", "2026-02-30T14:00:00Z", cutoff):
            with self.subTest(setting=setting), patch.dict(os.environ, {"DEEPSEEK_MULTILINE_ASK_AFTER": setting}):
                for stamp in (None, "", old, cutoff, "2026-12-28T14:00:01+00:00", "2026-12-32T14:00:01Z"):
                    self.assertIsNone(gw.parse_command(text, stamp))
                self.assertEqual(gw.parse_command(text, new), ("ask", "x\ny") if setting == cutoff else None)
                for body, value in (("  /deepseek status \n", ("status", "")),
                                    ("/deepseek review kinoko34077/devflow#1", ("review", "kinoko34077/devflow#1")),
                                    ("/deepseek ask /deepseek status", ("ask", "/deepseek status")),
                                    ("/deepseek ask x\u2028/deepseek status", ("ask", "x\u2028/deepseek status"))):
                    self.assertEqual(gw.parse_command(body, old), value)

    def test_multiline_payload_and_no_expansion_of_existing_caps(self):
        cutoff, new = "2026-12-28T14:00:00Z", "2026-12-28T14:00:01Z"
        with patch.dict(os.environ, {"DEEPSEEK_MULTILINE_ASK_AFTER": cutoff}):
            for prompt in ("one\n\ntwo", "分析\r\n確認🙂", "x\ry",
                           "x\ny\u2028z", "/deepseek status\nliteral text",
                           " \nfirst nonempty payload", "x\n" + "界" * (gw.MAX_INPUT - 2)):
                with self.subTest(prompt_length=len(prompt)):
                    self.assertEqual(gw.parse_command("/deepseek ask " + prompt, new), ("ask", prompt.strip()))
            for body in ("/deepseek ask\nno ASCII space", "/deepseek ask \n ",
                         "/deepseek ask x\n" + "界" * (gw.MAX_INPUT - 1),
                         "/deepseek ask x\n/deepseek status",
                         "/deepseek ask x\r  /deepseek cancel 123",
                         "/deepseek ask x\ny\u2028/deepseek status",
                         "/deepseek ask \n/deepseek review kinoko34077/devflow#1",
                         "/deepseek status\nextra", "/deepseek review \nkinoko34077/devflow#1"):
                self.assertIsNone(gw.parse_command(body, new))
            body = "/deepseek ask x\ny"
            padded = body + " " * (gw.MAX_INPUT + 100 - len(body))
            self.assertEqual(gw.parse_command(padded, new), ("ask", "x\ny"))
            self.assertIsNone(gw.parse_command(padded + " ", new))

    def test_wide_ask_envelope_only_after_exact_owner_cutover(self):
        cutoff, new = "2027-01-01T05:55:00Z", "2027-01-01T05:55:01Z"
        old = "2027-01-01T05:54:59Z"
        prefix = "/deepseek ask "
        prompt = "x" * (gw.MAX_INPUT + 1)
        with patch.object(gw, "ASK_WIDE_AFTER_UTC", cutoff), \
             patch.dict(os.environ, {"DEEPSEEK_MULTILINE_ASK_AFTER": "2026-12-28T14:00:00Z"}):
            for stamp in (None, "", old, cutoff, "2027-01-01T05:55:01+00:00"):
                self.assertIsNone(gw.parse_command(prefix + prompt, stamp))
                self.assertEqual(gw.parse_command(prefix + "short", stamp), ("ask", "short"))
            self.assertEqual(gw.parse_command(prefix + prompt, new), ("ask", prompt))
            self.assertIsNone(gw.parse_command("/deepseek status" + " " * gw.COMMENT_BODY_LIMIT, new))
            self.assertIsNone(gw.parse_command("/deepseek review kinoko34077/devflow#1" + " " * 6000, new))
            exact = "x" * (gw.REVIEW_INPUT_BUDGET - gw.REVIEW_PROTOCOL_RESERVE - len(prefix))
            self.assertEqual(gw.parse_command(prefix + exact, new), ("ask", exact))
            self.assertIsNone(gw.parse_command(prefix + exact + "x", new))
            # Raw UTF-8 bytes, not codepoints or stripped payload alone.
            budget = gw.REVIEW_INPUT_BUDGET - gw.REVIEW_PROTOCOL_RESERVE - len(prefix)
            wide = "界" * (budget // 3) + "a" * (budget % 3)
            self.assertEqual(gw.parse_command(prefix + wide, new), ("ask", wide))
            self.assertIsNone(gw.parse_command(prefix + wide + " ", new))
            self.assertIsNone(gw.parse_command(prefix + "\ud800", new))
            self.assertIsNone(gw.parse_command(prefix + prompt + "\n/deepseek status", new))
            self.assertEqual(gw.parse_command(prefix + prompt + "\ntext", new), ("ask", prompt + "\ntext"))
            with patch.dict(os.environ, {"DEEPSEEK_MULTILINE_ASK_AFTER": "2027-01-01T06:00:00Z"}):
                self.assertIsNone(gw.parse_command(prefix + prompt + "\ntext", new))
        for setting in ("", "bad", "2027-02-30T00:00:00Z"):
            with patch.object(gw, "ASK_WIDE_AFTER_UTC", setting):
                self.assertIsNone(gw.parse_command(prefix + prompt, new))

    def test_deployed_wide_cutover_matches_owner_approval(self):
        prefix = "/deepseek ask "
        text = "界" * 6485
        self.assertIsNone(gw.parse_command(prefix + text, "2027-01-01T06:03:48Z"))
        self.assertIsNone(gw.parse_command(prefix + text, "2027-01-01T06:03:49Z"))
        self.assertEqual(gw.parse_command(prefix + text, "2027-01-01T06:03:50Z"), ("ask", text))

    def test_no_key_status_reports_no_api_call(self):
        from kinotch_time_policy.deepseek_pricing import DeepSeekPricingDecision
        decision = DeepSeekPricingDecision(False, "deepseek_peak_pricing_blocked",
            datetime(2026,11,2,4,tzinfo=timezone.utc), None, None,
            datetime(2026,11,3,tzinfo=timezone.utc))
        with patch.dict(os.environ, {"DEEPSEEK_ENABLED":"false"}), \
             patch.object(gw,"request_json") as remote, \
             patch.object(gw._TIME_POLICY,"evaluate_start",return_value=decision) as evaluate:
            answer=gw.run(event(), "kinoko34077", "fake-github", "")
            self.assertIn("OFF", answer)
            self.assertIn("PEAK",answer)
            self.assertIn("未登録",answer)
            self.assertIn("deepseek_peak_pricing_blocked",answer)
            self.assertIn("2026-11-02T04:00:00+00:00",answer)
            evaluate.assert_called_once_with()
            remote.assert_not_called()

    def test_present_key_status_is_nonbillable_and_does_not_expose_key(self):
        from kinotch_time_policy.deepseek_pricing import DeepSeekPricingDecision
        decision = DeepSeekPricingDecision(False, "deepseek_pricing_calendar_unavailable",
                                          None, None, None, None)
        with patch.dict(os.environ, {"DEEPSEEK_ENABLED":"true"}), \
             patch.object(gw,"request_json") as remote, \
             patch.object(gw._TIME_POLICY,"evaluate_start",return_value=decision):
            answer = gw.run(event(), "kinoko34077", "fake-github", "fixture-secret")
            self.assertIn("登録検出",answer)
            self.assertIn("有効性未検証",answer)
            self.assertIn("deepseek_pricing_calendar_unavailable",answer)
            self.assertIn("不明",answer)
            self.assertNotIn("fixture-secret",answer)
            self.assertIn("未呼出し",answer)
            remote.assert_not_called()

    def test_no_model_call_without_enabled_gate(self):
        with patch.dict(os.environ, {"DEEPSEEK_ENABLED":"false"}),patch.object(gw,"request_json") as remote:
            with self.assertRaises(gw.Refused):
                gw.run(event("/deepseek ask hello"),"kinoko34077","fake-github","fake-deepseek")
            remote.assert_not_called()

    def test_legacy_partial_review_checks_same_head(self):
        ref="kinoko34077/devflow#17"
        head="a"*40
        for current in (True,False):
            with self.subTest(current=current), patch.dict(os.environ, {"DEEPSEEK_ENABLED":"true"}), \
                 patch.object(gw,"offpeak_allowed",return_value=True), \
                 patch.object(gw,"admission_replay"), \
                 patch.object(gw,"publish"), \
                 patch.object(gw,"review_prompt",return_value=("prompt",head,ref)), \
                 patch.object(gw,"deepseek_complete",side_effect=gw.IncompleteModelOutput("length",{},"partial review text")), \
                 patch.object(gw,"still_current",side_effect=[True,current]) as check:
                reply=gw.run(event("/deepseek review "+ref),"kinoko34077","fake-gh","fake-ds")
                self.assertIn(head,reply)
                self.assertEqual("partial review text" in reply,current)
                self.assertEqual(check.call_count, 2)
                check.assert_called_with(ref,head,"fake-gh")

    def test_still_current_checks_public_visibility_and_head(self):
        ref = "kinoko34077/devflow#17"
        head = "a"*40
        for values, allowed in (([{"private":True}], False),
                                ([{"private":False},{"state":"closed","head":{"sha":head}}], False),
                                ([{"private":False},{"state":"open","head":{"sha":"b"*40}}], False),
                                ([{"private":False},{"state":"open","head":{"sha":head}}], True)):
            with self.subTest(values=values), patch.object(gw,"request_json",side_effect=values):
                self.assertEqual(gw.still_current(ref,head,"fake-gh"),allowed)

    def test_legacy_review_rejects_changed_target_before_model(self):
        ref = "kinoko34077/devflow#17"
        head = "a"*40
        with patch.dict(os.environ, {"DEEPSEEK_ENABLED":"true"}), \
             patch.object(gw,"offpeak_allowed",return_value=True), \
             patch.object(gw,"admission_replay"), patch.object(gw,"publish"), \
             patch.object(gw,"review_prompt",return_value=("prompt",head,ref)), \
             patch.object(gw,"still_current",return_value=False), \
             patch.object(gw,"deepseek_complete") as model:
            with self.assertRaisesRegex(gw.Refused,"no model request"):
                gw.run(event("/deepseek review "+ref),"kinoko34077","fake-gh","fake-ds")
            model.assert_not_called()

    def test_review_public_only_and_head_pin(self):
        ref="kinoko34077/devflow#17"
        meta={"private":False}
        pr={"state":"open","head":{"sha":"a"*40},"changed_files":1}
        files=[{"filename":"one.py","patch":"@@ -0,0 +1 @@\n+safe","additions":1,"deletions":0}]
        with patch.object(gw,"request_json",side_effect=[meta,pr,files]):
            prompt,head,target=gw.review_prompt(ref,"fake-gh")
            self.assertEqual(head,"a"*40)
            self.assertEqual(target,ref)
            self.assertIn("one.py",prompt)
        with patch.object(gw,"request_json",return_value={"private":True}):
            with self.assertRaises(gw.Refused):
                gw.review_prompt(ref,"fake-gh")


    def test_review_accepts_realistic_large_single_file_and_more_than_15_files(self):
        files = [{"filename": f"src/{i}.py", "patch": "@@ -0,0 +1 @@\n+" + "x"*1800,
                  "additions": 1, "deletions": 0} for i in range(16)]
        files[0]["patch"] = "@@ -0,0 +1 @@\n+" + "x"*12000
        pr = {"state": "open", "head": {"sha": "a"*40}, "changed_files": len(files)}
        with patch.object(gw, "request_json", side_effect=[{"private": False}, pr, files]):
            prompt, _, _ = gw.review_prompt("kinoko34077/devflow#17", "fake-gh")
        self.assertGreater(len(prompt), 29047)
        self.assertIn(files[0]["patch"], prompt)
        self.assertIn("src/15.py", prompt)

    def test_review_exact_budget_includes_framing_and_separator(self):
        ref = "kinoko34077/devflow#17"
        pr = {"state": "open", "head": {"sha": "a"*40}, "changed_files": 2}
        files = [{"filename": name, "patch": "@@ -0,0 +1 @@\n+x",
                  "additions": 1, "deletions": 0} for name in ("one.py", "two.py")]
        def build():
            with patch.object(gw, "request_json",
                              side_effect=[{"private": False}, pr, files]):
                return gw.review_prompt(ref, "fake-gh")[0]
        baseline = build()
        remaining = 65536 - 1024 - len(baseline.encode("utf-8"))
        self.assertGreater(remaining, 0)
        files[1]["patch"] += "x" * remaining
        self.assertEqual(len(build().encode("utf-8")) + 1024, 65536)
        files[1]["patch"] += "x"
        with self.assertRaisesRegex(gw.Refused, "input budget exceeded"):
            build()

    def test_review_rejects_independent_coverage_defects(self):
        ref = "kinoko34077/devflow#17"
        pr = {"state": "open", "head": {"sha": "a"*40}, "changed_files": 2}
        row = {"filename": "one.py", "patch": "@@ -1 +1 @@\n-old\n+new",
               "additions": 1, "deletions": 1}
        second = dict(row, filename="two.py")
        for count, rows, reason in (
            (2, [row, row], "changed-file identity"),
            (1, [row, second], "changed-file coverage"),
            (2, [], "changed-file coverage"),
            (True, [row], "changed-file coverage"),
            (3001, [row], "changed-file coverage"),
            (2, [row, dict(second, deletions=2)], "patch incomplete"),
            (2, [row, dict(second, patch="-old\n+new")], "missing patch"),
        ):
            with self.subTest(count=count, reason=reason), patch.object(
                    gw, "request_json", side_effect=[
                        {"private": False}, dict(pr, changed_files=count), rows]):
                with self.assertRaisesRegex(gw.Refused, reason):
                    gw.review_prompt(ref, "fake-gh")

    def test_review_rejects_total_budget_or_incomplete_patch(self):
        ref = "kinoko34077/devflow#17"
        pr = {"state": "open", "head": {"sha": "a"*40}, "changed_files": 1}
        base = {"filename": "one.py", "patch": "@@ -0,0 +1 @@\n+safe",
                "additions": 1, "deletions": 0}
        for row, reason in (
            (dict(base, patch="@@ -0,0 +1 @@\n+" + "界"*22000), "input budget exceeded"),
            (dict(base, additions=2), "patch incomplete"),
            (dict(base, patch=None), "missing patch"),
        ):
            with self.subTest(reason=reason), patch.object(
                    gw, "request_json", side_effect=[{"private": False}, pr, [row]]):
                with self.assertRaisesRegex(gw.Refused, reason):
                    gw.review_prompt(ref, "fake-gh")

    def test_review_pages_shrink_at_same_offset_and_verify_coverage(self):
        ref = "kinoko34077/devflow#17"
        files = [{"filename": f"{i}.py", "patch": "@@ -0,0 +1 @@\n+x",
                  "additions": 1, "deletions": 0} for i in range(151)]
        pr = {"state": "open", "head": {"sha": "a"*40}, "changed_files": len(files)}
        calls = []
        def remote(url, *, token):
            if url.endswith("/repos/kinoko34077/devflow"):
                return {"private": False}
            if url.endswith("/pulls/17"):
                return pr
            query = parse_qs(urlsplit(url).query)
            size, page = int(query["per_page"][0]), int(query["page"][0])
            calls.append((size, page))
            if (size, page) == (100, 2):
                raise gw.ResponseTooLarge("remote response too large")
            return files[(page-1)*size:page*size]
        with patch.object(gw, "request_json", side_effect=remote):
            prompt, _, _ = gw.review_prompt(ref, "fake-gh")
        self.assertEqual(calls, [(100, 1), (100, 2), (50, 3), (50, 4)])
        for row in files:
            self.assertEqual(prompt.count("FILE " + row["filename"] + "\n"), 1)
        for rows in (files[:1], [files[0], files[0]]):
            with patch.object(gw, "request_json", side_effect=[{"private": False}, pr, rows]):
                with self.assertRaises(gw.Refused):
                    gw.review_prompt(ref, "fake-gh")

    def test_no_fixed_daily_limit_and_reuses_existing_history(self):
        history=[{"id":i+1,"user":{"login":"github-actions[bot]"},"body":"### DeepSeek実行受付\n\nGitHub comment #"+str(i+1)} for i in range(120)]
        # The formerly configured 20 attempts must not gate actual budget.
        with patch.dict(os.environ, {"DEEPSEEK_DAILY_LIMIT":"20"}), patch.object(gw,"read_comment_history") as read:
            gw.admission_replay("fake-gh",201,history=history)
            read.assert_not_called()
            with self.assertRaisesRegex(gw.Refused,"already answered"):
                gw.admission_replay("fake-gh",42,history=history)

    def test_duplicate_request_fails_before_model_call(self):
        history=[{"id":1,"user":{"login":"github-actions[bot]"},"body":"### DeepSeek実行受付\n\nGitHub comment #42"}]
        with patch.dict(os.environ, {"DEEPSEEK_DAILY_LIMIT":"20"}), patch.object(gw,"request_json",return_value=history):
            with self.assertRaisesRegex(gw.Refused,"already answered"):
                gw.admission_replay("fake-gh",42)

    def test_budget_ignores_model_body_replay_text_and_id_prefix_collision(self):
        history=[
            {"user":{"login":"github-actions[bot]"},"body":
                "### DeepSeek実行受付\n\nGitHub comment #420\n\nこの依頼は再実行しません。"},
            {"user":{"login":"github-actions[bot]"},"body":
                "<!-- dsd:v1 id=420 -->\n### DeepSeek応答（参考情報）\n\n"
                "GitHub comment #42\n### DeepSeek実行受付\n\nGitHub comment #42"},
            {"user":{"login":"github-actions[bot]"},"body":
                "### DeepSeek応答（参考情報）\n\n<!-- dsd:v1 id=42 -->\nGitHub comment #42"},
        ]
        with patch.dict(os.environ, {"DEEPSEEK_DAILY_LIMIT":"2"}), \
             patch.object(gw,"read_comment_history",return_value=history):
            gw.admission_replay("t",42) # one actual reservation, id 420 only
        for body in ("### DeepSeek実行受付\n\nGitHub comment #42",
                     "<!-- dsd:v1 id=42 -->\n### DeepSeek実行失敗"):
            receipt={"user":{"login":"github-actions[bot]"},"body":body}
            with self.subTest(body=body), \
                 patch.dict(os.environ, {"DEEPSEEK_DAILY_LIMIT":"20"}), \
                 patch.object(gw,"read_comment_history",return_value=history+[receipt]):
                with self.assertRaisesRegex(gw.Refused,"already answered"):
                    gw.admission_replay("t",42)

    def test_budget_does_not_count_terminal_or_queue_markers_as_reservations(self):
        history=[{"user":{"login":"github-actions[bot]"},"body":body} for body in
            ("<!-- dsq:v1 id=42 sha="+"0"*64+" -->\n### DeepSeek自動延期",
             "<!-- dsc:v1 id=51 -->\n### DeepSeek取り下げ完了",
             "<!-- dsd:v1 id=51 -->\n### DeepSeek実行失敗")]
        with patch.dict(os.environ, {"DEEPSEEK_DAILY_LIMIT":"1"}), \
             patch.object(gw,"read_comment_history",return_value=history):
            gw.admission_replay("t",42)

    def test_budget_malformed_reservation_fails_closed(self):
        history=[{"user":{"login":"github-actions[bot]"},"body":
                  "### DeepSeek実行受付\n\nGitHub comment #42oops"}]
        with patch.object(gw,"read_comment_history",return_value=history), \
             self.assertRaisesRegex(gw.Refused,"invalid stored reservation"):
            gw.admission_replay("t",42)

    def test_budget_invalid_bot_body_holds_but_empty_text_is_not_marker(self):
        base={"user":{"login":"github-actions[bot]"}}
        for fields in ({}, {"body":None}, {"body":False}, {"body":0}, {"body":[]}, {"body":{}}):
            with self.subTest(fields=fields), \
                 patch.object(gw,"read_comment_history",return_value=[{**base,**fields}]), \
                 self.assertRaisesRegex(gw.Refused,"invalid stored comment"):
                gw.admission_replay("t",42)
        with patch.object(gw,"read_comment_history",return_value=[{**base,"body":""}]):
            gw.admission_replay("t",42)

    def test_missing_comment_history_fails_closed(self):
        with patch.object(gw,"request_json",return_value=[{"user":{"login":"nobody"}}]*100):
            with self.assertRaises(gw.Refused):
                gw.admission_replay("fake-gh",42)

    def test_redirects_are_forbidden(self):
        self.assertIsNone(gw._NoCrossOriginRedirect().redirect_request(None,None,302,"redirect",{},"https://evil.example/path"))

    def test_issue_owner_id_enforced_even_if_bot_is_the_actor(self):
        ev=event()
        ev["sender"]["login"]=gw.BOT
        ev["comment"]["user"]["id"]=0
        self.assertIsNone(gw.admission(ev,gw.BOT))



class CommentHistoryTests(unittest.TestCase):
    def test_byte_limit_shrinks_at_current_offset_without_skipping(self):
        history = [{"id": i} for i in range(1, 38)]
        calls = []
        def remote(url, *, token):
            query = parse_qs(urlsplit(url).query)
            size, page = int(query["per_page"][0]), int(query["page"][0])
            calls.append((size, page))
            if (size, page) == (20, 2):
                raise gw.ResponseTooLarge("remote response too large")
            return history[(page-1)*size:page*size]
        with patch.object(gw, "request_json", side_effect=remote):
            self.assertEqual(gw.read_comment_history("t"), history)
        self.assertEqual(calls, [(20,1),(20,2),(10,3),(10,4)])

    def test_transport_byte_boundary_raises_specific_get_refusal(self):
        from io import BytesIO
        for raw, expected in [(b"[]" + b" " * (gw.MAX_RESPONSE - 2), False),
                              (b"[]" + b" " * (gw.MAX_RESPONSE - 1), True)]:
            with self.subTest(oversized=expected), patch.object(gw._HTTP, "open", return_value=BytesIO(raw)):
                if expected:
                    with self.assertRaises(gw.ResponseTooLarge):
                        gw.request_json(gw.COMMENTS_URL, token="fixture")
                else:
                    self.assertEqual(gw.request_json(gw.COMMENTS_URL, token="fixture"), [])

    def test_long_transport_scoped_to_model_comment_post_and_fixed_history_page(self):
        from io import BytesIO
        raw = b"[]" + b" " * gw.MAX_RESPONSE
        cases = ((gw.DEEPSEEK, {}, True),
                 (gw.COMMENTS_URL, {}, True),
                 (gw.COMMENTS_URL + "?per_page=20&page=1", None, True),
                 (gw.COMMENTS_URL + "?per_page=10&page=2&since=2026-12-28T00:00:00Z", None, True),
                 (gw.COMMENTS_URL, None, False),
                 (gw.COMMENTS_URL + "?per_page=21&page=1", None, False),
                 (gw.COMMENTS_URL + "?per_page=20&page=1&other=x", None, False),
                 (gw.HUB + "/repos/kinoko34077/devflow", None, False))
        for url, data, allowed in cases:
            with self.subTest(url=url), patch.object(gw._HTTP, "open", return_value=BytesIO(raw)):
                if allowed:
                    self.assertEqual(gw.request_json(url, token="fixture", data=data), [])
                else:
                    with self.assertRaises(gw.ResponseTooLarge):
                        gw.request_json(url, token="fixture", data=data)

    def test_model_socket_idle_timeout_is_separate_from_metadata(self):
        from io import BytesIO
        for url, data, expected in (
            (gw.DEEPSEEK, {}, 600),
            (gw.COMMENTS_URL, {}, 35),
            (gw.COMMENTS_URL + "?per_page=20&page=1", None, 35),
        ):
            with self.subTest(url=url), patch.object(gw._HTTP, "open", return_value=BytesIO(b"\n\n[]")) as remote:
                self.assertEqual(gw.request_json(url, token="fixture", data=data), [])
                self.assertEqual(remote.call_args.kwargs["timeout"], expected)

    def test_long_response_bounds_remain_enforced(self):
        from io import BytesIO
        for url, data, limit in (
            (gw.DEEPSEEK, {}, gw.LONG_RESPONSE_LIMIT),
            (gw.COMMENTS_URL, {}, gw.LONG_RESPONSE_LIMIT),
            (gw.COMMENTS_URL + "?per_page=5&page=1", None, 5 * gw.LONG_RESPONSE_LIMIT),
        ):
            for delta in (0, 1):
                raw = b"[]" + b" " * (limit - 2 + delta)
                with self.subTest(url=url, delta=delta), patch.object(gw._HTTP, "open", return_value=BytesIO(raw)):
                    if delta:
                        with self.assertRaises(gw.ResponseTooLarge):
                            gw.request_json(url, token="fixture", data=data)
                    else:
                        self.assertEqual(gw.request_json(url, token="fixture", data=data), [])

    def test_many_long_escaped_history_rows_do_not_collapse_pagination(self):
        import json
        from io import BytesIO
        body = "😀" * gw.MAX_OUTPUT
        rows = [{"id": i + 1, "body": body if i % 4 == 0 else "", "user": {"login": "github-actions[bot]"}} for i in range(240)]
        calls = []
        def remote(request, *, timeout):
            query = parse_qs(urlsplit(request.full_url).query)
            size, page = int(query["per_page"][0]), int(query["page"][0])
            calls.append((size, page))
            return BytesIO(json.dumps(rows[(page-1)*size:page*size]).encode())
        with patch.object(gw._HTTP, "open", side_effect=remote):
            self.assertEqual(gw.read_comment_history("fixture"), rows)
        self.assertEqual(calls, [(20, i) for i in range(1, 14)])

    def test_consecutive_size_refusals_preserve_nonzero_offset(self):
        history = [{"id": i} for i in range(1, 24)]
        calls = []
        def remote(url, *, token):
            query = parse_qs(urlsplit(url).query)
            size, page = int(query["per_page"][0]), int(query["page"][0])
            offset = (page - 1) * size
            calls.append((size, page))
            if offset == 20 and size > 1:
                raise gw.ResponseTooLarge("remote response too large")
            return history[offset:offset+size]
        with patch.object(gw, "request_json", side_effect=remote):
            self.assertEqual(gw.read_comment_history("t"), history)
        self.assertEqual(calls, [(20,1),(20,2),(10,3),(5,5),(1,21),(1,22),(1,23),(1,24)])

    def test_size_refusal_at_singleton_still_fails_closed(self):
        with patch.object(gw, "request_json", side_effect=gw.ResponseTooLarge("remote response too large")) as remote:
            with self.assertRaises(gw.ResponseTooLarge):
                gw.read_comment_history("t")
            self.assertEqual(remote.call_count, len(gw.COMMENT_PAGE_SIZES))

    def test_duplicate_page_or_invalid_row_refused(self):
        first = [{"id": i} for i in range(1, 21)]
        for second in [[{"id":20}], [{"id":None}], [{"id":i} for i in range(21,42)]]:
            with self.subTest(second=second):
                with patch.object(gw, "request_json", side_effect=[first, second]):
                    with self.assertRaises(gw.Refused):
                        gw.read_comment_history("t")

    def test_non_size_failure_not_retried(self):
        with patch.object(gw, "request_json", side_effect=gw.Refused("remote request unavailable")) as remote:
            with self.assertRaises(gw.Refused):
                gw.read_comment_history("t")
            remote.assert_called_once()

    def test_total_rows_and_read_count_remain_bounded(self):
        page = [{"id": i} for i in range(1, 21)]
        with patch.object(gw, "COMMENT_HISTORY_LIMIT", 20), patch.object(gw, "request_json", return_value=page):
            with self.assertRaisesRegex(gw.Refused, "configured limit"):
                gw.read_comment_history("t")
        with patch.object(gw, "COMMENT_READ_LIMIT", 1), patch.object(gw, "request_json", return_value=page):
            with self.assertRaisesRegex(gw.Refused, "read budget"):
                gw.read_comment_history("t")

    def test_replay_checks_later_pages_even_above_100_comments(self):
        history = [{"id": i, "user":{"login":"nobody"}, "body":""} for i in range(1,122)]
        history[-1] = {"id":121, "user":{"login":"github-actions[bot]"},
                       "body":"### DeepSeek実行受付\n\nGitHub comment #42"}
        def remote(url, *, token):
            query = parse_qs(urlsplit(url).query)
            self.assertIn("since", query)
            size, page = int(query["per_page"][0]), int(query["page"][0])
            return history[(page-1)*size:page*size]
        with patch.dict(os.environ, {"DEEPSEEK_DAILY_LIMIT":"20"}), patch.object(gw, "request_json", side_effect=remote):
            with self.assertRaisesRegex(gw.Refused, "already answered"):
                gw.admission_replay("t",42)

if __name__ == "__main__":
    unittest.main()
