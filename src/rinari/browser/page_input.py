"""The page's side of an input: which element it is for, and whether it can take it.

One function runs in the page before every click, key and value. The element is
the one named: `spec` is `{"selector": css}`, or `{"node": true}` when the
function runs on the very node of a snapshot's element_id (`own`). `{"box": …}`
is what an app from before 0.4.6 allows: the element with exactly that border
box, and nothing at all when two could be it.

A refusal comes back as `{"refused": CODE, "reason": text}` and nothing was done
(`uncertain` marks the ones where something may have been).

- point: where to press so that the click is the element's. It scrolls it in and
  tries its middle, then other spots of it, then its label. What a click there
  goes to is told as the page is drawn: text given to a component belongs to the
  slot it is shown in. Refused when something else would get the click.
- type: who takes the keys (the field, the one a label is for, the one inside a
  component, the editor around a paragraph), with the focus on it. `body` is
  «where the focus is». `focused` then says whether the keys still go there, also
  when the page itself moved them on: a code of several boxes, or a field put in
  the place of the one named.
- fill / select / check: the same field, its value set as a person would leave
  it, and refused when the field did not keep it.
"""

from __future__ import annotations

import json
from typing import Any

_JS = r"""
const KEY = Symbol.for('rinari.field');
const NO_TEXT = ['checkbox', 'radio', 'button', 'submit', 'reset', 'file', 'image', 'hidden'];
// How a field with a format of its own is written (HTML, not what it shows).
const FORMAT = {date: 'YYYY-MM-DD', time: 'HH:MM', 'datetime-local': 'YYYY-MM-DDTHH:MM',
  month: 'YYYY-MM', week: 'YYYY-Www', number: 'digits only, with a dot for decimals'};
// What a click is for: the nearest of these gets it.
const WIDGET = 'a[href],area[href],button,input,select,option,textarea,summary,label,'
  + ['button', 'link', 'checkbox', 'radio', 'switch', 'tab', 'option', 'menuitem',
    'menuitemcheckbox', 'menuitemradio', 'treeitem'].map((role) => '[role=' + role + ']').join();
const DIALOG = 'dialog,[role=dialog],[role=alertdialog],[aria-modal=true]';
const refuse = (code, reason, more) => ({refused: code, reason, ...more});
const short = (text) => String(text || '').trim().replace(/\s+/g, ' ').slice(0, 40);
const describe = (el) => {
  if (!el || el.nodeType !== 1) return 'nothing';
  const tag = el.tagName.toLowerCase();
  if (tag === 'body' || tag === 'html') return tag;
  let out = tag + (el.id ? '#' + el.id : '');
  const cls = typeof el.className === 'string' ? el.className.trim().split(/\s+/) : [];
  if (cls[0]) out += '.' + cls.slice(0, 2).join('.');
  const role = el.getAttribute('role');
  if (role) out += '[role=' + role + ']';
  const label = short(el.getAttribute('aria-label') || el.getAttribute('placeholder')
    || el.getAttribute('title') || el.innerText);
  return label ? out + ' «' + label + '»' : out;
};
const component = (el) => el.localName.includes('-');
const root = (el) => el === document.body || el === document.documentElement;

// -- the page as it is drawn --------------------------------------------------------
// The shadow roots around the element, closed ones too: they are known from inside.
const roots = new Map();
const slotOf = (n) => n.assignedSlot || (roots.has(n.parentNode)
  && Array.from(roots.get(n.parentNode).querySelectorAll('slot'))
    .find((slot) => slot.assignedNodes().includes(n))) || null;
const up = (n) => slotOf(n) || n.parentNode || (n.nodeType === 11 && n.host) || null;
const within = (el, node) => {
  for (let n = node; n; n = up(n)) if (n === el) return true;
  return false;
};
const widget = (node) => {
  for (let n = node; n; n = up(n)) if (n.nodeType === 1 && n.matches(WIDGET)) return n;
  return null;
};
const deepActive = () => {
  let active = document.activeElement;
  for (;;) {
    const inside = active && (active.shadowRoot || roots.get(active));
    if (!inside || !inside.activeElement) return active;
    active = inside.activeElement;
  }
};
const rangeOf = (node) => {
  const range = document.createRange();
  if (node.nodeType === 3) range.selectNode(node); else range.selectNodeContents(node);
  return range;
};
const boxes = (thing) => Array.from(thing.getClientRects())
  .filter((r) => r.width > 0 && r.height > 0);
const covers = (thing, x, y) => boxes(thing)
  .some((r) => x >= r.left && x <= r.right && y >= r.top && y <= r.bottom);
const hitAt = (x, y) => {
  let hit = document.elementFromPoint(x, y);
  for (;;) {
    const inside = hit && (hit.shadowRoot || roots.get(hit));
    const inner = inside ? inside.elementFromPoint(x, y) : null;
    if (!inner || inner === hit || !inside.contains(inner)) return hit;
    hit = inner;
  }
};
// Who gets a click there. For text given to a component the page names the
// component, and the click goes through the slot the text is shown in.
const targetAt = (x, y) => {
  const hit = hitAt(x, y);
  const text = hit && Array.from(hit.childNodes)
    .find((n) => n.nodeType === 3 && slotOf(n) && covers(rangeOf(n), x, y));
  return text || hit;
};

// -- text fields ----------------------------------------------------------------------
const why = (el, use) => {
  if (el.matches(':disabled') || el.getAttribute('aria-disabled') === 'true') return 'is disabled';
  if (el instanceof HTMLSelectElement) return 'is a list: use browser.select';
  if (el instanceof HTMLInputElement) {
    if (NO_TEXT.includes(el.type) || (use === 'type' && ['range', 'color'].includes(el.type))) {
      return 'is a ' + el.type + ' input, not a text field';
    }
    return el.readOnly ? 'is read-only' : '';
  }
  if (el instanceof HTMLTextAreaElement) return el.readOnly ? 'is read-only' : '';
  if (use === 'fill') {
    return 'is not an input or textarea' + (el.isContentEditable ? ': use browser.type' : '');
  }
  if (el.getAttribute('aria-readonly') === 'true') return 'is read-only';
  if (el.isContentEditable) return '';
  const role = el.getAttribute('role');
  const custom = ['textbox', 'searchbox', 'combobox', 'spinbutton'].includes(role);
  return custom && el.tabIndex >= 0 ? '' : 'is not a text field';
};
const editor = (el) => {
  let host = el;
  while (host.parentElement && host.parentElement.isContentEditable) host = host.parentElement;
  return host;
};
const text = (el) => !why(el, 'type');
const toggle = (el) => el instanceof HTMLInputElement && ['checkbox', 'radio'].includes(el.type);
const takes = {type: text, fill: (el) => !why(el, 'fill'), check: toggle,
  select: (el) => el instanceof HTMLSelectElement}[op];
const fieldsIn = (tree, fits) => {
  const found = [];
  for (const el of tree.querySelectorAll('*')) {
    if (fits(el) && !(el.isContentEditable && editor(el) !== el)) found.push(el);
    if (el.shadowRoot) found.push(...fieldsIn(el.shadowRoot, fits));
  }
  return found;
};
// Who takes what is meant for `el`: itself, the field its label is for, or the
// only one inside a component.
const fieldFor = (el) => {
  if (takes(el)) return el;
  const label = el.closest('label');
  if (label && label.control) return label.control;
  if (component(el)) {
    const inside = [el.shadowRoot, el].flatMap((tree) => (tree ? fieldsIn(tree, takes) : []));
    if (inside.length === 1) return inside[0];
  }
  return el;
};
const changed = (el) => {
  el.dispatchEvent(new Event('input', {bubbles: true, composed: true}));
  el.dispatchEvent(new Event('change', {bubbles: true}));
};
// Did the page move the text on with the focus? `typed` is all of it so far.
const movedOn = (first, to, typed) => {
  if (!to || !text(to)) return false;
  const length = Array.from(typed).length;
  const plain = (text) => String(text || '').replace(/[^\p{L}\p{N}]/gu, '');
  if (!first.isConnected) { // a field put in the place of the one named, with its text
    const now = plain('value' in to ? to.value : to.innerText);
    return now !== '' && now.endsWith(plain(typed));
  }
  const all = fieldsIn(first.getRootNode(), text);
  const start = all.indexOf(first);
  const row = all.slice(start, all.indexOf(to) + 1).map((f) => f.value || '');
  if (start < 0 || row.length < 2) return false;
  // A code of several boxes: each one left behind is full.
  const full = row.slice(0, -1).every((value, i) => Array.from(value).length === 1
    || value.length === all[start + i].maxLength);
  const kept = Array.from(row.join('')).length;
  return full && kept <= length && kept >= Array.from(plain(typed)).length;
};

if (op === 'focused') {
  const mark = window[KEY] || {};
  if (mark.anywhere) return {focused: true};
  const field = mark.field && mark.field.deref();
  const first = mark.first && mark.first.deref();
  for (let tree = field && field.getRootNode(); tree && tree.host; tree = tree.host.getRootNode()) {
    roots.set(tree.host, tree);
  }
  const active = deepActive();
  if (field && field.isConnected && within(field, active)) return {focused: true};
  if (first && movedOn(first, active, arg || '')) {
    const now = new WeakRef(active);
    window[KEY] = {field: now, first: first.isConnected ? mark.first : now};
    return {focused: true};
  }
  return {focused: false, now: describe(active)};
}

// -- the element ------------------------------------------------------------------------
const inBox = () => {
  const near = (a, b) => Math.abs(a - b) <= 1.5;
  const [left, top, right, bottom] = spec.box;
  const found = [];
  const visit = (tree) => {
    for (const el of tree.querySelectorAll('*')) {
      const r = el.getBoundingClientRect();
      const same = near(r.left, left) && near(r.top, top)
        && near(r.right, right) && near(r.bottom, bottom);
      if (same) found.push(el);
      if (el.shadowRoot) visit(el.shadowRoot);
    }
  };
  visit(document);
  return found;
};
let words = null; // a piece of text the snapshot names: its element is the one around it
let el = null;
if (spec.node) {
  words = own.nodeType === 3 ? own : null;
  el = own.nodeType === 9 ? own.body : words ? words.parentNode : own;
  if (el && el.nodeType === 11) el = el.host;
  if (el && (!el.isConnected || !el.ownerDocument.defaultView)) el = null;
} else if (spec.box) {
  const same = inBox();
  const able = takes ? same.filter(takes) : [];
  if (able.length > 1) {
    return refuse('TARGET_AMBIGUOUS', 'Nothing done: ' + able.map(describe).join(' and ')
      + ' lie in the same place. Name the one you mean with a CSS selector.');
  }
  const [x, y] = [(spec.box[0] + spec.box[2]) / 2, (spec.box[1] + spec.box[3]) / 2];
  const over = targetAt(x, y);
  if (!takes && !same.length && over) return {x, y}; // a piece of text, in sight
  el = able[0] || same.find((one) => over && within(one, over)) || same[0] || null;
} else {
  el = document.querySelector(spec.selector);
}
if (!el || el.nodeType !== 1) {
  return refuse('TARGET_NOT_FOUND', typeof spec.selector === 'string' ? 'selector not found'
    : 'the element is no longer on the page as the snapshot saw it: take a fresh snapshot');
}
for (let tree = el.getRootNode(); tree && tree.host; tree = tree.host.getRootNode()) {
  roots.set(tree.host, tree);
}
const name = describe(el);

if (op === 'point') {
  const goal = widget(el) || el; // an icon or a text of a button is the button's
  const list = goal instanceof HTMLOptionElement && goal.closest('select');
  if (list && !boxes(goal).length) { // it opens its options outside the page
    return refuse('INVALID_ARGUMENT', 'Not clicked: ' + describe(goal) + ' is an option of '
      + describe(list) + '. Use browser.select on that list with the value '
      + JSON.stringify(goal.value) + '.');
  }
  if (goal.matches(':disabled')) {
    return refuse('NOT_EDITABLE', 'Not clicked: ' + describe(goal) + ' is disabled.');
  }
  // The click is the goal's when it falls on it and not on another widget
  // inside it, or on the label that is for it.
  const its = (node) => {
    const w = widget(node);
    if (within(goal, node)) return !w || within(w, goal) || w === goal.control;
    return Boolean(w && w.localName === 'label' && w.control === goal);
  };
  // The title of a card whose link is laid over all of it: the click is the link's.
  const overCard = (node) => {
    const link = widget(node);
    if (!link || link.localName === 'label' || goal !== el || widget(el)) return null;
    let card = up(link);
    while (card && !within(card, el)) card = up(card);
    if (!card || card.nodeType !== 1 || root(card)) return null;
    for (let n = link; n && n !== card; n = up(n)) {
      if (n.nodeType !== 1) continue;
      if (n.matches(DIALOG) || getComputedStyle(n).position === 'fixed') return null;
    }
    const r = card.getBoundingClientRect();
    if (r.width >= innerWidth * 0.9 && r.height >= innerHeight * 0.9) return null; // the page
    const spots = [[0.5, 0.5], [0.1, 0.1], [0.9, 0.1], [0.1, 0.9], [0.9, 0.9]]
      .map(([fx, fy]) => targetAt(r.left + r.width * fx, r.top + r.height * fy));
    return spots.filter((n) => n && widget(n) === link).length >= 3 ? link : null;
  };
  // An element with no widget around it that ignores the pointer: what is under it.
  const under = (node) => (goal === el && !widget(el) && !root(node) && within(node, el)
    && getComputedStyle(el).pointerEvents === 'none' ? node : null);
  const spots = (thing) => {
    let found = boxes(thing);
    if (!found.length && thing.nodeType === 1) { // no box of its own: its content's
      found = [thing, thing.shadowRoot].flatMap((tree) => (tree ? boxes(rangeOf(tree)) : []));
    }
    const at = (r, fx, fy) => [r.left + r.width * fx, r.top + r.height * fy];
    const rest = [[0.25, 0.5], [0.75, 0.5], [0.5, 0.25], [0.5, 0.75], [0.1, 0.5], [0.9, 0.5]];
    return [...found.slice(0, 8).map((r) => at(r, 0.5, 0.5)),
      ...found.slice(0, 1).flatMap((r) => rest.map(([fx, fy]) => at(r, fx, fy)))];
  };
  const hidden = ({x, y, node}) => {
    if (getComputedStyle(goal).visibility !== 'visible' || within(node, goal)) return true;
    for (let n = up(goal); n; n = up(n)) {
      if (n.nodeType === 1 && !root(n) && getComputedStyle(n).overflow !== 'visible'
        && !covers(n, x, y)) return true;
    }
    return false;
  };
  const places = [...(words ? [[el, rangeOf(words)]] : []), [el, el],
    ...(goal !== el ? [[goal, goal]] : []), ...Array.from(goal.labels || [], (l) => [l, l])];
  let first = null; // the first spot, and what is there
  for (const [shown, thing] of places) {
    shown.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
    const tried = spots(thing).map(([x, y]) => ({x, y, node: targetAt(x, y)}));
    if (!first && tried.length) first = {...tried[0], hidden: tried[0].node && hidden(tried[0])};
    const best = tried.find((s) => s.node && within(el, s.node) && its(s.node))
      || tried.find((s) => s.node && its(s.node))
      || tried.find((s) => s.node && within(goal, s.node));
    if (best) return {x: best.x, y: best.y};
    for (const s of tried) {
      const other = s.node && (overCard(s.node) || under(s.node));
      if (other) return {x: s.x, y: s.y, on: describe(other)};
    }
  }
  const what = 'Not clicked: ' + describe(goal);
  if (!first) return refuse('TARGET_NOT_VISIBLE', what + ' has no visible box.');
  if (!first.node) return refuse('TARGET_NOT_VISIBLE', what + ' is outside the visible area.');
  if (getComputedStyle(goal).pointerEvents === 'none') {
    return refuse('NOT_EDITABLE', what + ' does not take clicks (pointer-events: none), as a'
      + ' page does with what is disabled.');
  }
  if (first.hidden) return refuse('TARGET_NOT_VISIBLE', what + ' is hidden or cut off there.');
  const over = first.node.nodeType === 1 ? first.node : up(first.node);
  return refuse('TARGET_COVERED', what + ': ' + describe(widget(over) || over) + ' is over it and'
    + ' would get the click. Click that instead if it is what you want; if it is in the way,'
    + ' close or move it first and take a fresh snapshot.');
}

if (op === 'type') {
  if (root(el)) {
    window[KEY] = {anywhere: true};
    return {focused: true};
  }
  let field = fieldFor(el);
  let reason = why(field, 'type');
  if (reason && field === el && component(el) && reason !== 'is disabled') {
    // A component that shows nothing of its inside, or has several fields: the
    // one it gives the focus to.
    el.focus();
    const active = deepActive();
    if (active !== el && within(el, active) && text(active)) [field, reason] = [active, ''];
    else if (active === el && !el.shadowRoot) reason = '';
  }
  if (reason) {
    return refuse('NOT_EDITABLE', 'Nothing typed: ' + describe(field) + ' ' + reason + '.');
  }
  if (arg && field instanceof HTMLInputElement) { // Enter there would send its form
    return refuse('INVALID_ARGUMENT', 'Nothing typed: ' + describe(field) + ' is a single line.'
      + ' Leave the line breaks out; press_enter presses Enter at the end.');
  }
  const host = field.isContentEditable ? editor(field) : field;
  if (!within(host, deepActive())) host.focus();
  const active = deepActive();
  if (!within(host, active)) {
    return refuse('FOCUS_MOVED', 'Nothing typed: ' + describe(field)
      + ' did not take the focus (' + describe(active) + ' has it).');
  }
  if (host !== field) { // a paragraph of an editor: the text goes at its end
    const end = rangeOf(field);
    end.collapse(false);
    const tree = field.getRootNode();
    const selection = (tree.getSelection ? tree : window).getSelection();
    selection.removeAllRanges();
    selection.addRange(end);
  }
  const mark = new WeakRef(host);
  window[KEY] = {field: mark, first: mark};
  return {focused: true};
}
if (op === 'fill') {
  const field = fieldFor(el);
  const reason = why(field, 'fill');
  // A component that keeps its fields to itself has a value of its own.
  const closed = reason && reason !== 'is disabled' && component(field)
    && typeof field.value === 'string';
  if (reason && !closed) {
    return refuse('NOT_EDITABLE', 'Not filled: ' + describe(field) + ' ' + reason + '.');
  }
  const proto = field instanceof HTMLTextAreaElement
    ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  const set = (value) => {
    if (closed) field.value = value;
    else Object.getOwnPropertyDescriptor(proto, 'value').set.call(field, value);
  };
  const before = field.value;
  set(arg);
  if (arg && !field.value) {
    set(before);
    return refuse('INVALID_ARGUMENT', 'Not filled: ' + describe(field) + ' did not take '
      + JSON.stringify(arg.slice(0, 40)) + (FORMAT[field.type]
        ? '. It is a ' + field.type + ' field: ' + FORMAT[field.type] : '') + '.');
  }
  changed(field);
  const secret = field.type === 'password' || field.getAttribute('type') === 'password';
  const same = secret || field.value === arg.replace(/\r\n?/g, '\n');
  return same ? {filled: true} : {filled: true, shows: String(field.value).slice(0, 80)};
}
if (op === 'select') {
  const field = fieldFor(el);
  if (!takes(field)) {
    return refuse('INVALID_ARGUMENT', name + ' is not a <select> element');
  }
  if (field.matches(':disabled')) {
    return refuse('NOT_EDITABLE', 'Nothing selected: ' + describe(field) + ' is disabled.');
  }
  const options = Array.from(field.options);
  const option = options.find((o) => o.value === arg);
  if (!option) {
    const listed = options.slice(0, 20).map((o) => JSON.stringify(o.value)
      + (short(o.text) && short(o.text) !== o.value ? ' (' + short(o.text) + ')' : ''));
    return refuse('OPTION_NOT_FOUND', 'Nothing selected (it still shows '
      + JSON.stringify(field.value) + '): no option has the value ' + JSON.stringify(arg)
      + '. Options: ' + listed.join(', ') + (options.length > 20 ? ', ...' : '') + '.');
  }
  if (option.matches(':disabled')) {
    return refuse('NOT_EDITABLE', 'Nothing selected: the option ' + JSON.stringify(arg)
      + ' is disabled.');
  }
  field.value = arg;
  changed(field);
  return {selected: field.value};
}
if (op === 'check') {
  const field = fieldFor(el);
  if (!takes(field)) {
    return refuse('INVALID_ARGUMENT', name
      + ' is not a checkbox or radio input: click it instead (browser.click)');
  }
  if (field.matches(':disabled')) {
    return refuse('NOT_EDITABLE', 'Not changed: ' + describe(field) + ' is disabled.');
  }
  if (field.checked === arg) return arg;
  if (arg || field.type === 'checkbox') {
    field.click(); // as a person does: pages answer to the click, not to the property
  } else { // no click takes the mark off a radio
    field.checked = false;
    changed(field);
  }
  if (field.checked === arg) return arg;
  return refuse('NOT_EDITABLE', describe(field) + ' was clicked and still shows '
    + (arg ? 'unchecked' : 'checked') + '. Look at the page before trying again.',
  {uncertain: true});
}
return refuse('INVALID_ARGUMENT', 'unknown input operation ' + op);
"""


def _body(op: str, spec: dict[str, Any] | None, arg: Any) -> str:
    return (
        f"const op = {json.dumps(op)};\nconst spec = {json.dumps(spec)};\n"
        f"const arg = {json.dumps(arg)};\n{_JS}\n"
    )


def input_expression(op: str, spec: dict[str, Any] | None = None, arg: Any = None) -> str:
    """The expression that runs one operation on the page."""
    return f"(() => {{\nconst own = null;\n{_body(op, spec, arg)}}})()"


def input_function(op: str, arg: Any = None) -> str:
    """The function that runs one operation on the node it is called on."""
    return f"function () {{\nconst own = this;\n{_body(op, {'node': True}, arg)}}}"
