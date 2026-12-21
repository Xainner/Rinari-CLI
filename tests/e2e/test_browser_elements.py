"""Clicking and typing reach the element named, in a real browser without a window.

Opt-in (`RINARI_TEST_REAL_BROWSER=1`): the rules live in the page
(`browser/page_input.py`), and only a browser knows what a click goes to. Each
case is a small page, what is asked of it and what the page got. Nothing is
loaded from outside.
"""

from __future__ import annotations

import base64
import json
import os
import struct
import time
from collections.abc import Callable
from typing import Any

import pytest

from rinari.browser.manager import BrowserError, BrowserManager

pytestmark = pytest.mark.skipif(
    os.environ.get("RINARI_TEST_REAL_BROWSER") != "1", reason="opt-in browser"
)

HEAD = """<!doctype html><meta charset=utf-8>
<style>body{margin:0;font:16px sans-serif}*{box-sizing:border-box}</style>
<script>window.log=[];
const on=(id)=>document.getElementById(id).addEventListener('click',(e)=>{
  e.stopPropagation();log.push(id)});
</script>"""


class Page:
    """One tab: its HTML, and the tools' operations on it."""

    def __init__(self, manager: BrowserManager, tab: str) -> None:
        self.manager = manager
        self.tab = tab

    def show(self, html: str) -> None:
        self.manager.navigate(self.tab, "about:blank")
        written = json.dumps(HEAD + html)
        self.js(f"document.open();document.write({written});document.close();0")
        time.sleep(0.05)

    def js(self, expression: str) -> Any:
        return self.manager.evaluate(self.tab, expression)["value"]

    def named(self, role: str, name: str | None = None) -> str:
        """The element_id a snapshot gives for that role and name."""
        nodes = self.manager.a11y_tree(self.tab)["nodes"]
        shown = [n for n in nodes if not n["ignored"] and n["role"] == role]
        found = [n["element_id"] for n in shown if name is None or n["name"] == name]
        assert found, [(n["role"], n["name"]) for n in nodes if not n["ignored"]]
        return found[0]

    def click(self, selector: str) -> dict:
        return self.manager.click(self.tab, selector=selector)

    def fill(self, selector: str, value: str) -> dict:
        return self.manager.fill(self.tab, selector, value)

    def type(self, selector: str, text: str, enter: bool = False) -> dict:
        return self.manager.type_text(self.tab, selector, text, press_enter=enter)

    def check(self, selector: str, checked: bool = True) -> dict:
        return self.manager.set_checked(self.tab, selector, checked)


@pytest.fixture(scope="module")
def chrome(tmp_path_factory):
    manager = BrowserManager(session_id="elements", home_root=tmp_path_factory.mktemp("home"))
    try:
        manager.launch()
        tab = manager.new_page()["target_id"]
        size = {"width": 1000, "height": 700, "deviceScaleFactor": 1, "mobile": False}
        manager.call(tab, "Emulation.setDeviceMetricsOverride", size)
        yield manager, tab
    finally:
        manager.close()


@pytest.fixture
def page(chrome) -> Page:
    return Page(*chrome)


Act = Callable[[Page], Any]


def _slot(mode: str) -> str:
    return """<script>customElements.define('x-b',class extends HTMLElement{constructor(){super();
    const r=this.attachShadow({mode:'MODE'});
    r.innerHTML='<button style="width:90px;height:32px"><slot></slot></button>';
    r.querySelector('button').addEventListener('click',()=>log.push('inner'))}})</script>""".replace(
        "MODE", mode
    )


def _card(link: str, inside: str = "") -> str:
    return f"""<div style="position:relative;width:300px;height:140px;border:1px solid">
    <h3 id=t style="margin:8px">Blue shoes</h3><p style="margin:8px">Very blue</p>
    <a id=a href="#x" aria-label="Open" {link}>{inside}</a></div><script>on('a')</script>"""


def _soon(page: Page, seen: str, wanted: Any) -> Any:
    """What the page got, given a moment: a player starts a little later."""
    until = time.monotonic() + 3
    while (got := page.js(seen)) != wanted and time.monotonic() < until:
        time.sleep(0.05)
    return got


