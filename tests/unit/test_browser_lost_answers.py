"""An action on the page whose answer was lost is unknown, never «failed, retry»."""

from __future__ import annotations

from dataclasses import replace

import pytest

from rinari.browser.cdp import CdpError
from tests.unit.test_browser_cdp import _manager
from tests.unit.test_every_tool import EVERY
from tests.unit.test_tool_contract import _ctx, project  # noqa: F401


class _Lossy:
    """A CDP session that answers everything but one method."""

    def __init__(self, lost: str, code: str) -> None:
        self.lost, self.code = lost, code

    def send(self, method, params=None, *, session_id=None, timeout_s=None):
        if method == self.lost:
            raise CdpError(self.code, f"{method} lost", retryable=True)
        if method == "Runtime.evaluate":
            return {"result": {"objectId": "o1", "value": {}}}
        return {}


@pytest.mark.parametrize("code", ["CDP_TIMEOUT", "CDP_DISCONNECTED"])
@pytest.mark.parametrize(
    "name,arguments,lost",
    [
        ("browser.upload", {"selector": "input", "path": "f.txt"}, "DOM.setFileInputFiles"),
        ("browser.select", {"selector": "select", "value": "a"}, "Runtime.evaluate"),
        ("browser.check", {"selector": "input", "checked": True}, "Runtime.evaluate"),
        ("browser.fill", {"selector": "input", "value": "a"}, "Runtime.evaluate"),
        ("browser.evaluate", {"expression": "document.forms[0].submit()"}, "Runtime.evaluate"),
        ("browser.open", {"url": "about:blank"}, "Target.createTarget"),
        ("browser.tabs_close", {"target_id": "t1"}, "Target.closeTarget"),
        ("browser.set_cookie", {"name": "a", "value": "b"}, "Network.setCookie"),
        ("browser.viewport", {"width": 400}, "Emulation.setDeviceMetricsOverride"),
    ],
)
def test_a_lost_answer_leaves_the_action_unknown(
    project,  # noqa: F811
    monkeypatch,
    name,
    arguments,
    lost,
    code,
) -> None:
    tmp, root = project
    (root / "f.txt").write_text("x")
    manager = _manager(tmp)
    session = _Lossy(lost, code)
    monkeypatch.setattr(manager, "_session_for", lambda *a, **k: (session, "s1"))
    monkeypatch.setattr(manager, "_require_session", lambda *a, **k: session)
    monkeypatch.setattr(manager, "_revive", lambda: None)
    monkeypatch.setattr(manager, "_settle_external", lambda: None)
    ctx = replace(_ctx(tmp, root), browser=manager)

    result = EVERY.get(name).handler(arguments, ctx)

    assert not result.ok and result.data["outcome"] == "unknown"
    assert not result.error.retryable
