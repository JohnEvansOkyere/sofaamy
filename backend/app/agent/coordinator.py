"""The coordinator: plain Python, no AI. It decides which specialist runs
next, applies the business rules, and turns an approved draft into real BMS
records (lead → quote workspace → items → Sent) plus a WhatsApp message.

Replies to inbound WhatsApp messages are sent by the agent itself. A quote
the checks flag waits for a rep; the customer is told it is being checked.
Whenever a person is needed the conversation is escalated, and while a rep
is handling it (agent_paused) the agent stays quiet.
"""
import json
import re
import time
import traceback
from datetime import datetime, timedelta

from fastapi import HTTPException
import anthropic
import httpx
from sqlalchemy import func, select, update, or_

from .. import models, schemas
from ..database import SessionLocal
from . import catalog, specialists as agents, whatsapp

LOW_CONFIDENCE = 0.75
LOCK_STALE = timedelta(minutes=6)
RETRY_WAITS = (3, 10)  # seconds before the 2nd and 3rd attempt
QUIET = 8  # seconds of silence before replying: customers send bursts of messages
MAX_QUIET_WAIT = 30
RUN_BUDGET = 200  # seconds; no new agent pass starts after this (function limit 300 s)
STRANDED = timedelta(seconds=90)  # unanswered this long with no runner: run again
STRANDED_MAX_AGE = timedelta(minutes=30)  # older than this, it waits for a person
RUNS_PER_HOUR = 20  # more agent runs than this for one number: pause and flag
WINDOW = timedelta(hours=24)  # WhatsApp customer-service window for free-form replies
IMAGE_MIMES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
HISTORY = 30
HANDOFF_INTENTS = ("payment_proof", "complaint", "accept_quote")  # a rep is flagged
FULL_HANDOFF_INTENTS = ("payment_proof", "complaint")  # the agent only acknowledges
QUOTE_INTENTS = ("quote_request", "more_details", "quote_change")
MONEY = re.compile(r"(GH₵|GHS|₵)\s*\d|\d[\d,.]*\s*(k\b|GH₵|GHS|₵|cedis?\b)", re.I)  # an amount, not the word
AGENT = "Fabra Assistant"
OLD_NAME = re.compile(r"sofaamy", re.I)  # still in older chats; must never reach a customer
ASK_LOCATION = "Which town or area is the site in?"
NO_DETAILS = "Please share the type of window/door/glass, the size (width × height) and the quantity."
APPROVED = ("Thank you{name} 🙏 We've received your approval of the quotation.\n\n"
            "Our team will contact you about the site measurement and the deposit.")
CHECKING = ("Thank you{name}. Our team is checking the details of your quotation "
            "and will send it to you shortly. 🙏")
HOLDING = "Thank you{name}. A member of our team will get back to you shortly. 🙏"
STOP_WORDS = {"stop", "unsubscribe", "stop messaging me", "stop sending messages"}
# a bare "ok" / "thanks" / 👍 after our reply needs no answer (and no AI call)
ACK = re.compile(r"(ok+(ay)?|k+|noted|alright|all right|fine|cool|great|sure|thanks?|thank you|"
                 r"thank u|thx|tnx|god bless( you)?)([ ,.!]+(ok+(ay)?|noted|thanks?|thank you|"
                 r"thank u|so much|very much|a lot|sir|madam|boss|bye))*")
# the eval's checks, applied to every live reply: no unconfirmed address or time frame
ADDRESS = re.compile(r"\b(street|road|junction|opposite|near the|behind the|off the|P\.?O\.? Box|GA-\d)", re.I)
DURATION = re.compile(r"\b\d+\s*(-\s*\d+\s*)?(working )?(hours?|days?|weeks?|months?)\b", re.I)
# a call-back or visit time only a person can commit to ("by 5pm", "this afternoon")
CLOCK = re.compile(r"\b\d{1,2}(:\d{2})?\s*(am|pm)\b|\b(this|tomorrow) (morning|afternoon|evening)\b|"
                   r"\b(by|before) (noon|midday|close of (business|day)|end of (the )?day)\b", re.I)


def _now():
    return datetime.utcnow()


def ghs(amount: float) -> str:
    return f"GHS {amount:,.2f}"


# ── inbound ─────────────────────────────────────────────────────────────────

def conversation_for(db, wa_id: str, profile_name: str = "") -> models.WaConversation:
    conv = db.scalar(select(models.WaConversation).where(models.WaConversation.wa_id == wa_id))
    if conv is None:
        conv = models.WaConversation(wa_id=wa_id, profile_name=profile_name)
        db.add(conv)
        db.flush()
    elif profile_name and not conv.profile_name:
        conv.profile_name = profile_name
    return conv


def record_inbound(db, msg: dict, media: tuple[bytes, str] | None = None):
    """Store one inbound message. Returns its conversation, or None when this
    WhatsApp message id was already stored (Meta re-delivers webhooks)."""
    if msg.get("wa_message_id") and db.scalar(select(models.WaMessage.id).where(
            models.WaMessage.wa_message_id == msg["wa_message_id"])):
        return None
    conv = conversation_for(db, msg["from"], msg.get("profile_name", ""))
    kind, mime, b64 = msg["kind"], msg.get("mime", ""), ""
    if media:
        data, mime = media[0], (media[1] or mime).split(";")[0].strip()
        if (kind == "image" and mime in IMAGE_MIMES) or (kind == "document" and mime == "application/pdf"):
            b64 = agents.image_to_b64(data)
    db.add(models.WaMessage(
        conversation_id=conv.id, direction="in", wa_message_id=msg.get("wa_message_id"),
        kind=kind, text=msg.get("text", ""), media_mime=mime if b64 else "", media_b64=b64))
    conv.last_inbound_at = _now()
    conv.updated_at = _now()
    if conv.status in ("closed", "quoted", "awaiting_customer", "open"):
        conv.status = "open"
    db.commit()
    return conv


