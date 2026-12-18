"""The coordinator: plain Python, no AI. It decides which specialist runs
next, applies the business rules, and turns an approved draft into real BMS
records (lead → quote workspace → items → Sent) plus a WhatsApp message.

Replies to inbound WhatsApp messages are sent by the agent itself. A quote
the checks flag waits for a rep; the customer is told it is being checked.
"""
import json
import re
import traceback
from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import select, update, or_

from .. import models, schemas
from ..database import SessionLocal
from . import catalog, specialists as agents, whatsapp

LOW_CONFIDENCE = 0.75
LOCK_STALE = timedelta(minutes=6)
WINDOW = timedelta(hours=24)  # WhatsApp customer-service window for free-form replies
IMAGE_MIMES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
HISTORY = 30
HANDOFF_INTENTS = ("payment_proof", "complaint", "accept_quote")
QUOTE_INTENTS = ("quote_request", "more_details", "quote_change")
MONEY = re.compile(r"(GH₵|GHS|₵|cedi)", re.I)
AGENT = "Sofaamy Assistant"
CHECKING = ("Thank you{name}. Our team is checking the details of your quotation "
            "and will send it to you shortly. 🙏")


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
    Returns the id of the last draft created (or None)."""
    db = SessionLocal()
    draft_id = None
    try:
        if not _acquire(db, conv_id):
            return None
        try:
            for _ in range(3):
                conv = db.get(models.WaConversation, conv_id)
                db.refresh(conv)
                fresh = [m for m in conv.messages if m.direction == "in" and not m.processed]
                if not fresh and not force:
                    break
                for m in fresh:
                    m.processed = 1
                db.commit()
                draft = run_pipeline(db, conv, rep_guidance)
                draft_id = draft.id
                if auto_send_url:
                    _auto_send(db, draft, auto_send_url)
                force, rep_guidance = False, ""
            conv = db.get(models.WaConversation, conv_id)
            conv.last_error = ""
            db.commit()
        except Exception as exc:  # recorded for the rep; never lost silently
            db.rollback()
            conv = db.get(models.WaConversation, conv_id)
            conv.last_error = f"{type(exc).__name__}: {exc}"[:2000]
            conv.status = "awaiting_rep"
            db.commit()
            traceback.print_exc()
        finally:
            _release(db, conv_id)
    finally:
        db.close()
    return draft_id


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
        if item.confidence < LOW_CONFIDENCE:
            issues.append(f"Low confidence on item {i + 1} ({item.customer_words}): {item.confidence:.2f}")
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
        rows.append(f"{n}. {line['name']} — {line['width_mm']} × {line['height_mm']} mm"
                    f" × {line['qty']}: {ghs(line['line_total'])}")
    total = priced["totals"]["client_grand_total"]
    labour = round(total - sum(line["line_total"] for line in priced["lines"]), 2)
    if labour > 0:
        rows.append(f"Labour: {ghs(labour)}")
    rows.append(f"*Total: {ghs(total)}*")
    return "\n".join(rows)


FALLBACK = {
    "quote": ("Hello {name}, thank you for contacting Sofaamy. Here is our price for the items you sent:\n\n"
              + agents.QUOTE_LINES + "\n\nThis is based on the sizes you shared and becomes final after our team "
              "takes site measurements. View and approve the full quotation here: " + agents.QUOTE_LINK),
    "ask_details": "Hello {name}, thank you for contacting Sofaamy. To prepare your quotation, please help us with:\n{questions}",
    "handoff": "Hello {name}, thank you for your message. A member of our team will get back to you shortly. 🙏",
    "reply": "Hello {name}, welcome to Sofaamy! What would you like a quotation for? Please share the type (window, door, shower, glass door…), the sizes (width × height) and the quantity.",
}


def _message(kind, brief, messages, rep_guidance, trace, name):
    """Writer agent, with checks; falls back to a fixed template if the
    wording breaks a rule (e.g. contains its own price)."""
    fallback = FALLBACK[kind].format(
        name=name or "there",
        questions="\n".join(f"• {q}" for q in brief.get("questions", [])))
    if kind == "reply" and brief.get("customer_questions"):
        fallback = FALLBACK["handoff"].format(name=name or "there")
    try:
        reply, t = agents.write(kind, brief, messages, rep_guidance)
        trace.append(t)
        text = reply.message.strip()
    except Exception as exc:
        trace.append({"agent": "write", "error": str(exc)})
        return fallback, ["Writer failed; standard wording used"]
    notes = [f"Customer asked something the agent can't answer yet: {q}" for q in reply.needs_team]
    if kind == "quote":
        if text.count(agents.QUOTE_LINES) != 1 or text.count(agents.QUOTE_LINK) != 1:
            return fallback, notes + ["Writer left out the price/link placeholders; standard wording used"]
    if MONEY.search(text.replace(agents.QUOTE_LINES, "")):
        return fallback, notes + ["Writer mentioned money itself; standard wording used"]
    return text, notes


def _quoted_items(conv) -> list[str]:
    """What we last quoted this customer, so questions about it can be answered."""
    items = json.loads(conv.spec_json or "{}").get("items", [])
    return [f"{catalog.product_name(i['product_id'])} {i['width_mm']}×{i['height_mm']} mm × {i['qty']}"
            for i in items]


def run_pipeline(db, conv, rep_guidance: str = "") -> models.AgentDraft:
    messages = list(conv.messages)[-HISTORY:]
    trace: list = []
    _supersede_pending(db, conv)

    tri, t = agents.triage(messages, rep_guidance)
    trace.append(t)
    name = (tri.customer_name or conv.profile_name or "").split(" ")[0]
    payload: dict = {"triage": tri.model_dump()}
    issues: list[str] = []
    needs_attention = False
    confidence = 1.0

    if any(m.kind == "audio" and not m.text for m in messages[-3:]):
        tri.needs_human, tri.human_reason = True, tri.human_reason or "Customer sent a voice note"

    asked = tri.customer_questions
    if tri.needs_human or tri.intent in HANDOFF_INTENTS:
        kind, needs_attention = "handoff", True
        issues.append(tri.human_reason or f"Intent: {tri.intent}")
        brief = {"customer_name": name, "situation": tri.summary}
        conv.status = "handoff"
    elif tri.intent not in QUOTE_INTENTS:
        # greeting, thanks, general or quote questions: answer like a rep would
        kind = "reply"
        brief = {"customer_name": name, "situation": tri.summary, "customer_questions": asked,
                 "quote_already_sent": _quoted_items(conv)}
        needs_attention = tri.intent == "other"
        if needs_attention:
            issues.append(f"Unusual message: {tri.summary}")
        conv.status = "awaiting_rep"
    else:
        spec, check = _spec_flow(messages, rep_guidance, trace)
        complete, questions, issues, confidence = _review(spec, check)
        payload.update(spec=spec.model_dump(), verification=check.model_dump())
        if questions or not complete:
            kind = "ask_details"
            if not questions:
                questions = ["Please share the type of window/door/glass, the size (width × height) and the quantity."]
            brief = {"customer_name": name, "questions": questions, "customer_questions": asked,
                     "already_understood": [f"{catalog.product_name(i['product_id'])} {i['width_mm']}×{i['height_mm']} mm × {i['qty']}" for i in complete]}
            payload["questions"] = questions
        else:
            kind = "quote"
            priced = catalog.price_items(complete, tri.site_location or "")
            payload["priced"] = priced
            payload["quote_lines"] = quote_lines(priced)
            brief = {"customer_name": name,
                     "items": [f"{l['name']} {l['width_mm']}×{l['height_mm']} mm × {l['qty']}" for l in priced["lines"]],
                     "assumptions": sorted({a for i in complete for a in i["assumptions"]}),
                     "customer_questions": asked,
                     "not_quoted_rep_will_follow_up": spec.unsupported_requests}
            conv.spec_json = json.dumps({"items": complete, "location": tri.site_location or ""})
        needs_attention = bool(issues) or confidence < LOW_CONFIDENCE
        conv.status = "awaiting_rep"

    text, writer_notes = _message(kind, brief, messages, rep_guidance, trace, name)
    issues += writer_notes
    needs_attention = needs_attention or bool(writer_notes)
    if kind == "quote":
        text = text.replace(agents.QUOTE_LINES, payload["quote_lines"])
    payload.update(issues=issues, trace=trace, rep_guidance=rep_guidance)
    draft = models.AgentDraft(
        conversation_id=conv.id, kind=kind, message=text,
        payload_json=json.dumps(payload, default=str), confidence=confidence,
        needs_attention=1 if needs_attention else 0)
    db.add(draft)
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
                            kind="text", text=text, sent_by=who, processed=1))
    return wa_id


def _create_bms_quote(db, conv, draft, payload, reviewer) -> models.Project:
    from .. import main as bms
    priced = payload["priced"]
    location = (json.loads(conv.spec_json or "{}")).get("location", "")
    fresh = catalog.price_items(
        [{k: l[k] for k in ("product_id", "width_mm", "height_mm", "qty", "glass", "colour")}
         for l in priced["lines"]], location)
    if abs(fresh["totals"]["client_grand_total"] - priced["totals"]["client_grand_total"]) > 0.5:
        raise HTTPException(409, "Prices changed since this draft was prepared. Regenerate it.")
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
    for i, line in enumerate(priced["lines"], 1):
        design = catalog.build_design(line, ref=f"WA-{i}", location=location)
        bms.save_design(schemas.DesignQuoteIn(
            project_id=project.id, design=schemas.DesignIn(**design)), db)
    db.refresh(project)
    conv.lead_id, conv.project_id, draft.project_id = lead_row.id, project.id, project.id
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
    if project is not None:
        bms._process_quote_workspace_status(db, project, "Sent", reviewer)
        conv.status = "quoted"
    elif draft.kind == "handoff":
        conv.status = "handoff"
    else:
        conv.status = "awaiting_customer"
    draft.status, draft.reviewed_by, draft.reviewed_at = "sent", reviewer, _now()
    draft.message = text
    db.commit()
    return {"sent": True, "simulated": wa_id is None,
            "project_id": project.id if project else None}


def _auto_send(db, draft, public_url: str):
    """Send the agent's reply itself. A flagged quote is held for a rep and
    the customer gets a short holding message, so no wrong price goes out."""
    if draft.kind == "quote" and draft.needs_attention:
        conv = draft.conversation
        name = (json.loads(draft.payload_json or "{}").get("triage") or {}).get("customer_name") or ""
        _send(db, conv, CHECKING.format(name=f", {name.split(' ')[0]}" if name else ""), AGENT)
        conv.status = "awaiting_rep"
        db.commit()
        return
    approve(db, draft.id, AGENT, None, public_url)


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
    db.commit()
