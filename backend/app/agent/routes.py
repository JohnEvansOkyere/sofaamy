"""HTTP surface of the WhatsApp quote agent: Meta webhook + the rep inbox."""
import base64
import json
import os
from datetime import datetime, time

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import models
from ..database import get_db
from . import catalog, coordinator, specialists, whatsapp

router = APIRouter()


def _public_url(request: Request) -> str:
    return os.environ.get("PUBLIC_APP_URL") or str(request.base_url)


# ── Meta webhook ────────────────────────────────────────────────────────────

@router.get("/api/whatsapp/webhook")
def verify_webhook(request: Request):
    q = request.query_params
    token = os.environ.get("WHATSAPP_VERIFY_TOKEN", "")
    if q.get("hub.mode") == "subscribe" and token and q.get("hub.verify_token") == token:
        return Response(q.get("hub.challenge", ""), media_type="text/plain")
    raise HTTPException(403, "Verification failed")


@router.post("/api/whatsapp/webhook")
async def receive_webhook(request: Request, background: BackgroundTasks,
                          db: Session = Depends(get_db)):
    raw = await request.body()
    if not whatsapp.signature_ok(raw, request.headers.get("X-Hub-Signature-256")):
        raise HTTPException(401, "Bad signature")
    payload = json.loads(raw or b"{}")
    coordinator.record_delivery_failures(db, whatsapp.parse_failures(payload))
    conv_ids = set()
    for msg in whatsapp.parse_webhook(payload):
        media = None
        if msg["media_id"] and msg["kind"] in ("image", "document"):
            try:
                media = whatsapp.download_media(msg["media_id"])
            except Exception as exc:  # keep the message; the agent sees it without the file
                msg["text"] = (msg["text"] + f"\n[attachment could not be downloaded: {exc}]").strip()
        conv = coordinator.record_inbound(db, msg, media)
        if conv is not None:
            conv_ids.add(conv.id)
    # Meta wants a fast 200; the agents run after the response is sent.
    # Each delivery (status updates included) also restarts killed runs.
    for conv_id in conv_ids | set(coordinator.stranded(db)):
        background.add_task(coordinator.process_conversation, conv_id,
                            auto_send_url=_public_url(request))
    return {"ok": True}


# ── rep inbox ───────────────────────────────────────────────────────────────

@router.get("/api/agent/status")
def agent_status():
    return {"whatsapp_live": whatsapp.configured(), "model": specialists.MODEL,
            "fast_model": specialists.FAST_MODEL,
            "followup_template": whatsapp.followup_template()}


def _draft_payload(d: models.AgentDraft) -> dict:
    payload = json.loads(d.payload_json or "{}")
    return {
        "id": d.id, "kind": d.kind, "status": d.status, "message": d.message,
        "confidence": d.confidence, "needs_attention": bool(d.needs_attention),
        "reviewed_by": d.reviewed_by, "review_note": d.review_note,
        "project_id": d.project_id, "created_at": d.created_at.isoformat(),
        "issues": payload.get("issues", []),
        "summary": (payload.get("triage") or {}).get("summary", ""),
        "intent": (payload.get("triage") or {}).get("intent", ""),
        "lines": (payload.get("priced") or {}).get("lines", []),
        "totals": (payload.get("priced") or {}).get("totals"),
        "questions": payload.get("questions", []),
        "trace": payload.get("trace", []),
    }


KIND_WORDS = {"quote": "a quote", "ask_details": "questions for the customer",
              "handoff": "a handoff to the team", "reply": "a reply"}


