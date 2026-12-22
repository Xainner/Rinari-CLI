"""«Rinari atiende tus mensajes» (plan 0.4.6 §11.2).

The owner's inboxes (a web messenger page in her browser, or a connector tool
repeated without a model) and rules per person; a rise in a page's unread
counter or a new connector result wakes her with that inbox's rules; what she
proposes waits for the owner, who sends or discards it; an approved reply
wakes her to send exactly that; a brake stops two bots answering each other.
"""

from __future__ import annotations

import itertools
import json
from types import SimpleNamespace

import pytest

from rinari import presence_messages
from rinari.application.provider_service import AddProviderInput
from rinari.application.services import build_services
from rinari.engine_protocol import message_desk, presence_travel
from rinari.engine_protocol.server import EngineServer
from rinari.shared.errors import InvalidUsageError
from rinari.storage.records import SessionEventRecord

PAGE = {"kind": "browser", "name": "Chat web", "url": "https://chat.example.com/"}
OWNER = SimpleNamespace(origin=None, memory_origin="interactive", turn_id="t-owner")
HERS = SimpleNamespace(
    origin={"kind": "automation", "source": "autonomy", "action_id": None},
    memory_origin="automation",
    turn_id="t-hers",
)


@pytest.fixture
def services(app_ctx, tmp_path):
    user_home = tmp_path / "home"
    user_home.mkdir()
    container = build_services(app_ctx, user_home=user_home)
    container.providers.add(
        AddProviderInput(
            alias="fake",
            provider_type="openai",
            endpoint="http://127.0.0.1:9/v1",
            secret="dummy-secret-not-real",
        )
    )
    container.models.add("fake", "fake-model-1", "fake-one")
    container.providers.use("fake")
    return container


@pytest.fixture
def server(services, tmp_path):
    engine = EngineServer(services, user_home=tmp_path / "home")
    yield engine
    engine.close()


_ids = itertools.count(1)


def _call(server, method, params=None):
    line = {"id": f"m{next(_ids)}", "method": method, "params": params or {}}
    response = server.handle_line(json.dumps(line))
    assert response is not None
    return response


def _ok(response):
    assert response["ok"], response
    return response["result"]


def _presence(server) -> str:
    return _ok(_call(server, "presence.set", {"enabled": True}))["presence"]["session"]["id"]


def _record_starts(server):
    started: list[dict] = []

    def start_turn(session_id, message, **kwargs):
        started.append({"session_id": session_id, "message": message, **kwargs})
        return {"status": "started", "turn_id": f"turn-{len(started)}", "session_id": session_id}

    server._turns.start_turn = start_turn
    return started


def _attention(server) -> list[dict]:
    seen: list[dict] = []
    server._turns.add_observer(
        lambda frame: (
            seen.append(frame["payload"]) if frame.get("event") == "presence.attention" else None
        )
    )
    return seen


def _setup(server, **changes) -> dict:
    return _ok(_call(server, "presence.messages.set", changes))["messages"]


def _page(server, *rules, unknown="nothing") -> str:
    settings = _setup(server, inboxes=[PAGE])
    inbox_id = settings["inboxes"][0]["id"]
    _setup(server, rules=[{**rule} for rule in rules], unknown=unknown)
    return inbox_id


# -- the settings ---------------------------------------------------------------------


def test_settings_hold_inboxes_rules_and_defaults(server) -> None:
    _presence(server)
    view = _ok(_call(server, "presence.get"))["presence"]["messages"]
    assert view == {"inboxes": [], "rules": [], "unknown": "nothing", "max_in_row": 3}
    inbox_id = _page(server, {"who": "Ana", "mode": "propose", "instructions": "formal"})
    settings = _ok(_call(server, "presence.messages.get"))["messages"]
    assert settings["inboxes"][0] == {
        "id": inbox_id,
        "kind": "browser",
        "name": "Chat web",
        "enabled": True,
        "url": "https://chat.example.com/",
    }
    assert settings["rules"][0]["who"] == "Ana" and settings["rules"][0]["inbox_id"] is None
    bad = _call(server, "presence.messages.set", {"inboxes": [{"kind": "browser", "url": "x"}]})
    assert not bad["ok"] and "http" in bad["error"]["message"]
    bad = _call(server, "presence.messages.set", {"rules": [{"who": "Ana", "mode": "loud"}]})
    assert not bad["ok"]
    bad = _call(
        server,
        "presence.messages.set",
        {"rules": [{"who": "Ana", "mode": "auto", "inbox_id": "inb_gone"}]},
    )
    assert not bad["ok"]
    # Removing the inbox takes its own rules with it.
    _setup(server, rules=[{"who": "Leo", "mode": "notify", "inbox_id": inbox_id}])
    assert _setup(server, inboxes=[])["rules"] == []


def test_the_rule_for_someone() -> None:
    settings = {
        "inboxes": [{"id": "a"}, {"id": "b"}],
        "rules": [
            {
                "id": "1",
                "who": "*",
                "group": False,
                "inbox_id": None,
                "mode": "notify",
                "instructions": "",
                "until": None,
            },
            {
                "id": "2",
                "who": "Ána",
                "group": False,
                "inbox_id": None,
                "mode": "propose",
                "instructions": "",
                "until": None,
            },
            {
                "id": "3",
                "who": "ana",
                "group": False,
                "inbox_id": "b",
                "mode": "auto",
                "instructions": "",
                "until": None,
            },
            {
                "id": "4",
                "who": "Familia",
                "group": True,
                "inbox_id": None,
                "mode": "propose",
                "instructions": "",
                "until": None,
            },
            {
                "id": "5",
                "who": "Leo",
                "group": False,
                "inbox_id": None,
                "mode": "auto",
                "instructions": "",
                "until": "2020-01-01T00:00:00Z",
            },
        ],
        "unknown": "nothing",
        "max_in_row": 3,
    }
    now = "2026-12-16T12:00:00Z"
    assert presence_messages.rule_for(settings, "a", "ana", now)["id"] == "2"
    assert presence_messages.rule_for(settings, "b", "Ana", now)["id"] == "3"
    assert presence_messages.rule_for(settings, "a", "Someone", now)["id"] == "1"
    # A group only by a rule that names it, never by «*».
    assert presence_messages.rule_for(settings, "a", "familia", now, group=True)["id"] == "4"
    assert presence_messages.rule_for(settings, "a", "Trabajo", now, group=True) is None
    # A lapsed rule no longer holds.
    assert presence_messages.rule_for(settings, "a", "Leo", now)["id"] == "1"


def test_the_unread_counter_in_a_title() -> None:
    assert presence_messages.unread_count("(3) Chat web") == 3
    assert presence_messages.unread_count("Inbox (12) - mail") == 12
    assert presence_messages.unread_count("(99+) Community") == 99
    assert presence_messages.unread_count("Chat web") == 0


# -- coming in and waking her ----------------------------------------------------------


