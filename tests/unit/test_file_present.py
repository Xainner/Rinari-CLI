"""file.present: hand files, folders and pages to the owner (plan 0.4.0 #35)."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from rinari.policy.engine import PermissionProfile
from rinari.policy.sandbox import FilesystemSandbox, ProcessLimits
from rinari.shared.clock import FakeClock
from rinari.tools.definition import ToolContext
from rinari.tools.native.present import present_tools

TOOL = present_tools()[0]


@pytest.fixture
def seen() -> list[tuple[str, dict]]:
    return []


@pytest.fixture
def ctx(tmp_path: Path, seen) -> ToolContext:
    root = tmp_path / "project"
    root.mkdir()
    return ToolContext(
        session_id="session-1",
        kind="PROJECT",
        cwd=root,
        project_root=root,
        user_home=tmp_path,
        profile=PermissionProfile.WORKSPACE,
        sandbox=FilesystemSandbox(root, (root,)),
        limits=ProcessLimits(),
        artifact_root=tmp_path / "artifacts",
        clock=FakeClock(),
        activity_sink=lambda name, payload: seen.append((name, payload)),
        tool_call_id="c1",
    )


def _files(root: Path) -> None:
    (root / "cancion.mp3").write_bytes(b"ID3" + b"\0" * 64)
    (root / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 64)
    (root / "informe.pdf").write_bytes(b"%PDF-1.7\n")
    (root / "ventas.xlsx").write_bytes(b"PK\x03\x04" + b"\0" * 32)
    (root / "datos.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    (root / "sitio.html").write_text("<h1>hola</h1>", encoding="utf-8")
    (root / "notas.md").write_text("# Notas", encoding="utf-8")
    (root / "main.py").write_text("print(1)", encoding="utf-8")
    with zipfile.ZipFile(root / "entrega.zip", "w") as archive:
        archive.writestr("a.txt", "a")
        archive.writestr("b/c.txt", "c")
    (root / "salida").mkdir()
    (root / "salida" / "uno.txt").write_text("1", encoding="utf-8")
    (root / "salida" / "fotos").mkdir()


def test_every_kind_gets_its_card(ctx, seen):
    _files(ctx.cwd)
    names = [
        "cancion.mp3",
        "logo.png",
        "informe.pdf",
        "ventas.xlsx",
        "datos.csv",
        "sitio.html",
        "notas.md",
        "main.py",
        "entrega.zip",
        "salida",
    ]
    items = [{"path": name} for name in names]
    items += [
        {"url": "http://localhost:5173/"},
        {"url": "https://qwen.ai/blog", "caption": "  la fuente  "},
    ]
    result = TOOL.handler({"items": items}, ctx)
    assert result.ok, result.error
    assert result.data["presented"] == 12
    name, payload = seen[0]
    assert name == "file.presented" and payload["present_id"] == "c1"
    kinds = [item["kind"] for item in payload["items"]]
    assert kinds == [
        "audio",
        "image",
        "pdf",
        "office",
        "sheet",
        "html",
        "markdown",
        "text",
        "archive",
        "folder",
        "preview",
        "web",
    ]
    by_name = {item["name"]: item for item in payload["items"]}
    assert by_name["entrega.zip"]["entries"] == ["a.txt", "b/c.txt"]
    assert by_name["salida"] == {
        "path": str((ctx.cwd / "salida").resolve()),
        "name": "salida",
        "caption": "",
        "kind": "folder",
        "entry_count": 2,
        "entries": ["fotos/", "uno.txt"],
    }
    assert by_name["cancion.mp3"]["mime"] == "audio/mpeg"
    assert by_name["qwen.ai"]["caption"] == "la fuente"


def test_saved_outputs_of_the_conversation_can_be_presented(ctx, seen):
    saved = ctx.artifact_root / ctx.session_id / "media" / "clip.mp4"
    saved.parent.mkdir(parents=True)
    saved.write_bytes(b"\0\0\0\x18ftypisom" + b"\0" * 32)
    result = TOOL.handler({"items": [{"path": "artifact://session-1/media/clip.mp4"}]}, ctx)
    assert result.ok, result.error
    item = seen[0][1]["items"][0]
    assert item["kind"] == "video" and item["uri"] == "artifact://session-1/media/clip.mp4"


def test_nothing_outside_the_conversation_is_presented(ctx, seen, tmp_path):
    outside = tmp_path / "secreto.txt"
    outside.write_text("x", encoding="utf-8")
    for bad in (
        [{"path": str(outside)}],
        [{"path": "artifact://otra-sesion/x.png"}],
        [{"path": "no-existe.mp3"}],
        [{"url": "file:///C:/x.txt"}],
        [{"path": "a", "url": "https://x.dev"}],
        [],
    ):
        result = TOOL.handler({"items": bad}, ctx)
        assert not result.ok, bad
    assert seen == []


def _stored_ctx(ctx: ToolContext, app_ctx):
    """The same context with the Engine's artifact store, as in a real turn."""
    from dataclasses import replace

    from rinari.artifacts.store import ArtifactStore

    store = ArtifactStore(app_ctx)
    # The owner's conversation could read the Engine's folder (full access).
    sandbox = FilesystemSandbox(ctx.cwd, (ctx.cwd,), unrestricted_reads=True)
    return replace(ctx, artifact_root=store._root(), artifact_store=store, sandbox=sandbox), store