# ── processing ──────────────────────────────────────────────────────────────

def _acquire(db, conv_id: int) -> bool:
    stale = _now() - LOCK_STALE
    res = db.execute(update(models.WaConversation)
                     .where(models.WaConversation.id == conv_id)
                     .where(or_(models.WaConversation.processing_started_at.is_(None),
                                models.WaConversation.processing_started_at < stale))
                     .values(processing_started_at=_now()))
    db.commit()
    return res.rowcount == 1


def _release(db, conv_id: int):
    db.execute(update(models.WaConversation).where(models.WaConversation.id == conv_id)
               .values(processing_started_at=None))
    db.commit()


def process_conversation(conv_id: int, rep_guidance: str = "", force: bool = False,
                         auto_send_url: str | None = None) -> int | None:
    """Run the agents on new messages. Safe to call concurrently: one runner
    per conversation, and it keeps going while new messages keep arriving.
    With auto_send_url (the app's public address) each reply is sent at once.
    A paused (rep-handled) or blocked conversation is left alone unless forced.
    Returns the id of the last draft created (or None)."""
    db = SessionLocal()
    draft_id, taken, started = None, [], time.monotonic()
    try:
        if not _acquire(db, conv_id):
            return None
        try:
            if auto_send_url and not force:
                _show_typing(db, conv_id)  # at once, so the customer knows we are here
                _wait_for_quiet(db, conv_id)
                _show_typing(db, conv_id)  # again: WhatsApp drops the bubble after 25 s
            while True:
                conv = db.get(models.WaConversation, conv_id)
                db.refresh(conv)
                fresh = [m for m in conv.messages if m.direction == "in" and not m.processed]
                if not force:
                    if not fresh or conv.agent_paused or conv.status == "blocked":
                        break
                    if _handled_without_agents(db, conv, fresh):
                        continue
                taken = [m.id for m in fresh]
                draft = _run_with_retries(db, conv_id, rep_guidance, taken, started)
                draft_id, taken = draft.id, []
                if auto_send_url:
                    _auto_send(db, draft, auto_send_url)
                force, rep_guidance = False, ""
                if time.monotonic() - started > RUN_BUDGET:
                    break  # anything left is picked up by stranded()
            conv = db.get(models.WaConversation, conv_id)
            conv.last_error = ""
            db.commit()
        except Exception as exc:  # recorded for the rep; never lost silently
            db.rollback()
            conv = db.get(models.WaConversation, conv_id)
            conv.last_error = f"{type(exc).__name__}: {exc}"[:2000]
            conv.status = "awaiting_rep"
            for m in conv.messages:  # a person has them now; the sweep must not loop on a failure
                if m.id in taken:
                    m.processed = 1
            _escalate(conv, "The agent could not answer", pause=False)
            db.commit()
            if auto_send_url and taken:
                _send_holding(db, conv)
            traceback.print_exc()
        finally:
            _release(db, conv_id)
    finally:
        db.close()
    return draft_id


def _transient(exc: Exception) -> bool:
    """Worth another attempt: network trouble, rate limit, overload."""
    return isinstance(exc, (anthropic.APIConnectionError, anthropic.RateLimitError)) or (
        isinstance(exc, anthropic.APIStatusError) and exc.status_code >= 500)


def _run_with_retries(db, conv_id: int, rep_guidance: str, handled: list[int], started: float):
    """Retry the agents on a passing failure. Only the agents are retried,
    never a send, so a customer can't get a reply twice. A refusal or a
    broken output would fail the same way again, so it is not retried."""
    for wait in (*RETRY_WAITS, None):
        try:
            return run_pipeline(db, db.get(models.WaConversation, conv_id), rep_guidance, handled)
        except Exception as exc:
            db.rollback()
            if wait is None or not _transient(exc) or time.monotonic() - started + wait > RUN_BUDGET:
                raise
            traceback.print_exc()
            time.sleep(wait)


def _wait_for_quiet(db, conv_id: int):
    """Customers send bursts ("Hi" / "I need windows" / "3 pieces" / photo):
    wait until they have been quiet for QUIET seconds, then answer once."""
    waited = 0.0
    while waited < MAX_QUIET_WAIT:
        db.expire_all()
        last = db.scalar(select(func.max(models.WaMessage.created_at)).where(
            models.WaMessage.conversation_id == conv_id, models.WaMessage.direction == "in"))
        gap = QUIET - (_now() - last).total_seconds() if last else 0
        if gap <= 0:
            return
        gap = min(gap, MAX_QUIET_WAIT - waited)
        time.sleep(gap)
        waited += gap


def _show_typing(db, conv_id: int):
    """Blue ticks and the typing bubble, only when a reply is coming."""
    if not whatsapp.configured():
        return
    db.expire_all()
    conv = db.get(models.WaConversation, conv_id)
    fresh = [m for m in conv.messages if m.direction == "in" and not m.processed]
    if not fresh or conv.agent_paused or conv.status == "blocked" or _no_reply_needed(conv, fresh):
        return
    last = db.scalar(select(models.WaMessage.wa_message_id).where(
        models.WaMessage.conversation_id == conv_id, models.WaMessage.direction == "in",
        models.WaMessage.wa_message_id.is_not(None)).order_by(models.WaMessage.id.desc()).limit(1))
    if last:
        whatsapp.mark_read(last)


