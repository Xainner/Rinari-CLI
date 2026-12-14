"""Edits keep a file's line endings (`rinari.tools.line_endings`).

A real run on 2026-12-14 (deepseek-v4.1-flash): every `fs.patch` on a
`calc.py` written with Windows line endings failed with «old_string not
found», because the model sends `\\n` and `fs.read` shows lines without `\\r`.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from rinari.policy.engine import normalize_profile
from rinari.policy.sandbox import FilesystemSandbox, ProcessLimits
from rinari.runtime.cancellation import CancellationToken
from rinari.shared.clock import FakeClock
from rinari.tools.definition import ToolContext, ToolErrorCode
from rinari.tools.line_endings import conform, edit, style
from rinari.tools.native.fs import fs_patch, fs_write

CRLF_CALC = (
    "def suma(a, b):\r\n    return a + b\r\n\r\n\r\ndef doble(x):\r\n    return suma(x, x)\r\n"
)


def _ctx(root: Path) -> ToolContext:
    return ToolContext(
        session_id="s1",
        kind="PROJECT",
        cwd=root,
        project_root=root,
        user_home=root.parent,
        profile=normalize_profile("workspace"),
        sandbox=FilesystemSandbox(read_root=root, write_roots=(root,)),
        limits=ProcessLimits(timeout_s=10, max_output_bytes=1024 * 1024),
        artifact_root=root / "artifacts",
        clock=FakeClock(start=1_700_000_000.0, step=0.1),
        cancellation=CancellationToken(),
    )


@pytest.fixture
def root(tmp_path) -> Path:
    folder = tmp_path / "proj"
    folder.mkdir()
    return folder


def _bytes(path: Path) -> str:
    return path.read_bytes().decode("utf-8")


def test_the_style_of_a_text() -> None:
    assert style("a\r\nb\r\n") == "crlf"
    assert style("a\nb\n") == "lf"
    assert style("a\r\nb\n") is None
    assert style("one line") is None
    assert conform("a\nb\n", "crlf") == "a\r\nb\r\n"
    assert conform("a\r\nb\r\n", "lf") == "a\nb\n"
    assert conform("a\r\nb\n", "crlf") == "a\r\nb\n"  # mixed: as sent
    assert edit("x\ny\n", "x\n", "z\n") == ("x\n", "z\n", None)


def test_a_patch_sent_in_lf_lands_in_a_crlf_file(root) -> None:
    calc = root / "calc.py"
    calc.write_bytes(CRLF_CALC.encode("utf-8"))
    result = fs_patch(
        {
            "path": "calc.py",
            "old_string": "def suma(a, b):\n    return a + b\n",
            "new_string": (
                'def suma(a, b):\n    """Devuelve la suma de a y b."""\n    return a + b\n'
            ),
        },
        _ctx(root),
    )
    assert result.ok, result.error
    assert result.data["line_endings"] == "crlf"
    text = _bytes(calc)
    assert style(text) == "crlf"
    assert '    """Devuelve la suma de a y b."""\r\n' in text


def test_a_patch_sent_in_crlf_lands_in_an_lf_file(root) -> None:
    notes = root / "notes.md"
    notes.write_bytes(b"uno\ndos\ntres\n")
    result = fs_patch(
        {"path": "notes.md", "old_string": "uno\r\ndos\r\n", "new_string": "uno\r\nDOS\r\n"},
        _ctx(root),
    )
    assert result.ok, result.error
    assert _bytes(notes) == "uno\nDOS\ntres\n"


def test_an_exact_match_keeps_its_text_and_its_new_lines_follow_the_file(root) -> None:
    calc = root / "calc.py"
    calc.write_bytes(CRLF_CALC.encode("utf-8"))
    result = fs_patch(
        {
            "path": "calc.py",
            "old_string": "    return suma(x, x)",
            "new_string": "    # dos veces\n    return suma(x, x)",
        },
        _ctx(root),
    )
    assert result.ok, result.error
    assert "    # dos veces\r\n    return suma(x, x)\r\n" in _bytes(calc)
    assert style(_bytes(calc)) == "crlf"


def test_a_patch_that_already_matches_reports_nothing(root) -> None:
    plain = root / "plain.txt"
    plain.write_bytes(b"a\nb\n")
    result = fs_patch({"path": "plain.txt", "old_string": "a\n", "new_string": "A\n"}, _ctx(root))
    assert result.ok and "line_endings" not in result.data
    assert _bytes(plain) == "A\nb\n"


def test_replace_all_in_a_crlf_file(root) -> None:
    calc = root / "calc.py"
    calc.write_bytes(CRLF_CALC.encode("utf-8"))
    result = fs_patch(
        {
            "path": "calc.py",
            "old_string": "suma(",
            "new_string": "sumar(",
            "replace_all": True,
        },
        _ctx(root),
    )
    assert result.ok and result.data["replacements"] == 2
    assert _bytes(calc) == CRLF_CALC.replace("suma(", "sumar(")


def test_a_file_with_mixed_endings_is_left_as_it_is(root) -> None:
    mixed = root / "mixed.txt"
    mixed.write_bytes(b"uno\r\ndos\ntres\r\n")
    missing = fs_patch(
        {"path": "mixed.txt", "old_string": "uno\ndos\n", "new_string": "x\n"}, _ctx(root)
    )
    assert not missing.ok and missing.error.code is ToolErrorCode.NOT_FOUND
    exact = fs_patch(
        {"path": "mixed.txt", "old_string": "dos\n", "new_string": "DOS\n"}, _ctx(root)
    )
    assert exact.ok and "line_endings" not in exact.data
    assert _bytes(mixed) == "uno\r\nDOS\ntres\r\n"


def test_a_batch_patch_keeps_each_files_endings(root) -> None:
    calc = root / "calc.py"
    calc.write_bytes(CRLF_CALC.encode("utf-8"))
    plain = root / "plain.txt"
    plain.write_bytes(b"a\nb\n")
    result = fs_patch(
        {
            "files": [
                {
                    "path": "calc.py",
                    "edits": [
                        {"old_string": "def doble(x):\n", "new_string": "def doble(x):\n    # 2x\n"}
                    ],
                },
                {"path": "plain.txt", "edits": [{"old_string": "b\n", "new_string": "B\n"}]},
            ]
        },
        _ctx(root),
    )
    assert result.ok, result.error
    by_path = {Path(row["path"]).name: row for row in result.data["files"]}
    assert by_path["calc.py"]["line_endings"] == "crlf"
    assert "line_endings" not in by_path["plain.txt"]
    assert "def doble(x):\r\n    # 2x\r\n" in _bytes(calc)
    assert style(_bytes(calc)) == "crlf"
    assert _bytes(plain) == "a\nB\n"


def test_a_rewrite_keeps_the_files_endings(root) -> None:
    calc = root / "calc.py"
    calc.write_bytes(CRLF_CALC.encode("utf-8"))
    content = "def resta(a, b):\n    return a - b\n"
    result = fs_write({"path": "calc.py", "content": content}, _ctx(root))
    assert result.ok, result.error
    assert result.data["line_endings"] == "crlf"
    assert _bytes(calc) == content.replace("\n", "\r\n")
    assert result.data["bytes_written"] == len(content.replace("\n", "\r\n").encode("utf-8"))


def test_a_new_file_and_mixed_content_are_written_as_sent(root) -> None:
    fresh = fs_write({"path": "new.txt", "content": "a\nb\n"}, _ctx(root))
    assert fresh.ok and "line_endings" not in fresh.data
    assert _bytes(root / "new.txt") == "a\nb\n"
    crlf = root / "crlf.txt"
    crlf.write_bytes(b"x\r\ny\r\n")
    mixed = fs_write({"path": "crlf.txt", "content": "a\r\nb\n"}, _ctx(root))
    assert mixed.ok and "line_endings" not in mixed.data
    assert _bytes(crlf) == "a\r\nb\n"