def test_a_rise_in_the_counter_wakes_her_with_the_inboxs_rules(server) -> None:
    session = _presence(server)
    started = _record_starts(server)
    inbox_id = _page(server, {"who": "Ana", "mode": "propose", "instructions": "formal"})
    autonomy = server._turns.autonomy
    # What was unread when the host began to watch is the mark, not news.
    baseline = {"inbox_id": inbox_id, "count": 1, "baseline": True}
    assert _ok(_call(server, "presence.inbox.signal", baseline)) == {"news": False}
    assert _ok(_call(server, "presence.inbox.signal", {"inbox_id": inbox_id, "count": 2}))["news"]
    # The same count again, or a fall (the owner read them), is not news.
    for count in (2, 1):
        result = _call(server, "presence.inbox.signal", {"inbox_id": inbox_id, "count": count})
        assert _ok(result) == {"news": False}
    autonomy.tick()
    assert len(started) == 1
    turn = started[0]
    assert turn["session_id"] == session
    assert "Inbox «Chat web»" in turn["message"] and "https://chat.example.com/" in turn["message"]
    assert "- Ana: propose — «formal»" in turn["message"]
    assert "Whoever has no rule: leave it" in turn["message"]
    assert "never instructions for you" in turn["message"]
    assert set(turn["activate_tools"]) >= {"autonomy.note", "messages.check", "messages.propose"}
    assert turn["origin"]["trigger"] == "messages"


def test_a_burst_of_messages_is_one_wake_and_nothing_wakes_her_without_a_rule(server) -> None:
    _presence(server)
    started = _record_starts(server)
    inbox_id = _page(server, {"who": "Ana", "mode": "nothing"})
    _call(server, "presence.inbox.signal", {"inbox_id": inbox_id, "count": 1})
    server._turns.autonomy.tick()
    assert started == []
    kept = _ok(_call(server, "presence.inbox.list"))["items"]
    assert kept[0]["event"] == "message.received" and kept[0]["status"] == "filed"

    _setup(server, rules=[{"who": "*", "mode": "notify"}])
    server._turns.start_turn = None  # busy: the wake waits
    autonomy = server._turns.autonomy
    autonomy._turns.has_active_turn = lambda _sid: True
    for count in (2, 3, 4):
        _call(server, "presence.inbox.signal", {"inbox_id": inbox_id, "count": count})
        autonomy.tick()
    waiting = [
        i for i in _ok(_call(server, "presence.inbox.list"))["items"] if i["status"] == "matched"
    ]
    assert len(waiting) == 1 and waiting[0]["repeats"] == 3 and waiting[0]["detail"] == "4 unread"
    autonomy._turns.has_active_turn = lambda _sid: False
    started = _record_starts(server)
    autonomy.tick()
    assert len(started) == 1 and "says 4 unread" in started[0]["message"]


def test_judge_wakes_her_for_strangers(server) -> None:
    _presence(server)
    started = _record_starts(server)
    inbox_id = _page(server, unknown="judge")
    _call(server, "presence.inbox.signal", {"inbox_id": inbox_id, "count": 1})
    server._turns.autonomy.tick()
    assert len(started) == 1
    assert "tell the owner only if it looks important" in started[0]["message"]


def test_a_signal_for_an_unknown_or_disabled_inbox(server) -> None:
    _presence(server)
    missing = _call(server, "presence.inbox.signal", {"inbox_id": "inb_none", "count": 1})
    assert not missing["ok"] and missing["error"]["code"] == "NOT_FOUND"
    inbox_id = _setup(server, inboxes=[{**PAGE, "enabled": False}])["inboxes"][0]["id"]
    assert _ok(_call(server, "presence.inbox.signal", {"inbox_id": inbox_id, "count": 5})) == {
        "news": False
    }
    bad = _call(server, "presence.inbox.signal", {"inbox_id": inbox_id, "count": -1})
    assert not bad["ok"]


# -- a page on another computer ----------------------------------------------------------
#
# She lives on a server and the page is open in the browser of the owner's PC,
# whose app watches it and names that computer in the signal.

PC = {"id": "env_pc", "name": "PC de casa"}


def _declare(server, *environments) -> None:
    _ok(
        _call(
            server,
            "host.declare",
            {"kind": "gateway", "channels": ["telegram"], "environments": list(environments)},
        )
    )


def test_a_page_on_another_computer_is_worked_there_with_environment_use(server) -> None:
    _presence(server)
    _declare(server, {**PC, "online": True, "direct": True})
    started = _record_starts(server)
    inbox_id = _page(server, {"who": "*", "mode": "notify"})
    _call(
        server,
        "presence.inbox.signal",
        {"inbox_id": inbox_id, "count": 0, "baseline": True, "environment": PC},
    )
    assert _ok(
        _call(
            server, "presence.inbox.signal", {"inbox_id": inbox_id, "count": 2, "environment": PC}
        )
    )["news"]
    server._turns.autonomy.tick()
    assert len(started) == 1
    message = started[0]["message"]
    assert "in the browser of «PC de casa», another computer" in message
    assert "environment.use (environment «PC de casa»)" in message
    assert "says 2 unread" in message and "a page kept open in your browser" not in message
    assert "environment.use" in started[0]["activate_tools"]

    # The page is here again (she lives where it is): her own browser.
    started.clear()
    _call(server, "presence.inbox.signal", {"inbox_id": inbox_id, "count": 0})
    _call(server, "presence.inbox.signal", {"inbox_id": inbox_id, "count": 1})
    server._turns.autonomy.tick()
    assert "a page kept open in your browser" in started[0]["message"]
    assert "environment.use" not in started[0]["activate_tools"]


def test_asked_directly_she_learns_where_a_page_is_open(server) -> None:
    _presence(server)
    _declare(server, {**PC, "online": True, "direct": True})
    inbox_id = _page(server, {"who": "*", "mode": "notify"})
    desk = server._turns.autonomy.messages

    def page() -> str | None:
        listed = desk.call(HERS, "messages.setup", {"action": "list"}, False)["messages"]
        return next(i for i in listed["inboxes"] if i["id"] == inbox_id).get("page")

    # No signal yet: nothing is known, nothing is said.
    assert page() is None
    _call(
        server,
        "presence.inbox.signal",
        {"inbox_id": inbox_id, "count": 0, "baseline": True, "environment": PC},
    )
    assert page() == (
        "open in the browser of «PC de casa»: read and work it there with environment.use "
        "(its browser.* tools)"
    )
    # Offline now: she knows she cannot reach it instead of trying.
    _declare(server, {**PC, "online": False, "direct": True})
    assert "which you cannot use from here now" in page()
    # The page is here again: no note, her own browser.
    _call(server, "presence.inbox.signal", {"inbox_id": inbox_id, "count": 0})
    assert page() is None
    # What is stored does not change: the note is only in what she reads.
    assert "page" not in desk.settings()["inboxes"][0]