def _wave() -> str:
    """A second of silence, so that the player's button is enabled."""
    size = 8000
    head = struct.pack(
        "<4sI4s4sIHHIIHH", b"RIFF", 36 + size, b"WAVE", b"fmt ", 16, 1, 1, 8000, 8000, 1, 8
    )
    data = head + struct.pack("<4sI", b"data", size) + b"\x80" * size
    return "data:audio/wav;base64," + base64.b64encode(data).decode()


CLICKS: dict[str, tuple[str, Act, str, Any]] = {
    "the text a component shows in its button": (
        _slot("open") + "<x-b>Send</x-b>",
        lambda p: p.click(p.named("button", "Send")),
        "log.join()",
        "inner",
    ),
    "an element a component shows in its button": (
        _slot("open") + "<x-b><b>Send</b></x-b>",
        lambda p: p.click(p.named("button", "Send")),
        "log.join()",
        "inner",
    ),
    "the same behind a closed shadow root": (
        _slot("closed") + "<x-b>Send</x-b>",
        lambda p: p.click(p.named("button", "Send")),
        "log.join()",
        "inner",
    ),
    "a component inside a component": (
        """<script>customElements.define('x-in',class extends HTMLElement{constructor(){super();
        const r=this.attachShadow({mode:'open'});r.innerHTML='<button><slot></slot></button>';
        r.querySelector('button').addEventListener('click',()=>log.push('deep'))}});
        customElements.define('x-out',class extends HTMLElement{constructor(){super();
        this.attachShadow({mode:'open'}).innerHTML='<x-in><slot></slot></x-in>'}})</script>
        <x-out>Save</x-out>""",
        lambda p: p.click(p.named("button", "Save")),
        "log.join()",
        "deep",
    ),
    "a button over a video of its size": (
        """<div style="position:relative;width:320px;height:180px">
        <video style="position:absolute;inset:0;width:320px;height:180px"></video>
        <button id=play aria-label=Play style="position:absolute;inset:0;opacity:.5"></button></div>
        <script>on('play')</script>""",
        lambda p: p.click(p.named("button", "Play")),
        "log.join()",
        "play",
    ),
    "the browser's own player": (
        f'<audio id=v controls src="{_wave()}"></audio>'
        "<script>v.addEventListener('play',()=>log.push('play'))</script>",
        lambda p: (_soon(p, "v.readyState", 4), p.click(p.named("button"))),
        "log.join()",
        "play",
    ),
    "an icon that ignores the pointer, in a button": (
        """<button id=del style="width:40px;height:40px"><svg width=20 height=20
        style="pointer-events:none"><rect width=20 height=20 /></svg></button>
        <script>on('del')</script>""",
        lambda p: p.click("svg"),
        "log.join()",
        "del",
    ),
    "a switch whose checkbox has no size": (
        """<style>.s{position:relative;display:inline-block;width:60px;height:34px}
        .s input{opacity:0;width:0;height:0}.s span{position:absolute;inset:0}</style>
        <label class=s><input id=c type=checkbox aria-label=Notify><span></span></label>""",
        lambda p: p.click(p.named("checkbox", "Notify")),
        "c.checked",
        True,
    ),
    "a checkbox not displayed, beside the link of its label": (
        """<input id=c type=checkbox style="display:none"><label for=c>Accept the
        <a id=terms href="#t">terms and all of their many long conditions</a></label>
        <script>on('terms')</script>""",
        lambda p: p.click("#c"),
        "[c.checked,log.length].join()",
        "true,0",
    ),
    "a checkbox a component draws in its label": (
        """<style>.at{position:absolute;left:0;top:0;width:20px;height:20px;margin:0}</style><script>
        customElements.define('x-tick',class extends HTMLElement{constructor(){super();
        this.attachShadow({mode:'open'}).innerHTML='<svg width=20 height=20>'
        +'<rect width=20 height=20 /></svg>'}})</script>
        <label style="position:relative;display:block;height:24px">
        <input id=c type=checkbox class=at><x-tick class=at></x-tick>
        <span style="margin-left:26px">Accept</span></label>""",
        lambda p: p.click("#c"),
        "c.checked",
        True,
    ),
    "a title under the link of its card": (
        _card('style="position:absolute;inset:0"'),
        lambda p: p.click("#t"),
        "log.join()",
        "a",
    ),
    "a title under a link stretched with ::after": (
        "<style>#a::after{content:'';position:absolute;inset:0}</style>" + _card("", "See it"),
        lambda p: p.click(p.named("heading", "Blue shoes")),
        "log.join()",
        "a",
    ),
    "the text of a row, and not the button in its middle": (
        """<div id=row style="position:relative;width:400px;padding:10px"><span>Settings</span>
        <button id=off style="position:absolute;left:180px;top:6px">Off</button></div>
        <script>on('row');on('off')</script>""",
        lambda p: p.click(p.named("StaticText", "Settings")),
        "log.join()",
        "row",
    ),
    "a row, and not the button in its middle": (
        """<div id=row role=button tabindex=0 style="position:relative;width:400px;height:60px">Rep
        <button id=del style="position:absolute;left:170px;top:15px;width:60px">Del</button></div>
        <script>on('row');on('del')</script>""",
        lambda p: p.click("#row"),
        "log.join()",
        "row",
    ),
    "a link broken in two lines": (
        """<p style="width:220px;line-height:30px">Some words before the link that is
        <a id=a href="#x">broken here in two lines</a> and more words after it</p>
        <script>on('a')</script>""",
        lambda p: p.click(p.named("link")),
        "log.join()",
        "a",
    ),
    "a link laid out as contents": (
        """<a id=a href="#x" style="display:contents">
        <div style="width:200px;height:50px">Open</div></a>
        <script>on('a')</script>""",
        lambda p: p.click(p.named("link")),
        "log.join()",
        "a",
    ),
    "the hidden text of an icon button": (
        """<style>.sr{position:absolute;width:1px;height:1px;margin:-1px;overflow:hidden;
        clip:rect(0,0,0,0);white-space:nowrap}</style><button id=b style="width:40px;height:40px">
        <svg width=20 height=20></svg><span class=sr>Delete</span></button>
        <script>on('b')</script>""",
        lambda p: p.click(p.named("StaticText", "Delete")),
        "log.join()",
        "b",
    ),
    "a button half covered by a bubble": (
        """<button id=b style="width:300px;height:40px">Pay</button><div id=over
        style="position:absolute;left:120px;top:0;width:60px;height:40px"></div>
        <script>on('b');on('over')</script>""",
        lambda p: p.click("#b"),
        "log.join()",
        "b",
    ),
    "a label that wraps its input": (
        "<label><input id=c type=checkbox> Accept</label>",
        lambda p: p.click("#c"),
        "c.checked",
        True,
    ),
    "a checkbox behind its label": (
        """<style>#c,label{position:absolute;left:0;top:0;width:20px;height:20px;margin:0}
        label{width:200px}</style><input id=c type=checkbox><label for=c>Accept</label>""",
        lambda p: p.click("#c"),
        "c.checked",
        True,
    ),
    "an element below the visible area": (
        """<div style="height:3000px"></div><button id=b>Buy</button><script>on('b')</script>""",
        lambda p: p.click(p.named("button", "Buy")),
        "log.join()",
        "b",
    ),
}


