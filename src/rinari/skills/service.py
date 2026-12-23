"""SkillService: discovery, conflict resolution, lazy load, activation (phase 6),
and the skill library (install, review, on/off, edit, import).

Sources (harness.md 50 conflict order, highest wins):

    project   <root>/.rinari/skills/<name>/SKILL.md   (requires project trust)
    user      ~/.rinari/skills/<name>/SKILL.md
    packaged  <package>/assets/skills/<name>/SKILL.md

The library labels them by origin: `rinari` (packaged), `installed` (user
folder: installed, imported or created), `learned` and `project`. What a
folder cannot say about itself (provenance, content hash, on/off, approval)
lives in `skill_records`. A disabled or pending skill is left out of the
catalog, activation and reconciliation; the library still shows it.

Discovery is read-only and deterministic; activation is per-session state
(persisted in `sessions.active_skills_json`) plus an activation-trace event —
never a global mutation. `validate_skill` reports (does not raise) so `rinari
skills validate/test` can render a report.
"""

from __future__ import annotations

import contextlib
import json
import re
import shutil
import tempfile
from pathlib import Path

from rinari.application.context import AppContext
from rinari.search_score import rank, skill_candidate
from rinari.shared.clock import now_iso
from rinari.skills import requirements as skill_requirements
from rinari.skills.install import (
    IMPORT_FOLDERS,
    SkillFetcher,
    find_candidates,
    import_kind,
    parse_source,
)
from rinari.skills.manifest import (
    SKILL_FILE,
    SkillError,
    SkillManifest,
    load_skill_manifest,
    validate_skill,
)
from rinari.skills.review import content_hash, review_skill
from rinari.storage.records import SessionEventRecord

_PACKAGE_SKILLS = Path(__file__).resolve().parent.parent / "assets" / "skills"
# A skill's other files are read on demand, a page at a time, so its SKILL.md
# (injected every turn while active) can stay an index. Standard skills ship
# scripts next to their docs: those are text too, and worth reading first.
_REFERENCE_SUFFIXES = (
    ".md",
    ".txt",
    ".json",
    ".py",
    ".sh",
    ".ps1",
    ".bat",
    ".cmd",
    ".js",
    ".mjs",
    ".ts",
    ".yaml",
    ".yml",
    ".toml",
    ".csv",
    ".html",
    ".xml",
)
_REFERENCE_LINES = 400
_REFERENCE_MAX_BYTES = 512 * 1024
_EDITABLE_ORIGINS = ("installed", "learned")
#: Pairs of skills the owner said are not duplicates ("a|b", sorted).
DUPLICATES_DISMISSED_KEY = "skills.duplicates.dismissed"
# A quote shorter than this could match almost any message by accident.
MIN_OWNER_QUOTE = 12
# Spaces and the quotation marks a model may wrap a quote in (ASCII,
# guillemets and curly quotes, written as escapes).
_QUOTE_MARKS = " \"'\u00ab\u00bb\u201c\u201d\u2018\u2019"


def _normalized_quote(text: str) -> str:
    """Compare quotes on words: case, spacing and wrapping quotes do not matter."""
    return " ".join(text.split()).strip(_QUOTE_MARKS).casefold()


def quotes_owner(owner_text: str, quote: str) -> bool:
    """Whether `quote` is in words the owner wrote (an errand's owner message)."""
    needle = _normalized_quote(quote or "")
    return len(needle) >= MIN_OWNER_QUOTE and needle in _normalized_quote(owner_text or "")


# Injected in front of a standard skill's body: it was written for another
# agent, so its tool names and "run this script" steps need Rinari's mapping.
_STANDARD_PREAMBLE = """\
[Rinari] This skill follows the Agent Skills standard (written for Claude, Codex or \
a similar agent). Its tool names map to Rinari's: Bash/shell -> shell.exec, Read -> \
fs.read, Write -> fs.write, Edit -> fs.patch, Grep -> search.regex, Glob -> \
search.files, WebFetch -> web.fetch, WebSearch -> web.search.
Its folder is {folder}. Read its other files with skills.read (name "{name}", path \
relative to that folder). Run its scripts with shell.exec using that folder as cwd; \
policy and approvals apply as usual."""


