"""Meta WhatsApp Cloud API: webhook parsing, media download, sending.

Environment:
  WHATSAPP_TOKEN            permanent/system-user access token
  WHATSAPP_PHONE_NUMBER_ID  the sending number's id (not the phone number)
  WHATSAPP_APP_SECRET       app secret, to verify X-Hub-Signature-256
  WHATSAPP_VERIFY_TOKEN     any string; must match the one set in Meta's webhook config
  WHATSAPP_GRAPH_VERSION    default v23.0
  WHATSAPP_FOLLOWUP_TEMPLATE  name of an approved template (no variables) used
                            to reach a customer after the 24-hour window
  WHATSAPP_TEMPLATE_LANG    its language code, default en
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


def parse_failures(payload: dict) -> list[tuple[str, str]]:
    """(our message id, reason) for each sent message WhatsApp could not deliver."""
    out = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            for st in (change.get("value") or {}).get("statuses", []):
                if st.get("status") == "failed":
                    err = (st.get("errors") or [{}])[0]
                    out.append((st.get("id", ""), err.get("title") or err.get("message") or "delivery failed"))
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


def _messages_url() -> str:
    return f"{GRAPH}/{_version()}/{os.environ['WHATSAPP_PHONE_NUMBER_ID']}/messages"


def mark_read(message_id: str):
    """Blue ticks plus "typing…" while the agents work (best effort)."""
    try:
        with httpx.Client(timeout=10) as http:
            r = http.post(_messages_url(), headers=_headers(), json={
                "messaging_product": "whatsapp", "status": "read", "message_id": message_id,
                "typing_indicator": {"type": "text"}})
        if r.status_code >= 400:  # still best effort: record Meta's reason only
            print(f"whatsapp.mark_read: {r.status_code} {r.text[:300]}")
    except httpx.HTTPError:
        pass


def followup_template() -> str:
    return os.environ.get("WHATSAPP_FOLLOWUP_TEMPLATE", "")


def send_template(to: str, name: str) -> str:
    """Send an approved template: the only kind of message WhatsApp allows
    after the 24-hour window. Returns Meta's message id."""
    return _post({"messaging_product": "whatsapp", "to": to, "type": "template",
                  "template": {"name": name, "language": {
                      "code": os.environ.get("WHATSAPP_TEMPLATE_LANG", "en")}}})


def send_text(to: str, body: str) -> str:
    """Send a free-form text (only allowed inside the 24-hour customer
    service window). Returns Meta's message id."""
    return _post({"messaging_product": "whatsapp", "recipient_type": "individual",
                  "to": to, "type": "text", "text": {"preview_url": True, "body": body}})


def _post(body: dict) -> str:
    with httpx.Client(timeout=30) as http:
        r = http.post(_messages_url(), headers=_headers(), json=body)
    if r.status_code >= 400:
        try:
            detail = r.json().get("error", {}).get("message", r.text)
        except ValueError:
            detail = r.text
        raise SendError(f"WhatsApp send failed ({r.status_code}): {detail}")
    return r.json()["messages"][0]["id"]