@pytest.mark.parametrize("case", CLICKS)
def test_a_click_reaches_what_was_named(page, case) -> None:
    html, act, seen, wanted = CLICKS[case]
    page.show(html)
    act(page)
    assert _soon(page, seen, wanted) == wanted


def test_a_click_that_goes_to_the_cards_link_says_so(page) -> None:
    page.show(_card('style="position:absolute;inset:0"'))
    assert page.click("#t")["on"] == "a#a «Open»"


_BANNER = """<button id=b>Send</button><div style="position:fixed;inset:0">
<button id=ok style="position:absolute;inset:0;width:100%">Accept cookies</button></div>
<script>on('b');on('ok')</script>"""
_CLOSE = """<div style="position:relative;height:100vh"><h1 id=t>Title</h1>
<button id=ok style="position:absolute;inset:0;width:100%">Close</button></div>
<script>on('ok')</script>"""
_DIALOG = """<div style="position:relative;width:300px;height:140px"><h3 id=t>Blue shoes</h3>
<div role=dialog style="position:absolute;inset:0"><button id=ok style="width:100%;height:100%">OK
</button></div></div><script>on('ok')</script>"""

REFUSED: dict[str, tuple[str, Act, str, str]] = {
    "a banner covers it": (_BANNER, lambda p: p.click("#b"), "TARGET_COVERED", "Accept cookies"),
    "a button the size of the page": (_CLOSE, lambda p: p.click("#t"), "TARGET_COVERED", "Close"),
    "a dialog in the same card": (_DIALOG, lambda p: p.click("#t"), "TARGET_COVERED", "OK"),
    "a disabled button": (
        "<button id=b disabled>Send</button>",
        lambda p: p.click("#b"),
        "NOT_EDITABLE",
        "is disabled",
    ),
    "a link that ignores the pointer": (
        '<div><a id=a href="#x" style="pointer-events:none">Next</a></div>',
        lambda p: p.click("#a"),
        "NOT_EDITABLE",
        "does not take clicks",
    ),
    "a closed accordion": (
        """<div style="height:0;overflow:hidden"><button id=b>In</button></div><p>below</p>""",
        lambda p: p.click("#b"),
        "TARGET_NOT_VISIBLE",
        "hidden or cut off",
    ),
    "an option of a list": (
        "<select id=s><option value=cr>Costa Rica</option></select>",
        lambda p: p.click("option"),
        "INVALID_ARGUMENT",
        'browser.select on that list with the value "cr"',
    ),
    "a field that is read-only": (
        "<input id=i readonly value=42>",
        lambda p: p.type("#i", "1"),
        "NOT_EDITABLE",
        "read-only",
    ),
    "a line break in a single line": (
        "<form onsubmit='log.push(1)'><input id=i></form>",
        lambda p: p.type("#i", "one\ntwo"),
        "INVALID_ARGUMENT",
        "single line",
    ),
    "a page that takes the focus away": (
        """<input id=a><input id=b><script>
        a.addEventListener('input',()=>{if(a.value.length===5)b.focus()})</script>""",
        lambda p: p.type("#a", "a long enough text"),
        "FOCUS_MOVED",
        "Stopped after 10 of 18 characters: the focus moved to input#b",
    ),
    "a date written the local way": (
        "<input id=d type=date value=2026-01-01>",
        lambda p: p.fill("#d", "31/12/2026"),
        "INVALID_ARGUMENT",
        "YYYY-MM-DD",
    ),
    "a number with its unit": (
        "<input id=d type=number value=5>",
        lambda p: p.fill("#d", "12 kg"),
        "INVALID_ARGUMENT",
        "digits only",
    ),
}