def _is_ack(text: str) -> bool:
    t = re.sub(r"[^\w\s,.!']", "", (text or "").lower()).strip(" ,.!'")
    return not t or bool(ACK.fullmatch(t))


def _no_reply_needed(conv, fresh) -> bool:
    """"ok" / "thanks" after our reply: nothing to answer."""
    outs = [m for m in conv.messages if m.direction == "out"]
    return bool(outs) and "?" not in outs[-1].text and all(m.kind == "text" and _is_ack(m.text) for m in fresh)


def _handled_without_agents(db, conv, fresh) -> bool:
    """Messages that need no AI: a bare acknowledgement, an opt-out, or a
    flood from one number. Marks them read and returns True if handled."""
    texts = [(m.text or "").strip().lower() for m in fresh]
    if any(t in STOP_WORDS for t in texts):
        _escalate(conv, "Customer asked us to stop messaging")
    elif _no_reply_needed(conv, fresh):
        pass
    elif db.scalar(select(func.count(models.AgentDraft.id)).where(
            models.AgentDraft.conversation_id == conv.id,
            models.AgentDraft.created_at > _now() - timedelta(hours=1))) >= RUNS_PER_HOUR:
        _escalate(conv, f"More than {RUNS_PER_HOUR} agent replies in an hour; agent paused")
    else:
        return False
    for m in fresh:
        m.processed = 1
    db.commit()
    return True


def _escalate(conv, reason: str, pause: bool = True):
    """A person is needed. With pause the agent also stops replying until a
    rep hands the conversation back."""
    if not conv.escalation:
        conv.escalated_at = _now()
    conv.escalation = reason[:500]
    if pause:
        conv.agent_paused = 1


def _first_name(conv, draft=None) -> str:
    said = ""
    if draft is not None:
        said = (json.loads(draft.payload_json or "{}").get("triage") or {}).get("customer_name") or ""
    name = (said or conv.profile_name or "").strip()
    return f", {_display_name(name)}" if name else ""


def _send_holding(db, conv):
    try:
        _send(db, conv, HOLDING.format(name=_first_name(conv)), AGENT)
        db.commit()
    except (whatsapp.SendError, HTTPException):
        db.rollback()


def stranded(db) -> list[int]:
    """Conversations whose new messages nobody is working on (a run was
    killed mid-way). Older than STRANDED_MAX_AGE they wait for a person."""
    now = _now()
    W, C = models.WaMessage, models.WaConversation
    return list(db.scalars(
        select(W.conversation_id).join(C, C.id == W.conversation_id)
        .where(W.direction == "in", W.processed == 0,
               W.created_at < now - STRANDED, W.created_at > now - STRANDED_MAX_AGE,
               C.agent_paused == 0, C.status != "blocked",
               or_(C.processing_started_at.is_(None), C.processing_started_at < now - LOCK_STALE))
        .distinct().limit(5)).all())


def _supersede_pending(db, conv):
    for d in conv.drafts:
        if d.status == "pending":
            d.status, d.reviewed_at = "superseded", _now()


def _spec_flow(messages, rep_guidance, trace):
    """extract → verify; one self-correction round if the checker disagrees."""
    spec, t = agents.extract(messages, rep_guidance)
    trace.append(t)
    check, t = agents.verify(messages, spec, rep_guidance)
    trace.append(t)
    if check.overall == "fail":
        feedback = "A checker reviewed your previous extraction and raised these problems; fix them if they are right:\n" + "\n".join(
            [f"- item {c.item_index}: {c.problem}" for c in check.checks if c.verdict != "correct"]
            + [f"- missed: {m}" for m in check.missed_requests])
        spec, t = agents.extract(messages, (rep_guidance + "\n\n" + feedback).strip())
        trace.append(t)
        check, t = agents.verify(messages, spec, rep_guidance)
        trace.append(t)
    return spec, check


def _review(spec, check):
    """Business rules over the agents' output. Returns
    (complete_items, questions, issues_for_rep, confidence)."""
    complete, questions, issues = [], list(spec.questions_for_customer), []
    confidences = []
    for i, item in enumerate(spec.items):
        confidences.append(item.confidence)
        if not (item.product_id and item.width_mm and item.height_mm):
            if not spec.questions_for_customer:
                questions.append(f"Could you confirm the type and size (width × height) for: {item.customer_words}?")
            continue
        row = {"product_id": item.product_id, "width_mm": item.width_mm,
               "height_mm": item.height_mm, "qty": item.qty or 1,
               "glass": item.glass, "colour": item.colour,
               "customer_words": item.customer_words,
               "assumptions": item.assumptions, "unit_conversion": item.unit_conversion,
               "confidence": item.confidence}
        problem = catalog.size_problem(row)
        if problem:
            issues.append(problem)
            questions.append(f"Please confirm the size of the {catalog.product_name(item.product_id).lower()}: "
                             f"is it {item.width_mm} mm wide by {item.height_mm} mm high?")
            continue
        verdict = next((c.verdict for c in check.checks if c.item_index == i), "correct")
        if item.confidence < LOW_CONFIDENCE or verdict == "incorrect":
            # don't hold the whole quote over one doubtful item: ask about it
            issues.append(f"Asked the customer to confirm item {i + 1} ({item.customer_words}): "
                          f"confidence {item.confidence:.2f}, checker {verdict}")
            questions.append(f"Please confirm \"{item.customer_words}\": I have it as "
                             f"{catalog.product_name(item.product_id)}, {item.width_mm} × {item.height_mm} mm, "
                             f"quantity {item.qty or 1}. Is that right? (assumed: {'; '.join(item.assumptions) or 'nothing'})")
            continue
        complete.append(row)
    for c in check.checks:
        if c.verdict != "correct":
            issues.append(f"Checker: item {c.item_index + 1} {c.verdict} — {c.problem}")
    issues += [f"Checker: not quoted — {m}" for m in check.missed_requests]
    issues += [f"Not in catalogue, rep to follow up: {u}" for u in spec.unsupported_requests]
    confidence = min(confidences) if confidences else 0.0
    if check.overall == "fail":
        confidence = min(confidence, 0.5)
    return complete, questions[:3], issues, round(confidence, 2)