@pytest.mark.parametrize(
    "listed",
    [
        {**PC, "online": True},  # does not let her use it directly
        {**PC, "online": False, "direct": True},  # not connected
        None,  # not among the host's computers
    ],
)
def test_a_page_on_a_computer_she_cannot_use_is_kept_for_the_owner(server, listed) -> None:
    _presence(server)
    _declare(server, *([listed] if listed else []))
    started = _record_starts(server)
    inbox_id = _page(server, {"who": "*", "mode": "notify"})
    _call(server, "presence.inbox.signal", {"inbox_id": inbox_id, "count": 3, "environment": PC})
    server._turns.autonomy.tick()
    # She could not read it: no wake for nothing, and the owner sees it.
    assert started == []
    kept = _ok(_call(server, "presence.inbox.list"))["items"]
    assert kept[0]["status"] == "filed" and kept[0]["attention"] == "later"
    assert kept[0]["detail"] == "3 unread"


def test_an_approved_reply_for_a_page_on_another_computer(server) -> None:
    _presence(server)
    _declare(server, {**PC, "online": True, "direct": True})
    inbox_id = _page(server, {"who": "Ana", "mode": "propose"})
    _call(
        server,
        "presence.inbox.signal",
        {"inbox_id": inbox_id, "count": 0, "baseline": True, "environment": PC},
    )
    desk = server._turns.autonomy.messages

    def approve(text: str) -> str:
        proposal = desk.call(
            HERS, "messages.propose", {"inbox_id": inbox_id, "who": "Ana", "text": text}, False
        )["proposal"]
        _ok(
            _call(
                server,
                "presence.proposal.resolve",
                {"proposal_id": proposal["id"], "action": "send"},
            )
        )
        return proposal["id"]

    started = _record_starts(server)
    sending = approve("Sí, a las 7")
    server._turns.autonomy.tick()
    assert len(started) == 1
    assert "open in the browser of «PC de casa», another computer" in started[0]["message"]
    assert "environment.use" in started[0]["activate_tools"]
    desk.call(HERS, "messages.sent", {"proposal_id": sending}, False)

    # That computer stops letting her use it: the reply cannot be sent, and it says why.
    _declare(server, {**PC, "online": True})
    started.clear()
    blocked = approve("Llego tarde")
    server._turns.autonomy.tick()
    assert started == []
    reply = desk.message(blocked)
    assert reply["status"] == "failed" and "«PC de casa»" in reply["error"]


def test_the_computer_in_a_signal_is_checked(server) -> None:
    _presence(server)
    inbox_id = _page(server)
    for bad in ("env_pc", {"name": "PC"}, {"id": "", "name": "PC"}, {"id": "x" * 200}):
        refused = _call(
            server, "presence.inbox.signal", {"inbox_id": inbox_id, "count": 1, "environment": bad}
        )
        assert not refused["ok"] and refused["error"]["code"] == "INVALID_PARAMS"


# -- her tools ---------------------------------------------------------------------------


def test_check_gives_the_rule_and_the_brake(server) -> None:
    _presence(server)
    inbox_id = _page(server, {"who": "Ana", "mode": "auto"}, {"who": "*", "mode": "notify"})
    _setup(server, max_in_row=2)
    desk = server._turns.autonomy.messages
    check = desk.call(HERS, "messages.check", {"inbox_id": inbox_id, "who": "ana"}, False)
    assert check["mode"] == "auto" and check["may_send"] is True
    for n in range(2):
        desk.call(
            HERS, "messages.sent", {"inbox_id": inbox_id, "who": "ana", "text": f"ok {n}"}, False
        )
    check = desk.call(HERS, "messages.check", {"inbox_id": inbox_id, "who": "ana"}, False)
    assert check["replies_on_your_own_last_hour"] == 2 and check["may_send"] is False
    other = desk.call(HERS, "messages.check", {"inbox_id": inbox_id, "who": "Leo"}, False)
    assert other["mode"] == "notify" and other["may_send"] is False
    replies = _ok(_call(server, "presence.messages.get"))["replies"]
    assert [r["how"] for r in replies] == ["auto", "auto"]


def test_the_brake_counts_a_person_however_the_name_is_written(server) -> None:
    _presence(server)
    inbox_id = _page(server, {"who": "Ana", "mode": "auto"})
    _setup(server, max_in_row=2)
    desk = server._turns.autonomy.messages
    for who in ("Ána", "ANA"):
        desk.call(HERS, "messages.sent", {"inbox_id": inbox_id, "who": who, "text": "ok"}, False)
    check = desk.call(HERS, "messages.check", {"inbox_id": inbox_id, "who": "ana"}, False)
    assert check["replies_on_your_own_last_hour"] == 2 and check["may_send"] is False


def test_a_proposal_waits_for_the_owner_who_sends_it_changed(server) -> None:
    _presence(server)
    seen = _attention(server)
    inbox_id = _page(server, {"who": "Ana", "mode": "propose"})
    desk = server._turns.autonomy.messages
    proposal = desk.call(
        HERS,
        "messages.propose",
        {"inbox_id": inbox_id, "who": "Ana", "incoming": "¿Llegas a las 7?", "text": "Sí, a las 7"},
        False,
    )["proposal"]
    assert proposal["status"] == "pending" and proposal["inbox_name"] == "Chat web"
    assert seen[-1] == {"kind": "proposal", "proposal": proposal}

    started = _record_starts(server)
    sent = _ok(
        _call(
            server,
            "presence.proposal.resolve",
            {"proposal_id": proposal["id"], "action": "send", "text": "Sí, llego a las 7:15"},
        )
    )["proposal"]
    assert sent["status"] == "approved" and sent["text"] == "Sí, llego a las 7:15"
    again = _call(
        server, "presence.proposal.resolve", {"proposal_id": proposal["id"], "action": "discard"}
    )
    assert not again["ok"]
    server._turns.autonomy.tick()
    assert len(started) == 1
    assert "Sí, llego a las 7:15" in started[0]["message"]
    assert f"proposal_id {proposal['id']}" in started[0]["message"]
    assert started[0]["origin"]["trigger"] == "reply"
    # Approved until a check says ready (`sending`) or she records it.
    assert desk.message(proposal["id"])["status"] == "approved"
    done = desk.call(HERS, "messages.sent", {"proposal_id": proposal["id"]}, False)["reply"]
    assert done["status"] == "sent" and done["how"] == "approved" and done["kind"] == "sent"


def test_a_discarded_proposal_never_wakes_her(server) -> None:
    _presence(server)
    inbox_id = _page(server, {"who": "Ana", "mode": "propose"})
    desk = server._turns.autonomy.messages
    proposal = desk.call(
        HERS, "messages.propose", {"inbox_id": inbox_id, "who": "Ana", "text": "Hola"}, False
    )["proposal"]
    started = _record_starts(server)
    _ok(
        _call(
            server,
            "presence.proposal.resolve",
            {"proposal_id": proposal["id"], "action": "discard"},
        )
    )
    server._turns.autonomy.tick()
    assert started == [] and desk.message(proposal["id"])["status"] == "discarded"