class SkillService:
    def __init__(
        self,
        ctx: AppContext,
        trust=None,
        *,
        user_home: Path | None = None,
        fetcher: SkillFetcher | None = None,
    ) -> None:
        self._ctx = ctx
        self._trust = trust
        self._user_home = Path(user_home) if user_home is not None else Path.home()
        self._fetcher = fetcher or SkillFetcher(home=ctx.home)
        # Set by the Engine server: a learned skill becomes a `skill.learned` event.
        self.on_learned = None
        from rinari.skills.learning import SkillLearning

        self.learning = SkillLearning(self)

    # -- discovery -----------------------------------------------------------

    def user_skills_dir(self) -> Path:
        return self._ctx.layout.dir("skills")

    def project_skills_dir(self, root: Path | None) -> Path | None:
        if root is None:
            return None
        d = root / ".rinari" / "skills"
        return d if d.is_dir() else None

    def _bases(self, project: Path | None) -> list[tuple[str, Path]]:
        proj_dir = self.project_skills_dir(project)
        trusted = (
            proj_dir is not None and self._trust is not None and self._trust.is_trusted(project)
        )
        bases: list[tuple[str, Path]] = []
        for source, base in (
            ("packaged", _PACKAGE_SKILLS),
            ("user", self.user_skills_dir()),
            ("project", proj_dir if trusted else None),
        ):
            if base is not None and base.is_dir():
                bases.append((source, base))
        return bases

    @staticmethod
    def _folders(base: Path) -> list[Path]:
        # Dot folders are the service's own staging/backup/history, never skills.
        return [
            entry
            for entry in sorted(base.iterdir(), key=lambda p: p.name)
            if entry.is_dir() and not entry.name.startswith(".")
        ]

    def _records(self) -> dict[str, dict]:
        repo = getattr(self._ctx, "skill_repo", None)
        if repo is None:
            return {}
        return {row["name"]: row for row in repo.list()}

    def discover(
        self, project: Path | None = None, *, include_disabled: bool = False
    ) -> dict[str, SkillManifest]:
        """name -> manifest, project > user > packaged, project gated by trust.
        Disabled and pending skills are left out unless asked for."""
        found: dict[str, SkillManifest] = {}
        for source, base in self._bases(project):
            for entry in self._folders(base):
                try:
                    found[entry.name] = load_skill_manifest(entry, source)
                except SkillError:
                    continue  # unreadable/invalid skills never break discovery
        if include_disabled:
            return found
        records = self._records()
        return {name: m for name, m in found.items() if _usable(records.get(name))}

    def get(
        self, name: str, project: Path | None = None, *, include_disabled: bool = False
    ) -> SkillManifest:
        found = self.discover(project, include_disabled=include_disabled)
        if name not in found:
            raise SkillError("SKILL_NOT_FOUND", f"skill not found: {name}")
        return found[name]

    def summaries(
        self,
        project: Path | None = None,
        session=None,
    ) -> list[dict]:
        """Compact metadata for the prompt (harness.md 49: bodies stay out)."""
        found = self.discover(project)
        active = _session_active(session)
        return [_summary(found[name], name in active) for name in sorted(found)]

    def searchable(self, project: Path | None = None, session=None) -> list[dict]:
        """Every installed skill as `capability.search` needs it: with the tools it
        requires, and with why it is `off` when it is, so that it is found and said
        instead of looking like something Rinari does not have."""
        found = self.discover(project, include_disabled=True)
        records = self._records()
        active = _session_active(session)
        out = []
        for name in sorted(found):
            row = _summary(found[name], name in active)
            row["required_tools"] = list(found[name].required_tools)
            record = records.get(name)
            if not _enabled(record):
                row["off"] = "The owner turned it off; they can turn it on in Settings → Skills."
            elif not _usable(record):
                row["off"] = "It waits for the owner, who can approve it in Settings → Skills."
            out.append(row)
        return out

    def search(self, query: str, project: Path | None = None) -> list[dict]:
        """The skills that match, best first, scored as `capability.search` does."""
        rows = {row["name"]: row for row in self.summaries(project)}
        found = rank(query, [skill_candidate(row) for row in rows.values()])
        return [rows[match.key] for match in found.matches]

    def load(self, name: str, project: Path | None = None) -> str:
        """Lazy full-body load (the payload an activation injects)."""
        return self.prompt_body(name, project)

    def prompt_body(self, name: str, project: Path | None = None) -> str:
        """The body the model sees: a standard skill gets Rinari's mapping first."""
        manifest = self.get(name, project)
        if manifest.format != "standard":
            return manifest.body
        preamble = _STANDARD_PREAMBLE.format(folder=Path(manifest.path).parent, name=name)
        return f"{preamble}\n\n{manifest.body}"

    def show(self, name: str, project: Path | None = None) -> SkillManifest:
        return self.get(name, project)

    # -- reference files (progressive disclosure) --------------------------------

    def references(
        self, name: str, project: Path | None = None, *, include_disabled: bool = False
    ) -> list[str]:
        """Text files a skill ships besides SKILL.md, relative to its folder."""
        manifest = self.get(name, project, include_disabled=include_disabled)
        root = Path(manifest.path).parent
        return sorted(
            p.relative_to(root).as_posix()
            for p in root.rglob("*")
            if p.is_file()
            and not p.is_symlink()
            and p.name != SKILL_FILE
            and p.suffix.lower() in _REFERENCE_SUFFIXES
        )

    def read_reference(
        self,
        name: str,
        path: str,
        project: Path | None = None,
        offset: int = 0,
        limit: int = _REFERENCE_LINES,
        *,
        include_disabled: bool = False,
    ) -> dict:
        """One page of a skill file; never a file outside the skill folder."""
        manifest = self.get(name, project, include_disabled=include_disabled)
        root = Path(manifest.path).parent.resolve()
        relative = Path(str(path or "").strip().replace("\\", "/"))
        if not relative.parts or relative.is_absolute() or ".." in relative.parts:
            raise SkillError("SKILL_INVALID", "path must be relative to the skill folder")
        target = (root / relative).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            known = ", ".join(self.references(name, project, include_disabled=True)) or "none"
            raise SkillError("SKILL_NOT_FOUND", f"no reference {path!r} in {name}; has: {known}")
        if target.suffix.lower() not in _REFERENCE_SUFFIXES or target.name == SKILL_FILE:
            raise SkillError("SKILL_INVALID", "only the skill's text files can be read this way")
        raw = target.read_bytes()
        if len(raw) > _REFERENCE_MAX_BYTES or b"\0" in raw:
            raise SkillError("SKILL_INVALID", f"{path} is too large or not text")
        lines = raw.decode("utf-8", errors="replace").splitlines()
        start = max(0, int(offset or 0))
        size = max(1, min(_REFERENCE_LINES, int(limit or _REFERENCE_LINES)))
        end = start + size
        return {
            "name": manifest.name,
            "path": relative.as_posix(),
            "text": "\n".join(lines[start:end]),
            "offset": start,
            "total_lines": len(lines),
            "next_offset": end if end < len(lines) else None,
        }

    # -- session activation state ---------------------------------------------

    def active_versions_for(self, session) -> tuple[tuple[str, str], ...]:
        """The (name, version) pairs pinned on one session record."""
        if session is None:
            return ()
        return tuple(session.active_skills or ())

    def active_names(self, session_id: str) -> frozenset[str]:
        """The skills pinned on a conversation (none for one with no record)."""
        return _session_active(self._ctx.session_repo.get(session_id) if session_id else None)

    def _session(self, session_id: str):
        rec = self._ctx.session_repo.get(session_id)
        if rec is None:
            raise SkillError("SKILL_NOT_FOUND", f"unknown session: {session_id}")
        return rec

    def activatable(self, name: str, project: Path | None = None) -> SkillManifest:
        """The skill an activation would pin, when this machine can run it.

        A sub-agent has no session record to pin it on: it keeps what it
        activates for its own run (skills.tools, ToolContext.skill_pins).
        """
        manifest = self.get(name, project)
        here = skill_requirements.check(manifest.metadata, manifest.compatibility)
        if not here["available"]:
            # It declares what it needs and this machine lacks it (E7a): say what,
            # instead of a procedure that fails halfway.
            raise SkillError(
                "SKILL_UNAVAILABLE",
                f"The skill {manifest.name} cannot run in this environment: "
                f"{skill_requirements.describe_missing(here['missing'])}.",
            )
        return manifest

    def activate(self, name: str, session_id: str, project: Path | None = None) -> SkillManifest:
        manifest = self.activatable(name, project)
        rec = self._session(session_id)
        current = tuple(rec.active_skills or ())
        if (manifest.name, manifest.version) in current:
            return manifest
        current = tuple(pair for pair in current if pair[0] != name)
        # Only the skills: a skill pinned mid-turn must not undo what the
        # owner changed in the session meanwhile.
        self._ctx.session_repo.update_fields(
            session_id, active_skills=(*current, (manifest.name, manifest.version))
        )
        self._trace(
            session_id,
            "SkillActivated",
            {
                "skill": manifest.name,
                "version": manifest.version,
                "source": manifest.source,
            },
        )
        return manifest

    def deactivate(self, name: str, session_id: str, project: Path | None = None) -> bool:
        rec = self._session(session_id)
        current = tuple(rec.active_skills or ())
        if name not in tuple(n for n, _ in current):
            return False
        self._ctx.session_repo.update_fields(
            session_id, active_skills=tuple(pair for pair in current if pair[0] != name)
        )
        self._trace(session_id, "SkillDeactivated", {"skill": name})
        return True

    @staticmethod
    def _known_tools() -> set[str]:
        """Every tool a session can register (rinari.*, skills.*, agent.*…),
        not only the native ones: validating against less flagged real tools."""
        try:
            from rinari.tools.catalog import builtin_catalog
            from rinari.tools.native.desktop import desktop_tools

            # The desktop pack (open, media, windows and the hands) is given
            # to local turns only, so it is not in the catalog; its tools are
            # still real for a skill that needs them (computer-use).
            return set(builtin_catalog().names()) | {tool.name for tool in desktop_tools(None)}
        except Exception:
            return set()

    def validate(self, name: str | None = None, project: Path | None = None) -> list[dict]:
        known = self._known_tools()
        found = self.discover(project)
        targets = [self.get(name, project)] if name else list(found.values())
        report: list[dict] = []
        for m in targets:
            issues = validate_skill(m, known)
            report.append(
                {
                    "name": m.name,
                    "source": m.source,
                    "version": m.version,
                    "ok": not issues,
                    "issues": issues,
                }
            )
        return report

    def test(self, name: str, project: Path | None = None) -> dict:
        """Deterministic dry-run: parse + validate (no model, no tools run)."""
        try:
            m = self.get(name, project)
        except SkillError as exc:
            return {"name": name, "ok": False, "code": exc.code, "message": exc.message}
        report = self.validate(name, project)
        entry = report[0]
        return {
            "name": m.name,
            "ok": entry["ok"],
            "source": m.source,
            "version": m.version,
            "issues": entry["issues"],
        }

    # -- library ------------------------------------------------------------------

    def library(self, project: Path | None = None) -> list[dict]:
        """Every skill folder, effective one per name, including disabled,
        pending and invalid ones (with their error), for the settings page."""
        records = self._records()
        known = self._known_tools()
        entries: dict[str, dict] = {}
        for source, base in self._bases(project):
            for folder in self._folders(base):
                previous = entries.get(folder.name)
                entries[folder.name] = self._entry(
                    folder,
                    source,
                    records.get(folder.name),
                    known,
                    shadows=previous["origin"] if previous else None,
                )
        return [entries[name] for name in sorted(entries)]

    def _entry(
        self,
        folder: Path,
        source: str,
        record: dict | None,
        known: set[str],
        *,
        shadows: str | None = None,
    ) -> dict:
        try:
            manifest: SkillManifest | None = load_skill_manifest(folder, source)
            error = None
        except SkillError as exc:
            manifest, error = None, {"code": exc.code, "message": exc.message}
        origin = _origin(source, record)
        installed_hash = (record or {}).get("content_hash")
        here = (
            skill_requirements.check(manifest.metadata, manifest.compatibility)
            if manifest
            else {"available": True, "missing": [], "requires": None}
        )
        return {
            "name": folder.name,
            "description": manifest.description if manifest else "",
            "version": manifest.version if manifest else None,
            "format": manifest.format if manifest else None,
            "risk": manifest.risk if manifest else None,
            "origin": origin,
            "enabled": _enabled(record),
            "status": (record or {}).get("status") or "active",
            "valid": manifest is not None,
            "error": error,
            "issues": validate_skill(manifest, known) if manifest else [],
            # E7a: what it declares it needs from the machine, checked here.
            "requires": here["requires"],
            "available": here["available"],
            "missing": here["missing"],
            "shadows": shadows,
            "editable": origin in _EDITABLE_ORIGINS,
            "modified": (
                content_hash(folder) != installed_hash
                if origin in _EDITABLE_ORIGINS and installed_hash
                else None
            ),
            "provenance": {
                "source_kind": (record or {}).get("source_kind"),
                "source": (record or {}).get("source"),
                "installed_at": (record or {}).get("installed_at"),
                "updated_at": (record or {}).get("updated_at"),
                "learned_from": (record or {}).get("learned_from"),
            },
        }

    def detail(self, name: str, project: Path | None = None) -> dict:
        """One library entry plus what the settings page shows about it."""
        entry = next((row for row in self.library(project) if row["name"] == name), None)
        if entry is None:
            raise SkillError("SKILL_NOT_FOUND", f"skill not found: {name}")
        folder = self._folder_of(name, project)
        view = dict(entry)
        view["path"] = str(folder)
        view["review"] = review_skill(folder).to_dict()
        skill_md = folder / SKILL_FILE
        # The whole file, frontmatter included: what the editor starts from.
        view["skill_md"] = (
            skill_md.read_text(encoding="utf-8", errors="replace") if skill_md.is_file() else ""
        )
        if entry["valid"]:
            manifest = load_skill_manifest(folder, _source_of(entry["origin"]))
            view.update(
                body=manifest.body,
                references=self.references(name, project, include_disabled=True),
                triggers=list(manifest.triggers),
                required_tools=list(manifest.required_tools),
                optional_tools=list(manifest.optional_tools),
                allowed_tools=list(manifest.allowed_tools),
                license=manifest.license,
                compatibility=manifest.compatibility,
                metadata=dict(manifest.metadata),
            )
        else:
            view["body"] = view["skill_md"]
            view["references"] = []
        # What «Deshacer» restores after Rinari changed a learned or installed
        # skill, shown next to it so the owner can review the change.
        view["previous"] = (
            self.learning.previous(name) if entry["origin"] in _EDITABLE_ORIGINS else None
        )
        return view

    def _folder_of(self, name: str, project: Path | None = None) -> Path:
        folder = None
        for _source, base in self._bases(project):
            candidate = base / name
            if candidate.is_dir():
                folder = candidate  # later bases win, as in discover()
        if folder is None:
            raise SkillError("SKILL_NOT_FOUND", f"skill not found: {name}")
        return folder

    def set_enabled(self, name: str, enabled: bool, project: Path | None = None) -> dict:
        entry = next((row for row in self.library(project) if row["name"] == name), None)
        if entry is None:
            raise SkillError("SKILL_NOT_FOUND", f"skill not found: {name}")
        repo = self._ctx.skill_repo
        existing = repo.get(name)
        repo.upsert(
            name,
            origin=(existing or {}).get("origin") or entry["origin"],
            enabled=bool(enabled),
            updated_at=self._now(),
        )
        return self.detail(name, project)

    # -- install / update / import -------------------------------------------------

    def inspect(self, source: str, name: str | None = None, *, allow_large: bool = False) -> dict:
        """What installing `source` would bring in, with its review. Installs nothing.

        With `name` (or a source that names one skill), only that skill is
        fetched. When a source holds too many skills to bring them all, only
        their SKILL.md come in: each candidate says `partial` and is reviewed
        whole when it is chosen (plan 0.4.0 #53).
        """
        spec = parse_source(source)
        with tempfile.TemporaryDirectory(
            prefix="rinari-skill-", ignore_cleanup_errors=True
        ) as work:
            fetched = self._fetcher.fetch(spec, Path(work), name=name, allow_large=allow_large)
            library = self.library()
            candidates = [
                self._candidate_view(
                    folder, fetched.root, library=library, review=not fetched.partial
                )
                for folder in find_candidates(fetched.root)
            ]
        return {
            "source": spec.display,
            "kind": spec.kind,
            "candidates": candidates,
            "partial": fetched.partial,
        }

    def import_scan(self) -> list[dict]:
        """Skills in Claude's, Codex's and the shared `.agents` folders.

        A quick list (plan 0.4.0 #53): name, description, where it is and
        whether it is installed, without reading the skill's content. Folders
        of 100+ MB took over a minute to review and blocked the Engine. The
        review runs, as a job, only for the skills the owner picks (`inspect`
        with the folder). The same skill in several folders is listed once,
        with every place it is in.
        """
        library = self.library()
        found: dict[str, dict] = {}
        for kind, relative in IMPORT_FOLDERS:
            base = self._user_home / relative
            if not base.is_dir():
                continue
            for folder in find_candidates(base):
                real = str(folder.resolve())
                view = self._candidate_view(folder, None, library=library, review=False)
                key = f"{view['name']}\0{view['description']}"
                if key in found:
                    if real not in found[key]["paths"]:
                        found[key]["paths"].append(real)
                        found[key]["kinds"].append(kind)
                    continue
                view.update(kind=kind, kinds=[kind], paths=[real])
                found[key] = view
        return list(found.values())

    def _candidate_view(
        self,
        folder: Path,
        root: Path | None,
        *,
        library: list[dict] | None = None,
        review: bool = True,
    ) -> dict:
        try:
            manifest: SkillManifest | None = load_skill_manifest(folder, "user")
            error = None
        except SkillError as exc:
            manifest, error = None, {"code": exc.code, "message": exc.message}
        name = manifest.name if manifest else folder.name
        rows = library if library is not None else self.library()
        existing = next((row for row in rows if row["name"] == name), None)
        return {
            "name": name,
            "description": manifest.description if manifest else "",
            "version": manifest.version if manifest else None,
            "format": manifest.format if manifest else None,
            "path": folder.relative_to(root).as_posix() if root else str(folder),
            "error": error,
            "review": review_skill(folder).to_dict() if review else None,
            "installed": (
                {"origin": existing["origin"], "source": existing["provenance"]["source"]}
                if existing
                else None
            ),
        }

    def install(
        self,
        source: str | Path,
        name: str | None = None,
        *,
        expected_hash: str | None = None,
        replace: bool = False,
        allow_large: bool = False,
    ) -> SkillManifest:
        """Copy one skill from `source` into ~/.rinari/skills.

        A review with findings needs `expected_hash` equal to the reviewed
        content's hash: the owner confirmed exactly this content, not whatever
        the source serves on the second download.
        """
        spec = parse_source(str(source))
        with tempfile.TemporaryDirectory(
            prefix="rinari-skill-", ignore_cleanup_errors=True
        ) as work:
            fetched = self._fetcher.fetch(spec, Path(work), name=name, allow_large=allow_large)
            folder = self._pick(find_candidates(fetched.root), name or spec.skill)
            manifest = load_skill_manifest(folder, "user")
            review = review_skill(folder)
            if review.findings and expected_hash != review.content_hash:
                raise SkillError(
                    "REVIEW_REQUIRED",
                    f"{manifest.name}: the review found {len(review.findings)} item(s); "
                    "confirm this exact content to install it",
                    details={"name": manifest.name, "review": review.to_dict()},
                )
            self._place(folder, manifest.name, replace=replace)
        kind = import_kind(spec.path, self._user_home) if spec.kind == "dir" else spec.kind
        previous = self._ctx.skill_repo.get(manifest.name) or {}
        now = self._now()
        self._ctx.skill_repo.upsert(
            manifest.name,
            origin="installed",
            source_kind=kind,
            source=spec.display,
            content_hash=review.content_hash,
            status="active",
            enabled=previous.get("enabled", 1),
            installed_at=previous.get("installed_at") if replace else now,
            updated_at=now,
        )
        return load_skill_manifest(self.user_skills_dir() / manifest.name, "user")

    def update(
        self,
        name: str,
        *,
        source: str | None = None,
        expected_hash: str | None = None,
        force: bool = False,
    ) -> SkillManifest:
        """Reinstall an installed skill from its recorded source (or `source`).
        Local edits since the install are kept unless `force`."""
        folder = self.user_skills_dir() / name
        if not folder.is_dir():
            raise SkillError("SKILL_NOT_FOUND", f"skill not installed: {name}")
        record = self._ctx.skill_repo.get(name) or {}
        origin = source or record.get("source")
        if not origin:
            raise SkillError("NOT_UPDATABLE", f"{name} has no recorded source to update from")
        installed = record.get("content_hash")
        if not force and installed and content_hash(folder) != installed:
            raise SkillError(
                "LOCALLY_MODIFIED",
                f"{name} was edited after it was installed; updating would discard those edits",
            )
        manifest = self.install(origin, name, expected_hash=expected_hash, replace=True)
        # The source replaced every version Rinari saved: «Deshacer» must not
        # bring back content from before this update.
        shutil.rmtree(self.user_skills_dir() / ".history" / name, ignore_errors=True)
        return manifest

    def remove(self, name: str) -> bool:
        dest = self.user_skills_dir() / name
        if not dest.is_dir():
            return False
        shutil.rmtree(dest)
        shutil.rmtree(self.user_skills_dir() / ".history" / name, ignore_errors=True)
        repo = getattr(self._ctx, "skill_repo", None)
        if repo is not None:
            repo.delete(name)
        return True

    # -- learned skills (rinari.skills.learning) -------------------------------------

    def propose(self, name: str, skill_md: str, references=None, **kwargs) -> dict:
        return self.learning.propose(
            name, skill_md, references, known=self._known_tools(), **kwargs
        )

    def validate_draft(self, name: str, skill_md: str, references=None, **kwargs) -> dict:
        return self.learning.validate_draft(
            name, skill_md, references, known=self._known_tools(), **kwargs
        )

    # -- overlap between skills (rinari.skills.similarity) -----------------------------

    def similarity_index(self, project: Path | None = None):
        from rinari.skills.similarity import SimilarityIndex, SkillText

        return SimilarityIndex(
            SkillText(m.name, m.description, tuple(m.triggers), m.body, m.source)
            for m in self.discover(project).values()
        )

    def similar_skills(
        self,
        draft: SkillManifest,
        project: Path | None = None,
        *,
        exclude: tuple[str, ...] = (),
    ) -> list[dict]:
        """Enabled skills whose purpose is close to this draft, best first."""
        from rinari.skills.similarity import SkillText

        candidate = SkillText(draft.name, draft.description, tuple(draft.triggers), draft.body)
        return [
            s.to_dict()
            for s in self.similarity_index(project).similar_to(candidate, exclude=exclude)
        ]

    def duplicate_pairs(self, project: Path | None = None) -> list[dict]:
        """Pairs of the owner's own skills that look like the same job.

        Only user and project skills: Rinari's own skills are not the owner's
        to merge. Pairs the owner said are different stay hidden.
        """
        index = self.similarity_index(project)
        own = [m.name for m in self.discover(project).values() if m.source != "packaged"]
        dismissed = self._dismissed_pairs()
        out = []
        for a, b in index.pairs(among=own):
            if _pair_key(a.name, b.name) in dismissed:
                continue
            out.append(
                {
                    "skills": [a.name, b.name],
                    "score": round(a.score, 3),
                    "shared": list(a.shared),
                }
            )
        return out

    def dismiss_duplicate(self, a: str, b: str) -> list[str]:
        from rinari.storage.records import ConfigValue

        if not a or not b or a == b:
            raise SkillError("SKILL_INVALID", "two different skill names are required")
        dismissed = self._dismissed_pairs() | {_pair_key(a, b)}
        self._ctx.config_repo.set(
            ConfigValue(
                key=DUPLICATES_DISMISSED_KEY,
                value=json.dumps(sorted(dismissed)),
                updated_at=self._now(),
            )
        )
        return sorted(dismissed)

    def _dismissed_pairs(self) -> set[str]:
        raw = self._ctx.config_repo.get(DUPLICATES_DISMISSED_KEY)
        try:
            values = json.loads(raw) if raw else []
        except (TypeError, ValueError):
            return set()
        return {v for v in values if isinstance(v, str)} if isinstance(values, list) else set()

    def auto_learn(self) -> str:
        from rinari.skills.learning import AUTO_LEARN_KEY

        return self._ctx.config_repo.get(AUTO_LEARN_KEY) or "propose"

    def set_auto_learn(self, mode: str) -> str:
        from rinari.skills.learning import AUTO_LEARN_KEY, AUTO_LEARN_MODES
        from rinari.storage.records import ConfigValue

        if mode not in AUTO_LEARN_MODES:
            raise SkillError("SKILL_INVALID", f"auto_learn must be {' or '.join(AUTO_LEARN_MODES)}")
        self._ctx.config_repo.set(
            ConfigValue(key=AUTO_LEARN_KEY, value=mode, updated_at=self._now())
        )
        return mode

    def owner_message_quoting(self, session_id: str, quote: str) -> str | None:
        """ID of an owner message in this conversation that contains `quote`.

        Owner means what the person wrote: a user-role message whose origin is
        absent or `user`. Runtime notes, returned subagent work, peer agents
        and scheduled runs travel as user messages too, but they do not
        count; neither do files or tool output, which are never user
        messages. A subagent looks in the conversation that spawned it.
        """
        needle = _normalized_quote(quote)
        if len(needle) < MIN_OWNER_QUOTE:
            return None
        root = session_id.split("-agt_", 1)[0]
        with contextlib.suppress(Exception):
            for message in reversed(self._ctx.message_repo.list(root)):
                if message.role != "user":
                    continue
                if (message.origin or {}).get("kind", "user") != "user":
                    continue
                for text in (message.display_content, message.content):
                    if text and needle in _normalized_quote(text):
                        return message.id
        return None

    def notify_learned(self, payload: dict) -> None:
        if self.on_learned is not None:
            with contextlib.suppress(Exception):
                self.on_learned(payload)

    # Small seams the learning module uses; same rules as install/update.
    @staticmethod
    def packaged_dir() -> Path:
        return _PACKAGE_SKILLS

    def place(self, folder: Path, name: str, *, replace: bool) -> None:
        self._place(folder, name, replace=replace)

    def record(self, name: str) -> dict | None:
        repo = getattr(self._ctx, "skill_repo", None)
        return repo.get(name) if repo is not None else None

    def upsert_record(self, name: str, **fields) -> dict:
        return self._ctx.skill_repo.upsert(name, **fields)

    def now(self) -> str:
        return self._now()

    def stamp(self) -> str:
        # Sortable and valid as a Windows folder name (no colons).
        return self._now().replace(":", "").replace(".", "")

    def write(self, name: str, content: str) -> dict:
        """Replace an installed or learned skill's SKILL.md after validating it."""
        folder = self.user_skills_dir() / name
        record = self._ctx.skill_repo.get(name) or {}
        if not folder.is_dir() or _origin("user", record) not in _EDITABLE_ORIGINS:
            raise SkillError("NOT_EDITABLE", f"{name} is not an installed skill")
        with tempfile.TemporaryDirectory(
            prefix="rinari-skill-", ignore_cleanup_errors=True
        ) as work:
            probe = Path(work) / name
            probe.mkdir()
            (probe / SKILL_FILE).write_text(content, encoding="utf-8")
            manifest = load_skill_manifest(probe, "user")
        if manifest.name != name:
            raise SkillError("SKILL_INVALID", f"the name must stay {name!r}")
        target = folder / SKILL_FILE
        staging = folder / f".{SKILL_FILE}.saving"
        staging.write_text(content, encoding="utf-8")
        staging.replace(target)
        # content_hash keeps the installed version, so the library shows the
        # edit as a local modification and an update will not silently drop it.
        self._ctx.skill_repo.upsert(name, origin=_origin("user", record), updated_at=self._now())
        return self.detail(name)

    def create(self, name: str, description: str = "") -> str:
        if not _name_like(name):
            raise SkillError("NAME_INVALID", f"skill name invalid: {name!r}")
        dest = self.user_skills_dir() / name
        if dest.exists():
            raise SkillError("ALREADY_EXISTS", f"skill already exists: {name!r}")
        dest.mkdir(parents=True)
        body = (
            f"---\n"
            f"name: {name}\n"
            f"description: {description or 'TODO: what does this skill do?'}\n"
            f"version: 0.1.0\n"
            f"risk: low\n"
            f"required_tools:\n  - fs.read\n"
            f"---\n\n"
            f"# Procedure\n"
            f"1. ...\n\n"
            f"# Verification\n"
            f"- ...\n\n"
            f"# Failure handling\n"
            f"- ...\n\n"
            f"# Success criteria\n"
            f"- ...\n"
        )
        (dest / SKILL_FILE).write_text(body, encoding="utf-8")
        repo = getattr(self._ctx, "skill_repo", None)
        if repo is not None:
            now = self._now()
            repo.upsert(
                name,
                origin="installed",
                source_kind="created",
                content_hash=content_hash(dest),
                installed_at=now,
                updated_at=now,
            )
        return str(dest / SKILL_FILE)

    @staticmethod
    def _pick(candidates: list[Path], name: str | None) -> Path:
        if not candidates:
            raise SkillError("SKILL_NOT_FOUND", "no SKILL.md found in that source")
        if name:
            for folder in candidates:
                with contextlib.suppress(SkillError):
                    if load_skill_manifest(folder, "user").name == name:
                        return folder
                if folder.name == name:
                    return folder
            raise SkillError("SKILL_NOT_FOUND", f"no skill named {name!r} in that source")
        if len(candidates) == 1:
            return candidates[0]
        raise SkillError(
            "SKILL_AMBIGUOUS",
            f"that source has {len(candidates)} skills; choose one",
            details={"candidates": [folder.name for folder in candidates]},
        )

    def _place(self, folder: Path, name: str, *, replace: bool) -> None:
        """Copy into the user folder through a staging folder, so a failed copy
        never leaves a half skill where discovery would load it."""
        root = self.user_skills_dir()
        root.mkdir(parents=True, exist_ok=True)
        dest = root / name
        if dest.exists() and not replace:
            raise SkillError("ALREADY_EXISTS", f"skill already installed: {name}")
        staging = root / f".{name}.incoming"
        backup = root / f".{name}.previous"
        for leftover in (staging, backup):
            if leftover.exists():
                shutil.rmtree(leftover)
        shutil.copytree(folder, staging, ignore=_skip_links_and_vcs)
        if dest.exists():
            dest.rename(backup)
            staging.rename(dest)
            shutil.rmtree(backup, ignore_errors=True)
        else:
            staging.rename(dest)

    def _now(self) -> str:
        return now_iso(self._ctx.clock)

    def _trace(self, session_id: str, event: str, payload: dict) -> None:
        with contextlib.suppress(Exception):
            # trace is observability, never a functional dependency
            self._ctx.event_repo.insert(
                SessionEventRecord(
                    id=self._ctx.ids.new("evt"),
                    session_id=session_id,
                    seq=self._ctx.event_repo.next_seq(session_id),
                    type=event,
                    payload=payload,
                    created_at=now_iso(self._ctx.clock),
                )
            )