def _step(t: dict) -> str:
    """One agent call from the trace, in plain words."""
    out, agent = t.get("output") or {}, t.get("agent", "")
    if t.get("error"):
        return f"{agent.capitalize()} failed: {t['error'][:160]}"
    if agent == "triage":
        return f"Understood: {out.get('summary', '')}"
    if agent == "extract":
        items = out.get("items") or []
        sized = [f"{i.get('qty') or '?'} × {catalog.product_name(i['product_id']) if i.get('product_id') else 'unclear item'} "
                 f"{i.get('width_mm') or '?'}×{i.get('height_mm') or '?'}" for i in items]
        return "Read: " + ("; ".join(sized) if sized else "no items yet")
    if agent == "verify":
        problems = [c["problem"] for c in out.get("checks", []) if c.get("verdict") != "correct" and c.get("problem")]
        problems += out.get("missed_requests", [])
        return "Checker agreed" if out.get("overall") == "pass" else "Checker disagreed: " + "; ".join(problems)[:240]
    if agent == "write":
        return "Wrote the message"
    return agent


def _timeline(conv) -> list[dict]:
    """Everything the agent and the reps did in this conversation, oldest first."""
    events = [{"at": m.created_at, "type": "message_in" if m.direction == "in" else "message_out",
               "text": ("Customer: " if m.direction == "in" else f"Sent by {m.sent_by or 'team'}: ")
               + (m.text or f"[{m.kind}]")[:140]} for m in conv.messages]
    for d in conv.drafts:
        payload = json.loads(d.payload_json or "{}")
        trace = payload.get("trace", [])
        events.append({
            "at": d.created_at, "type": "draft", "draft_id": d.id, "kind": d.kind,
            "text": f"Agent prepared {KIND_WORDS.get(d.kind, d.kind)}"
                    + (f" · {ghs_total}" if (ghs_total := _total(payload)) else ""),
            "steps": [_step(t) for t in trace],
            "flags": payload.get("issues", []) if d.needs_attention else [],
            "tokens": sum(t.get("input_tokens", 0) + t.get("output_tokens", 0) for t in trace),
            "guidance": payload.get("rep_guidance", ""),
        })
        if d.reviewed_at and d.status != "sent":  # a sent draft shows as the outgoing message
            verb = {"rejected": f"Rejected by {d.reviewed_by}",
                    "superseded": "Replaced: the customer wrote again",
                    "send_failed": f"Sending failed ({d.reviewed_by})"}.get(d.status, d.status)
            note = f": {d.review_note}" if d.review_note and d.status != "superseded" else ""
            events.append({"at": d.reviewed_at, "type": d.status, "draft_id": d.id, "text": verb + note})
        if d.status == "sent" and d.project_id:
            events.append({"at": d.reviewed_at, "type": "quote", "project_id": d.project_id,
                           "text": "Quote created in the BMS and marked Sent"})
    events.sort(key=lambda e: (e["at"], e["type"] == "quote"))
    for e in events:
        e["at"] = e["at"].isoformat()
    return events


def _total(payload: dict) -> str:
    totals = (payload.get("priced") or {}).get("totals")
    return f"GHS {totals['client_grand_total']:,.2f}" if totals else ""


