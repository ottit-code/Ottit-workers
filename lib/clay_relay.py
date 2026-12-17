"""Bison -> Clay reply relay.

Why: Bison's lead_replied webhook payload carries each reply three times
(text_body, html_body, raw_body MIME) plus base64-encoded headers. Long threads,
inline images or attachments push it past Clay's 100 KB webhook limit; Clay
rejects it, and after enough failures Bison auto-disables the webhook — every
reply after that (interested leads included) is silently dropped.

The Clay reply tables only read: event.type, data.lead.{uuid,first_name,
last_name,email}, data.campaign.name, data.sender_email.email and
data.reply.text_body. So we keep the envelope shape intact, drop the heavy
fields, and cap text_body so the payload always fits.
"""
from __future__ import annotations

import copy
import json
import logging
import time

import httpx

from lib.notifications import create_notification

logger = logging.getLogger(__name__)

# Clay rejects webhook payloads over 100 KB; stay well under it.
MAX_PAYLOAD_BYTES = 60_000
TEXT_BODY_MAX_CHARS = 20_000
_HEAVY_REPLY_FIELDS = ("raw_body", "html_body", "headers")
_RETRY_DELAYS = (2, 5, 15, 45)  # seconds between forward attempts


def _size(payload) -> int:
    return len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def _truncate(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + "\n\n[...truncated by Ottit relay]"


def trim_bison_payload(payload: dict, max_bytes: int = MAX_PAYLOAD_BYTES) -> dict:
    """Return a copy of a Bison webhook envelope small enough for Clay."""
    out = copy.deepcopy(payload)
    data = out.get("data") if isinstance(out, dict) else None
    if not isinstance(data, dict):
        return out

    reply = data.get("reply")
    if isinstance(reply, dict):
        for k in _HEAVY_REPLY_FIELDS:
            reply.pop(k, None)
        atts = reply.get("attachments")
        if isinstance(atts, list):
            # Keep names only; never forward file content.
            reply["attachments"] = [
                {"file_name": a.get("file_name") or a.get("name")}
                for a in atts if isinstance(a, dict)
            ]
        if isinstance(reply.get("text_body"), str):
            reply["text_body"] = _truncate(reply["text_body"], TEXT_BODY_MAX_CHARS)

    # Belt and braces: if still too big, shrink text_body, then drop any
    # remaining large string fields outside the ones Clay reads.
    limit = TEXT_BODY_MAX_CHARS
    while _size(out) > max_bytes and isinstance(reply, dict) and limit > 1_000:
        limit //= 2
        if isinstance(reply.get("text_body"), str):
            reply["text_body"] = _truncate(reply["text_body"], limit)
    if _size(out) > max_bytes:
        _drop_large_strings(out, keep_path=("data", "reply", "text_body"))
    return out


def _drop_large_strings(node, keep_path, path=(), threshold=2_000):
    if isinstance(node, dict):
        for k in list(node):
            p = path + (k,)
            v = node[k]
            if isinstance(v, str) and len(v) > threshold and p != keep_path:
                node[k] = _truncate(v, threshold)
            else:
                _drop_large_strings(v, keep_path, p, threshold)
    elif isinstance(node, list):
        for v in node:
            _drop_large_strings(v, keep_path, path, threshold)


def _summary(payload: dict) -> str:
    data = payload.get("data") or {}
    lead = data.get("lead") or {}
    reply = data.get("reply") or {}
    camp = data.get("campaign") or {}
    name = " ".join(filter(None, [lead.get("first_name"), lead.get("last_name")]))
    text = (reply.get("text_body") or "").strip().split("\nOn ")[0][:500]
    return (
        f"Lead: {name} <{lead.get('email') or reply.get('from_email_address') or '?'}>\n"
        f"Campaign: {camp.get('name') or '?'}\n"
        f"Reply: {text}"
    )


def forward_to_clay(clay_url: str, payload: dict, workspace_id: str,
                    client: httpx.Client | None = None, sleep=time.sleep) -> bool:
    """POST the trimmed payload to Clay, retrying transient failures.

    Never raises. On final failure, raises a critical notification (Slack)
    containing the lead and reply text so the reply is not lost.
    """
    body = trim_bison_payload(payload)
    own_client = client is None
    client = client or httpx.Client(timeout=20)
    last = ""
    try:
        for attempt in range(len(_RETRY_DELAYS) + 1):
            try:
                res = client.post(clay_url, json=body)
                if res.status_code < 300:
                    logger.info("clay_relay forwarded ws=%s bytes=%d attempt=%d",
                                workspace_id, _size(body), attempt + 1)
                    return True
                last = f"HTTP {res.status_code}: {res.text[:300]}"
                if res.status_code == 413:
                    body = trim_bison_payload(body, max_bytes=20_000)
                elif res.status_code < 500 and res.status_code != 429:
                    break  # other 4xx won't succeed on retry
            except httpx.HTTPError as e:
                last = repr(e)
            logger.warning("clay_relay attempt %d failed ws=%s: %s", attempt + 1, workspace_id, last)
            if attempt < len(_RETRY_DELAYS):
                sleep(_RETRY_DELAYS[attempt])
    finally:
        if own_client:
            client.close()

    logger.error("clay_relay gave up ws=%s: %s", workspace_id, last)
    create_notification(
        "critical",
        "clay_relay_failed",
        f"Reply could not be delivered to Clay ({workspace_id}) — handle manually",
        f"{_summary(payload)}\n\nLast error: {last}",
        entity_type="reply",
        entity_id=str(((payload.get("data") or {}).get("reply") or {}).get("id") or ""),
    )
    return False