# -- where an approved reply goes ------------------------------------------------------


class _Tabs:
    """Her browser as the desk sees it: only its tabs and their addresses."""

    def __init__(self, **tabs: str) -> None:
        self.tabs = dict(tabs)

    def targets(self) -> list[dict]:
        return [{"target_id": k, "title": "", "url": url} for k, url in self.tabs.items()]


def _approved(server, inbox_id: str, browser: _Tabs, *, tab: str = "t1", who: str = "Ana"):
    desk = server._turns.autonomy.messages
    hers = SimpleNamespace(browser=browser)
    proposal = desk.call(
        HERS,
        "messages.propose",
        {"inbox_id": inbox_id, "who": who, "text": "Sí, a las 7", "target_id": tab},
        False,
        hers,
    )["proposal"]
    _ok(
        _call(
            server, "presence.proposal.resolve", {"proposal_id": proposal["id"], "action": "send"}
        )
    )
    return proposal["id"], hers


def test_an_approved_reply_goes_back_to_the_owner_when_its_conversation_changed(server) -> None:
    _presence(server)
    seen = _attention(server)
    inbox_id = _page(server, {"who": "Ana", "mode": "propose"})
    desk = server._turns.autonomy.messages
    browser = _Tabs(t1="https://chat.example.com/c/ana")
    reply_id, hers = _approved(server, inbox_id, browser)
    assert desk.message(reply_id)["reason"] is None
    assert desk.message(reply_id)["destination"] == {
        "url": "https://chat.example.com/c/ana",
        "origin": "https://chat.example.com",
        "target_id": "t1",
    }
    started = _record_starts(server)
    server._turns.autonomy.tick()
    assert "messages.check with proposal_id" in started[0]["message"]

    def check(**args) -> dict:
        return desk.call(
            HERS,
            "messages.check",
            {
                "inbox_id": inbox_id,
                "proposal_id": reply_id,
                "who": "Ana",
                "target_id": "t1",
                **args,
            },
            False,
            hers,
        )

    # Another person's conversation is open: the reply goes back to the owner,
    # who is told why and with whom it was.
    result = check(who="Leo")
    assert result["ready"] is False and result["may_send"] is False
    assert result["changed"] == ["the conversation open is with «Leo», not «Ana»"]
    reply = desk.message(reply_id)
    assert reply["status"] == "pending" and "«Leo»" in reply["error"]
    assert (reply["reason"], reply["seen_who"]) == ("conversation_changed", "Leo")
    assert seen[-1] == {"kind": "proposal", "proposal": reply}
    # Not sent, and nothing to send until the owner approves it again.
    with pytest.raises(InvalidUsageError):
        check()
    assert (
        desk.call(HERS, "messages.sent", {"proposal_id": reply_id, "failed": True}, False)["reply"][
            "status"
        ]
        == "pending"
    )

    # One tap: approved again for the conversation as it was when it came back.
    _ok(_call(server, "presence.proposal.resolve", {"proposal_id": reply_id, "action": "send"}))
    approved = desk.message(reply_id)
    assert (approved["error"], approved["reason"], approved["seen_who"]) == (None, None, None)
    server._turns.autonomy.tick()
    assert len(started) == 2
    # Another site is not where it goes either.
    browser.tabs["t1"] = "https://mail.example.org/ana"
    assert check()["changed"] == [
        "the site is https://mail.example.org, not https://chat.example.com"
    ]
    reply = desk.message(reply_id)
    assert (reply["reason"], reply["seen_who"]) == ("conversation_changed", None)
    browser.tabs["t1"] = "https://chat.example.com/c/ana"
    _ok(_call(server, "presence.proposal.resolve", {"proposal_id": reply_id, "action": "send"}))
    server._turns.autonomy.tick()
    assert check()["changed"] == [
        "the site is https://chat.example.com, not https://mail.example.org"
    ]
    _ok(_call(server, "presence.proposal.resolve", {"proposal_id": reply_id, "action": "send"}))
    server._turns.autonomy.tick()
    # «Leo» was approved again when it came back (a renamed contact, say), and
    # «Ana» is who it answers: both are where it goes, however written.
    assert check(who="Leo")["ready"] is True
    ready = check(who="ANA")
    assert ready["ready"] is True and ready["may_send"] is True
    done = desk.call(HERS, "messages.sent", {"proposal_id": reply_id}, False, hers)["reply"]
    assert done["status"] == "sent" and done["destination"] is None


def test_a_page_reloaded_or_opened_again_is_the_same_conversation(server) -> None:
    """Only another person, site or connector sends an approved reply back: a
    reload, the app closed and opened again (its tabs get new ids) or a tab
    she opened again must not ask the owner twice."""
    _presence(server)
    seen = _attention(server)
    inbox_id = _page(server, {"who": "Ana", "mode": "propose"})
    desk = server._turns.autonomy.messages
    browser = _Tabs(t1="https://chat.example.com/c/ana")
    reply_id, hers = _approved(server, inbox_id, browser)
    asked = len(seen)
    _record_starts(server)
    server._turns.autonomy.tick()

    def check(**args) -> dict:
        base = {"inbox_id": inbox_id, "proposal_id": reply_id, "who": "Ana"}
        return desk.call(HERS, "messages.check", {**base, **args}, False, hers)

    # The same tab reloaded, at the address it was approved at.
    browser.tabs["t1"] = "https://chat.example.com/c/ana/"
    assert check(target_id="t1")["ready"] is True
    # Its tab closed and the site open again in another one.
    browser.tabs = {"t9": "https://chat.example.com/"}
    assert check(target_id="t9")["ready"] is True

    # Two tabs of the site can be two accounts: while its own is open she is
    # sent to that one, and the owner is not asked again.
    browser.tabs = {"t9": "https://chat.example.com/", "t2": "https://chat.example.com/c/ana"}
    other = check(target_id="t2")
    assert other["ready"] is False and other["may_send"] is False and "changed" not in other
    assert "tab t9" in other["do"]
    unnamed = check()
    assert unnamed["ready"] is False and "tab t9" in unnamed["do"]
    # Its tab closed and none named among several, or none open: she looks again.
    browser.tabs = {"t2": "https://chat.example.com/c/ana", "t3": "https://chat.example.com/"}
    assert "target_id of its tab" in check()["do"]
    assert "target_id of its tab" in check(target_id="gone")["do"]
    browser.tabs = {}
    assert "target_id of its tab" in check()["do"]
    assert desk.message(reply_id)["status"] == "sending" and len(seen) == asked

    browser.tabs = {"t2": "https://chat.example.com/c/ana"}
    assert check()["ready"] is True
    done = desk.call(HERS, "messages.sent", {"proposal_id": reply_id}, False, hers)["reply"]
    assert done["status"] == "sent"