@pytest.mark.parametrize("case", REFUSED)
def test_what_cannot_be_reached_is_said_and_nothing_is_done(page, case) -> None:
    html, act, code, reason = REFUSED[case]
    page.show(html)
    before = page.js(
        "[log.join(),...Array.from(document.querySelectorAll('input'),i=>i.value)].join()"
    )
    with pytest.raises(BrowserError) as refused:
        act(page)
    assert refused.value.code == code and reason in refused.value.message
    if code != "FOCUS_MOVED":
        after = page.js(
            "[log.join(),...Array.from(document.querySelectorAll('input'),i=>i.value)].join()"
        )
        assert after == before


def test_an_option_in_sight_is_clicked(page) -> None:
    page.show("<select id=s size=3><option>a</option><option>b</option><option>c</option></select>")
    page.click("option:nth-of-type(2)")
    assert page.js("s.value") == "b"


def test_an_element_taken_out_of_the_page_is_not_another_one(page) -> None:
    page.show("<button id=b>Gone</button>")
    named = page.named("button", "Gone")
    page.js("b.outerHTML='<button id=c>Gone</button>';on('c');0")
    with pytest.raises(BrowserError) as gone:
        page.click(named)
    assert gone.value.code == "TARGET_NOT_FOUND" and "fresh snapshot" in gone.value.message
    assert page.js("log.length") == 0


# -- the field named ------------------------------------------------------------------

