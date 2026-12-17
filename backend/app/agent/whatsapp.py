"""Meta WhatsApp Cloud API: webhook parsing, media download, sending.

Environment:
  WHATSAPP_TOKEN            permanent/system-user access token
  WHATSAPP_PHONE_NUMBER_ID  the sending number's id (not the phone number)
  WHATSAPP_APP_SECRET       app secret, to verify X-Hub-Signature-256
  WHATSAPP_VERIFY_TOKEN     any string; must match the one set in Meta's webhook config
  WHATSAPP_GRAPH_VERSION    default v23.0
Without WHATSAPP_TOKEN the agent runs in simulation mode: approved replies
are recorded in the BMS but not sent.
"""
import hashlib
import hmac
import os

import httpx

GRAPH = "https://graph.facebook.com"
MAX_MEDIA_BYTES = 4_000_000  # keeps a stored attachment inside one API request


def _version() -> str:
    return os.environ.get("WHATSAPP_GRAPH_VERSION", "v23.0")


def configured() -> bool:
    return bool(os.environ.get("WHATSAPP_TOKEN") and os.environ.get("WHATSAPP_PHONE_NUMBER_ID"))


def _headers() -> dict:
    return {"Authorization": f"Bearer {os.environ['WHATSAPP_TOKEN']}"}


def signature_ok(raw_body: bytes, header: str | None) -> bool:
    secret = os.environ.get("WHATSAPP_APP_SECRET", "")
    if not secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256="))


def parse_webhook(payload: dict) -> list[dict]:
    """Inbound customer messages from one webhook delivery (status updates
    for our own sent messages are ignored)."""
    out = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            names = {c.get("wa_id"): (c.get("profile") or {}).get("name", "")
                     for c in value.get("contacts", [])}
            for m in value.get("messages", []):
                kind, text, media_id, mime = m.get("type", "other"), "", "", ""
                if kind == "text":
                    text = (m.get("text") or {}).get("body", "")
                elif kind in ("image", "document", "audio", "video", "sticker"):
                    media = m.get(kind) or {}
                    media_id, mime = media.get("id", ""), media.get("mime_type", "")
                    text = media.get("caption", "")
                elif kind == "button":
                    kind, text = "text", (m.get("button") or {}).get("text", "")
                elif kind == "interactive":
                    reply = (m.get("interactive") or {})
                    picked = reply.get("button_reply") or reply.get("list_reply") or {}
                    kind, text = "text", picked.get("title", "")
                if kind == "document" and mime != "application/pdf":
                    kind = "other"
                if kind in ("video", "sticker"):
                    kind = "other"
                out.append({
                    "wa_message_id": m.get("id"), "from": m.get("from", ""),
                    "profile_name": names.get(m.get("from"), ""),
                    "kind": kind if kind in ("text", "image", "document", "audio") else "other",
                    "text": text, "media_id": media_id, "mime": mime,
                })
    return out


def download_media(media_id: str) -> tuple[bytes, str]:
    with httpx.Client(timeout=30) as http:
        meta = http.get(f"{GRAPH}/{_version()}/{media_id}", headers=_headers())
        meta.raise_for_status()
        info = meta.json()
        if int(info.get("file_size") or 0) > MAX_MEDIA_BYTES:
            raise ValueError("attachment too large")
        blob = http.get(info["url"], headers=_headers())
        blob.raise_for_status()
        return blob.content, info.get("mime_type", "")


class SendError(RuntimeError):
    pass


def send_text(to: str, body: str) -> str:
    """Send a free-form text (only allowed inside the 24-hour customer
    service window). Returns Meta's message id."""
    url = f"{GRAPH}/{_version()}/{os.environ['WHATSAPP_PHONE_NUMBER_ID']}/messages"
    with httpx.Client(timeout=30) as http:
        r = http.post(url, headers=_headers(), json={
            "messaging_product": "whatsapp", "recipient_type": "individual",
            "to": to, "type": "text", "text": {"preview_url": True, "body": body}})
    if r.status_code >= 400:
        try:
            detail = r.json().get("error", {}).get("message", r.text)
        except ValueError:
            detail = r.text
        raise SendError(f"WhatsApp send failed ({r.status_code}): {detail}")
    return r.json()["messages"][0]["id"]