def test_a_loose_file_in_the_conversation_gets_a_uri_the_store_opens(ctx, seen, app_ctx):
    """A browser capture used to leave a loose copy in the conversation's folder;
    presenting it made `artifact://<session>/<file>`, which nothing could open."""
    ctx, store = _stored_ctx(ctx, app_ctx)
    loose = store._root() / ctx.session_id / "screenshot-1792631230.png"
    loose.parent.mkdir(parents=True, exist_ok=True)
    loose.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 64)
    result = TOOL.handler({"items": [{"path": str(loose)}]}, ctx)
    assert result.ok, result.error
    uri = seen[0][1]["items"][0]["uri"]
    assert uri.startswith(f"artifact://{ctx.session_id}/media/")
    assert store.get(uri) == loose.read_bytes()


def test_a_stored_file_is_named_by_its_own_uri(ctx, seen, app_ctx):
    from rinari.artifacts.transfer import import_file

    ctx, store = _stored_ctx(ctx, app_ctx)
    source = ctx.cwd / "logo.png"
    source.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 64)
    record = import_file(store, ctx.session_id, source)
    stored = store._storage_path(record.storage_path)
    result = TOOL.handler({"items": [{"path": str(stored)}]}, ctx)
    assert result.ok, result.error
    assert seen[0][1]["items"][0]["uri"] == record.uri()
    assert len(store.list(session_id=ctx.session_id)) == 1  # nothing imported twice


def test_a_made_image_saved_in_the_project_is_one_card_with_its_dated_copy(tmp_path) -> None:
    """The model presents its project copy; the dated copy by URI is the same picture."""
    import types

    from rinari.tools.native.present import present_items

    picture = b"\x89PNG\r\n\x1a\n" + b"latte" * 64
    saved = tmp_path / "lunar-latte.png"
    dated = tmp_path / "lunar-latte-20261102-003131.png"
    saved.write_bytes(picture)
    dated.write_bytes(picture)
    events: list[dict] = []
    ctx = types.SimpleNamespace(
        turn_state=types.SimpleNamespace(presented=set()),
        activity_sink=lambda name, payload: events.append(payload),
    )
    first = present_items(ctx, [{"path": str(saved), "name": saved.name, "kind": "image"}], "p1")
    late = present_items(
        ctx,
        [{"path": str(dated), "name": dated.name, "kind": "image", "uri": "artifact://img/x.png"}],
        "p2",
    )
    assert len(first) == 1 and late == []
    assert len(events) == 1


def test_a_long_caption_is_trimmed_not_refused(ctx, seen):
    """Review 2026-12, A8: the schema refused a caption the handler trims anyway,
    so a long one cost the whole call."""
    from rinari.policy.approvals import ApprovalEngine
    from rinari.policy.engine import PolicyEngine
    from rinari.tools.native.present import MAX_CAPTION_CHARS
    from rinari.tools.registry import ToolRegistry
    from rinari.tools.runtime import ToolRuntime

    (ctx.cwd / "informe.md").write_text("# Informe", encoding="utf-8")
    registry = ToolRegistry()
    registry.register(TOOL)
    runtime = ToolRuntime(
        registry, PolicyEngine(), ApprovalEngine(prompt=lambda req: "n"), clock=FakeClock()
    )
    caption = "palabra " * 100
    result = runtime.execute(
        "file.present", {"items": [{"path": "informe.md", "caption": caption}]}, ctx
    )
    assert result.ok, result.error
    shown = seen[0][1]["items"][0]["caption"]
    assert len(shown) == MAX_CAPTION_CHARS and caption.startswith(shown)


# -- 2026-12 review: «presented» only when a card went out ------------------------------


def _one_image(ctx) -> dict:
    target = ctx.cwd / "shot.png"
    target.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    return {"items": [{"path": "shot.png"}]}


