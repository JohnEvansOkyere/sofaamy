"""WhatsApp quote agent: coordinator rules, BMS hand-off and webhook, with the
Claude specialists replaced by fakes (no API calls, no cost).

    cd backend
    python -m unittest discover -s tests -p 'test_quote_agent.py'
"""
import hashlib
import hmac
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

TEST_DIR = tempfile.TemporaryDirectory(prefix="sofaamy-quote-agent-")
os.environ["SOFAAMY_DATABASE_URL"] = f"sqlite:///{TEST_DIR.name}/test.db"
# Simulation mode: nothing is really sent. Set to empty rather than removed:
# the app loads backend/.env on import, and load_dotenv never overrides a
# variable that is already set, so a real token there cannot leak into tests.
os.environ["WHATSAPP_TOKEN"] = ""
os.environ["WHATSAPP_PHONE_NUMBER_ID"] = ""
os.environ["WHATSAPP_APP_SECRET"] = "test-secret"

import anthropic
import httpx
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import main, models
from app.agent import catalog, coordinator, specialists as s, whatsapp

_NO_SEND = patch.object(whatsapp, "configured", lambda: False)


def setUpModule():
    _NO_SEND.start()
    coordinator.QUIET = 0  # no burst wait in tests (test_burst_waits_for_quiet sets its own)
    assert not whatsapp.configured()


def tearDownModule():
    _NO_SEND.stop()
    # Directory left for TemporaryDirectory to remove at exit: in a multi-file
    # run the shared engine may still be using it (see test_revision_integrity).
    main.engine.dispose()


def network_error():
    return anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.anthropic.com"))


def trace(name, result=None):
    return {"agent": name, "output": result.model_dump() if result is not None else {}}


def triage(intent="quote_request", needs_human=False, name="Ama", location="East Legon", questions=()):
    result = s.Triage(
        intent=intent, customer_questions=list(questions), customer_name=name, site_location=location,
        needs_human=needs_human, human_reason="needs a person" if needs_human else "",
        summary="wants a price")
    return lambda messages, guidance="": (result, trace("triage", result))


def item(pid="trialco-sliding-window", w=1500, h=1250, qty=2, confidence=0.95):
    return s.SpecItem(customer_words="sliding window", product_id=pid, width_mm=w,
                      height_mm=h, qty=qty, glass=None, colour=None,
                      unit_conversion="", assumptions=["Trialco system assumed"],
                      confidence=confidence)


def spec(items, questions=(), unsupported=()):
    return s.Spec(items=items, questions_for_customer=list(questions),
                  unsupported_requests=list(unsupported))


def passed(n):
    return s.Verification(checks=[s.ItemCheck(item_index=i, verdict="correct", problem="")
                                  for i in range(n)], missed_requests=[], overall="pass")


def missed(n, what):
    """The checker agrees with every item but says a catalogue item was left out."""
    return s.Verification(checks=passed(n).checks, missed_requests=[what], overall="fail")


GOOD_QUOTE = ("Hello Ama, thanks for reaching out.\n\n" + s.QUOTE_LINES +
              "\n\nBased on your sizes, final after site measurement. View: " + s.QUOTE_LINK)


class Fakes:
    """Patch all four specialists for one test."""

    def __init__(self, tri, extracts, verifies, reply=GOOD_QUOTE, needs_team=()):
        self.calls = {"extract": 0, "verify": 0}
        extracts, verifies = list(extracts), list(verifies)

        def extract(messages, guidance=""):
            self.calls["extract"] += 1
            self.last_guidance = guidance
            result = extracts.pop(0)
            return result, trace("extract", result)

        def verify(messages, spec_, guidance=""):
            self.calls["verify"] += 1
            result = verifies.pop(0)
            return result, trace("verify", result)

        self.patches = [
            patch.object(s, "triage", tri), patch.object(s, "extract", extract),
            patch.object(s, "verify", verify),
            patch.object(s, "write", self._write),
        ]
        self.reply, self.needs_team = reply, list(needs_team)

    def _write(self, kind, brief, messages, guidance=""):
        self.brief = brief
        return s.Reply(message=self.reply, needs_team=self.needs_team), trace("write")

    def __enter__(self):
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in self.patches:
            p.stop()