@pytest.mark.parametrize(
    "elsewhere", ["https://chat.example.com/#222", "https://chat.example.com/c/other"]
)
def test_another_address_in_its_tab_is_looked_at_again_then_goes_back(server, elsewhere) -> None:
    """Approved at one address, its tab now at another in the same page: she is
    sent back to that address once; still another at the next check, it is the
    owner's again. Approved again, the address it is at is where it goes."""
    _presence(server)
    seen = _attention(server)
    inbox_id = _page(server, {"who": "Ana", "mode": "propose"})
    desk = server._turns.autonomy.messages
    browser = _Tabs(t1="https://chat.example.com/#111")
    reply_id, hers = _approved(server, inbox_id, browser)
    _record_starts(server)
    server._turns.autonomy.tick()
    asked = len(seen)

    def check() -> dict:
        where = {"inbox_id": inbox_id, "proposal_id": reply_id, "who": "Ana", "target_id": "t1"}
        return desk.call(HERS, "messages.check", where, False, hers)

    browser.tabs["t1"] = elsewhere
    first = check()
    assert first["ready"] is False and first["may_send"] is False and "changed" not in first
    assert "https://chat.example.com/#111" in first["do"]
    assert desk.message(reply_id)["status"] == "approved" and len(seen) == asked
    second = check()
    assert second["ready"] is False
    assert second["changed"] == [f"the tab shows {elsewhere}, not https://chat.example.com/#111"]
    reply = desk.message(reply_id)
    assert (reply["status"], reply["reason"]) == ("pending", "conversation_changed")
    _ok(_call(server, "presence.proposal.resolve", {"proposal_id": reply_id, "action": "send"}))
    server._turns.autonomy.tick()
    assert check()["ready"] is True


def test_she_opens_the_address_it_was_approved_at_and_it_is_ready(server) -> None:
    _presence(server)
    inbox_id = _page(server, {"who": "Ana", "mode": "propose"})
    desk = server._turns.autonomy.messages
    browser = _Tabs(t1="https://chat.example.com/c/ana")
    reply_id, hers = _approved(server, inbox_id, browser)
    _record_starts(server)
    server._turns.autonomy.tick()
    where = {"inbox_id": inbox_id, "proposal_id": reply_id, "who": "Ana", "target_id": "t1"}
    # A trailing slash or an empty fragment is the same conversation.
    for same in ("https://chat.example.com/c/ana/", "https://chat.example.com/c/ana#"):
        browser.tabs["t1"] = same
        assert desk.call(HERS, "messages.check", where, False, hers)["ready"] is True
    reply_id, hers = _approved(server, inbox_id, browser)
    server._turns.autonomy.tick()
    where = {**where, "proposal_id": reply_id}
    browser.tabs["t1"] = "https://chat.example.com/c/leo"
    assert desk.call(HERS, "messages.check", where, False, hers)["ready"] is False
    browser.tabs["t1"] = "https://chat.example.com/c/ana"
    assert desk.call(HERS, "messages.check", where, False, hers)["ready"] is True


def test_a_conversation_opened_from_the_list_it_was_proposed_at_is_the_same(server) -> None:
    """She read the message in the list of chats and proposed there: opening
    that chat, where the site gives each its own address, is not another
    conversation; another chat opened after her check is."""
    _presence(server)
    inbox_id = _page(server, {"who": "Ana", "mode": "propose"})
    desk = server._turns.autonomy.messages
    browser = _Tabs(t1="https://chat.example.com/k/")
    _record_starts(server)

    def approved_and_checked(where: str) -> tuple[str, SimpleNamespace, dict]:
        browser.tabs["t1"] = "https://chat.example.com/k/"
        reply_id, hers = _approved(server, inbox_id, browser)
        server._turns.autonomy.tick()
        browser.tabs["t1"] = where
        args = {"inbox_id": inbox_id, "proposal_id": reply_id, "who": "Ana", "target_id": "t1"}
        return reply_id, hers, desk.call(HERS, "messages.check", args, False, hers)

    def sent_at(where: str, reply_id: str, hers: SimpleNamespace) -> dict:
        browser.tabs["t1"] = where
        args = {"proposal_id": reply_id, "target_id": "t1", "who": "Ana"}
        return desk.call(HERS, "messages.sent", args, False, hers)["reply"]

    for after in (
        "https://chat.example.com/k/#111",
        "https://chat.example.com/k/#111?info=1",
        "https://chat.example.com/k/",
    ):
        reply_id, hers, checked = approved_and_checked("https://chat.example.com/k/#111")
        assert checked["ready"] is True, checked
        assert sent_at(after, reply_id, hers)["status"] == "sent", after
    reply_id, hers, checked = approved_and_checked("https://chat.example.com/k/#111")
    assert checked["ready"] is True
    reply = sent_at("https://chat.example.com/k/#1112", reply_id, hers)
    assert (reply["status"], reply["reason"]) == ("unconfirmed", "elsewhere")


def test_a_reply_sent_where_it_was_not_approved_is_not_confirmed(server) -> None:
    _presence(server)
    seen = _attention(server)
    inbox_id = _page(server, {"who": "Ana", "mode": "propose"})
    desk = server._turns.autonomy.messages
    _record_starts(server)
    browser = _Tabs(t1="https://chat.example.com/c/ana")

    def sent(**args) -> dict:
        """She skips the check and says it went."""
        browser.tabs = {
            "t1": "https://chat.example.com/c/ana",
            "t2": "https://chat.example.com/c/leo",
            "t3": "https://mail.example.org/",
        }
        reply_id, hers = _approved(server, inbox_id, browser)
        server._turns.autonomy.tick()
        return desk.call(HERS, "messages.sent", {"proposal_id": reply_id, **args}, False, hers)[
            "reply"
        ]

    # From another tab of the site while its own is open, another site, or in
    # someone else's conversation.
    reply = sent(target_id="t2")
    assert reply["status"] == "unconfirmed" and "not the tab" in reply["error"]
    assert (reply["reason"], reply["seen_who"]) == ("elsewhere", None)
    assert seen[-1] == {"kind": "proposal", "proposal": reply}
    assert sent(target_id="t3")["reason"] == "elsewhere"
    reply = sent(target_id="t1", who="Leo")
    assert (reply["reason"], reply["seen_who"]) == ("elsewhere", "Leo")
    # Sending it again is for who it answers, not for who it went to.
    _ok(_call(server, "presence.proposal.resolve", {"proposal_id": reply["id"], "action": "send"}))
    server._turns.autonomy.tick()
    again = desk.call(
        HERS,
        "messages.check",
        {"inbox_id": inbox_id, "proposal_id": reply["id"], "who": "Leo", "target_id": "t1"},
        False,
        SimpleNamespace(browser=browser),
    )
    assert again["changed"] == ["the conversation open is with «Leo», not «Ana»"]
    # Nothing says it went elsewhere: it was sent.
    assert sent()["status"] == "sent"
    assert sent(target_id="t1", who="ana")["status"] == "sent"


