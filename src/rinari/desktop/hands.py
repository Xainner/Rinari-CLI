"""Level 3 of the hands: what a look saw, the marks on its capture and the shared mouse.

Platform-neutral (idea-orbe.md §4.3-4.4). A look (`desktop.snapshot`) is
one window's controls, each with a number (its ref), and a capture of the
window with those numbers drawn where the controls are; the model acts by
ref, by a point of the capture or by a cell of a lettered grid. The real
mouse and keyboard are the owner's too: one chat at a time uses them, and
when the owner touches either Rinari stops before her next move and asks.
"""

from __future__ import annotations

import io
import re
import string
import threading
from dataclasses import dataclass, field
from typing import Any

from rinari.desktop.backend import DesktopError, ScreenRect, WindowInfo

# What an action does beyond this PC, as the model declares it (idea-orbe.md
# §4.6): these cannot be undone and are confirmed by default (RC-2).
IRREVERSIBLE = ("send", "buy", "publish", "delete")
EFFECTS = ("none", *IRREVERSIBLE)
# The longest side of a capture sent to a model: larger ones are scaled down
# (the marks are drawn after, so they stay legible).
MAX_IMAGE_SIDE = 1600
GRID_COLUMNS = 12
# One chat at a time on the real mouse and keyboard.
HANDS_LOCK = threading.Lock()
HANDS_WAIT_S = 15.0

_ROLE_WORDS = {
    "edit": "field",
    "document": "document",
    "combobox": "dropdown",
    "listitem": "list item",
    "menuitem": "menu item",
    "tabitem": "tab",
    "treeitem": "tree item",
    "hyperlink": "link",
    "checkbox": "checkbox",
    "radio": "option",
    "splitbutton": "button",
    "dataitem": "row",
}