class QuoteAgentTest(unittest.TestCase):
    phone_seq = 0

    def setUp(self):
        self.db = main.SessionLocal()
        QuoteAgentTest.phone_seq += 1
        self.phone = f"23324000{QuoteAgentTest.phone_seq:04d}"

    def tearDown(self):
        self.db.close()

    def inbound(self, text, wa_message_id=None):
        conv = coordinator.record_inbound(self.db, {
            "wa_message_id": wa_message_id, "from": self.phone, "profile_name": "Ama Owusu",
            "kind": "text", "text": text})
        return conv

    def run_agents(self, conv):
        draft_id = coordinator.process_conversation(conv.id)
        self.db.expire_all()
        return self.db.get(models.AgentDraft, draft_id)

    # ── quoting ──────────────────────────────────────────────────────────

    def test_complete_request_gets_priced_quote_then_approval_creates_bms_records(self):
        conv = self.inbound("2 sliding windows 1500 by 1250 please")
        with Fakes(triage(), [spec([item()])], [passed(1)]):
            draft = self.run_agents(conv)
        self.assertEqual(draft.kind, "quote")
        payload = json.loads(draft.payload_json)
        expected = catalog.price_items([{"product_id": "trialco-sliding-window", "width_mm": 1500,
                                         "height_mm": 1250, "qty": 2}])
        total = expected["totals"]["client_grand_total"]
        self.assertAlmostEqual(payload["priced"]["totals"]["client_grand_total"], total, places=2)
        self.assertIn(coordinator.ghs(total), draft.message)
        self.assertIn(s.QUOTE_LINK, draft.message)       # link is added on send
        self.assertFalse(draft.needs_attention)

        result = coordinator.approve(self.db, draft.id, "Kofi Rep", None, "https://bms.example")
        self.assertTrue(result["simulated"])
        project = self.db.get(models.Project, result["project_id"])
        self.assertAlmostEqual(main._project_client_quote_totals(project)["client_grand_total"], total, places=2)
        self.assertTrue(all(q.status == "Sent" for q in main._current_quote_workspace_quotes(project)))
        lead = self.db.scalar(main.select(models.Lead).where(models.Lead.project_id == project.id))
        self.assertEqual((lead.source, lead.phone, lead.stage), ("WhatsApp", f"+{self.phone}", "quoted"))
        sent = [m for m in self.db.get(models.WaConversation, conv.id).messages if m.direction == "out"]
        self.assertEqual(len(sent), 1)
        self.assertIn(f"https://bms.example/share/quote/{main.project_share_token(project.id)}", sent[0].text)
        self.assertNotIn(s.QUOTE_LINK, sent[0].text)
        self.assertEqual(self.db.get(models.AgentDraft, draft.id).status, "sent")
        with self.assertRaises(HTTPException):  # no double send
            coordinator.approve(self.db, draft.id, "Kofi Rep", None, "https://bms.example")

    def test_agent_sends_a_clean_quote_itself(self):
        conv = self.inbound("2 sliding windows 1500 by 1250 please")
        with Fakes(triage(), [spec([item()])], [passed(1)]):
            draft_id = coordinator.process_conversation(conv.id, auto_send_url="https://bms.example")
        self.db.expire_all()
        draft = self.db.get(models.AgentDraft, draft_id)
        self.assertEqual((draft.status, draft.reviewed_by), ("sent", coordinator.AGENT))
        conv = self.db.get(models.WaConversation, conv.id)
        self.assertEqual(conv.status, "quoted")
        sent = [m for m in conv.messages if m.direction == "out"]
        self.assertEqual(len(sent), 1)
        self.assertIn(f"https://bms.example/share/quote/{main.project_share_token(draft.project_id)}", sent[0].text)

    def test_flagged_quote_is_held_and_customer_told_it_is_being_checked(self):
        conv = self.inbound("sliding window 1500x1250")
        with Fakes(triage(), [spec([item(qty=1)])] * 2, [missed(1, "a casement window 600x600")] * 2):
            draft_id = coordinator.process_conversation(conv.id, auto_send_url="https://bms.example")
        self.db.expire_all()
        draft = self.db.get(models.AgentDraft, draft_id)
        self.assertEqual(draft.status, "pending")
        self.assertIsNone(draft.project_id)
        conv = self.db.get(models.WaConversation, conv.id)
        self.assertEqual(conv.status, "awaiting_rep")
        sent = [m for m in conv.messages if m.direction == "out"]
        self.assertEqual(len(sent), 1)
        self.assertIn("checking the details", sent[0].text)
        self.assertNotIn("GHS", sent[0].text)

    def test_failed_run_is_retried_automatically(self):
        conv = self.inbound("2 sliding windows 1500 by 1250 please")
        ok, calls = triage(), {"n": 0}

        def flaky(messages, guidance=""):
            calls["n"] += 1
            if calls["n"] == 1:
                raise network_error()
            return ok(messages, guidance)

        with Fakes(flaky, [spec([item()])], [passed(1)]), patch.object(coordinator.time, "sleep") as sleep:
            draft = self.run_agents(conv)
        self.assertEqual((calls["n"], sleep.call_count), (2, 1))
        self.assertEqual(draft.kind, "quote")
        self.assertEqual(self.db.get(models.WaConversation, conv.id).last_error, "")

    def test_run_that_keeps_failing_is_shown_to_the_rep(self):
        conv = self.inbound("2 sliding windows 1500 by 1250 please")

        def down(messages, guidance=""):
            raise network_error()

        with Fakes(down, [], []), patch.object(coordinator.time, "sleep") as sleep:
            self.assertIsNone(coordinator.process_conversation(conv.id))
        self.db.expire_all()
        conv = self.db.get(models.WaConversation, conv.id)
        self.assertEqual(sleep.call_count, len(coordinator.RETRY_WAITS))
        self.assertIn("APIConnectionError", conv.last_error)
        self.assertEqual(conv.status, "awaiting_rep")
        self.assertTrue(conv.escalation)
        self.assertTrue(all(m.processed for m in conv.messages))  # with the rep now, not re-run

    def test_activity_timeline_stats_and_project_link(self):
        from app.agent import routes
        before = routes.stats(self.db)
        conv = self.inbound("sliding window 1500x1250")
        with Fakes(triage(), [spec([item(qty=1)]), spec([item(qty=2)])], [passed(1), passed(1)]):
            first = self.run_agents(conv)
            self.inbound("make it 2")
            second = self.run_agents(conv)
        coordinator.reject(self.db, second.id, "Kofi Rep", "use grey frames")
        with Fakes(triage(), [spec([item(qty=2)])], [passed(1)]):
            third = coordinator.process_conversation(conv.id, "use grey frames", force=True)
        result = coordinator.approve(self.db, third, "Kofi Rep", None, "https://bms.example")

        view = routes.conversation(conv.id, self.db)
        texts = [e["text"] for e in view["timeline"]]
        self.assertIn("Replaced: the customer wrote again", texts)
        self.assertIn("Rejected by Kofi Rep: use grey frames", texts)
        self.assertTrue(any(t.startswith("Sent by Kofi Rep: ") for t in texts))
        self.assertEqual(texts[-1], "Quote created in the BMS and marked Sent")
        drafts = [e for e in view["timeline"] if e["type"] == "draft"]
        self.assertEqual(len(drafts), 3)
        self.assertEqual(drafts[0]["steps"][:3], ["Understood: wants a price",
                                                  "Read: 1 × Trialco Sliding Window 1500×1250",
                                                  "Checker agreed"])
        self.assertEqual(drafts[2]["guidance"], "use grey frames")
        self.assertEqual(view["project_number"], self.db.get(models.Project, result["project_id"]).project_number)
        self.assertEqual(routes.by_project(result["project_id"], self.db), {"conversation_id": conv.id})

        after = routes.stats(self.db)
        self.assertEqual(after["quotes_sent"] - before["quotes_sent"], 1)
        self.assertEqual(after["messages_in"] - before["messages_in"], 2)
        self.assertGreater(after["quoted_value"], before["quoted_value"])

    def test_missing_details_asks_questions(self):
        conv = self.inbound("how much for a shower")
        incomplete = s.SpecItem(customer_words="a shower", product_id=None, width_mm=None, height_mm=None,
                                qty=None, glass=None, colour=None, unit_conversion="",
                                assumptions=[], confidence=0.3)
        with Fakes(triage(), [spec([incomplete], questions=["What size is the shower opening?"])],
                   [passed(1)], reply="Hello Ama, what size is the shower opening?"):
            draft = self.run_agents(conv)
        self.assertEqual(draft.kind, "ask_details")
        self.assertEqual(json.loads(draft.payload_json)["questions"], ["What size is the shower opening?"])

    def test_implausible_size_is_confirmed_not_quoted(self):
        conv = self.inbound("window 120 by 150")
        with Fakes(triage(), [spec([item(w=120, h=150)])], [passed(1)], reply="Please confirm the size."):
            draft = self.run_agents(conv)
        self.assertEqual(draft.kind, "ask_details")
        self.assertTrue(draft.needs_attention)

    def test_checker_disagreement_triggers_one_correction_round(self):
        conv = self.inbound("3 casement windows 1200x1200")
        wrong = spec([item(pid="fdt-casement-window", w=1200, h=1200, qty=1)])
        fixed = spec([item(pid="fdt-casement-window", w=1200, h=1200, qty=3)])
        fail = s.Verification(checks=[s.ItemCheck(item_index=0, verdict="incorrect",
                                                  problem="customer asked for 3")],
                              missed_requests=[], overall="fail")
        with Fakes(triage(), [wrong, fixed], [fail, passed(1)]) as fakes:
            draft = self.run_agents(conv)
        self.assertEqual(fakes.calls, {"extract": 2, "verify": 2})
        self.assertIn("customer asked for 3", fakes.last_guidance)
        self.assertEqual(json.loads(draft.payload_json)["priced"]["lines"][0]["qty"], 3)

    def test_writer_inventing_money_falls_back_to_standard_wording(self):
        conv = self.inbound("sliding window 1500x1250")
        bad = "Hi Ama, it costs GHS 500 only! " + s.QUOTE_LINES + " " + s.QUOTE_LINK
        with Fakes(triage(), [spec([item(qty=1)])], [passed(1)], reply=bad):
            draft = self.run_agents(conv)
        self.assertNotIn("GHS 500 only", draft.message)
        self.assertTrue(draft.needs_attention)

    def test_payment_proof_is_handed_to_a_person(self):
        conv = self.inbound("I have paid the deposit, see momo")
        with Fakes(triage(intent="payment_proof", needs_human=True), [], [],
                   reply="Thank you, a member of our team will confirm shortly."):
            draft = self.run_agents(conv)
        self.assertEqual(draft.kind, "handoff")
        self.assertTrue(draft.needs_attention)

    def test_general_question_is_answered_not_handed_off(self):
        conv = self.inbound("Do you people do installation too?")
        with Fakes(triage(intent="question", questions=["Do you do installation?"]), [], [],
                   reply="Yes, our team delivers and installs everything we make.") as fakes:
            draft = self.run_agents(conv)
        self.assertEqual(draft.kind, "reply")
        self.assertEqual(fakes.calls, {"extract": 0, "verify": 0})
        self.assertEqual(fakes.brief["customer_questions"], ["Do you do installation?"])
        self.assertFalse(draft.needs_attention)

    def test_question_the_profile_cannot_answer_is_flagged_for_the_rep(self):
        conv = self.inbound("Where is your office?")
        with Fakes(triage(intent="question", questions=["Where is your office?"]), [], [],
                   reply="Let me confirm the directions with the team for you.",
                   needs_team=["Office address"]):
            draft = self.run_agents(conv)
        self.assertEqual(draft.kind, "reply")
        self.assertTrue(draft.needs_attention)
        self.assertTrue(any("Office address" in i for i in json.loads(draft.payload_json)["issues"]))

    def test_question_alongside_sizes_is_passed_to_the_quote_writer(self):
        conv = self.inbound("2 sliding windows 1500x1250, do you install?")
        with Fakes(triage(questions=["Do you install?"]), [spec([item()])], [passed(1)]) as fakes:
            draft = self.run_agents(conv)
        self.assertEqual(draft.kind, "quote")
        self.assertEqual(fakes.brief["customer_questions"], ["Do you install?"])

    def test_thanks_after_a_quote_gets_a_reply_not_a_new_quote(self):
        conv = self.inbound("sliding window 1500x1250")
        with Fakes(triage(), [spec([item(qty=1)])], [passed(1)]):
            self.run_agents(conv)
        self.inbound("ok thank you, I will discuss with my husband")
        with Fakes(triage(intent="thanks"), [], [], reply="You're welcome, Ama. Take your time.") as fakes:
            draft = self.run_agents(conv)
        self.assertEqual(draft.kind, "reply")
        self.assertEqual(fakes.calls, {"extract": 0, "verify": 0})
        self.assertEqual(fakes.brief["quote_already_sent"], ["Trialco Sliding Window 1500×1250 mm × 1"])

    def test_new_message_supersedes_pending_draft(self):
        conv = self.inbound("sliding window 1500x1250")
        with Fakes(triage(), [spec([item(qty=1)]), spec([item(qty=4)])], [passed(1), passed(1)]):
            first = self.run_agents(conv)
            self.inbound("sorry make it 4")
            second = self.run_agents(conv)
        self.assertEqual(self.db.get(models.AgentDraft, first.id).status, "superseded")
        self.assertEqual(second.status, "pending")

    def test_outside_24h_window_is_refused_before_creating_records(self):
        conv = self.inbound("sliding window 1500x1250")
        with Fakes(triage(), [spec([item(qty=1)])], [passed(1)]):
            draft = self.run_agents(conv)
        conv = self.db.get(models.WaConversation, conv.id)
        conv.last_inbound_at = datetime.utcnow() - timedelta(hours=25)
        self.db.commit()
        leads_before = self.db.scalar(main.select(main.func.count(models.Lead.id)))
        with self.assertRaises(HTTPException) as ctx:
            coordinator.approve(self.db, draft.id, "Kofi Rep", None, "https://bms.example")
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(self.db.scalar(main.select(main.func.count(models.Lead.id))), leads_before)

    # ── reliability ──────────────────────────────────────────────────────────

    def test_refusal_is_not_retried(self):
        conv = self.inbound("2 sliding windows 1500 by 1250 please")
        calls = {"n": 0}

        def refuses(messages, guidance=""):
            calls["n"] += 1
            raise s.AgentRefused("triage: model declined")

        with Fakes(refuses, [], []), patch.object(coordinator.time, "sleep") as sleep:
            coordinator.process_conversation(conv.id)
        self.assertEqual((calls["n"], sleep.call_count), (1, 0))

    def test_failure_sends_holding_message_and_escalates(self):
        conv = self.inbound("2 sliding windows 1500 by 1250 please")

        def down(messages, guidance=""):
            raise s.AgentRefused("down")

        with Fakes(down, [], []):
            coordinator.process_conversation(conv.id, auto_send_url="https://bms.example")
        self.db.expire_all()
        conv = self.db.get(models.WaConversation, conv.id)
        sent = [m.text for m in conv.messages if m.direction == "out"]
        self.assertEqual(len(sent), 1)
        self.assertIn("get back to you", sent[0])
        self.assertTrue(coordinator.needs_you(conv))

    def test_killed_run_leaves_messages_for_the_sweep(self):
        conv = self.inbound("sliding window 1500x1250")
        msg = conv.messages[-1]
        msg.created_at = datetime.utcnow() - timedelta(minutes=2)
        self.db.commit()
        self.assertIn(conv.id, coordinator.stranded(self.db))  # never processed: picked up again
        conv.agent_paused = 1
        self.db.commit()
        self.assertNotIn(conv.id, coordinator.stranded(self.db))  # a rep has it
        self.assertEqual(coordinator.needs_you(conv), "Customer is waiting for a reply")

    def test_burst_waits_for_quiet(self):
        conv = self.inbound("hi")
        with patch.object(coordinator, "QUIET", 8), patch.object(coordinator.time, "sleep") as sleep:
            coordinator._wait_for_quiet(self.db, conv.id)
        waits = [c[0][0] for c in sleep.call_args_list]
        self.assertGreater(waits[0], 6)  # waited for the customer to finish typing
        self.assertLessEqual(sum(waits), coordinator.MAX_QUIET_WAIT)  # but never for ever

    # ── no AI needed ─────────────────────────────────────────────────────────

    def _quoted(self):
        conv = self.inbound("sliding window 1500x1250")
        with Fakes(triage(), [spec([item(qty=1)])], [passed(1)]):
            coordinator.process_conversation(conv.id, auto_send_url="https://bms.example")
        self.db.expire_all()
        return self.db.get(models.WaConversation, conv.id)

    def _typing_order(self, conv):
        """What happens, in order, before the agents run."""
        calls = []
        with patch.object(whatsapp, "configured", lambda: True), \
                patch.object(whatsapp, "mark_read", lambda mid: calls.append(mid)), \
                patch.object(whatsapp, "send_text", lambda to, text: None), \
                patch.object(coordinator, "_wait_for_quiet", lambda db, cid: calls.append("wait")), \
                Fakes(triage(intent="greeting"), [], [], reply="Hello Ama. Send us the sizes."):
            coordinator.process_conversation(conv.id, auto_send_url="https://bms.example")
        return calls

    def test_typing_shows_before_the_quiet_wait(self):
        conv = self.inbound("Hello", f"wamid.{self.phone}.1")
        self.assertEqual(self._typing_order(conv), [f"wamid.{self.phone}.1", "wait", f"wamid.{self.phone}.1"])
        self.inbound("ok", f"wamid.{self.phone}.2")  # no reply is coming: no bubble
        self.assertEqual(self._typing_order(conv), ["wait"])
        coordinator.take_over(self.db, conv.id, "Kofi Rep")
        self.inbound("I need 2 windows", f"wamid.{self.phone}.3")  # a rep has the chat
        self.assertEqual(self._typing_order(conv), ["wait"])

    def test_bare_thanks_after_our_reply_gets_no_reply_and_no_ai(self):
        conv = self._quoted()
        self.inbound("Ok thank you 🙏")
        with Fakes(triage(intent="thanks"), [], []) as fakes, \
                patch.object(s, "triage", side_effect=AssertionError("no AI call")):
            self.assertIsNone(coordinator.process_conversation(conv.id, auto_send_url="https://bms.example"))
        self.db.expire_all()
        conv = self.db.get(models.WaConversation, conv.id)
        self.assertEqual(len([m for m in conv.messages if m.direction == "out"]), 1)
        self.assertEqual(coordinator.needs_you(conv), "")
        self.assertEqual(fakes.calls, {"extract": 0, "verify": 0})

    def test_ok_answering_our_question_still_goes_to_the_agents(self):
        conv = self.inbound("window 120 by 150")
        with Fakes(triage(), [spec([item(w=120, h=150)])], [passed(1)], reply="Is it 1200 by 1500 mm?"):
            coordinator.process_conversation(conv.id, auto_send_url="https://bms.example")
        self.inbound("ok")
        with Fakes(triage(intent="more_details"), [spec([item(w=1200, h=1500, qty=1)])], [passed(1)]):
            self.assertIsNotNone(coordinator.process_conversation(conv.id, auto_send_url="https://bms.example"))

    def test_stop_pauses_the_agent(self):
        conv = self.inbound("STOP")
        self.db.add(models.WaMessage(conversation_id=conv.id, direction="out", text="Hello", processed=1))
        self.db.commit()
        self.assertIsNone(coordinator.process_conversation(conv.id, auto_send_url="https://bms.example"))
        self.db.expire_all()
        conv = self.db.get(models.WaConversation, conv.id)
        self.assertTrue(conv.agent_paused)
        self.assertIn("stop", conv.escalation)

    def test_flood_from_one_number_pauses_the_agent(self):
        conv = self.inbound("price for windows 1500x1250")
        for _ in range(coordinator.RUNS_PER_HOUR):
            self.db.add(models.AgentDraft(conversation_id=conv.id, kind="reply", status="sent"))
        self.db.commit()
        with Fakes(triage(), [], []):
            self.assertIsNone(coordinator.process_conversation(conv.id))
        self.db.expire_all()
        self.assertTrue(self.db.get(models.WaConversation, conv.id).agent_paused)

    # ── people ───────────────────────────────────────────────────────────────

    def test_handoff_flags_a_rep_but_the_agent_keeps_answering(self):
        conv = self.inbound("I have paid the deposit, see momo")
        with Fakes(triage(intent="payment_proof", needs_human=True), [], [],
                   reply="Thank you, a member of our team will confirm shortly."):
            coordinator.process_conversation(conv.id, auto_send_url="https://bms.example")
        self.db.expire_all()
        conv = self.db.get(models.WaConversation, conv.id)
        self.assertEqual(conv.escalation, "needs a person")
        self.assertFalse(conv.agent_paused)
        self.inbound("also do you do showers?")
        with Fakes(triage(intent="question"), [], [], reply="Yes, we make frameless showers."):
            self.assertIsNotNone(coordinator.process_conversation(conv.id, auto_send_url="https://bms.example"))
        self.assertEqual(self.db.get(models.WaConversation, conv.id).escalation, "needs a person")

    def test_rep_reply_takes_over_until_handed_back(self):
        conv = self._quoted()
        coordinator.manual_reply(self.db, conv.id, "Kofi Rep", "Hi Ama, Kofi here.")
        self.inbound("Hi Kofi, can we do Monday?")
        with Fakes(triage(), [], []):
            self.assertIsNone(coordinator.process_conversation(conv.id, auto_send_url="https://bms.example"))
        self.db.expire_all()
        conv = self.db.get(models.WaConversation, conv.id)
        self.assertEqual((conv.agent_paused, conv.paused_by), (1, "Kofi Rep"))
        self.assertEqual(coordinator.needs_you(conv), "Customer is waiting for a reply")
        coordinator.hand_back(self.db, conv.id)
        self.assertEqual(coordinator.needs_you(conv), "")
        self.inbound("what glass do you advise for a bathroom?")
        with Fakes(triage(intent="question"), [], [], reply="Frosted glass gives privacy."):
            self.assertIsNotNone(coordinator.process_conversation(conv.id, auto_send_url="https://bms.example"))

    def test_held_quote_pauses_agent_and_rep_approval_resumes_it(self):
        conv = self.inbound("sliding window 1500x1250")
        with Fakes(triage(), [spec([item(qty=1)])] * 2, [missed(1, "a casement window 600x600")] * 2):
            draft_id = coordinator.process_conversation(conv.id, auto_send_url="https://bms.example")
        self.db.expire_all()
        conv = self.db.get(models.WaConversation, conv.id)
        self.assertTrue(conv.agent_paused)
        self.assertTrue(conv.escalation.startswith("Quote held for checking"))
        coordinator.approve(self.db, draft_id, "Kofi Rep", None, "https://bms.example")
        self.db.expire_all()
        conv = self.db.get(models.WaConversation, conv.id)
        self.assertEqual((conv.agent_paused, conv.escalation), (0, ""))

    # ── stress-test findings (10 simulated customers, 2026-12-18) ─────────

    def send(self, conv):
        coordinator.process_conversation(conv.id, auto_send_url="https://bms.example")
        self.db.expire_all()
        return self.db.get(models.WaConversation, conv.id)

    def test_discount_request_flags_a_rep_but_the_changed_quote_still_goes_out(self):
        conv = self.inbound("3 sliding windows 1500x1250")
        with Fakes(triage(), [spec([item(qty=3)])], [passed(1)]):
            self.send(conv)
        self.inbound("make them black, and the price too much, reduce it small")
        haggle = triage(intent="quote_change", needs_human=True)
        black = item(qty=3).model_copy(update={"colour": "black"})
        with Fakes(haggle, [spec([black])], [passed(1)]) as fakes:
            conv = self.send(conv)
        draft = max(conv.drafts, key=lambda d: d.id)
        self.assertEqual((draft.kind, draft.status), ("quote", "sent"))
        self.assertEqual(fakes.brief["team_follow_up"], "needs a person")
        self.assertTrue(conv.escalation)
        self.assertFalse(conv.agent_paused)

    def test_unclear_item_is_asked_about_not_held(self):
        conv = self.inbound("6 sliding 4ft by 5ft and 2 small one for bathroom 60 by 60")
        unsure = item(pid="trialco-sliding-window", w=600, h=600, qty=2, confidence=0.6)
        with Fakes(triage(), [spec([item(w=1219, h=1524, qty=6), unsure])], [passed(2)],
                   reply="For the 2 bathroom windows, sliding or projected?") as fakes:
            conv = self.send(conv)
        draft = max(conv.drafts, key=lambda d: d.id)
        self.assertEqual((draft.kind, draft.status), ("ask_details", "sent"))
        self.assertTrue(any("600 × 600" in q for q in fakes.brief["questions"]))
        self.assertFalse(conv.agent_paused)

    def test_side_question_does_not_hold_the_quote(self):
        conv = self.inbound("2 sliding windows 1500x1250, can you quote in pounds?")
        with Fakes(triage(questions=["Quote in pounds?"]), [spec([item()])], [passed(1)],
                   needs_team=["Paying from abroad in pounds"]):
            conv = self.send(conv)
        draft = max(conv.drafts, key=lambda d: d.id)
        self.assertEqual((draft.kind, draft.status), ("quote", "sent"))
        self.assertTrue(draft.needs_attention)
        self.assertTrue(conv.escalation)       # the rep still follows up on the pounds
        self.assertFalse(conv.agent_paused)
        self.assertFalse(any("checking the details" in m.text for m in conv.messages))

    def test_unchanged_quote_is_not_sent_again(self):
        conv = self.inbound("2 sliding windows 1500x1250")
        with Fakes(triage(), [spec([item()])], [passed(1)]):
            self.send(conv)
        self.inbound("hello?? does the price include installation")
        with Fakes(triage(questions=["Is installation included?"]), [spec([item()])], [passed(1)],
                   reply="Installation is done by our team; I'll confirm what's included.") as fakes:
            conv = self.send(conv)
        drafts = sorted(conv.drafts, key=lambda d: d.id)
        self.assertEqual([d.kind for d in drafts], ["quote", "reply"])
        self.assertEqual(fakes.brief["quote_already_sent"], ["Trialco Sliding Window 1500×1250 mm × 2"])
        self.assertEqual(sum("/share/quote/" in m.text for m in conv.messages), 1)

    def test_inbox_state_says_what_a_quoted_chat_is_waiting_on(self):
        from app.agent import routes
        conv = self.inbound("2 sliding windows 1500x1250")
        with Fakes(triage(), [spec([item()])], [passed(1)]):
            conv = self.send(conv)
        self.inbound("No\nThank you")  # bare thanks: no reply, status was overwritten before
        conv = self.db.get(models.WaConversation, conv.id)
        coordinator.hand_back(self.db, conv.id)
        project = self.db.get(models.Project, conv.project_id)
        self.assertEqual(routes._state(conv, project)["label"], "Waiting for customer to approve the quote")
        for m in conv.messages:
            m.created_at -= timedelta(days=3)
        self.db.commit()
        self.assertEqual(routes._state(conv, project),
                         {"tone": "orange", "label": "Follow up: quote not approved after 3 days"})
        main._process_quote_workspace_status(self.db, project, "Accepted", "Kofi Rep")
        self.db.expire_all()
        self.assertEqual(routes._state(conv, project)["label"], "Quote approved")

    def test_checking_message_is_not_repeated(self):
        conv = self.inbound("sliding window 1500x1250")
        held = lambda: Fakes(triage(), [spec([item(qty=1)])] * 2, [missed(1, "a fixed window")] * 2)
        with held():
            self.send(conv)
        coordinator.hand_back(self.db, conv.id)
        self.inbound("hello??")
        with held():
            conv = self.send(conv)
        self.assertEqual(sum("checking the details" in m.text for m in conv.messages), 1)

    def test_old_voice_note_does_not_hand_off_a_typed_message(self):
        conv = self.inbound("hello")
        self.db.add(models.WaMessage(conversation_id=conv.id, direction="in", kind="audio",
                                     text="", processed=1))
        self.db.commit()
        self.inbound("sorry, I'm typing it: 2 sliding windows 1500x1250")
        with Fakes(triage(), [spec([item()])], [passed(1)]):
            conv = self.send(conv)
        self.assertEqual(max(conv.drafts, key=lambda d: d.id).kind, "quote")

    def test_accepting_a_quote_is_answered_and_flagged(self):
        conv = self.inbound("ok go ahead. how do I pay?")
        with Fakes(triage(intent="accept_quote", needs_human=True), [], [],
                   reply="Great! An 80% deposit is paid before production; the team will send the payment details.") as fakes:
            conv = self.send(conv)
        draft = max(conv.drafts, key=lambda d: d.id)
        self.assertEqual((draft.kind, draft.status), ("reply", "sent"))
        self.assertTrue(fakes.brief["team_follow_up"])
        self.assertTrue(conv.escalation)

    def test_fallback_quote_keeps_its_placeholders_and_is_sent(self):
        conv = self.inbound("2 sliding windows 1500x1250")
        bad = "Hi Ama, it costs GHS 500 only! " + s.QUOTE_LINES + " " + s.QUOTE_LINK
        with Fakes(triage(), [spec([item()])], [passed(1)], reply=bad):
            conv = self.send(conv)
        draft = max(conv.drafts, key=lambda d: d.id)
        self.assertEqual((draft.kind, draft.status), ("quote", "sent"))
        self.assertIn("/share/quote/", draft.message)
        self.assertEqual(conv.last_error, "")

    def test_curtain_wall_goes_to_the_technical_team_without_a_quote(self):
        conv = self.inbound("office block: 8 casement 1200x1500 and curtain wall 85 m2")
        tech = s.Triage(intent="quote_request", customer_questions=[], customer_name="Yaw",
                        site_location="East Legon", needs_human=False, human_reason="",
                        technical_team=True, summary="commercial schedule with curtain wall")
        with Fakes(lambda m, g="": (tech, trace("triage", tech)), [], [],
                   reply="Our technical team quotes projects like this after a site visit.") as fakes:
            conv = self.send(conv)
        draft = max(conv.drafts, key=lambda d: d.id)
        self.assertEqual(draft.kind, "handoff")
        self.assertEqual(fakes.calls, {"extract": 0, "verify": 0})
        self.assertTrue(fakes.brief["technical_team"])
        self.assertTrue(conv.escalation)

    def test_saying_we_quote_in_cedis_is_not_treated_as_a_price(self):
        conv = self.inbound("can you quote in pounds?")
        with Fakes(triage(intent="question", questions=["Quote in pounds?"]), [], [],
                   reply="Our quotations are in Ghana cedis, also for customers abroad."):
            conv = self.send(conv)
        self.assertIn("Ghana cedis", max(conv.drafts, key=lambda d: d.id).message)
        self.assertRegex("that one is GHS 500", coordinator.MONEY)
        self.assertRegex("only 2,000 cedis", coordinator.MONEY)

    def test_rule_break_gets_one_rewrite_before_the_fixed_wording(self):
        conv = self.inbound("call me today")
        replies = iter(["The team will call you by 5pm.", "The team has your request and will call you."])
        with Fakes(triage(intent="question", questions=["Call me today"]), [], []) as fakes:
            with patch.object(s, "write", lambda k, b, m, g="": (s.Reply(message=next(replies), needs_team=[]),
                                                              {"agent": "write", "guidance": g})):
                conv = self.send(conv)
        draft = max(conv.drafts, key=lambda d: d.id)
        self.assertEqual(draft.message, "The team has your request and will call you.")
        self.assertFalse(any("standard wording" in i for i in json.loads(draft.payload_json)["issues"]))

    def test_repeating_the_customers_own_location_or_deadline_is_allowed(self):
        said = "i stay at dansoman near the shell filling station. call me before 6pm"
        self.assertEqual(coordinator._unconfirmed("Noted: Dansoman near the Shell filling station.", said), [])
        self.assertEqual(coordinator._unconfirmed("I've passed on your 6pm deadline.", said), [])
        self.assertEqual(coordinator._unconfirmed("The team will call you by 6pm.", said), ["6pm"])
        self.assertTrue(coordinator._unconfirmed("Our office is near the Accra Mall.", said))

    def test_second_rule_break_drops_only_the_offending_sentence(self):
        conv = self.inbound("when will you call me?")
        bad = "I've passed your request to the team, Ama. They will call you by 5pm. 🙏"
        with Fakes(triage(intent="question", questions=["When will you call?"]), [], [], reply=bad):
            conv = self.send(conv)
        draft = max(conv.drafts, key=lambda d: d.id)
        self.assertIn("passed your request to the team", draft.message)
        self.assertNotIn("5pm", draft.message)

    def test_dropping_a_sentence_keeps_the_paragraphs(self):
        text = "Hello Ama.\n\nThe team has your request. They will call by 5pm.\n\n1. Size?\n2. Call by 5pm?\n\nThank you."
        self.assertEqual(coordinator._drop_sentences(text, ""),
                         "Hello Ama.\n\nThe team has your request.\n\n1. Size?\n\nThank you.")

    def test_price_block_and_link_are_set_apart(self):
        text = f"Here is your price: {s.QUOTE_LINES} Final after measurement. View it here: {s.QUOTE_LINK}. Thanks"
        self.assertEqual(coordinator._tidy(text),
                         f"Here is your price:\n\n{s.QUOTE_LINES}\n\nFinal after measurement. View it here:\n"
                         f"{s.QUOTE_LINK}\n\nThanks")
        priced = catalog.price_items([{"product_id": "trialco-sliding-window", "width_mm": 1500,
                                       "height_mm": 1250, "qty": 2}])
        self.assertRegex(coordinator.quote_lines(priced),
                         r"^1\. \*.+\*\n1500 × 1250 mm, quantity 2\nGHS [\d,.]+\n\n(Labour: .+\n)?\*Total: GHS .+\*$")

    def test_titles_stay_with_the_name(self):
        self.assertEqual(coordinator._display_name("Mr. Mensah"), "Mr. Mensah")
        self.assertEqual(coordinator._display_name("Ama Owusu"), "Ama")
        self.assertEqual(coordinator._display_name(""), "")

    def test_writer_promising_a_call_time_falls_back(self):
        conv = self.inbound("call me today")
        with Fakes(triage(intent="question", questions=["Call me today"]), [], [],
                   reply="Sure, the team will call you by 5pm."):
            conv = self.send(conv)
        self.assertNotIn("5pm", max(conv.drafts, key=lambda d: d.id).message)

    def test_unanswerable_question_is_sent_and_flagged(self):
        conv = self.inbound("Where is your office?")
        with Fakes(triage(intent="question", questions=["Where is your office?"]), [], [],
                   reply="Let me confirm the directions with the team.", needs_team=["Office address"]):
            coordinator.process_conversation(conv.id, auto_send_url="https://bms.example")
        self.db.expire_all()
        conv = self.db.get(models.WaConversation, conv.id)
        self.assertEqual(len([m for m in conv.messages if m.direction == "out"]), 1)
        self.assertIn("Office address", conv.escalation)
        self.assertFalse(conv.agent_paused)

    def test_writer_promising_a_time_frame_falls_back(self):
        conv = self.inbound("how long does it take?")
        with Fakes(triage(intent="question", questions=["How long?"]), [], [],
                   reply="It takes about 2 weeks from deposit."):
            draft = self.run_agents(conv)
        self.assertNotIn("2 weeks", draft.message)
        self.assertTrue(draft.needs_attention)

    def test_followup_template_after_the_window(self):
        conv = self._quoted()
        conv.last_inbound_at = datetime.utcnow() - timedelta(hours=30)
        self.db.commit()
        self.assertFalse(coordinator.window_open(conv))
        coordinator.send_followup(self.db, conv.id, "Kofi Rep")
        self.db.expire_all()
        last = self.db.get(models.WaConversation, conv.id).messages[-1]
        self.assertEqual((last.direction, last.sent_by), ("out", "Kofi Rep"))
        self.assertIn("Follow-up template", last.text)

    def test_delivery_failure_is_flagged(self):
        conv = self._quoted()
        out = [m for m in conv.messages if m.direction == "out"][0]
        out.wa_message_id = f"wamid.out.{self.phone}"
        self.db.commit()
        coordinator.record_delivery_failures(self.db, [(out.wa_message_id, "Re-engagement message")])
        self.db.expire_all()
        self.assertIn("did not deliver", self.db.get(models.WaConversation, conv.id).escalation)

    def test_blocked_number_is_ignored(self):
        conv = self.inbound("buy crypto now")
        coordinator.set_blocked(self.db, conv.id, True)
        self.inbound("hello??")
        with Fakes(triage(), [], []):
            self.assertIsNone(coordinator.process_conversation(conv.id))
        self.assertEqual(coordinator.needs_you(self.db.get(models.WaConversation, conv.id)), "")

    # ── BMS records ──────────────────────────────────────────────────────────

    def test_quote_change_revises_the_same_bms_quote(self):
        conv = self._quoted()
        first_project = conv.project_id
        leads = self.db.scalar(main.select(main.func.count(models.Lead.id)))
        self.inbound("please make it 3 windows")
        with Fakes(triage(intent="quote_change"), [spec([item(qty=3)])], [passed(1)]):
            draft_id = coordinator.process_conversation(conv.id, auto_send_url="https://bms.example")
        self.db.expire_all()
        draft = self.db.get(models.AgentDraft, draft_id)
        self.assertEqual((draft.status, draft.project_id), ("sent", first_project))
        self.assertEqual(self.db.scalar(main.select(main.func.count(models.Lead.id))), leads)
        project = self.db.get(models.Project, first_project)
        quotes = main._current_quote_workspace_quotes(project)
        self.assertEqual([q.status for q in quotes], ["Sent"])
        expected = json.loads(draft.payload_json)["priced"]["totals"]["client_grand_total"]
        self.assertAlmostEqual(main._project_client_quote_totals(project)["client_grand_total"], expected, places=2)

    def test_missing_site_is_asked_once_then_the_quote_goes_out(self):
        conv = self.inbound("2 sliding windows 1500x1250")
        with Fakes(triage(location=None), [spec([item()])], [passed(1)], reply="Where is the site?") as fakes:
            conv = self.send(conv)
        self.assertEqual(conv.drafts[-1].kind, "ask_details")
        self.assertEqual(fakes.brief["questions"], [coordinator.ASK_LOCATION])
        self.inbound("just give me the price")
        with Fakes(triage(location=None), [spec([item()])], [passed(1)]):
            conv = self.send(conv)
        self.assertEqual((conv.drafts[-1].kind, conv.drafts[-1].status), ("quote", "sent"))

    def test_site_answer_fills_the_location(self):
        conv = self.inbound("2 sliding windows 1500x1250")
        with Fakes(triage(location=None), [spec([item()])], [passed(1)], reply="Where is the site?"):
            self.send(conv)
        self.inbound("Tema")
        with Fakes(triage(intent="more_details", location="Tema"), [spec([item()])], [passed(1)]):
            conv = self.send(conv)
        project = self.db.get(models.Project, conv.project_id)
        self.assertEqual((project.location, project.items[0].location), ("Tema", "Tema"))

    def _approve_online(self, conv):
        token = main.project_share_token(conv.project_id)
        res = TestClient(main.app).post(f"/api/share/project/{token}/accept", json={"confirmed_by": ""})
        self.db.expire_all()
        return res, self.db.get(models.WaConversation, conv.id)

    def test_online_approval_is_confirmed_once_and_the_agent_knows(self):
        conv = self._quoted()
        before = len(conv.messages)
        for _ in range(2):
            res, conv = self._approve_online(conv)
            self.assertEqual(res.status_code, 200)
        self.assertEqual(len(conv.messages), before + 1)
        self.assertIn("received your approval", conv.messages[-1].text)
        self.assertIn("approved the quotation", conv.escalation)
        self.inbound("Oh no question, I'm okay")
        with Fakes(triage(intent="thanks"), [], [], reply="Alright Ama.") as fakes:
            self.send(conv)
        self.assertEqual(fakes.brief["quote_status"], "approved")

    def test_approval_still_counts_when_whatsapp_cannot_send(self):
        conv = self._quoted()
        conv.last_inbound_at -= timedelta(days=2)
        self.db.commit()
        before = len(conv.messages)
        res, conv = self._approve_online(conv)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.db.get(models.Project, conv.project_id).status, "accepted")
        self.assertEqual(len(conv.messages), before)
        self.assertIn("no WhatsApp confirmation", conv.escalation)

    def test_old_company_name_never_reaches_the_customer(self):
        conv = self.inbound("hello")
        with Fakes(triage(intent="greeting"), [], [], reply="Welcome to Sofaamy!"):
            draft = self.run_agents(conv)
        self.assertNotIn("sofaamy", draft.message.lower())
        self.assertIn("Fabra", draft.message)

    def test_new_request_after_a_quote_gets_its_own_bms_quote(self):
        conv = self._quoted()
        first_project = conv.project_id
        self.inbound("I also need a shower 1200 by 2000 for my other house")
        with Fakes(triage(intent="quote_request"), [spec([item(pid="fl-h1", w=1200, h=2000, qty=1)])], [passed(1)]):
            draft_id = coordinator.process_conversation(conv.id, auto_send_url="https://bms.example")
        self.db.expire_all()
        self.assertNotEqual(self.db.get(models.AgentDraft, draft_id).project_id, first_project)

    def test_lock_allows_one_runner_per_conversation(self):
        conv = self.inbound("hello")
        self.assertTrue(coordinator._acquire(self.db, conv.id))
        self.assertFalse(coordinator._acquire(self.db, conv.id))
        coordinator._release(self.db, conv.id)
        self.assertTrue(coordinator._acquire(self.db, conv.id))
        coordinator._release(self.db, conv.id)