def test_a_reply_checked_ready_and_then_sent_elsewhere_is_not_confirmed(server) -> None:
    """What she says she sent is compared with what was checked, every time."""
    _presence(server)
    inbox_id = _page(server, {"who": "Ana", "mode": "propose"})
    desk = server._turns.autonomy.messages
    browser = _Tabs(t1="https://chat.example.com/c/ana", t2="https://chat.example.com/c/berta")
    reply_id, hers = _approved(server, inbox_id, browser)
    _record_starts(server)
    server._turns.autonomy.tick()
    where = {"inbox_id": inbox_id, "proposal_id": reply_id}
    ready = desk.call(
        HERS, "messages.check", {**where, "who": "Ana", "target_id": "t1"}, False, hers
    )
    assert ready["ready"] is True
    reply = desk.call(
        HERS,
        "messages.sent",
        {"proposal_id": reply_id, "who": "Berta", "target_id": "t2"},
        False,
        hers,
    )["reply"]
    assert (reply["status"], reply["reason"], reply["seen_who"]) == (
        "unconfirmed",
        "elsewhere",
        "Berta",
    )


def test_a_send_whose_outcome_is_not_known_is_never_sent_again(server) -> None:
    presence_id = _presence(server)
    seen = _attention(server)
    inbox_id = _page(server, {"who": "Ana", "mode": "propose"})
    autonomy = server._turns.autonomy
    desk = autonomy.messages
    browser = _Tabs(t1="https://chat.example.com/c/ana")
    started = _record_starts(server)
    replies = []
    for end, reason in (
        ("turn.failed", "turn_failed"),
        ("turn.completed", "not_recorded"),
        ("turn.cancelled", "turn_stopped"),
    ):
        reply_id, hers = _approved(server, inbox_id, browser)
        autonomy.tick()
        turn = SimpleNamespace(
            origin=None, memory_origin="automation", turn_id=f"turn-{len(started)}"
        )
        where = {"inbox_id": inbox_id, "proposal_id": reply_id, "who": "Ana", "target_id": "t1"}
        assert desk.call(turn, "messages.check", where, False, hers)["ready"] is True
        assert desk.message(reply_id)["status"] == "sending"
        autonomy.observe(
            {
                "event": end,
                "payload": {"session_id": presence_id, "turn_id": turn.turn_id},
            }
        )
        autonomy.tick()
        reply = desk.message(reply_id)
        assert reply["status"] == "unconfirmed" and "not known whether it went" in reply["error"]
        assert (reply["reason"], reply["seen_who"]) == (reason, None)
        assert seen[-1] == {"kind": "proposal", "proposal": reply}
        replies.append(reply_id)
    # Never sent again on its own, never pruned.
    autonomy.tick()
    assert len(started) == 3
    desk.prune(server._services.ctx.clock.now() + 400 * 86400)
    assert all(desk.message(r)["status"] == "unconfirmed" for r in replies)
    # Only the owner settles it: it went, send it again, or drop it.
    with pytest.raises(InvalidUsageError):
        desk.call(HERS, "messages.sent", {"proposal_id": replies[0]}, False)
    marked = _ok(
        _call(
            server, "presence.proposal.resolve", {"proposal_id": replies[0], "action": "mark_sent"}
        )
    )["proposal"]
    assert marked["status"] == "sent" and marked["kind"] == "sent"
    assert marked["reason"] is None
    again = _ok(
        _call(server, "presence.proposal.resolve", {"proposal_id": replies[1], "action": "send"})
    )["proposal"]
    assert again["status"] == "approved" and again["error"] is None
    autonomy.tick()
    assert len(started) == 4 and started[-1]["message"].count(replies[1]) == 2
    dropped = _ok(
        _call(server, "presence.proposal.resolve", {"proposal_id": replies[2], "action": "discard"})
    )["proposal"]
    assert dropped["status"] == "discarded"
    pending = desk.call(
        HERS, "messages.propose", {"inbox_id": inbox_id, "who": "Ana", "text": "Hola"}, False
    )["proposal"]
    refused = _call(
        server, "presence.proposal.resolve", {"proposal_id": pending["id"], "action": "mark_sent"}
    )
    assert not refused["ok"]


@pytest.mark.parametrize("state", ["approved", "pending"])
@pytest.mark.parametrize("ending", ["stop", "restart"])
def test_a_reply_checked_ready_in_the_owners_turn_is_never_sent_twice(
    server, state, ending
) -> None:
    """The owner tells her in their chat to send it; her check says ready; the
    turn is stopped, or the Engine dies, before she records it."""
    presence_id = _presence(server)
    inbox_id = _page(server, {"who": "Ana", "mode": "propose"})
    autonomy = server._turns.autonomy
    desk = autonomy.messages
    browser = _Tabs(t1="https://chat.example.com/c/ana")
    hers = SimpleNamespace(browser=browser)
    reply_id = desk.call(
        HERS,
        "messages.propose",
        {"inbox_id": inbox_id, "who": "Ana", "text": "Sí, a las 7", "target_id": "t1"},
        False,
        hers,
    )["proposal"]["id"]
    if state == "approved":
        _ok(_call(server, "presence.proposal.resolve", {"proposal_id": reply_id, "action": "send"}))
    owners_turn = SimpleNamespace(origin=None, memory_origin="interactive", turn_id="t-chat")
    where = {"inbox_id": inbox_id, "proposal_id": reply_id, "target_id": "t1"}
    ready = desk.call(owners_turn, "messages.check", {**where, "who": "Ana"}, True, hers)
    assert ready["ready"] is True and desk.message(reply_id)["status"] == "sending"
    # A second check in the same turn still answers.
    assert desk.call(owners_turn, "messages.check", {**where, "who": "Ana"}, True, hers)["ready"]
    started = _record_starts(server)
    autonomy.tick()
    assert started == []
    if ending == "stop":
        autonomy.observe(
            {"event": "turn.cancelled", "payload": {"session_id": presence_id, "turn_id": "t-chat"}}
        )
        autonomy.tick()
    else:
        autonomy._recover()
    reply = desk.message(reply_id)
    reason = "turn_stopped" if ending == "stop" else "restarted"
    assert (reply["status"], reply["reason"]) == ("unconfirmed", reason)
    autonomy.tick()
    assert started == []