def quote_lines(priced: dict) -> str:
    rows = []
    for n, line in enumerate(priced["lines"], 1):
        rows.append(f"{n}. *{line['name']}*\n{line['width_mm']} × {line['height_mm']} mm, "
                    f"quantity {line['qty']}\n{ghs(line['line_total'])}")
    total = priced["totals"]["client_grand_total"]
    labour = round(total - sum(line["line_total"] for line in priced["lines"]), 2)
    rows.append((f"Labour: {ghs(labour)}\n" if labour > 0 else "") + f"*Total: {ghs(total)}*")
    return "\n\n".join(rows)


FALLBACK = {
    "quote": ("Hello {name}, thank you for contacting Fabra.\n\nHere is our price for the items you sent:\n\n"
              + agents.QUOTE_LINES + "\n\nThis is based on the sizes you shared and becomes final after our team "
              "takes site measurements.\n\nView and approve your quotation here:\n" + agents.QUOTE_LINK),
    "ask_details": "Hello {name}, thank you for contacting Fabra.\n\nTo prepare your quotation, please help us with:\n\n{questions}",
    "handoff": "Hello {name}, thank you for your message.\n\nA member of our team will get back to you shortly. 🙏",
    "reply": ("Hello {name}, welcome to Fabra! What would you like a quotation for?\n\nPlease share:\n\n"
              "- Type (window, door, shower, glass door…)\n- Size (width × height)\n- Quantity"),
}
# mid-conversation: no second welcome
FALLBACK_LATER = {
    "quote": ("Here is the price for the items you sent:\n\n" + agents.QUOTE_LINES +
              "\n\nIt is based on your sizes and becomes final after our site measurement.\n\n"
              "View and approve it here:\n" + agents.QUOTE_LINK),
    "ask_details": "To prepare your quotation, please help me with:\n\n{questions}",
    "handoff": "Thank you, {name}. I've passed this on and our team will get back to you on it. 🙏",
    "reply": "Thank you, {name}. I've passed this on and our team will get back to you on it. 🙏",
}
TITLES = {"mr", "mrs", "ms", "miss", "dr", "ing", "eng", "engr", "rev", "pastor", "prof", "auntie", "aunty",
          "uncle", "madam", "maame", "nana", "togbe", "hon", "lawyer", "sir"}


def _display_name(full: str) -> str:
    """First name, or title + name when it starts with one ("Mr. Mensah", not "Mr.")."""
    words = full.split()
    if not words:
        return ""
    if words[0].rstrip(".").lower() in TITLES and len(words) > 1:
        return f"{words[0]} {words[1]}"
    return words[0]


def _unconfirmed(plain: str, said: str) -> list[str]:
    """Addresses or times the company hasn't confirmed. Repeating the
    customer's own location, or a time they set ("your 6pm deadline"), is fine."""
    hits = []
    for m in ADDRESS.finditer(plain):
        place = re.sub(r"[^\w ]", "", plain[m.start():m.end() + 15].lower()).strip()
        if place not in re.sub(r"[^\w ]", "", said):  # the trigger and the place after it
            hits.append(m.group(0))
    for rx in (DURATION, CLOCK):
        for m in rx.finditer(plain):
            theirs = m.group(0).lower().replace(" ", "") in said.replace(" ", "") and \
                "your" in plain[max(0, m.start() - 30):m.start()].lower()
            if not theirs:
                hits.append(m.group(0))
    return hits


def _rule_broken(kind, text, said="") -> str:
    if kind == "quote" and (text.count(agents.QUOTE_LINES) != 1 or text.count(agents.QUOTE_LINK) != 1):
        return "Writer left out the price/link placeholders"
    plain = text.replace(agents.QUOTE_LINES, "")
    if MONEY.search(plain):
        return "Writer mentioned an amount itself"
    if OLD_NAME.search(plain):
        return "Writer used the wrong company name"
    if _unconfirmed(plain, said):
        return "Writer stated an address, a time frame or a time the company hasn't confirmed"
    return ""


def _drop_sentences(text: str, said: str) -> str:
    """The reply minus the sentences that break the address/time rule, with
    its paragraphs kept."""
    lines = []
    for line in text.split("\n"):
        kept = " ".join(p for p in re.split(r"(?<=[.!?🙏])\s+", line) if not _unconfirmed(p, said))
        if kept.strip(" -•") and not re.fullmatch(r"\d+\.", kept.strip()) or not line.strip():
            lines.append(kept)
    return _tidy("\n".join(lines))


def _tidy(text: str) -> str:
    """Spacing the writer can't get wrong: the price block is its own
    paragraph, the link its own line, never more than one blank line."""
    text = re.sub(r"\s*" + re.escape(agents.QUOTE_LINES) + r"\s*", f"\n\n{agents.QUOTE_LINES}\n\n", text)
    text = re.sub(r"\s*" + re.escape(agents.QUOTE_LINK) + r"\.?\s*", f"\n{agents.QUOTE_LINK}\n\n", text)
    return re.sub(r"\n[ \t]*(\n[ \t]*)+", "\n\n", text).strip()