def test_with_no_place_to_show_a_file_nothing_is_presented(ctx):
    """A subagent (no activity sink) heard «presented: 1» and nothing was shown."""
    import dataclasses
    import types

    state = types.SimpleNamespace(presented=set())
    quiet = dataclasses.replace(ctx, activity_sink=None, turn_state=state)
    result = TOOL.handler(_one_image(quiet), quiet)
    assert result.ok
    assert result.data["presented"] == 0 and result.data["not_shown"] == 1
    assert "no place to show files" in result.data["note"]
    assert state.presented == set()  # still unshown: the turn's end may show it


def test_a_card_that_failed_is_not_counted_as_shown(ctx):
    import dataclasses
    import types

    def broken(name, payload):
        raise RuntimeError("the window is gone")

    shown: list[dict] = []
    state = types.SimpleNamespace(presented=set())
    failing = dataclasses.replace(ctx, activity_sink=broken, turn_state=state)
    assert TOOL.handler(_one_image(failing), failing).data["presented"] == 0
    working = dataclasses.replace(
        ctx, activity_sink=lambda name, payload: shown.append(payload), turn_state=state
    )
    again = TOOL.handler(_one_image(working), working)
    assert again.data["presented"] == 1 and "already_shown" not in again.data
    assert len(shown) == 1


# -- 0.4.6: what can be shown is shown, and what cannot is said --------------------------


def _with_state(ctx, seen):
    import dataclasses
    import types

    return dataclasses.replace(ctx, turn_state=types.SimpleNamespace(presented=set()))


def test_one_bad_item_does_not_keep_the_others_from_the_user(ctx, seen):
    """Nine files were refused because the tenth did not exist."""
    (ctx.cwd / "informe.pdf").write_bytes(b"%PDF-1.7\n")
    (ctx.cwd / "datos.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    result = TOOL.handler(
        {
            "items": [
                {"path": "informe.pdf"},
                {"path": "no-existe.mp3"},
                {"url": "ftp://example.com/x"},
                {"path": "datos.csv"},
            ]
        },
        ctx,
    )
    assert result.ok, result.error
    assert [item["name"] for item in seen[0][1]["items"]] == ["informe.pdf", "datos.csv"]
    assert result.data["presented"] == 2
    assert [(f["item"], f.get("path") or f["url"], f["code"]) for f in result.data["failed"]] == [
        (1, "no-existe.mp3", "NOT_FOUND"),
        (2, "ftp://example.com/x", "INVALID_ARGUMENT"),
    ]
    assert "does not exist" in result.data["failed"][0]["reason"]
    assert "2 of the 4 items could not be shown" in result.data["note"]


def test_when_nothing_can_be_shown_the_call_fails_and_names_each_one(ctx, seen):
    result = TOOL.handler({"items": [{"path": "uno.mp3"}, {"path": "dos.mp3"}]}, ctx)
    assert not result.ok and seen == []
    assert "uno.mp3" in result.error.message and "dos.mp3" in result.error.message
    assert [f["path"] for f in result.error.details["failed"]] == ["uno.mp3", "dos.mp3"]


def test_a_new_version_of_a_large_file_is_shown_again(ctx, seen):
    """Past 64 MiB a file was told by its path, so its new version had «already
    been shown»."""
    import os

    ctx = _with_state(ctx, seen)
    video = ctx.cwd / "clip.mp4"
    try:
        with video.open("wb") as stream:
            stream.write(b"\0\0\0\x18ftypisom")
            stream.truncate(64 * 1024 * 1024 + 1)
        os.utime(video, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
        call = {"items": [{"path": "clip.mp4"}]}
        assert TOOL.handler(call, ctx).data["presented"] == 1
        assert TOOL.handler(call, ctx).data["already_shown"] == 1
        # Rendered again, as long as before.
        os.utime(video, ns=(1_700_000_060_000_000_000, 1_700_000_060_000_000_000))
        assert TOOL.handler(call, ctx).data["presented"] == 1
        assert len(seen) == 2
    finally:
        video.unlink(missing_ok=True)


def test_a_saved_output_made_again_under_its_name_is_shown_again(ctx, seen, app_ctx):
    from dataclasses import replace

    ctx, store = _stored_ctx(ctx, app_ctx)
    ctx = _with_state(ctx, seen)
    uri = store.create(ctx.session_id, "media", "grafico.png", b"\x89PNG\r\n\x1a\n uno").uri()
    call = {"items": [{"path": uri}]}
    assert TOOL.handler(call, ctx).data["presented"] == 1
    assert TOOL.handler(call, replace(ctx, tool_call_id="c2")).data["already_shown"] == 1
    store.create(ctx.session_id, "media", "grafico.png", b"\x89PNG\r\n\x1a\n dos")
    assert TOOL.handler(call, replace(ctx, tool_call_id="c3")).data["presented"] == 1
    assert [payload["present_id"] for _, payload in seen] == ["c1", "c3"]
