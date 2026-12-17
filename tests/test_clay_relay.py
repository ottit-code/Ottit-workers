import json
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from lib import clay_relay, config
from lib.clay_relay import MAX_PAYLOAD_BYTES, forward_to_clay, trim_bison_payload


def _bison_event(raw_kb=150):
    big = "x" * (raw_kb * 1024)
    return {
        "event": {"type": "LEAD_REPLIED", "name": "Lead Replied", "workspace_id": 2},
        "data": {
            "reply": {
                "id": 506686,
                "text_body": "Sure, Lets talk after Christmas.\n\nOn Wed... wrote:\n> " + "q" * 50_000,
                "html_body": "<div>" + big + "</div>",
                "raw_body": big,
                "headers": big,
                "attachments": [{"file_name": "logo.png", "file_url": "https://x/y"}],
                "from_email_address": "brett@thenutgarden.com",
            },
            "lead": {"uuid": "u-1", "first_name": "Brett", "last_name": "Davis",
                     "email": "brett@thenutgarden.com"},
            "campaign": {"id": 592, "name": "First-month plan"},
            "sender_email": {"email": "audrey@ottitcfo.co"},
        },
    }


def test_trim_keeps_every_field_clay_reads_and_fits():
    ev = _bison_event()
    out = trim_bison_payload(ev)
    assert len(json.dumps(out).encode()) <= MAX_PAYLOAD_BYTES
    d = out["data"]
    assert out["event"]["type"] == "LEAD_REPLIED"
    assert d["lead"] == ev["data"]["lead"]
    assert d["campaign"]["name"] == "First-month plan"
    assert d["sender_email"]["email"] == "audrey@ottitcfo.co"
    assert d["reply"]["text_body"].startswith("Sure, Lets talk after Christmas.")
    for k in ("raw_body", "html_body", "headers"):
        assert k not in d["reply"]
    assert d["reply"]["attachments"] == [{"file_name": "logo.png"}]
    # input untouched
    assert "raw_body" in ev["data"]["reply"]


def test_trim_small_payload_unchanged_except_heavy_fields():
    ev = {"event": {"type": "LEAD_REPLIED"}, "data": {"reply": {"text_body": "hi", "raw_body": "r"}}}
    assert trim_bison_payload(ev) == {"event": {"type": "LEAD_REPLIED"}, "data": {"reply": {"text_body": "hi"}}}


def test_trim_handles_huge_unexpected_fields():
    ev = _bison_event(raw_kb=1)
    ev["data"]["lead"]["notes"] = "n" * 200_000
    out = trim_bison_payload(ev)
    assert len(json.dumps(out).encode()) <= MAX_PAYLOAD_BYTES
    assert out["data"]["lead"]["email"] == "brett@thenutgarden.com"


def _resp(code, text="ok"):
    return httpx.Response(code, text=text, request=httpx.Request("POST", "https://clay"))


def test_forward_success_first_try():
    client = MagicMock()
    client.post.return_value = _resp(200)
    with patch.object(clay_relay, "create_notification") as notify:
        assert forward_to_clay("https://clay", _bison_event(), "ws_v2", client=client, sleep=lambda s: None)
    sent = client.post.call_args.kwargs["json"]
    assert "raw_body" not in sent["data"]["reply"]
    notify.assert_not_called()


def test_forward_retries_429_then_succeeds():
    client = MagicMock()
    client.post.side_effect = [_resp(429), _resp(502), _resp(200)]
    with patch.object(clay_relay, "create_notification") as notify:
        assert forward_to_clay("https://clay", _bison_event(), "ws_v2", client=client, sleep=lambda s: None)
    assert client.post.call_count == 3
    notify.assert_not_called()


def test_forward_gives_up_and_alerts_with_lead_details():
    client = MagicMock()
    client.post.return_value = _resp(500, "boom")
    with patch.object(clay_relay, "create_notification") as notify:
        assert not forward_to_clay("https://clay", _bison_event(), "ws_v2", client=client, sleep=lambda s: None)
    assert client.post.call_count == 5
    args = notify.call_args.args
    assert args[0] == "critical"
    assert "brett@thenutgarden.com" in args[3] and "Lets talk after Christmas" in args[3]


def test_forward_does_not_retry_plain_4xx():
    client = MagicMock()
    client.post.return_value = _resp(404, "Invalid URL")
    with patch.object(clay_relay, "create_notification"):
        assert not forward_to_clay("https://clay", _bison_event(), "ws_v2", client=client, sleep=lambda s: None)
    assert client.post.call_count == 1


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(config, "CLAY_RELAY_SECRET", "s3cret")
    monkeypatch.setattr(config, "CLAY_REPLIES_WEBHOOK_URLS", {"ws_v2": "https://clay/v2"})
    from api.routers import clay_relay as router_mod
    calls = []
    monkeypatch.setattr(router_mod, "forward_to_clay", lambda *a: calls.append(a))
    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(router_mod.router)
    return TestClient(app), calls


def test_endpoint_accepts_and_forwards(api):
    client, calls = api
    r = client.post("/webhooks/bison/clay-relay/ws_v2/s3cret", json=_bison_event(raw_kb=200))
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert calls and calls[0][0] == "https://clay/v2" and calls[0][2] == "ws_v2"


def test_endpoint_rejects_bad_secret_and_workspace(api):
    client, calls = api
    assert client.post("/webhooks/bison/clay-relay/ws_v2/nope", json={}).status_code == 404
    assert client.post("/webhooks/bison/clay-relay/ws_v9/s3cret", json={}).status_code == 404
    assert not calls


def test_endpoint_bad_json_still_200(api):
    client, calls = api
    r = client.post("/webhooks/bison/clay-relay/ws_v2/s3cret", content=b"not json",
                    headers={"Content-Type": "application/json"})
    assert r.status_code == 200 and r.json()["ok"] is False
    assert not calls
