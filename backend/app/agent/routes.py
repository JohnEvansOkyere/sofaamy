"""HTTP surface of the WhatsApp quote agent: Meta webhook + the rep inbox."""
import base64
import json
import os

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import models
from ..database import get_db
from . import coordinator, specialists, whatsapp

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
    conv_ids = set()
    for msg in whatsapp.parse_webhook(json.loads(raw or b"{}")):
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
    for conv_id in conv_ids:
        background.add_task(coordinator.process_conversation, conv_id)
    return {"ok": True}


# ── rep inbox ───────────────────────────────────────────────────────────────

@router.get("/api/agent/status")
def agent_status():
    return {"whatsapp_live": whatsapp.configured(), "model": specialists.MODEL}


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


@router.get("/api/agent/inbox")
def inbox(db: Session = Depends(get_db)):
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
            "processing": conv.processing_started_at is not None,
            "error": conv.last_error, "project_id": conv.project_id,
        })
    return rows


@router.get("/api/agent/conversations/{conv_id}")
def conversation(conv_id: int, db: Session = Depends(get_db)):
    conv = db.get(models.WaConversation, conv_id)
    if conv is None:
        raise HTTPException(404, "Conversation not found")
    return {
        "id": conv.id, "wa_id": conv.wa_id, "name": conv.profile_name,
        "status": conv.status, "error": conv.last_error,
        "processing": conv.processing_started_at is not None,
        "project_id": conv.project_id, "lead_id": conv.lead_id,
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