REWRITE = {
    "Writer left out the price/link placeholders": f"keep {agents.QUOTE_LINES} and {agents.QUOTE_LINK} exactly once each",
    "Writer mentioned an amount itself": "write no amounts or prices yourself; the price block shows them",
    "Writer used the wrong company name": f"the company is called {agents.COMPANY}; use no other company name",
    "Writer stated an address, a time frame or a time the company hasn't confirmed":
        "give no address, duration, day or clock time; say the team will confirm or contact them",
}


def _message(kind, brief, messages, rep_guidance, trace, name):
    """Writer agent, with checks; falls back to a fixed template if the
    wording breaks a rule (e.g. contains its own price)."""
    later = any(m.direction == "out" for m in messages)
    templates = FALLBACK_LATER if later else FALLBACK
    # replace, not str.format: format would turn the {{QUOTE_LINK}} placeholders into {QUOTE_LINK}
    template = templates["handoff" if kind == "reply" and brief.get("customer_questions") else kind]
    fallback = (template.replace("{name}", name or "there")
                .replace("{questions}", "\n".join(f"{n}. {q}" for n, q in enumerate(brief.get("questions", []), 1))))
    said = " ".join((m.text or "") for m in messages if m.direction == "in").lower()
    guidance, broken = rep_guidance, ""
    for attempt in range(2):  # one rewrite with the rule spelled out before the fixed wording
        try:
            reply, t = agents.write(kind, brief, messages, guidance)
            trace.append(t)
            text = _tidy(reply.message)
        except Exception as exc:
            trace.append({"agent": "write", "error": str(exc)})
            return fallback, ["Writer failed; standard wording used"]
        notes = [f"Customer asked something the agent can't answer yet: {q}" for q in reply.needs_team]
        broken = _rule_broken(kind, text, said)
        if not broken:
            return text, notes
        trace.append({"agent": "guard", "output": {"problem": broken}})
        if attempt == 1 and broken.startswith("Writer stated"):
            trimmed = _drop_sentences(text, said)  # keep the answer, lose the promise
            if len(trimmed) >= 25 and not _rule_broken(kind, trimmed, said):
                return trimmed, notes + [f"{broken}; that sentence was removed"]
        guidance = (rep_guidance + f"\n\nRewrite your reply: {REWRITE[broken]}.").strip()
    return fallback, notes + [f"{broken}; standard wording used"]


def _line_keys(priced: dict | None) -> list[tuple]:
    if not priced:
        return []
    return sorted((l["product_id"], l["width_mm"], l["height_mm"], l["qty"], l.get("glass"), l.get("colour"))
                  for l in priced["lines"])


def _last_sent_quote(conv) -> dict | None:
    sent = [d for d in conv.drafts if d.kind == "quote" and d.status == "sent"]
    if not sent:
        return None
    return json.loads(max(sent, key=lambda d: d.id).payload_json or "{}").get("priced")


def _quoted_items(conv) -> list[str]:
    """What we last quoted this customer, so questions about it can be answered."""
    items = json.loads(conv.spec_json or "{}").get("items", [])
    return [f"{catalog.product_name(i['product_id'])} {i['width_mm']}×{i['height_mm']} mm × {i['qty']}"
            for i in items]


def _quote_status(db, conv) -> str:
    """Where the customer's latest quote stands in the BMS. They approve it on
    the web page, so the chat alone doesn't show it."""
    project = db.get(models.Project, conv.project_id) if conv.project_id else None
    if project is None:
        return ""
    return {"accepted": "approved", "lost": "declined"}.get(project.status, "waiting for approval")


def _location_asked(conv) -> bool:
    """Asked once already: a customer who ignores it still gets the price."""
    return any(d.status == "sent" and json.loads(d.payload_json or "{}").get("asked_location")
               for d in conv.drafts)