_HANDLES = """<style>input{position:absolute;left:0;width:280px}</style>
<div style="position:relative;height:60px;width:300px">
<input id=min type=range max=500 value=50 aria-label="Minimum price">
<input id=max type=range max=500 value=400 aria-label="Maximum price"></div>"""


def test_the_field_named_is_filled_and_not_the_one_in_its_place(page) -> None:
    page.show(_HANDLES)
    page.fill(page.named("slider", "Maximum price"), "300")
    assert page.js("[min.value,max.value].join()") == "50,300"
    assert page.fill("#max", "900")["shows"] == "500"  # it stops at its end


def test_what_a_password_field_shows_is_never_told(page) -> None:
    page.show(
        "<input id=i type=password maxlength=4><script>"
        "i.addEventListener('input',()=>{i.value=i.value.slice(0,4)})</script>"
    )
    assert "shows" not in page.fill("#i", "a long password")


_COMPONENT = """<script>customElements.define('x-input',class extends HTMLElement{
constructor(){super();const r=this.attachShadow({mode:'%s',delegatesFocus:%s});
r.innerHTML='<input>';this.f=r.querySelector('input')}
%s get text(){return this.f.value}})</script><x-input id=h></x-input>"""


@pytest.mark.parametrize(
    "component",
    [
        _COMPONENT % ("open", "true", ""),
        _COMPONENT % ("open", "false", "focus(){this.f.focus()}"),
        _COMPONENT % ("open", "false", ""),
        _COMPONENT % ("closed", "true", ""),
    ],
    ids=["delegates", "its own focus()", "passes nothing on", "closed"],
)
def test_a_component_is_typed_into_through_its_field(page, component) -> None:
    page.show(component)
    page.type("#h", "hi")
    assert page.js("h.text") == "hi"


def test_a_component_is_filled_through_its_only_field(page) -> None:
    page.show(_COMPONENT % ("open", "false", ""))
    page.fill("#h", "hi")
    assert page.js("h.text") == "hi"


_EDITOR = (
    "<div id=e contenteditable=true style='width:300px'><p id=p1>one</p><p id=p2>two</p></div>"
)


def test_the_paragraph_named_gets_the_text(page) -> None:
    page.show(_EDITOR)
    page.type("#p2", "!")  # the editor without the focus
    page.type("#p1", "?")  # and with it, its caret elsewhere
    assert page.js("[p1.textContent,p2.textContent].join()") == "one?,two!"
    page.js("getSelection().collapse(p2.firstChild,2);0")
    page.type("#e", "XY")  # the editor itself: where its caret is
    assert page.js("p2.textContent") == "twXYo!"


def test_the_text_of_a_label_is_its_field(page) -> None:
    page.show("<label for=i>Email</label><input id=i><label><input id=c type=checkbox>Yes</label>")
    page.type(page.named("StaticText", "Email"), "ana.perez-ruiz@correo.co.cr")
    page.check("label:last-of-type")
    assert page.js("[i.value,c.checked].join()") == "ana.perez-ruiz@correo.co.cr,true"


def test_body_is_where_the_focus_is(page) -> None:
    page.show("<input id=i><script>i.focus()</script>")
    page.type("body", "a long enough text")
    assert page.js("i.value") == "a long enough text"


_CODE = """<div id=o>%s</div><script>for(const i of o.children)i.addEventListener('input',()=>{
if(i.nextElementSibling&&i.value.length>=%d)i.nextElementSibling.focus()});
addEventListener('keydown',(e)=>{if(e.key==='Enter')log.push('enter')});
const all=()=>Array.from(o.children,(i)=>i.value).join('')</script>"""


@pytest.mark.parametrize(
    ("boxes", "text"),
    [
        (_CODE % ("<input maxlength=1>" * 6, 1), "123456"),
        (_CODE % ("<input>" * 12, 1), "123456789012"),
        (_CODE % ("<input maxlength=4>" * 4, 4), "1234567812345678"),
    ],
    ids=["6 boxes", "12 without maxlength", "4 groups"],
)
def test_a_code_goes_on_from_box_to_box(page, boxes, text) -> None:
    page.show(boxes)
    page.type("#o input", text, enter=True)
    assert page.js("[all(),log.join()].join()") == f"{text},enter"


