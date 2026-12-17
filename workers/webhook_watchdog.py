"""Webhook watchdog — runs every minute.

Bison auto-disables a webhook after repeated delivery failures and doesn't
notify anyone. For every workspace we list the webhooks; any disabled one
whose URL matches WEBHOOK_WATCHDOG_URL_MATCH (Clay / the Clay relay) is
re-enabled, and Slack is alerted. Other disabled webhooks only alert.

Re-enable strategy: Bison's PUT /api/webhook-url/{id} does not document an
`enabled` field, so we try PUT with enabled=true, re-read, and if it's still
disabled we recreate the webhook (POST same name/url/events, then DELETE the
old one). Recreation gives it a new id; that's fine, nothing references it.
"""
from __future__ import annotations

import logging

from lib import config
from lib.emailbison import BisonClient
from lib.notifications import create_notification

logger = logging.getLogger(__name__)

# Webhooks we've already alerted about as "disabled, not auto-managed", so we
# don't post every minute. Cleared when the webhook is enabled again.
_alerted_unmanaged: set[tuple[str, int]] = set()


def _is_managed(url: str) -> bool:
    return any(m in (url or "") for m in config.WEBHOOK_WATCHDOG_URL_MATCH)


def _list_webhooks(client: BisonClient) -> list[dict]:
    return client._extract_list(client.get("/api/webhook-url"))


def _get_webhook(client: BisonClient, wid: int) -> dict:
    data = client.get(f"/api/webhook-url/{wid}")
    return data.get("data", data) if isinstance(data, dict) else {}


def reenable(client: BisonClient, hook: dict) -> tuple[bool, str, int]:
    """Return (ok, method, webhook_id_now)."""
    body = {"name": hook["name"], "url": hook["url"], "events": hook["events"], "enabled": True}
    try:
        client.put(f"/api/webhook-url/{hook['id']}", body)
        if _get_webhook(client, hook["id"]).get("enabled"):
            return True, "put", hook["id"]
    except Exception:
        logger.exception("watchdog: PUT re-enable failed for webhook %s", hook["id"])

    created = client.post("/api/webhook-url", {k: body[k] for k in ("name", "url", "events")})
    new = created.get("data", created) if isinstance(created, dict) else {}
    new_id = new.get("id")
    if not new_id:
        return False, "recreate", hook["id"]
    try:
        client.delete(f"/api/webhook-url/{hook['id']}")
    except Exception:
        logger.exception("watchdog: could not delete old webhook %s", hook["id"])
    return bool(new.get("enabled", True)), "recreate", new_id


def check_workspace(ws: dict, client: BisonClient) -> list[str]:
    actions: list[str] = []
    for hook in _list_webhooks(client):
        key = (ws["id"], hook.get("id"))
        if hook.get("enabled"):
            _alerted_unmanaged.discard(key)
            continue
        label = f"{ws['name']} webhook #{hook.get('id')} \"{hook.get('name')}\""
        if not _is_managed(hook.get("url", "")):
            if key not in _alerted_unmanaged:
                _alerted_unmanaged.add(key)
                create_notification(
                    "critical", "bison_webhook_disabled",
                    f"Bison disabled {label}",
                    f"URL: {hook.get('url')}\nNot auto-managed by the watchdog; re-enable it in Bison.",
                    entity_type="webhook", entity_id=f"{ws['id']}:{hook.get('id')}",
                )
            continue
        ok, method, now_id = reenable(client, hook)
        msg = (f"Re-enabled {label} via {method} (id now {now_id})" if ok
               else f"FAILED to re-enable {label} — fix it in Bison now")
        actions.append(msg)
        logger.warning("watchdog: %s", msg)
        create_notification(
            "critical", "bison_webhook_reenabled" if ok else "bison_webhook_reenable_failed",
            msg,
            f"URL: {hook.get('url')}\nBison had auto-disabled it after delivery failures. "
            "Replies that arrived while it was off were not delivered.",
            entity_type="webhook", entity_id=f"{ws['id']}:{now_id}",
        )
    return actions


_clients: dict[str, BisonClient] = {}


def run() -> None:
    if not config.WEBHOOK_WATCHDOG_ENABLED:
        return
    for ws in config.pollable_workspaces():
        try:
            client = _clients.setdefault(ws["id"], BisonClient(ws["bison_token"]))
            check_workspace(ws, client)
        except Exception:
            logger.exception("watchdog: workspace %s check failed", ws["id"])