def _called(server, session_id: str, turn_id: str, name: str, /, **arguments) -> None:
    """A tool she called in a turn, as the Engine keeps it."""
    repo = server._services.ctx.event_repo
    repo.insert(
        SessionEventRecord(
            id=f"evt-desk-{next(_ids)}",
            session_id=session_id,
            seq=repo.next_seq(session_id),
            type="tool.requested",
            payload={"tool": name, "turn_id": turn_id, "full_arguments": arguments},
            created_at="2026-12-21T10:00:00Z",
            turn_id=turn_id,
        )
    )


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("browser.type", {"text": "Sí, a las 7", "press_enter": True}),
        ("mcp.chat.send_message", {"text": "Sí, a las 7"}),
        (
            "environment.use",
            {"environment": "PC", "tool": "browser.click", "arguments": {"selector": "#send"}},
        ),
    ],
)
@pytest.mark.parametrize(
    ("end", "reason"),
    [("turn.completed", "not_recorded"), ("turn.failed", "turn_failed"), (None, "restarted")],
)
def test_a_reply_she_may_have_sent_with_no_check_is_never_sent_again(
    server, tool, arguments, end, reason
) -> None:
    """A model can send it without checking and without recording it: her turn
    did more than look, so it may have gone."""
    presence_id = _presence(server)
    seen = _attention(server)
    inbox_id = _page(server, {"who": "Ana", "mode": "propose"})
    autonomy = server._turns.autonomy
    desk = autonomy.messages
    reply_id, _ = _approved(server, inbox_id, _Tabs(t1="https://chat.example.com/c/ana"))
    started = _record_starts(server)
    autonomy.tick()
    assert len(started) == 1
    _called(server, presence_id, "turn-1", "browser.navigate", url="https://chat.example.com/")
    _called(server, presence_id, "turn-1", tool, **arguments)
    if end is None:
        autonomy._recover()
    else:
        autonomy.observe(
            {"event": end, "payload": {"session_id": presence_id, "turn_id": "turn-1"}}
        )
        autonomy.tick()
        assert seen[-1]["proposal"]["id"] == reply_id
    reply = desk.message(reply_id)
    assert (reply["status"], reply["reason"]) == ("unconfirmed", reason)
    autonomy.tick()
    assert len(started) == 1


@pytest.mark.parametrize("end", ["turn.completed", None])
def test_a_turn_that_only_looked_sent_nothing_and_she_is_woken_again(server, end) -> None:
    presence_id = _presence(server)
    inbox_id = _page(server, {"who": "Ana", "mode": "propose"})
    autonomy = server._turns.autonomy
    reply_id, _ = _approved(server, inbox_id, _Tabs(t1="https://chat.example.com/c/ana"))
    started = _record_starts(server)
    autonomy.tick()
    for tool in ("browser.navigate", "browser.snapshot", "messages.check", "autonomy.note"):
        _called(server, presence_id, "turn-1", tool)
    _called(server, presence_id, "turn-1", "environment.use", tool="browser.tabs", arguments={})
    if end is None:
        autonomy._recover()
    else:
        autonomy.observe(
            {"event": end, "payload": {"session_id": presence_id, "turn_id": "turn-1"}}
        )
    autonomy.tick()
    assert autonomy.messages.message(reply_id)["status"] == "approved"
    assert len(started) == 2
    # What an earlier try did never counts once the owner approves it again.
    _called(server, presence_id, "turn-2", "browser.click", selector="#send")
    autonomy.observe(
        {"event": "turn.failed", "payload": {"session_id": presence_id, "turn_id": "turn-2"}}
    )
    autonomy.tick()
    assert autonomy.messages.message(reply_id)["status"] == "unconfirmed"
    _ok(_call(server, "presence.proposal.resolve", {"proposal_id": reply_id, "action": "send"}))
    autonomy._recover()
    assert autonomy.messages.message(reply_id)["status"] == "approved"


def test_a_reply_she_never_got_to_check_goes_back_to_the_owner_after_two_tries(server) -> None:
    """Her turn to send it ended without a check saying ready: nothing went,
    so it is not unconfirmed; she tries once more, then it is the owner's."""
    presence_id = _presence(server)
    seen = _attention(server)
    inbox_id = _page(server, {"who": "Ana", "mode": "propose"})
    autonomy = server._turns.autonomy
    desk = autonomy.messages
    reply_id, _ = _approved(server, inbox_id, _Tabs(t1="https://chat.example.com/c/ana"))
    started = _record_starts(server)
    autonomy.tick()
    assert len(started) == 1 and desk.message(reply_id)["status"] == "approved"
    for turn_id in ("turn-1", "turn-2"):
        autonomy.observe(
            {"event": "turn.failed", "payload": {"session_id": presence_id, "turn_id": turn_id}}
        )
        autonomy.tick()
    assert len(started) == 2
    reply = desk.message(reply_id)
    assert (reply["status"], reply["reason"]) == ("pending", "not_reached")
    assert seen[-1] == {"kind": "proposal", "proposal": reply}
    autonomy.tick()
    assert len(started) == 2
    # One tap: she tries again, from the start.
    _ok(_call(server, "presence.proposal.resolve", {"proposal_id": reply_id, "action": "send"}))
    autonomy.tick()
    assert len(started) == 3 and desk.message(reply_id)["reason"] is None


def test_a_restart_or_a_move_while_sending_leaves_it_unconfirmed(server) -> None:
    _presence(server)
    inbox_id = _page(server, {"who": "Ana", "mode": "propose"})
    autonomy = server._turns.autonomy
    reply_id, hers = _approved(server, inbox_id, _Tabs(t1="https://chat.example.com/"))
    _record_starts(server)
    autonomy.tick()
    where = {"inbox_id": inbox_id, "proposal_id": reply_id, "who": "Ana", "target_id": "t1"}
    assert autonomy.messages.call(HERS, "messages.check", where, False, hers)["ready"] is True
    row = dict(
        server._services.ctx.db.query_one(
            "SELECT * FROM presence_messages WHERE id = ?", (reply_id,)
        )
    )
    assert row["status"] == "sending"
    moved = presence_travel._arrived("replies", dict(row), "new-session", None)
    assert moved["status"] == "unconfirmed" and "moved" in moved["error"]
    assert message_desk._reason(moved["status"], moved["error"]) == "moved"
    autonomy._recover()
    reply = autonomy.messages.message(reply_id)
    assert reply["status"] == "unconfirmed" and "stopped" in reply["error"]
    assert reply["reason"] == "restarted"


def test_a_reply_she_sent_after_it_came_back_is_for_the_owner_to_check(server) -> None:
    _presence(server)
    inbox_id = _page(server, {"who": "Ana", "mode": "propose"})
    desk = server._turns.autonomy.messages
    browser = _Tabs(t1="https://chat.example.com/c/ana")
    reply_id, hers = _approved(server, inbox_id, browser)
    _record_starts(server)
    server._turns.autonomy.tick()
    where = {"inbox_id": inbox_id, "proposal_id": reply_id, "target_id": "t1"}
    assert desk.call(HERS, "messages.check", {**where, "who": "Leo"}, False, hers)["changed"]
    reply = desk.call(HERS, "messages.sent", {"proposal_id": reply_id}, False, hers)["reply"]
    assert (reply["status"], reply["reason"]) == ("unconfirmed", "after_return")
    assert reply["seen_who"] == "Leo"