def run_pipeline(db, conv, rep_guidance: str = "", handled=()) -> models.AgentDraft:
    """handled: ids of the inbound messages this run answers; they are marked
    read in the same commit as the draft, so a run killed mid-way leaves
    them unread for stranded() to pick up again."""
    messages = list(conv.messages)[-HISTORY:]
    trace: list = []
    _supersede_pending(db, conv)

    tri, t = agents.triage(messages, rep_guidance)
    trace.append(t)
    name = _display_name(tri.customer_name or conv.profile_name or "")
    payload: dict = {"triage": tri.model_dump()}
    issues: list[str] = []
    needs_attention = False
    confidence = 1.0

    # a voice note is only a reason to hand over when it is what we are answering now
    new = [m for m in messages if m.id in handled] or [m for m in messages if m.direction == "in"][-1:]
    voice_only = bool(new) and all(m.kind == "audio" and not m.text for m in new)
    if voice_only:
        tri.needs_human, tri.human_reason = True, tri.human_reason or "Customer sent a voice note"

    asked = tri.customer_questions
    already_told = bool(conv.escalation)  # the customer already knows the team will follow up
    team_follow_up = ""
    if tri.technical_team:
        tri.needs_human = True
        tri.human_reason = tri.human_reason or "Curtain wall / large commercial project: technical team to quote"
    if tri.needs_human or tri.intent in HANDOFF_INTENTS:
        # a rep is flagged, but the agent still does what it can (price, answer)
        team_follow_up = tri.human_reason or f"Intent: {tri.intent}"
        issues.append(team_follow_up)
        _escalate(conv, team_follow_up, pause=False)
    if voice_only or tri.technical_team or tri.intent in FULL_HANDOFF_INTENTS:
        kind, needs_attention = "handoff", True
        brief = {"customer_name": name, "situation": tri.summary, "team_already_told": already_told,
                 "voice_note": voice_only, "technical_team": tri.technical_team}
        conv.status = "handoff"
    elif tri.intent not in QUOTE_INTENTS:
        # greeting, thanks, general or quote questions: answer like a rep would
        kind = "reply"
        brief = {"customer_name": name, "situation": tri.summary, "customer_questions": asked,
                 "quote_already_sent": _quoted_items(conv)}
        needs_attention = tri.intent == "other" or bool(team_follow_up)
        if tri.intent == "other":
            issues.append(f"Unusual message: {tri.summary}")
        conv.status = "handoff" if team_follow_up else "awaiting_rep"
    else:
        team_issues = issues
        spec, check = _spec_flow(messages, rep_guidance, trace)
        complete, questions, issues, confidence = _review(spec, check)
        issues = team_issues + issues
        payload.update(spec=spec.model_dump(), verification=check.model_dump())
        location = tri.site_location or ""
        if not location and tri.intent == "quote_change":
            location = json.loads(conv.spec_json or "{}").get("location", "")
        priced = None if questions or not complete else catalog.price_items(complete, location)
        unchanged = priced is not None and _line_keys(priced) == _line_keys(_last_sent_quote(conv))
        if not location and not unchanged and not _location_asked(conv):
            if not questions and not complete:
                questions = [NO_DETAILS]
            questions.append(ASK_LOCATION)
            payload["asked_location"] = True
        if questions or not complete:
            kind = "ask_details"
            if not questions:
                questions = [NO_DETAILS]
            brief = {"customer_name": name, "questions": questions, "customer_questions": asked,
                     "already_understood": [f"{catalog.product_name(i['product_id'])} {i['width_mm']}×{i['height_mm']} mm × {i['qty']}" for i in complete]}
            payload["questions"] = questions
        elif unchanged:
            # nothing changed since the quote they already have: answer, don't re-send it
            kind = "reply"
            brief = {"customer_name": name, "situation": tri.summary, "customer_questions": asked,
                     "quote_already_sent": _quoted_items(conv)}
        else:
            kind = "quote"
            payload["priced"] = priced
            payload["quote_lines"] = quote_lines(priced)
            brief = {"customer_name": name,
                     "items": [f"{l['name']} {l['width_mm']}×{l['height_mm']} mm × {l['qty']}" for l in priced["lines"]],
                     "assumptions": sorted({a for i in complete for a in i["assumptions"]}),
                     "customer_questions": asked,
                     "not_quoted_rep_will_follow_up": spec.unsupported_requests}
            last = _last_sent_quote(conv)
            if last:
                brief["quote_already_sent"] = _quoted_items(conv)
                brief["total_changed"] = abs(last["totals"]["client_grand_total"]
                                             - priced["totals"]["client_grand_total"]) > 0.5
            conv.spec_json = json.dumps({"items": complete, "location": location})
            # held for a rep only when an item may be missing from the price;
            # side questions (currency, coverage…) are flagged but don't block it
            payload["hold"] = [f"Checker: not quoted — {m}" for m in check.missed_requests]
        needs_attention = bool(issues) or confidence < LOW_CONFIDENCE
        conv.status = "handoff" if team_follow_up else "awaiting_rep"
    if kind != "handoff":
        brief.update(team_follow_up=team_follow_up, team_already_told=already_told)
    if kind != "quote":  # a new quote needs its own approval
        brief["quote_status"] = _quote_status(db, conv)

    text, writer_notes = _message(kind, brief, messages, rep_guidance, trace, name)
    issues += writer_notes
    # what a person still has to pick up after this reply goes out
    payload["follow_up"] = ([team_follow_up] if team_follow_up else []) + \
        [n for n in writer_notes if n.startswith("Customer asked")] + \
        ([f"Not in catalogue: {u}" for u in payload["spec"]["unsupported_requests"]] if "spec" in payload else []) + \
        ([f"Unusual message: {tri.summary}"] if tri.intent == "other" else [])
    needs_attention = needs_attention or bool(writer_notes)
    if kind == "quote":
        text = text.replace(agents.QUOTE_LINES, payload["quote_lines"])
    payload.update(issues=issues, trace=trace, rep_guidance=rep_guidance)
    draft = models.AgentDraft(
        conversation_id=conv.id, kind=kind, message=text,
        payload_json=json.dumps(payload, default=str), confidence=confidence,
        needs_attention=1 if needs_attention else 0)
    db.add(draft)
    for m in conv.messages:
        if m.id in handled:
            m.processed = 1
    conv.updated_at = _now()
    db.commit()
    return draft


# ── rep actions ─────────────────────────────────────────────────────────────

def _check_window(conv):
    if conv.last_inbound_at and _now() - conv.last_inbound_at > WINDOW:
        raise HTTPException(409, "More than 24 hours since the customer's last message; "
                                 "WhatsApp only allows an approved template now.")


def _send(db, conv, text: str, who: str):
    """Send (or simulate) and log the outbound message."""
    _check_window(conv)
    wa_id = whatsapp.send_text(conv.wa_id, text) if whatsapp.configured() else None
    db.add(models.WaMessage(conversation_id=conv.id, direction="out", wa_message_id=wa_id,
                            kind="text", text=text, sent_by=who, processed=1, created_at=_now()))
    return wa_id