@router.get("/api/agent/stats")
def stats(db: Session = Depends(get_db)):
    """Today's numbers for the inbox header (server day, UTC = Ghana time)."""
    start = datetime.combine(datetime.utcnow().date(), time.min)
    D, M, C = models.AgentDraft, models.WaMessage, models.WaConversation
    sent_quotes = db.scalars(select(D).where(D.kind == "quote", D.status == "sent", D.reviewed_at >= start)).all()
    reviewed = db.scalars(select(D).where(D.status == "sent", D.reviewed_at >= start)).all()
    waits = sorted((d.reviewed_at - d.created_at).total_seconds() / 60 for d in reviewed)
    return {
        "messages_in": db.scalar(select(func.count(M.id)).where(M.direction == "in", M.created_at >= start)),
        "replies_sent": db.scalar(select(func.count(M.id)).where(M.direction == "out", M.created_at >= start)),
        "quotes_sent": len(sent_quotes),
        "quoted_value": round(sum(_quote_value(d) for d in sent_quotes), 2),
        "to_review": db.scalar(select(func.count(D.id)).where(D.status.in_(("pending", "send_failed")))),
        "handoffs_open": db.scalar(select(func.count(C.id)).where(C.status == "handoff")),
        "median_review_minutes": round(waits[len(waits) // 2], 1) if waits else None,
        "needs_you": sum(1 for c in db.scalars(select(C)).all() if coordinator.needs_you(c)),
        **_usage_today(db, start),
    }


# USD per million tokens: input, output, cache read, cache write. Estimate only.
PRICES = {"claude-opus-5-5": (4.0, 20.0, 0.20, 5.0),
          "claude-sonnet-5-5": (2.0, 10.0, 0.10, 2.5),
          "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125)}


def _usage_today(db, start) -> dict:
    """AI cost today, and the share of today's conversations that no person
    had to touch (no rep message, no escalation)."""
    D, M, C = models.AgentDraft, models.WaMessage, models.WaConversation
    cost = 0.0
    for d in db.scalars(select(D).where(D.created_at >= start)).all():
        for t in json.loads(d.payload_json or "{}").get("trace", []):
            p = PRICES.get(t.get("model"), PRICES["claude-opus-5-5"])
            cost += (t.get("input_tokens", 0) * p[0] + t.get("output_tokens", 0) * p[1]
                     + t.get("cache_read_tokens", 0) * p[2] + t.get("cache_write_tokens", 0) * p[3]) / 1e6
    active = set(db.scalars(select(M.conversation_id).where(M.direction == "in", M.created_at >= start)).all())
    touched = set(db.scalars(select(M.conversation_id).where(
        M.direction == "out", M.created_at >= start, M.sent_by != coordinator.AGENT)).all())
    touched |= set(db.scalars(select(C.id).where(C.escalated_at >= start)).all())
    return {"ai_cost_usd": round(cost, 2),
            "handled_by_agent_pct": round(100 * len(active - touched) / len(active)) if active else None}


@router.get("/api/agent/attention")
def attention(db: Session = Depends(get_db)):
    """For the menu badge and alerts: conversations a person must look at."""
    rows = [(c, coordinator.needs_you(c)) for c in db.scalars(
        select(models.WaConversation).order_by(models.WaConversation.updated_at.desc())).all()]
    rows = [{"id": c.id, "name": c.profile_name or f"+{c.wa_id}", "reason": r} for c, r in rows if r]
    return {"count": len(rows), "items": rows[:10]}


def _quote_value(d) -> float:
    totals = (json.loads(d.payload_json or "{}").get("priced") or {}).get("totals") or {}
    return totals.get("client_grand_total") or 0


@router.get("/api/agent/by-project/{project_id}")
def by_project(project_id: int, db: Session = Depends(get_db)):
    conv = db.scalar(select(models.WaConversation).where(models.WaConversation.project_id == project_id))
    return {"conversation_id": conv.id if conv else None}


FOLLOW_UP_AFTER_DAYS = 2  # quiet this long while we wait on the customer: chase them


def _state(conv, project) -> dict:
    """One plain line for the inbox: what this chat is waiting on.
    tone red = a person must act, orange = follow the customer up."""
    if conv.status == "blocked":
        return {"tone": "gray", "label": "Blocked"}
    reason = coordinator.needs_you(conv)
    if reason:
        return {"tone": "red", "label": reason}
    if conv.processing_started_at is not None:
        return {"tone": "purple", "label": "Agent is replying"}
    if conv.agent_paused:
        return {"tone": "purple", "label": f"{conv.paused_by or 'Team'} is handling this chat"}
    last = conv.messages[-1] if conv.messages else None
    quiet = (datetime.utcnow() - last.created_at).days if last else 0
    chase = quiet >= FOLLOW_UP_AFTER_DAYS
    from .. import main as bms  # the project's current quote per item, not superseded ones
    quotes = [q.status for q in bms._current_quote_workspace_quotes(project)] if project else []
    if quotes and all(s in ("Accepted", "Approved") for s in quotes):
        return {"tone": "green", "label": "Quote approved"}
    if "Declined" in quotes:
        return {"tone": "gray", "label": "Quote declined"}
    if "Sent" in quotes:
        return ({"tone": "orange", "label": f"Follow up: quote not approved after {quiet} days"} if chase
                else {"tone": "blue", "label": "Waiting for customer to approve the quote"})
    if conv.status == "handoff":
        return {"tone": "orange", "label": "Handed to the team"}
    if last and last.direction == "out" and (last.text or "").rstrip().endswith("?"):
        return ({"tone": "orange", "label": f"Follow up: no answer for {quiet} days"} if chase
                else {"tone": "blue", "label": "Waiting for the customer's answer"})
    return {"tone": "gray", "label": "Nothing to do"}


@router.get("/api/agent/inbox")
def inbox(request: Request, background: BackgroundTasks, db: Session = Depends(get_db)):
    for conv_id in coordinator.stranded(db):  # a run was killed: start it again
        background.add_task(coordinator.process_conversation, conv_id,
                            auto_send_url=_public_url(request))
    rows = []
    for conv in db.scalars(select(models.WaConversation)
                           .order_by(models.WaConversation.updated_at.desc())).all():
        last = conv.messages[-1] if conv.messages else None
        pending = next((d for d in reversed(conv.drafts) if d.status == "pending"), None)
        rows.append({
            "id": conv.id, "wa_id": conv.wa_id, "name": conv.profile_name,
            "status": conv.status, "updated_at": conv.updated_at.isoformat(),
            "last_text": (last.text or f"[{last.kind}]")[:120] if last else "",
            "pending_kind": pending.kind if pending else None,
            "needs_attention": bool(pending and pending.needs_attention) or bool(conv.last_error),
            "needs_you": coordinator.needs_you(conv),
            "paused": bool(conv.agent_paused), "paused_by": conv.paused_by,
            "processing": conv.processing_started_at is not None,
            "error": conv.last_error, "project_id": conv.project_id,
            "state": _state(conv, db.get(models.Project, conv.project_id) if conv.project_id else None),
        })
    return rows


@router.get("/api/agent/conversations/{conv_id}")
def conversation(conv_id: int, db: Session = Depends(get_db)):
    conv = db.get(models.WaConversation, conv_id)
    if conv is None:
        raise HTTPException(404, "Conversation not found")
    project = db.get(models.Project, conv.project_id) if conv.project_id else None
    return {
        "id": conv.id, "wa_id": conv.wa_id, "name": conv.profile_name,
        "status": conv.status, "error": conv.last_error,
        "processing": conv.processing_started_at is not None,
        "needs_you": coordinator.needs_you(conv), "escalated_at": conv.escalated_at.isoformat()
        if conv.escalation and conv.escalated_at else None,
        "paused": bool(conv.agent_paused), "paused_by": conv.paused_by,
        "window_open": coordinator.window_open(conv),
        "project_id": conv.project_id, "lead_id": conv.lead_id,
        "project_number": project.project_number if project else None,
        "state": _state(conv, project),
        "timeline": _timeline(conv),
        "messages": [{"id": m.id, "direction": m.direction, "kind": m.kind, "text": m.text,
                      "has_media": bool(m.media_b64), "mime": m.media_mime,
                      "sent_by": m.sent_by, "created_at": m.created_at.isoformat()}
                     for m in conv.messages],
        "drafts": [_draft_payload(d) for d in conv.drafts],
    }


@router.get("/api/agent/media/{message_id}")
def media(message_id: int, db: Session = Depends(get_db)):
    m = db.get(models.WaMessage, message_id)
    if m is None or not m.media_b64:
        raise HTTPException(404, "No attachment")
    return Response(base64.b64decode(m.media_b64), media_type=m.media_mime)


class ProcessIn(BaseModel):
    guidance: str = ""


@router.post("/api/agent/conversations/{conv_id}/process")
def process(conv_id: int, req: ProcessIn, db: Session = Depends(get_db)):
    if db.get(models.WaConversation, conv_id) is None:
        raise HTTPException(404, "Conversation not found")
    draft_id = coordinator.process_conversation(conv_id, req.guidance.strip(), force=True)
    if draft_id is None:
        conv = db.get(models.WaConversation, conv_id)
        db.refresh(conv)
        if conv.last_error:
            raise HTTPException(502, conv.last_error)
        raise HTTPException(409, "The agent is already working on this conversation")
    return conversation(conv_id, db)


class ApproveIn(BaseModel):
    reviewer: str
    message: str | None = None


@router.post("/api/agent/drafts/{draft_id}/approve")
def approve(draft_id: int, req: ApproveIn, request: Request, db: Session = Depends(get_db)):
    if not req.reviewer.strip():
        raise HTTPException(400, "Reviewer name is required")
    return coordinator.approve(db, draft_id, req.reviewer.strip(), req.message, _public_url(request))


class RejectIn(BaseModel):
    reviewer: str
    note: str = ""
    regenerate: bool = False


@router.post("/api/agent/drafts/{draft_id}/reject")
def reject(draft_id: int, req: RejectIn, db: Session = Depends(get_db)):
    if not req.reviewer.strip():
        raise HTTPException(400, "Reviewer name is required")
    coordinator.reject(db, draft_id, req.reviewer.strip(), req.note.strip())
    conv_id = db.get(models.AgentDraft, draft_id).conversation_id
    if req.regenerate:
        coordinator.process_conversation(conv_id, req.note.strip(), force=True)
    return conversation(conv_id, db)


class ReplyIn(BaseModel):
    reviewer: str
    text: str


@router.post("/api/agent/conversations/{conv_id}/reply")
def reply(conv_id: int, req: ReplyIn, db: Session = Depends(get_db)):
    if not req.reviewer.strip():
        raise HTTPException(400, "Reviewer name is required")
    coordinator.manual_reply(db, conv_id, req.reviewer.strip(), req.text)
    return conversation(conv_id, db)


class SimulateIn(BaseModel):
    phone: str = "233200000000"
    name: str = "Demo Customer"
    text: str = ""
    image_b64: str = ""
    mime: str = ""


@router.post("/api/agent/simulate")
def simulate(req: SimulateIn, db: Session = Depends(get_db)):
    """Inject a customer message as if it came from WhatsApp, then run the
    agents (used for demos and testing without a phone)."""
    phone = "".join(ch for ch in req.phone if ch.isdigit())
    if not phone or not (req.text.strip() or req.image_b64):
        raise HTTPException(400, "Phone and a message or image are required")
    kind = ("document" if req.mime == "application/pdf" else "image") if req.image_b64 else "text"
    media = (base64.b64decode(req.image_b64), req.mime) if req.image_b64 else None
    conv = coordinator.record_inbound(db, {
        "wa_message_id": None, "from": phone, "profile_name": req.name.strip(),
        "kind": kind, "text": req.text.strip(), "mime": req.mime}, media)
    coordinator.process_conversation(conv.id)
    return conversation(conv.id, db)


class RepIn(BaseModel):
    reviewer: str = ""


def _rep(req: RepIn) -> str:
    if not req.reviewer.strip():
        raise HTTPException(400, "Reviewer name is required")
    return req.reviewer.strip()


@router.post("/api/agent/conversations/{conv_id}/take-over")
def take_over(conv_id: int, req: RepIn, db: Session = Depends(get_db)):
    coordinator.take_over(db, conv_id, _rep(req))
    return conversation(conv_id, db)


@router.post("/api/agent/conversations/{conv_id}/hand-back")
def hand_back(conv_id: int, db: Session = Depends(get_db)):
    coordinator.hand_back(db, conv_id)
    return conversation(conv_id, db)


class BlockIn(BaseModel):
    blocked: bool = True


@router.post("/api/agent/conversations/{conv_id}/block")
def block(conv_id: int, req: BlockIn, db: Session = Depends(get_db)):
    coordinator.set_blocked(db, conv_id, req.blocked)
    return conversation(conv_id, db)


@router.post("/api/agent/conversations/{conv_id}/followup")
def followup(conv_id: int, req: RepIn, db: Session = Depends(get_db)):
    coordinator.send_followup(db, conv_id, _rep(req))
    return conversation(conv_id, db)