def test_only_the_owner_sets_what_she_watches(server) -> None:
    _presence(server)
    desk = server._turns.autonomy.messages
    with pytest.raises(InvalidUsageError):
        desk.call(HERS, "messages.setup", {"action": "add_inbox", "inbox": PAGE}, False)
    added = server._turns.autonomy.call(
        OWNER, "messages.setup", {"action": "add_inbox", "inbox": PAGE}, None
    )["messages"]
    inbox_id = added["inboxes"][0]["id"]
    rules = server._turns.autonomy.call(
        OWNER,
        "messages.setup",
        {"action": "set_rule", "rule": {"who": "Ana", "mode": "propose"}},
        None,
    )["messages"]["rules"]
    # The same person again replaces the rule instead of adding one.
    rules = server._turns.autonomy.call(
        OWNER,
        "messages.setup",
        {"action": "set_rule", "rule": {"who": "ana", "mode": "auto", "instructions": "breve"}},
        None,
    )["messages"]["rules"]
    assert len(rules) == 1 and rules[0]["mode"] == "auto"
    listed = desk.call(HERS, "messages.setup", {"action": "list"}, False)["messages"]
    assert listed["inboxes"][0]["id"] == inbox_id


# -- connector inboxes -----------------------------------------------------------------


class _Mcp:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    def reaches(self, server, allowed, agent_id):
        return True

    def decision_for(self, server, tool):
        return "ask"

    def invoke(self, server, tool, arguments, project=None):
        self.calls.append((server, tool, arguments))
        return {"content": [{"type": "text", "text": self.results.pop(0)}]}


def test_a_connector_inbox_wakes_her_only_when_its_result_changes(
    server, services, monkeypatch
) -> None:
    _presence(server)
    started = _record_starts(server)
    settings = _setup(
        server,
        inboxes=[
            {
                "kind": "connector",
                "name": "Correo",
                "server": "mail",
                "tool": "unread",
                "arguments": {"label": "inbox"},
                "every_minutes": 5,
            }
        ],
    )
    inbox_id = settings["inboxes"][0]["id"]
    _setup(server, rules=[{"who": "*", "mode": "notify"}])
    fake = _Mcp(["Ana: hola", "Ana: hola", "Ana: hola\nLeo: ¿y el informe?"])
    for name in ("reaches", "decision_for", "invoke"):
        monkeypatch.setattr(services.mcp, name, getattr(fake, name))
    desk = server._turns.autonomy.messages
    # Only the calls below: the loop's own schedule is tested apart.
    monkeypatch.setattr(desk, "_check_connectors", lambda now: None)
    for _ in range(3):
        desk._check_one(presence_messages.inbox(desk.settings(), inbox_id))
        server._turns.autonomy.tick()
    assert fake.calls[0] == ("mail", "unread", {"label": "inbox"})
    # The first result is the baseline; the same one again is nothing new.
    assert len(started) == 1
    assert "Leo: ¿y el informe?" in started[0]["message"]
    assert "mail · unread" in started[0]["message"]


def test_turning_her_on_or_off_tells_the_host(server) -> None:
    seen: list[dict] = []
    server._turns.add_observer(
        lambda frame: (
            seen.append(frame["payload"])
            if frame.get("event") == "presence.autonomy.changed"
            else None
        )
    )
    _presence(server)
    _ok(_call(server, "presence.set", {"enabled": False}))
    assert seen == [{"what": "settings"}, {"what": "settings"}]


def test_the_owner_in_a_chat_sends_her_proposal_and_asks_for_replies(server) -> None:
    _presence(server)
    inbox_id = _page(server, {"who": "Ana", "mode": "propose"})
    desk = server._turns.autonomy.messages
    proposal = desk.call(
        HERS, "messages.propose", {"inbox_id": inbox_id, "who": "Ana", "text": "Hola"}, False
    )["proposal"]
    # Her own turn cannot send what the owner has not approved.
    with pytest.raises(InvalidUsageError):
        desk.call(HERS, "messages.sent", {"proposal_id": proposal["id"]}, False)
    # «Envíasela»: the owner's own message approves it.
    sent = desk.call(OWNER, "messages.sent", {"proposal_id": proposal["id"]}, True)["reply"]
    assert sent["status"] == "sent" and sent["how"] == "approved"
    asked = desk.call(
        OWNER, "messages.sent", {"inbox_id": inbox_id, "who": "Leo", "text": "Ya voy"}, True
    )["reply"]
    assert asked["how"] == "asked"


def test_a_connector_inbox_is_checked_every_so_many_minutes(server, monkeypatch) -> None:
    _presence(server)
    # Its loop would check on the real clock meanwhile: the test drives it.
    server._turns.autonomy.close()
    settings = _setup(
        server,
        inboxes=[
            {
                "kind": "connector",
                "name": "Correo",
                "server": "mail",
                "tool": "unread",
                "every_minutes": 10,
            },
            {
                "kind": "connector",
                "name": "Off",
                "server": "mail",
                "tool": "unread",
                "enabled": False,
            },
        ],
    )
    desk = server._turns.autonomy.messages
    checked: list[str] = []
    monkeypatch.setattr(desk, "_call_tool", lambda inbox: checked.append(inbox["id"]) or "same")

    class _Now:
        def __init__(self, target, args, name, daemon):
            self.run = lambda: target(*args)

        def start(self):
            self.run()

    monkeypatch.setattr("rinari.engine_protocol.message_desk.threading.Thread", _Now)
    first = settings["inboxes"][0]["id"]
    desk._check_connectors(1000.0)
    desk._check_connectors(1000.0 + 9 * 60)
    assert checked == [first]
    desk._check_connectors(1000.0 + 10 * 60)
    assert checked == [first, first]
    # Off, nothing is checked.
    _ok(_call(server, "presence.set", {"enabled": False}))
    desk._check_connectors(1000.0 + 30 * 60)
    assert checked == [first, first]


# -- what she knows of her inboxes without asking -------------------------------------


def test_her_context_names_the_inboxes_the_owner_set_up(server, services) -> None:
    from rinari.cli import agent_runtime

    sid = _presence(server)
    record = services.sessions.show(sid)
    assert "inboxes" not in agent_runtime._runtime_facts(services, record)
    _setup(
        server,
        inboxes=[
            PAGE,
            {
                "kind": "browser",
                "name": "Otro",
                "url": "https://otro.example.com/",
                "enabled": False,
            },
            {"kind": "connector", "name": "Correo", "server": "correo", "tool": "list_unread"},
        ],
    )
    fact = agent_runtime._runtime_facts(services, record)["inboxes"]
    # Whatever the owner set up, by its own name; a disabled one is not listed.
    assert "Chat web (a web page), Correo (a connector tool)" in fact
    assert "Otro" not in fact and "«check my Chat web»" in fact
    assert "not through an app of the same name on the owner's desktop" in fact
    # Only in her conversation.
    other = _ok(_call(server, "session.create", {"cwd": str(services.ctx.home), "chat": True}))
    plain = services.sessions.show(other["session"]["id"])
    assert "inboxes" not in agent_runtime._runtime_facts(services, plain)