def _revisable_project(db, conv, payload, n_lines: int):
    """The customer's open WhatsApp quote when this draft changes it, so the
    BMS gets a revision instead of a second lead. None when a new quote is
    needed: nothing sent yet, already accepted/lost, or an item was dropped
    (a sent item can't be removed, so that becomes a fresh quote)."""
    if (payload.get("triage") or {}).get("intent") != "quote_change" or not conv.project_id:
        return None
    project = db.get(models.Project, conv.project_id)
    if project is None or project.status in ("accepted", "lost"):
        return None
    if not {i.ref for i in project.items} <= {f"WA-{n}" for n in range(1, n_lines + 1)}:
        return None
    return project


def _create_bms_quote(db, conv, draft, payload, reviewer) -> models.Project:
    from .. import main as bms
    priced = payload["priced"]
    location = (json.loads(conv.spec_json or "{}")).get("location", "")
    fresh = catalog.price_items(
        [{k: l[k] for k in ("product_id", "width_mm", "height_mm", "qty", "glass", "colour")}
         for l in priced["lines"]], location)
    if abs(fresh["totals"]["client_grand_total"] - priced["totals"]["client_grand_total"]) > 0.5:
        raise HTTPException(409, "Prices changed since this draft was prepared. Regenerate it.")
    project = _revisable_project(db, conv, payload, len(priced["lines"]))
    if project is None:
        said, profile = (payload["triage"].get("customer_name") or "").strip(), (conv.profile_name or "").strip()
        # prefer the fuller of the two when one is part of the other ("Ama" vs "Ama Owusu")
        name = (profile if said and said.lower() in profile.lower() else said or profile) or f"+{conv.wa_id}"
        families = {l["family"] for l in priced["lines"]}
        lead = bms.create_lead(schemas.LeadIn(
            name=f"{name} — WhatsApp quote", contact_name=name, phone=f"+{conv.wa_id}",
            site=location, source="WhatsApp",
            product_type="Frameless" if families == {"frameless"} else "Frame",
            sales_executive=reviewer, note=payload["triage"].get("summary", "")), db)
        bms.create_quote_workspace(schemas.QuoteWorkspaceIn(lead_id=lead["id"]), db)
        lead_row = db.get(models.Lead, lead["id"])
        project = db.get(models.Project, lead_row.project_id)
        conv.lead_id = lead_row.id
    # same refs as the first quote: an existing item is updated (a new
    # revision of its quote), a new one is added
    for i, line in enumerate(priced["lines"], 1):
        design = catalog.build_design(line, ref=f"WA-{i}", location=location)
        bms.save_design(schemas.DesignQuoteIn(
            project_id=project.id, design=schemas.DesignIn(**design)), db)
    db.refresh(project)
    conv.project_id, draft.project_id = project.id, project.id
    db.commit()
    return project


def approve(db, draft_id: int, reviewer: str, message: str | None, public_url: str) -> dict:
    from .. import main as bms
    draft = db.get(models.AgentDraft, draft_id)
    if draft is None:
        raise HTTPException(404, "Draft not found")
    if draft.status not in ("pending", "send_failed"):
        raise HTTPException(409, f"This draft is already {draft.status}")
    conv = draft.conversation
    payload = json.loads(draft.payload_json or "{}")
    text = (message if message is not None else draft.message).strip()
    if not text:
        raise HTTPException(400, "Message is empty")
    _check_window(conv)
    project = None
    if draft.kind == "quote":
        if agents.QUOTE_LINK not in text:
            raise HTTPException(400, f"Keep {agents.QUOTE_LINK} in the message — it becomes the quotation link")
        project = (db.get(models.Project, draft.project_id) if draft.project_id
                   else _create_bms_quote(db, conv, draft, payload, reviewer))
        link = f"{public_url.rstrip('/')}/share/quote/{bms.project_share_token(project.id)}"
        text = text.replace(agents.QUOTE_LINK, link)
    try:
        wa_id = _send(db, conv, text, reviewer)
    except whatsapp.SendError as exc:
        draft.status, draft.review_note = "send_failed", str(exc)
        draft.reviewed_by, draft.reviewed_at = reviewer, _now()
        db.commit()
        raise HTTPException(502, str(exc))
    draft.status, draft.reviewed_by, draft.reviewed_at = "sent", reviewer, _now()
    draft.message = text
    if reviewer != AGENT:  # a person dealt with it
        conv.escalation = ""
        if draft.kind == "quote":  # the held quote is out: the agent carries on
            conv.agent_paused, conv.paused_by = 0, ""
    db.commit()  # recorded as sent before anything else can fail: never sent twice
    if project is not None:
        bms._process_quote_workspace_status(db, project, "Sent", reviewer)
        conv.status = "quoted"
    elif draft.kind == "handoff":
        conv.status = "handoff"
    else:
        conv.status = "awaiting_customer"
    db.commit()
    return {"sent": True, "simulated": wa_id is None,
            "project_id": project.id if project else None}


def _auto_send(db, draft, public_url: str):
    """Send the agent's reply itself. A flagged quote is held for a rep and
    the customer gets a short holding message, so no wrong price goes out."""
    conv = draft.conversation
    payload = json.loads(draft.payload_json or "{}")
    issues = payload.get("issues") or []
    hold = payload.get("hold") or []
    if draft.kind == "quote" and hold:
        checking = CHECKING.format(name=_first_name(conv, draft))
        last_out = next((m.text for m in reversed(conv.messages) if m.direction == "out"), "")
        if last_out != checking:  # never the same holding line twice in a row
            _send(db, conv, checking, AGENT)
        conv.status = "awaiting_rep"
        _escalate(conv, "Quote held for checking: " + hold[0])
        db.commit()
        return
    approve(db, draft.id, AGENT, None, public_url)
    follow_up = payload.get("follow_up") or []
    if follow_up and draft.kind != "handoff":  # sent, but something is left for a rep
        # the headline reason only; the full list stays on the draft's issues
        _escalate(conv, follow_up[0], pause=False)
        db.commit()


