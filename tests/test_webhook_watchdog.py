from unittest.mock import MagicMock, patch

import pytest

from workers import webhook_watchdog as wd

WS = {"id": "ws_v2", "name": "Ottit V2", "bison_token": "t"}
CLAY = "https://api.clay.com/v3/sources/webhook/pull-in-data-from-a-webhook-abc"


def _hook(id_, url, enabled):
    return {"id": id_, "name": f"hook {id_}", "url": url, "enabled": enabled, "events": ["lead_replied"]}


class FakeBison:
    """In-memory Bison webhook API. put_honours_enabled toggles whether PUT
    {enabled: true} actually re-enables (undocumented in Bison's spec)."""

    def __init__(self, hooks, put_honours_enabled=True):
        self.hooks = {h["id"]: dict(h) for h in hooks}
        self.put_honours_enabled = put_honours_enabled
        self.calls = []

    @staticmethod
    def _extract_list(d):
        return d["data"]

    def get(self, path, params=None):
        self.calls.append(("GET", path))
        if path == "/api/webhook-url":
            return {"data": [dict(h) for h in self.hooks.values()]}
        return {"data": dict(self.hooks[int(path.rsplit("/", 1)[1])])}

    def put(self, path, body=None):
        self.calls.append(("PUT", path, body))
        h = self.hooks[int(path.rsplit("/", 1)[1])]
        h.update({k: body[k] for k in ("name", "url", "events")})
        if self.put_honours_enabled and body.get("enabled"):
            h["enabled"] = True
        return {"data": dict(h)}

    def post(self, path, body=None):
        self.calls.append(("POST", path, body))
        nid = max(self.hooks) + 1
        self.hooks[nid] = {"id": nid, "enabled": True, **body}
        return {"data": dict(self.hooks[nid])}

    def delete(self, path):
        self.calls.append(("DELETE", path))
        self.hooks.pop(int(path.rsplit("/", 1)[1]))
        return {}


@pytest.fixture(autouse=True)
def _reset():
    wd._alerted_unmanaged.clear()


def test_enabled_hooks_are_left_alone():
    b = FakeBison([_hook(18, CLAY, True)])
    with patch.object(wd, "create_notification") as n:
        assert wd.check_workspace(WS, b) == []
    assert [c[0] for c in b.calls] == ["GET"]
    n.assert_not_called()


def test_disabled_clay_hook_reenabled_via_put():
    b = FakeBison([_hook(18, CLAY, False)])
    with patch.object(wd, "create_notification") as n:
        actions = wd.check_workspace(WS, b)
    assert b.hooks[18]["enabled"] is True
    assert "via put" in actions[0]
    assert n.call_args.args[1] == "bison_webhook_reenabled"


def test_falls_back_to_recreate_when_put_ignores_enabled():
    b = FakeBison([_hook(18, CLAY, False)], put_honours_enabled=False)
    with patch.object(wd, "create_notification"):
        actions = wd.check_workspace(WS, b)
    assert 18 not in b.hooks
    (new,) = b.hooks.values()
    assert new["url"] == CLAY and new["events"] == ["lead_replied"] and new["enabled"]
    assert "via recreate" in actions[0]


def test_relay_url_is_managed_too():
    b = FakeBison([_hook(20, "https://w.example/webhooks/bison/clay-relay/ws_v2/s", False)])
    with patch.object(wd, "create_notification"):
        wd.check_workspace(WS, b)
    assert b.hooks[20]["enabled"]


def test_unmanaged_disabled_hook_alerts_once_and_is_not_touched():
    b = FakeBison([_hook(16, "https://new.inboxassure.app/x", False)])
    with patch.object(wd, "create_notification") as n:
        wd.check_workspace(WS, b)
        wd.check_workspace(WS, b)
    assert n.call_count == 1 and n.call_args.args[1] == "bison_webhook_disabled"
    assert not any(c[0] in ("PUT", "POST", "DELETE") for c in b.calls)
    assert b.hooks[16]["enabled"] is False


def test_run_survives_workspace_errors(monkeypatch):
    monkeypatch.setattr(wd.config, "pollable_workspaces", lambda: [WS])
    monkeypatch.setattr(wd, "_clients", {"ws_v2": MagicMock(get=MagicMock(side_effect=RuntimeError("down")))})
    wd.run()  # must not raise