class WebhookTest(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)

    def body(self, msg_id):
        return json.dumps({"entry": [{"changes": [{"value": {
            "contacts": [{"wa_id": "233249999999", "profile": {"name": "Yaw"}}],
            "messages": [{"id": msg_id, "from": "233249999999", "type": "text",
                          "text": {"body": "price for shower 900x2000"}}]}}]}]}).encode()

    def post(self, raw, secret="test-secret"):
        sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        return self.client.post("/api/whatsapp/webhook", content=raw,
                                headers={"X-Hub-Signature-256": sig, "Content-Type": "application/json"})

    def test_rejects_bad_signature(self):
        self.assertEqual(self.post(self.body("wamid.bad"), secret="wrong").status_code, 401)

    def test_stores_message_once_and_runs_agents_in_background(self):
        with patch.object(coordinator, "process_conversation") as run:
            self.assertEqual(self.post(self.body("wamid.1")).status_code, 200)
            self.assertEqual(self.post(self.body("wamid.1")).status_code, 200)  # Meta retry
        self.assertEqual(run.call_count, 1)
        db = main.SessionLocal()
        try:
            n = db.scalar(main.select(main.func.count(models.WaMessage.id)).where(
                models.WaMessage.wa_message_id == "wamid.1"))
            self.assertEqual(n, 1)
        finally:
            db.close()

    def test_delivery_failure_webhook_flags_the_conversation(self):
        db = main.SessionLocal()
        try:
            conv = coordinator.conversation_for(db, "233249999998", "Esi")
            db.add(models.WaMessage(conversation_id=conv.id, direction="out",
                                    wa_message_id="wamid.out.fail", text="Hello", processed=1))
            db.commit()
            raw = json.dumps({"entry": [{"changes": [{"value": {"statuses": [{
                "id": "wamid.out.fail", "status": "failed",
                "errors": [{"title": "Message undeliverable"}]}]}}]}]}).encode()
            self.assertEqual(self.post(raw).status_code, 200)
            db.expire_all()
            self.assertIn("Message undeliverable", db.get(models.WaConversation, conv.id).escalation)
            attention = self.client.get("/api/agent/attention").json()
            self.assertIn(conv.id, [i["id"] for i in attention["items"]])
            stats = self.client.get("/api/agent/stats").json()
            self.assertIn("ai_cost_usd", stats)
            self.assertGreaterEqual(stats["needs_you"], 1)
        finally:
            db.close()

    def test_verify_handshake(self):
        os.environ["WHATSAPP_VERIFY_TOKEN"] = "tok"
        ok = self.client.get("/api/whatsapp/webhook", params={
            "hub.mode": "subscribe", "hub.verify_token": "tok", "hub.challenge": "42"})
        self.assertEqual((ok.status_code, ok.text), (200, "42"))
        bad = self.client.get("/api/whatsapp/webhook", params={
            "hub.mode": "subscribe", "hub.verify_token": "nope", "hub.challenge": "42"})
        self.assertEqual(bad.status_code, 403)


if __name__ == "__main__":
    unittest.main()
