"""POST /webhooks/bison/clay-relay/{workspace_id}/{secret}

Bison posts lead_replied events here instead of straight to Clay. We answer
200 immediately (so Bison never counts a failure and never auto-disables the
webhook), then forward a trimmed copy to the workspace's Clay table in the
background. See lib/clay_relay.py for why.

Bison webhooks can't send custom headers, so the shared secret lives in the
path.
"""
from __future__ import annotations

import hmac
import json
import logging

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request

from lib import config
from lib.clay_relay import forward_to_clay

logger = logging.getLogger(__name__)
router = APIRouter(tags=["clay-relay"])


@router.post("/webhooks/bison/clay-relay/{workspace_id}/{secret}")
async def bison_clay_relay(workspace_id: str, secret: str, request: Request,
                           background: BackgroundTasks):
    if not config.CLAY_RELAY_SECRET:
        raise HTTPException(status_code=503, detail="CLAY_RELAY_SECRET not configured")
    if not hmac.compare_digest(secret, config.CLAY_RELAY_SECRET):
        raise HTTPException(status_code=404, detail="Not found")
    clay_url = config.CLAY_REPLIES_WEBHOOK_URLS.get(workspace_id)
    if not clay_url:
        raise HTTPException(status_code=404, detail="Unknown workspace")

    raw = await request.body()
    try:
        payload = json.loads(raw)
    except ValueError:
        # Still 200: a malformed event must not get the webhook disabled.
        logger.error("clay_relay bad json ws=%s bytes=%d", workspace_id, len(raw))
        return {"ok": False, "reason": "invalid json"}
    if not isinstance(payload, dict):
        return {"ok": False, "reason": "unexpected payload"}

    background.add_task(forward_to_clay, clay_url, payload, workspace_id)
    return {"ok": True}