def test_a_field_replaced_by_another_with_its_text_goes_on(page) -> None:
    page.show("""<div id=w><input id=q></div><script>q.addEventListener('input',()=>{
    const v=q.value;w.innerHTML='<input id=r>';r.value=v;r.focus();r.setSelectionRange(9,9)},
    {once:true})</script>""")
    page.type("#q", "a long enough text")
    assert page.js("r.value") == "a long enough text"


# -- the keys ---------------------------------------------------------------------------


def test_every_character_arrives_where_it_was_typed(page) -> None:
    page.show("<input id=i style='width:900px'><textarea id=a></textarea>")
    wrong = []
    for char in [chr(code) for code in range(32, 127)] + list("áñÑ¿¡üç€—“”…😀中"):
        page.js("i.value='xy';i.focus();i.setSelectionRange(1,1);0")
        page.type("#i", char)
        got = page.js("i.value")
        if got != f"x{char}y":
            wrong.append((char, got))
    assert wrong == []
    page.type("#a", "one\ntwo\tthree")
    assert page.js("a.value") == "one\ntwo\tthree"


def test_enter_sends_a_plain_form(page) -> None:
    page.show("""<form id=f><input id=i name=q></form><script>
    f.addEventListener('submit',(e)=>{e.preventDefault();log.push(i.value)})</script>""")
    page.type("#i", "rinari", enter=True)
    assert page.js("log.join()") == "rinari"


# -- a checkbox ----------------------------------------------------------------------------


def test_a_checkbox_changes_as_a_click_changes_it(page) -> None:
    # What React does to one it controls: it keeps the property and answers
    # only to a click that changed it.
    page.show("""<input id=c type=checkbox><script>window.state=false;
    const own=Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'checked');let seen=false;
    Object.defineProperty(c,'checked',{get(){return own.get.call(this)},
      set(v){seen=v;own.set.call(this,v)}});
    c.addEventListener('click',()=>{const now=own.get.call(c);if(now!==seen){seen=now;state=now}});
    </script>""")
    assert page.check("#c") == {"checked": True}
    assert page.js("[c.checked,state].join()") == "true,true"
    assert page.check("#c") == {"checked": True}  # already so: nothing is clicked
    assert page.js("[c.checked,state].join()") == "true,true"


def test_a_checkbox_the_page_puts_back_is_said(page) -> None:
    page.show("""<input id=c type=checkbox>
    <script>c.addEventListener('click',(e)=>e.preventDefault())</script>""")
    with pytest.raises(BrowserError) as back:
        page.check("#c")
    assert back.value.uncertain and "still shows unchecked" in back.value.message


# -- an app from before 0.4.6 ----------------------------------------------------------------


class OldHost:
    """The desktop's browser as it was: no way to run code on a node."""

    connected = True

    def __init__(self, manager: BrowserManager) -> None:
        self.manager = manager

    def send(self, target_id, method, params=None, *, domain=None, timeout_s=None, cancelled=None):
        assert method != "Runtime.callFunctionOn"
        return self.manager.call(target_id, method, params, domain=domain, timeout_s=timeout_s)


def test_with_an_old_app_two_fields_in_one_place_are_not_guessed(chrome, tmp_path) -> None:
    manager, tab = chrome
    old = Page(BrowserManager(session_id="old", home_root=tmp_path, backend=OldHost(manager)), tab)
    Page(manager, tab).show(_HANDLES)
    with pytest.raises(BrowserError) as unsure:
        old.fill(old.named("slider", "Maximum price"), "300")
    assert unsure.value.code == "TARGET_AMBIGUOUS" and "CSS selector" in unsure.value.message
    assert old.js("[min.value,max.value].join()") == "50,400"
    old.fill("#max", "300")
    assert old.js("[min.value,max.value].join()") == "50,300"

    Page(manager, tab).show("<p><button id=b>Send</button> Some text</p><script>on('b')</script>")
    old.click(old.named("button", "Send"))
    assert old.js("log.join()") == "b"
    old.js("document.querySelector('p').addEventListener('click',()=>log.push('p'));0")
    old.click(old.named("StaticText", " Some text"))
    assert old.js("log.join()") == "b,p"