@dataclass(frozen=True, slots=True)
class Control:
    """One control of a look. `rect` is in the screen's physical pixels."""

    ref: int
    role: str
    name: str
    rect: tuple[int, int, int, int]
    actions: tuple[str, ...] = ()
    value: str = ""
    enabled: bool = True
    focused: bool = False
    password: bool = False
    toggled: str | None = None
    expanded: str | None = None
    selected: bool = False
    handle: Any = field(default=None, compare=False, repr=False)

    def center(self) -> tuple[int, int]:
        x, y, w, h = self.rect
        return (x + w // 2, y + h // 2)

    def role_word(self) -> str:
        return _ROLE_WORDS.get(self.role, self.role)

    def label(self) -> str:
        """«Enviar» (button): how an approval or a result names it."""
        name = self.name or self.value or "(no name)"
        return f"«{_clip(name, 60)}» ({self.role_word()})"

    def line(self) -> str:
        """One line of the look the model reads."""
        parts = [f"[{self.ref}] {self.role_word()}"]
        if self.name:
            parts.append(f"«{_clip(self.name, 80)}»")
        if self.password:
            parts.append("(password: the owner types it)")
        elif self.value:
            parts.append(f'= "{_clip(self.value, 80)}"')
        if self.toggled:
            parts.append(self.toggled)
        if self.expanded and self.expanded != "leaf":
            parts.append(self.expanded)
        if self.selected:
            parts.append("selected")
        if self.focused:
            parts.append("· focused")
        if not self.enabled:
            parts.append("· disabled")
        return " ".join(parts)

    def as_dict(self) -> dict[str, Any]:
        row: dict[str, Any] = {"ref": self.ref, "role": self.role_word(), "name": self.name}
        if self.value and not self.password:
            row["value"] = self.value
        return row


@dataclass(slots=True)
class Look:
    """What the last `desktop.snapshot` saw: refs, and how its capture maps to the screen."""

    window: WindowInfo | None
    area: ScreenRect
    scale: float
    image_size: tuple[int, int]
    controls: dict[int, Control]
    grid: tuple[int, int] | None = None

    def to_screen(self, x: float, y: float) -> tuple[int, int]:
        width, height = self.image_size
        if not (0 <= x <= width and 0 <= y <= height):
            raise DesktopError(
                "invalid",
                f"x,y are pixels of the last capture, which is {width}x{height}: "
                f"({x:g}, {y:g}) is outside it.",
            )
        return (round(self.area.x + x * self.scale), round(self.area.y + y * self.scale))

    def cell(self, name: str) -> tuple[int, int]:
        if self.grid is None:
            raise DesktopError("invalid", "The last look has no grid: look again with grid: true.")
        match = re.fullmatch(r"\s*([A-Za-z])\s*(\d{1,2})\s*", name or "")
        columns, rows = self.grid
        if not match:
            raise DesktopError(
                "invalid", f"A cell is a letter and a number, like C4 (got «{name}»)."
            )
        column = string.ascii_uppercase.index(match.group(1).upper())
        row = int(match.group(2)) - 1
        if column >= columns or not 0 <= row < rows:
            last = string.ascii_uppercase[columns - 1]
            raise DesktopError("invalid", f"The grid goes from A1 to {last}{rows}.")
        width, height = self.image_size
        x = (column + 0.5) * width / columns
        y = (row + 0.5) * height / rows
        return self.to_screen(x, y)

    def control(self, ref: Any) -> Control:
        try:
            number = int(str(ref).strip().lstrip("[").rstrip("]"))
        except ValueError:
            raise DesktopError(
                "invalid", f"ref is the number of a control in the last look (got «{ref}»)."
            ) from None
        found = self.controls.get(number)
        if found is None:
            raise DesktopError(
                "not_found",
                f"The last look has no control {number}: look again (desktop.snapshot), the "
                "numbers change with every look.",
            )
        return found


@dataclass(slots=True)
class Hands:
    """A turn's hands: its last look and whether the owner took the mouse back."""

    look: Look | None = None
    # The owner took the mouse or the keyboard back after Rinari's last real
    # input: no more real input in this turn (CU-2). Their answer starts a new one.
    paused: bool = False
    # The system's last-input mark right after Rinari's own last input.
    mark: int | None = None
    # Where she left the pointer: if it moved, the owner touched the mouse (not
    # only the keyboard), and she waits for them to let go instead of stopping.
    cursor: tuple[int, int] | None = None
    # How often she waited in this turn; past OWNER_WAITS she stops and asks.
    waits: int = 0


def grid_size(width: int, height: int) -> tuple[int, int]:
    rows = max(2, min(20, round(GRID_COLUMNS * height / max(1, width))))
    return (GRID_COLUMNS, rows)


def _clip(text: str, size: int) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= size else flat[: size - 1] + "…"


def _font(size: int):
    from PIL import ImageFont

    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow without sized default fonts
        return ImageFont.load_default()


def render(png: bytes, look: Look, controls: list[Control]) -> bytes:
    """The capture scaled for a model, with each control's number where it is.

    Neon outlines and a numbered tag at each control's top-left corner (in
    Rinari's violet and magenta); with a grid, light lines and their letters.
    """
    from PIL import Image, ImageDraw

    with Image.open(io.BytesIO(png)) as source:
        image = source.convert("RGB")
    width, height = look.image_size
    if image.size != (width, height):
        image = image.resize((width, height), Image.Resampling.LANCZOS)
    overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    if look.grid is not None:
        columns, rows = look.grid
        font = _font(12)
        for column in range(1, columns):
            x = round(column * width / columns)
            draw.line([(x, 0), (x, height)], fill=(56, 189, 248, 90), width=1)
        for row in range(1, rows):
            y = round(row * height / rows)
            draw.line([(0, y), (width, y)], fill=(56, 189, 248, 90), width=1)
        for column in range(columns):
            for row in range(rows):
                label = f"{string.ascii_uppercase[column]}{row + 1}"
                x = column * width / columns + 3
                y = row * height / rows + 2
                draw.text((x, y), label, fill=(125, 211, 252, 200), font=font)
    font = _font(13)
    for control in controls:
        x, y, w, h = control.rect
        left = (x - look.area.x) / look.scale
        top = (y - look.area.y) / look.scale
        right = left + w / look.scale
        bottom = top + h / look.scale
        if right < 0 or bottom < 0 or left > width or top > height:
            continue
        draw.rectangle([left, top, right, bottom], outline=(217, 70, 239, 230), width=2)
        tag = str(control.ref)
        box = draw.textbbox((0, 0), tag, font=font)
        tag_w, tag_h = box[2] - box[0] + 6, box[3] - box[1] + 4
        tx = min(max(0, left), width - tag_w)
        ty = min(max(0, top - tag_h), height - tag_h)
        draw.rectangle([tx, ty, tx + tag_w, ty + tag_h], fill=(124, 58, 237, 235))
        draw.text((tx + 3, ty + 1 - box[1]), tag, fill=(255, 255, 255, 255), font=font)
    image = Image.alpha_composite(image.convert("RGBA"), overlay).convert("RGB")
    out = io.BytesIO()
    image.save(out, format="PNG", optimize=True)
    return out.getvalue()


def image_size_for(area: ScreenRect) -> tuple[tuple[int, int], float]:
    """The capture's size for a model and how many screen pixels each of its pixels is."""
    longest = max(area.width, area.height, 1)
    scale = max(1.0, longest / MAX_IMAGE_SIDE)
    return (max(1, round(area.width / scale)), max(1, round(area.height / scale))), scale


# Keys by the names a model writes, Spanish ones included.
KEY_ALIASES = {
    "control": "ctrl", "ctl": "ctrl", "strg": "ctrl", "mayus": "shift", "mayús": "shift",
    "option": "alt", "windows": "win", "super": "win", "meta": "win", "cmd": "win",
    "return": "enter", "intro": "enter", "escape": "esc", "supr": "delete", "del": "delete",
    "suprimir": "delete", "retroceso": "backspace", "back": "backspace", "ins": "insert",
    "inicio": "home", "fin": "end", "pgup": "pageup", "repag": "pageup", "pgdn": "pagedown",
    "avpag": "pagedown", "espacio": "space", "spacebar": "space", "arriba": "up",
    "abajo": "down", "izquierda": "left", "derecha": "right", "arrowup": "up",
    "arrowdown": "down", "arrowleft": "left", "arrowright": "right", "tabulador": "tab",
    "plus": "+", "minus": "-", "apps": "menu", "contextmenu": "menu", "prtsc": "printscreen",
}  # fmt: skip
MODIFIERS = ("ctrl", "shift", "alt", "win")
NAMED_KEYS = frozenset(
    {"enter", "tab", "esc", "backspace", "delete", "insert", "home", "end", "pageup",
     "pagedown", "up", "down", "left", "right", "space", "menu", "printscreen",
     *(f"f{n}" for n in range(1, 25))}
)  # fmt: skip


def parse_keys(text: str) -> list[str]:
    """«Ctrl+Shift+S» → ['ctrl', 'shift', 's']: modifiers first, then one key."""
    raw = str(text or "").strip().lower()
    if not raw:
        raise DesktopError("invalid", "keys is a shortcut like ctrl+s, enter or alt+tab.")
    # «ctrl++» is ctrl and the plus key.
    parts = [p.strip() for p in re.split(r"\+(?!$)", raw)] if raw != "+" else ["+"]
    keys: list[str] = []
    for part in parts:
        name = KEY_ALIASES.get(part, part)
        if name in MODIFIERS:
            if name not in keys:
                keys.append(name)
            continue
        if name in NAMED_KEYS or (len(name) == 1 and name.isprintable()):
            keys.append(name)
            continue
        raise DesktopError("invalid", f"Unknown key «{part}» in «{text}».")
    main = [k for k in keys if k not in MODIFIERS]
    if len(main) > 1:
        raise DesktopError(
            "invalid", f"One key at a time with its modifiers («{text}» has {len(main)})."
        )
    if not main:
        raise DesktopError("invalid", f"«{text}» has only modifiers; add the key they go with.")
    return [k for k in MODIFIERS if k in keys] + main


__all__ = [
    "EFFECTS",
    "GRID_COLUMNS",
    "HANDS_LOCK",
    "HANDS_WAIT_S",
    "IRREVERSIBLE",
    "MAX_IMAGE_SIDE",
    "Control",
    "Hands",
    "Look",
    "grid_size",
    "image_size_for",
    "parse_keys",
    "render",
]