def _summary(m: SkillManifest, active: bool) -> dict:
    here = skill_requirements.check(m.metadata, m.compatibility)
    row = {
        "name": m.name,
        "description": m.description,
        "version": m.version,
        "source": m.source,
        "risk": m.risk,
        "triggers": list(m.triggers),
        "active": active,
        # E7a: what it declares it needs, checked on this machine.
        "available": here["available"],
    }
    if here["missing"]:
        row["missing"] = here["missing"]
    if m.compatibility:
        row["compatibility"] = m.compatibility
    return row


def _usable(record: dict | None) -> bool:
    return record is None or (_enabled(record) and (record.get("status") or "active") == "active")


def _enabled(record: dict | None) -> bool:
    return record is None or bool(record.get("enabled", 1))


def _origin(source: str, record: dict | None) -> str:
    if source == "packaged":
        return "rinari"
    if source == "project":
        return "project"
    return (record or {}).get("origin") or "installed"


def _source_of(origin: str) -> str:
    return {"rinari": "packaged", "project": "project"}.get(origin, "user")


def _skip_links_and_vcs(directory: str, names: list[str]) -> list[str]:
    # A symlink could point at ~/.ssh; copying its target would put a secret
    # inside a folder the model is allowed to read.
    base = Path(directory)
    return [name for name in names if name == ".git" or (base / name).is_symlink()]


def _session_active(session) -> frozenset[str]:
    if session is None:
        return frozenset()
    return frozenset(name for name, _ in (session.active_skills or ()))


def _name_like(name: str) -> bool:
    return bool(re.match(r"^[a-z0-9][a-z0-9-]*$", name))


__all__ = ["SkillService"]


def _pair_key(a: str, b: str) -> str:
    return "|".join(sorted((a, b)))
