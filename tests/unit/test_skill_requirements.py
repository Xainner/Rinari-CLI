"""What a skill declares it needs from the machine (plan «Entornos», E7a, R3, R23)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from rinari.application.provider_service import AddProviderInput
from rinari.application.services import build_services
from rinari.cli.agent_runtime import _skill_prompt_parts
from rinari.skills import requirements
from rinari.skills.manifest import SkillError
from rinari.skills.tools import SkillToolHost, skill_tools

NEEDS_FFMPEG = """---
name: cut-video
description: Cut a video into clips.
compatibility: Needs a GPU for the fast path.
metadata:
  requires-os: windows, linux
  requires-bins: ffmpeg rinari-test-missing-program
---

Run ffmpeg to cut the clip.
"""

PLAIN = """---
name: plain-notes
description: Keep notes.
---

Write the note.
"""


def _have(*programs: str):
    present = set(programs)
    return lambda name: f"/usr/bin/{name}" if name in present else None


def test_nothing_declared_is_tried():
    here = requirements.check({}, "")
    assert here == {
        "available": True,
        "missing": [],
        "requires": {"os": [], "bins": [], "compatibility": ""},
    }


def test_the_system_and_the_programs_are_checked_and_compatibility_is_only_shown():
    metadata = {"requires-os": "Win32 macOS", "requires-bins": "ffmpeg, git ffmpeg"}
    here = requirements.check(metadata, "A GPU", which=_have("git"), platform="linux")
    assert here["requires"] == {
        "os": ["windows", "macos"],
        "bins": ["ffmpeg", "git"],
        "compatibility": "A GPU",
    }
    assert here["available"] is False
    assert here["missing"] == [
        {"kind": "os", "needs": ["windows", "macos"], "here": "linux"},
        {"kind": "bin", "name": "ffmpeg"},
    ]
    assert "ffmpeg is not on this environment's PATH" in requirements.describe_missing(
        here["missing"]
    )
    fine = requirements.check(metadata, "A GPU", which=_have("git", "ffmpeg"), platform="macos")
    assert fine["available"] is True and fine["missing"] == []


@pytest.fixture
def services(app_ctx, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    built = build_services(app_ctx, user_home=home)
    built.providers.add(
        AddProviderInput(
            alias="fake",
            provider_type="openai",
            endpoint="http://127.0.0.1:9/v1",
            secret="dummy-secret-not-real",
        )
    )
    built.models.add("fake", "fake-model-1", "fake-one")
    built.providers.use("fake")
    user = built.skills.user_skills_dir()
    for name, text in (("cut-video", NEEDS_FFMPEG), ("plain-notes", PLAIN)):
        folder = Path(user) / name
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(text, encoding="utf-8")
    return built


def test_the_library_says_what_is_missing_here(services):
    rows = {row["name"]: row for row in services.skills.library()}
    cut = rows["cut-video"]
    assert cut["available"] is False
    assert {"kind": "bin", "name": "rinari-test-missing-program"} in cut["missing"]
    assert cut["requires"]["compatibility"] == "Needs a GPU for the fast path."
    assert rows["plain-notes"]["available"] is True and rows["plain-notes"]["missing"] == []
    summaries = {row["name"]: row for row in services.skills.summaries()}
    assert summaries["cut-video"]["available"] is False
    assert summaries["cut-video"]["compatibility"] == "Needs a GPU for the fast path."
    assert "missing" not in summaries["plain-notes"]


def test_activating_it_here_says_why_and_points_to_another_environment(services, tmp_path):
    cwd = tmp_path / "chat"
    cwd.mkdir()
    sid = services.sessions.start(cwd).session.id
    with pytest.raises(SkillError) as raised:
        services.skills.activate("cut-video", sid)
    assert raised.value.code == "SKILL_UNAVAILABLE"
    assert "rinari-test-missing-program" in raised.value.message

    online = [{"id": "env_pc", "name": "PC de casa", "online": True}]
    tools = {
        t.name: t
        for t in skill_tools(SkillToolHost(service=services.skills, environments=lambda: online))
    }
    ctx = SimpleNamespace(session_id=sid)
    result = tools["skills.activate"].handler({"name": "cut-video"}, ctx)
    assert result.ok is False and result.error.code == "DEPENDENCY_ERROR"
    assert "PC de casa" in result.error.message and "environment.errand" in result.error.message
    alone = {t.name: t for t in skill_tools(SkillToolHost(service=services.skills))}
    lone = alone["skills.activate"].handler({"name": "cut-video"}, ctx)
    assert "environment.errand" not in lone.error.message
    shown = alone["skills.show"].handler({"name": "cut-video"}, ctx).data
    assert shown["available"] is False and shown["compatibility"]
    assert alone["skills.activate"].handler({"name": "plain-notes"}, ctx).ok


def test_the_catalog_marks_what_cannot_run_here(services):
    record = SimpleNamespace(active_skills=None)
    _active, catalog = _skill_prompt_parts(services, None, record)
    line = next(item for item in catalog.splitlines() if item.startswith("- cut-video"))
    assert "[not here:" in line and "rinari-test-missing-program" in line
    plain = next(item for item in catalog.splitlines() if item.startswith("- plain-notes"))
    assert "not here" not in plain


def test_a_top_level_requires_block_counts_too(tmp_path):
    """Round 0.4.5: `requires: bins:` at the top was ignored in silence."""
    from rinari.skills.manifest import load_skill_manifest

    folder = tmp_path / "needs-tool"
    folder.mkdir()
    (folder / "SKILL.md").write_text(
        "---\nname: needs-tool\ndescription: Uses a tool.\nrequires:\n"
        "  bins: [rinari-test-missing-program]\n  os: linux\n---\n\nRun it.\n",
        encoding="utf-8",
    )
    manifest = load_skill_manifest(folder, "user")
    assert manifest.metadata["requires-bins"] == "rinari-test-missing-program"
    assert manifest.metadata["requires-os"] == "linux"
    missing = requirements.check(manifest.metadata, manifest.compatibility)["missing"]
    assert {"kind": "bin", "name": "rinari-test-missing-program"} in missing
