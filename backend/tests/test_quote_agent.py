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

from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import main, models
from app.agent import catalog, coordinator, specialists as s, whatsapp

_NO_SEND = patch.object(whatsapp, "configured", lambda: False)


def setUpModule():
    _NO_SEND.start()
    assert not whatsapp.configured()


def tearDownModule():
    _NO_SEND.stop()
    main.engine.dispose()
    TEST_DIR.cleanup()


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
        with Fakes(triage(), [spec([item(qty=1, confidence=0.5)])], [passed(1)]):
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