def quote_approved(project_id: int):
    """The customer approved a quotation on its web page: confirm it in their
    chat and flag a rep for the measurement and deposit. Runs after the page
    has its answer, so a WhatsApp problem can't affect the approval."""
    with SessionLocal() as db:
        conv = db.scalar(select(models.WaConversation).join(models.AgentDraft).where(
            models.AgentDraft.project_id == project_id).limit(1))
        if conv is None or conv.status == "blocked":
            return
        reason = "Customer approved the quotation: arrange the site measurement and deposit"
        if not conv.agent_paused:  # otherwise the rep handling the chat answers
            try:
                _send(db, conv, APPROVED.format(name=_first_name(conv)), AGENT)
                conv.status = "awaiting_customer"
            except (whatsapp.SendError, HTTPException, httpx.HTTPError):
                reason += " (no WhatsApp confirmation was sent)"
        # keep an open reason (e.g. a complaint) visible next to this one
        _escalate(conv, f"{reason}. Also: {conv.escalation}" if conv.escalation else reason, pause=False)
        conv.updated_at = _now()
        db.commit()


def reject(db, draft_id: int, reviewer: str, note: str):
    draft = db.get(models.AgentDraft, draft_id)
    if draft is None:
        raise HTTPException(404, "Draft not found")
    if draft.status != "pending":
        raise HTTPException(409, f"This draft is already {draft.status}")
    draft.status, draft.reviewed_by, draft.review_note, draft.reviewed_at = "rejected", reviewer, note, _now()
    db.commit()


def manual_reply(db, conv_id: int, reviewer: str, text: str):
    conv = db.get(models.WaConversation, conv_id)
    if conv is None:
        raise HTTPException(404, "Conversation not found")
    if not text.strip():
        raise HTTPException(400, "Message is empty")
    _supersede_pending(db, conv)
    try:
        _send(db, conv, text.strip(), reviewer)
    except whatsapp.SendError as exc:
        raise HTTPException(502, str(exc))
    conv.status = "awaiting_customer"
    _take(conv, reviewer)  # a rep who replies has taken the conversation over
    _mark_read(conv)
    db.commit()


def _conv(db, conv_id: int):
    conv = db.get(models.WaConversation, conv_id)
    if conv is None:
        raise HTTPException(404, "Conversation not found")
    return conv


def _take(conv, reviewer: str):
    conv.agent_paused, conv.paused_by, conv.escalation = 1, reviewer, ""


def _mark_read(conv):
    for m in conv.messages:
        if m.direction == "in":
            m.processed = 1


def take_over(db, conv_id: int, reviewer: str):
    """The agent stops replying; this rep answers from the inbox."""
    _take(_conv(db, conv_id), reviewer)
    db.commit()


def hand_back(db, conv_id: int):
    """The rep is done: clear the flag and let the agent answer new messages
    (what was already said is treated as handled)."""
    conv = _conv(db, conv_id)
    conv.agent_paused, conv.paused_by, conv.escalation, conv.last_error = 0, "", "", ""
    if conv.status in ("handoff", "awaiting_rep"):
        conv.status = "awaiting_customer"
    _mark_read(conv)
    db.commit()


def set_blocked(db, conv_id: int, blocked: bool):
    """Spam or abuse: messages are still stored, nothing is answered or flagged."""
    conv = _conv(db, conv_id)
    conv.status = "blocked" if blocked else "awaiting_customer"
    conv.agent_paused, conv.escalation = (1, "") if blocked else (0, conv.escalation)
    _mark_read(conv)
    db.commit()


def window_open(conv) -> bool:
    return not conv.last_inbound_at or _now() - conv.last_inbound_at <= WINDOW


def send_followup(db, conv_id: int, reviewer: str):
    """After the 24-hour window only an approved template may be sent. When
    the customer replies to it, the window opens again."""
    conv = _conv(db, conv_id)
    name = whatsapp.followup_template()
    wa_id = None
    if whatsapp.configured():
        if not name:
            raise HTTPException(409, "Set WHATSAPP_FOLLOWUP_TEMPLATE to an approved template name")
        try:
            wa_id = whatsapp.send_template(conv.wa_id, name)
        except whatsapp.SendError as exc:
            raise HTTPException(502, str(exc))
    db.add(models.WaMessage(conversation_id=conv.id, direction="out", wa_message_id=wa_id,
                            kind="text", text=f"[Follow-up template: {name or 'not set'}]",
                            sent_by=reviewer, processed=1))
    conv.updated_at = _now()
    db.commit()


def record_delivery_failures(db, failures: list[tuple[str, str]]):
    """WhatsApp reported that a message we sent never arrived."""
    for wa_id, reason in failures:
        m = db.scalar(select(models.WaMessage).where(models.WaMessage.wa_message_id == wa_id))
        if m is not None:
            _escalate(m.conversation, f"WhatsApp did not deliver our message: {reason}", pause=False)
    db.commit()


def needs_you(conv) -> str:
    """Why a person should look at this conversation now, or ''."""
    if conv.status == "blocked":
        return ""
    if conv.escalation:
        return conv.escalation
    if conv.last_error:
        return "Agent error"
    if any(d.status in ("pending", "send_failed") for d in conv.drafts):
        return "Draft waiting"
    waiting = [m for m in conv.messages if m.direction == "in" and not m.processed]
    if waiting and conv.agent_paused:
        return "Customer is waiting for a reply"
    if waiting and not conv.processing_started_at and _now() - waiting[0].created_at > timedelta(minutes=2):
        return "Not answered"
    return ""
