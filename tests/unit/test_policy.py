import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from rinari.policy import command_line
from rinari.policy.approvals import (
    ApprovalEngine,
    ApprovalRequest,
)
from rinari.policy.engine import (
    CAPABILITY_FS_READ,
    CAPABILITY_FS_WRITE,
    CAPABILITY_SHELL,
    PermissionProfile,
    PolicyAction,
    PolicyEngine,
    SessionScope,
    classify_git_remote,
    is_sensitive_file,
    normalize_profile,
)
from rinari.policy.sandbox import FilesystemSandbox
from rinari.shared.errors import SandboxViolationError

PROJECT = Path("/proj")
HOME = Path("/home/xainner")


def _scope(
    kind="PROJECT", profile="workspace", root=PROJECT, cwd=PROJECT, home=HOME
) -> SessionScope:
    return SessionScope(
        kind=kind,
        root=root if root is not None else None,
        cwd=cwd,
        profile=normalize_profile(profile),
        user_home=home,
    )


# -- profile normalization ------------------------------------------------


def test_normalize_profile() -> None:
    assert normalize_profile(None) is PermissionProfile.WORKSPACE
    assert normalize_profile("safe") is PermissionProfile.READ_ONLY
    assert normalize_profile("read-only") is PermissionProfile.READ_ONLY
    assert normalize_profile("workspace") is PermissionProfile.WORKSPACE
    assert normalize_profile("full-access") is PermissionProfile.FULL_ACCESS
    assert normalize_profile("bogus") is PermissionProfile.WORKSPACE


# -- filesystem read --------------------------------------------------------


def test_read_inside_root_allowed() -> None:
    d = PolicyEngine().decide(CAPABILITY_FS_READ, _scope(), path="src/a.py")
    assert d.action is PolicyAction.ALLOW


def test_read_outside_root_is_free_in_workspace() -> None:
    d = PolicyEngine().decide(CAPABILITY_FS_READ, _scope(), path="/etc/passwd")
    assert d.action is PolicyAction.ALLOW


def test_read_outside_root_is_free_in_read_only() -> None:
    d = PolicyEngine().decide(CAPABILITY_FS_READ, _scope(profile="read-only"), path="/etc/passwd")
    assert d.action is PolicyAction.ALLOW


def test_read_outside_root_full_access_allowed() -> None:
    d = PolicyEngine().decide(CAPABILITY_FS_READ, _scope(profile="full-access"), path="/etc/passwd")
    assert d.action is PolicyAction.ALLOW


def test_system_secret_asks_in_project_mode_and_not_in_full_access() -> None:
    secret = "/home/xainner/.ssh/id_ed25519"
    d = PolicyEngine().decide(CAPABILITY_FS_READ, _scope(), path=secret)
    assert d.action is PolicyAction.ASK
    assert d.rule_id == "system_secret"
    assert "allow_project" not in d.choices
    # Permissions v4: full access asks nothing.
    full = PolicyEngine().decide(CAPABILITY_FS_READ, _scope(profile="full-access"), path=secret)
    assert full.action is PolicyAction.ALLOW


def test_project_env_files_are_ordinary_work() -> None:
    for path in ("/proj/.env", "/proj/.env.example", "/proj/credentials.json"):
        d = PolicyEngine().decide(CAPABILITY_FS_READ, _scope(), path=path)
        assert d.action is PolicyAction.ALLOW, path
        w = PolicyEngine().decide(CAPABILITY_FS_WRITE, _scope(), path=path)
        assert w.action is PolicyAction.ALLOW, path


def test_sensitive_file_detection() -> None:
    assert is_sensitive_file(Path("/x/.env"))
    assert is_sensitive_file(Path("/x/.env.prod"))
    assert is_sensitive_file(Path("/x/id_rsa"))
    assert is_sensitive_file(Path("/x/credentials.json"))
    assert not is_sensitive_file(Path("/x/main.py"))
    assert not is_sensitive_file(Path("/x/env.txt"))


# -- filesystem write -------------------------------------------------------


def test_write_inside_project_workspace_allowed() -> None:
    d = PolicyEngine().decide(
        CAPABILITY_FS_WRITE, _scope(), path="src/b.py", risk="medium", risk_class="local-reversible"
    )
    assert d.action is PolicyAction.ALLOW


def test_write_read_only_denied() -> None:
    d = PolicyEngine().decide(CAPABILITY_FS_WRITE, _scope(profile="read-only"), path="src/b.py")
    assert d.action is PolicyAction.DENY


def test_write_outside_project_asks() -> None:
    d = PolicyEngine().decide(CAPABILITY_FS_WRITE, _scope(), path="/elsewhere/x.py")
    assert d.action is PolicyAction.ASK


def test_write_chat_session_asks() -> None:
    d = PolicyEngine().decide(
        CAPABILITY_FS_WRITE,
        _scope(kind="CHAT", root=HOME, cwd=HOME),
        path="notes.md",
    )
    assert d.action is PolicyAction.ASK


def test_write_outside_project_asks_and_can_be_granted_for_good() -> None:
    d = PolicyEngine().decide(CAPABILITY_FS_WRITE, _scope(), path="/home/xainner/notes.md")
    assert d.action is PolicyAction.ASK
    assert d.rule_id == "write_outside_root"
    assert "allow_project" in d.choices


def test_write_home_chat_workspace_asks_not_allows() -> None:
    # CHAT at $HOME with the default profile: writing into $HOME is never
    # an implicit workspace (AGENTS.md section 13) - it must ask.
    d = PolicyEngine().decide(
        CAPABILITY_FS_WRITE,
        _scope(kind="CHAT", profile="workspace", root=HOME, cwd=HOME),
        path="evil.py",
    )
    assert d.action is PolicyAction.ASK


def test_write_home_chat_full_access_is_explicit_choice() -> None:
    # CHAT at $HOME with the EXPLICIT full-access profile: the user selected
    # broad access knowingly; the $HOME invariant targets implicit workspaces.
    d = PolicyEngine().decide(
        CAPABILITY_FS_WRITE,
        _scope(kind="CHAT", profile="full-access", root=HOME, cwd=HOME),
        path="evil.py",
    )
    assert d.action is PolicyAction.ALLOW


def test_write_outside_project_full_access_is_allowed() -> None:
    d = PolicyEngine().decide(
        CAPABILITY_FS_WRITE,
        _scope(profile="full-access"),
        path="/home/xainner/other-project/file.py",
    )
    assert d.action is PolicyAction.ALLOW


# -- shell --------------------------------------------------------------------


def test_shell_project_workspace_allowed() -> None:
    d = PolicyEngine().decide(CAPABILITY_SHELL, _scope(), command="pytest -q")
    assert d.action is PolicyAction.ALLOW


def test_shell_read_only_asks_and_the_answer_can_hold_for_that_exact_command() -> None:
    """Outside the test runners, «this session» covers only the same command."""
    d = PolicyEngine().decide(
        CAPABILITY_SHELL, _scope(profile="read-only"), command="npm run build"
    )
    assert d.action is PolicyAction.ASK
    assert d.choices == ("deny", "allow_once", "allow_session")
    assert d.binding_mode == "exact" and d.target == "npm run build"


def test_read_only_git_reads_run_and_what_is_always_asked_stays_so() -> None:
    scope = _scope(profile="read-only")
    for command in ("git status", "git log --oneline -5", "git diff HEAD~1", "git show HEAD:a.py"):
        assert PolicyEngine().decide(CAPABILITY_SHELL, scope, command=command).action is (
            PolicyAction.ALLOW
        ), command
    for command in ("git branch nueva", "git diff --output=x.txt", "git status; rm a.py"):
        assert PolicyEngine().decide(CAPABILITY_SHELL, scope, command=command).action is (
            PolicyAction.ASK
        ), command
    deletes = PolicyEngine().decide(CAPABILITY_SHELL, scope, command="rm -rf /home/xainner/Music")
    assert deletes.action is PolicyAction.ASK and deletes.choices == ("deny", "allow_once")


def test_read_only_still_denies_writes_and_allows_skill_activation() -> None:
    scope = _scope(profile="read-only")
    assert (
        PolicyEngine().decide("fs.write", scope, path=PROJECT / "a.py").action is PolicyAction.DENY
    )
    assert PolicyEngine().decide("state.mutate", scope).action is PolicyAction.ALLOW


def test_shell_chat_runs_but_writing_into_home_asks() -> None:
    chat = _scope(kind="CHAT", root=None, cwd=HOME)
    assert PolicyEngine().decide(CAPABILITY_SHELL, chat, command="ls").action is PolicyAction.ALLOW
    touch = PolicyEngine().decide(CAPABILITY_SHELL, chat, command="touch ./evil.txt")
    assert touch.action is PolicyAction.ASK


def test_shell_workspace_external_write_asks() -> None:
    d = PolicyEngine().decide(
        CAPABILITY_SHELL,
        _scope(),
        command="cp result.txt ../elsewhere/result.txt",
    )
    assert d.action is PolicyAction.ASK
    assert d.rule_id == "shell_external_mutation"


def test_shell_full_access_external_write_allowed() -> None:
    d = PolicyEngine().decide(
        CAPABILITY_SHELL,
        _scope(profile="full-access"),
        command="Set-Content ../elsewhere/result.txt ok",
    )
    assert d.action is PolicyAction.ALLOW


def test_shell_secret_target_asks_without_a_lasting_grant() -> None:
    d = PolicyEngine().decide(
        CAPABILITY_SHELL,
        _scope(),
        command="cp /home/xainner/.ssh/id_rsa ./key",
    )
    assert d.action is PolicyAction.ASK
    assert d.rule_id == "system_secret"
    assert "allow_project" not in d.choices
    full = PolicyEngine().decide(
        CAPABILITY_SHELL, _scope(profile="full-access"), command="cp /home/xainner/.ssh/id_rsa ./k"
    )
    assert full.action is PolicyAction.ALLOW


def test_git_push_is_free_in_full_access_and_asks_in_workspace() -> None:
    full = PolicyEngine().decide(
        CAPABILITY_SHELL, _scope(profile="full-access"), command="git push origin main"
    )
    assert full.action is PolicyAction.ALLOW
    work = PolicyEngine().decide(CAPABILITY_SHELL, _scope(), command="git push origin main")
    assert work.action is PolicyAction.ASK
    assert work.rule_id == "git_remote_mutation"
    assert "allow_project" in work.choices


def test_shell_force_push_asks_critical() -> None:
    d = PolicyEngine().decide(CAPABILITY_SHELL, _scope(), command="git push --force")
    assert d.action is PolicyAction.ASK
    assert d.risk == "critical"


def test_classify_git_remote() -> None:
    assert classify_git_remote("git push origin main") == "remote"
    assert classify_git_remote("git push --force origin") == "force"
    assert classify_git_remote("git push -f") == "force"
    assert classify_git_remote("git status") is None
    assert classify_git_remote("echo git push") is None
    # However it is written, wherever it is in the line.
    for command in (
        "git push -fu origin x",
        "git push origin +main",
        "git push --force-with-lease",
        "git -C ../lib --no-pager push -f",
        "git add -A\ngit push -f",
        "bash -c 'cd x; git push -f'",
    ):
        assert classify_git_remote(command) == "force", command
    assert classify_git_remote("git commit -F - <<'EOF'\nfix\nEOF\ngit push") == "remote"
    assert classify_git_remote('git commit -m "fix; git push -f"') is None


# -- sandbox: escape ---------------------------------------------------------


def test_sandbox_blocks_traversal(tmp_path) -> None:
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    sandbox = FilesystemSandbox(root, write_roots=(root,))
    resolved = sandbox.resolve("../outside/file.txt", base=root)
    assert resolved == (outside / "file.txt").resolve()
    with pytest.raises(SandboxViolationError):
        sandbox.assert_readable(resolved)
    with pytest.raises(SandboxViolationError):
        sandbox.assert_writable(resolved)


def test_sandbox_blocks_symlink_escape(tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("top secret", encoding="utf-8")
    link = root / "link.txt"
    try:
        os.symlink(outside, link)
    except OSError as exc:
        pytest.skip(f"symlinks not permitted on this host: {exc}")
    sandbox = FilesystemSandbox(root, write_roots=())
    resolved = sandbox.resolve("link.txt", base=root)
    assert resolved == outside.resolve()
    with pytest.raises(SandboxViolationError):
        sandbox.assert_writable(resolved)


def test_sandbox_junction_like_escape(tmp_path) -> None:
    # relative traversal through a nested path is canonicalized the same way
    root = tmp_path / "root"
    (root / ".hidden").mkdir(parents=True)
    sandbox = FilesystemSandbox(root, write_roots=(root,))
    resolved = sandbox.resolve(".hidden/../../escape.txt", base=root)
    assert resolved == (tmp_path / "escape.txt").resolve()
    with pytest.raises(SandboxViolationError):
        sandbox.assert_writable(resolved)


def test_sandbox_allows_inside_write_root(tmp_path) -> None:
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    sandbox = FilesystemSandbox(root, write_roots=(root,))
    resolved = sandbox.resolve("sub/file.txt", base=root)
    sandbox.assert_writable(resolved)
    sandbox.assert_readable(resolved)


def test_sandbox_write_only_inside_granted_root(tmp_path) -> None:
    root = tmp_path / "proj"
    home = tmp_path / "home"
    home.mkdir(parents=True)
    root.mkdir()
    sandbox = FilesystemSandbox(root, write_roots=(root,))
    target = home / "file.txt"
    with pytest.raises(SandboxViolationError):
        sandbox.assert_writable(target.resolve())


def test_sandbox_no_read_root(tmp_path) -> None:
    sandbox = FilesystemSandbox(None)
    with pytest.raises(SandboxViolationError):
        sandbox.assert_readable(tmp_path)


def test_explicit_full_access_sandbox_allows_canonical_external_paths(tmp_path) -> None:
    sandbox = FilesystemSandbox(None, unrestricted=True)
    external = (tmp_path.parent / "other-root" / "file.txt").resolve()
    sandbox.assert_readable(external)
    sandbox.assert_writable(external)


def test_private_change_snapshots_are_denied_even_with_full_access(tmp_path) -> None:
    private_root = (tmp_path / "rinari-home" / "change-blobs").resolve()
    scope = SessionScope(
        "CHAT",
        tmp_path,
        tmp_path,
        PermissionProfile.FULL_ACCESS,
        private_roots=(private_root,),
    )
    policy = PolicyEngine()
    target = private_root / "aa" / ("a" * 64)
    assert policy.decide(CAPABILITY_FS_READ, scope, path=target).action is PolicyAction.DENY
    assert policy.decide(CAPABILITY_FS_WRITE, scope, path=target).action is PolicyAction.DENY
    shell = policy.decide(
        CAPABILITY_SHELL,
        scope,
        command=f'Set-Content "{target}" value',
    )
    assert shell.action is PolicyAction.DENY
    assert shell.rule_id == "private_change_snapshot"


# -- approvals -----------------------------------------------------------------


def test_approval_requires_prompt_when_no_grant() -> None:
    engine = ApprovalEngine(prompt=lambda req: "n")
    outcome = engine.check(
        ApprovalRequest(capability=CAPABILITY_FS_WRITE, description="w", target="/x")
    )
    assert outcome.granted is False


def test_approval_once_not_reused() -> None:
    answers = iter(["y", "n"])
    engine = ApprovalEngine(prompt=lambda req: next(answers))
    req = ApprovalRequest(capability=CAPABILITY_FS_WRITE, description="w", target="/x")
    assert engine.check(req).granted is True
    assert engine.check(req).granted is False


def test_session_scope_reused_within_session_only() -> None:
    engine = ApprovalEngine(prompt=lambda req: "s")
    req = ApprovalRequest(
        capability=CAPABILITY_FS_WRITE, description="w", target="/x", session_id="s1"
    )
    assert engine.check(req).granted is True
    assert engine.check(req).granted is True  # same session
    other = ApprovalRequest(
        capability=CAPABILITY_FS_WRITE, description="w", target="/x", session_id="s2"
    )
    engine2 = ApprovalEngine(prompt=lambda r: "n")
    # grant is per engine-instance (per session runtime), so a new engine has none
    assert engine2.check(other).granted is False


def test_project_scope_shared_across_sessions_of_project() -> None:
    answers = iter(["p", "n"])
    engine = ApprovalEngine(prompt=lambda req: next(answers))
    req1 = ApprovalRequest(
        capability=CAPABILITY_FS_WRITE,
        description="w",
        target="/x",
        project_id="p1",
        session_id="s1",
    )
    req2 = ApprovalRequest(
        capability=CAPABILITY_FS_WRITE,
        description="w",
        target="/x",
        project_id="p1",
        session_id="s2",
    )
    assert engine.check(req1).granted is True
    assert engine.check(req2).granted is True
    other_project = ApprovalRequest(
        capability=CAPABILITY_FS_WRITE,
        description="w",
        target="/x",
        project_id="p2",
        session_id="s3",
    )
    assert engine.check(other_project).granted is False


def test_persistent_scope_stored() -> None:
    store: dict = {}
    engine = ApprovalEngine(prompt=lambda req: "a", persistent_store=store)
    req = ApprovalRequest(
        capability=CAPABILITY_FS_WRITE, description="w", target="/x", session_id="s1"
    )
    assert engine.check(req).granted is True
    assert len(store) == 1
    engine2 = ApprovalEngine(prompt=lambda r: "n", persistent_store=store)
    assert engine2.check(req).granted is True  # persistent grant honored


def test_no_approval_fatigue_for_allowed_reads() -> None:
    # reads inside root never reach the approval engine (policy = allow)
    d = PolicyEngine().decide(CAPABILITY_FS_READ, _scope(), path="a.py")
    assert d.action is PolicyAction.ALLOW
    assert d.action is not PolicyAction.ASK


def test_non_reusable_request_ignores_session_grant() -> None:
    answers = iter(("s", "n"))
    engine = ApprovalEngine(prompt=lambda _req: next(answers))
    ordinary = ApprovalRequest(
        capability=CAPABILITY_SHELL,
        description="ordinary",
        session_id="s1",
    )
    assert engine.check(ordinary).granted is True
    locked = ApprovalRequest(
        capability=CAPABILITY_SHELL,
        description="git push",
        session_id="s1",
        reusable=False,
        choices=("deny", "allow_once"),
    )
    assert engine.check(locked).granted is False


def test_audit_trail() -> None:
    engine = ApprovalEngine(prompt=lambda req: "y")
    engine.check(ApprovalRequest(capability="fs.write", description="w", target="/x"))
    audit = engine.audit()
    assert len(audit) == 1
    assert audit[0].granted is True


# -- permissions v3: hard list, untrusted content, local network -------------

from dataclasses import replace as _replace  # noqa: E402

from rinari.policy.engine import (  # noqa: E402
    CAPABILITY_MCP_WRITE,
    CAPABILITY_NETWORK,
)


def test_hard_list_asks_in_project_mode_never_for_good_and_not_in_full_access() -> None:
    project = _scope()
    force = PolicyEngine().decide(CAPABILITY_SHELL, project, command="git push --force origin main")
    delete = PolicyEngine().decide(CAPABILITY_SHELL, project, command="rm -rf /home/xainner/Music")
    for d in (force, delete):
        assert d.action is PolicyAction.ASK
        assert d.choices == ("deny", "allow_once")
        assert d.reusable is False
    assert delete.rule_id == "delete_outside_root"
    full = _scope(profile="full-access")
    for command in ("git push --force origin main", "rm -rf /home/xainner/Music", "rm -rf ./build"):
        assert PolicyEngine().decide(CAPABILITY_SHELL, full, command=command).action is (
            PolicyAction.ALLOW
        )


def test_the_catastrophic_list_is_refused_in_every_mode() -> None:
    # Read-only included: it asked once for these instead of refusing them.
    for profile in ("read-only", "workspace", "full-access"):
        for command in (
            "rm -rf /",
            "sudo rm -rf --no-preserve-root /",
            "mkfs.ext4 /dev/sda1",
            "dd if=/dev/zero of=/dev/nvme0n1",
            ":(){ :|:& };:",
            "format C: /q",
            "Remove-Item -Recurse -Force C:\\",
        ):
            d = PolicyEngine().decide(CAPABILITY_SHELL, _scope(profile=profile), command=command)
            assert d.action is PolicyAction.DENY, (profile, command)
            assert d.rule_id == "catastrophic"
            assert d.choices == ("deny",)


_MESSAGE = "$(cat <<'EOF'\nfix: refuse mkfs.ext4\n\nrm -rf / too\nEOF\n)"
# A search, a commit message, a test's name or a note.
_ONLY_NAMED = (
    ("sh", "rg diskpart docs"),
    ("sh", "git log --grep=mkfs > out.txt"),
    ("sh", "grep -rn mkfs . | head -5"),
    ("sh", "git commit -m 'docs: never run mkfs.ext4; rm -rf / wipes the disk'"),
    ("sh", f'git commit -m "{_MESSAGE}" && git status'),
    ("sh", "cat > notes.md <<'EOF'\nNever run mkfs.ext4 or rm -rf /\nEOF"),
    ("sh", "pytest -q -k 'not diskpart'"),
    ("sh", "gh issue list --search diskpart"),
    ("sh", "command -v mkfs.ext4 || which mkfs"),
    ("sh", "man mkfs"),
    ("sh", 'echo "rm -rf /"'),
    ("sh", "node build.js src/diskpart.ts"),
    ("cmd", "findstr /s diskpart docs\\*.md"),
    ("powershell", "Get-Content a.txt | Select-String 'Format-Volume'"),
    ("argv", 'git commit -m "docs: \\"diskpart\\" is refused"'),
    # Next to other commands, or in a file's name.
    ("sh", "rg mkfs src || true"),
    ("sh", "git commit -m 'docs: never run mkfs' && npm run build"),
    ("sh", "git log -G'rm -rf /' --oneline"),
    ("sh", "grep -rn mkfs src | sed 's/:.*//' | sort -u"),
    ("sh", "grep -rn mkfs src | awk -F: '{print $1}' | uniq"),
    ("sh", "mkdir -p docs && cat > docs/a.md <<'EOF'\nNever run rm -rf /\nEOF"),
    ("sh", "npx eslint src/mkfs.ts && rm src/mkfs.py"),
    ("sh", "curl -s 'https://a.com/search?q=mkfs'"),
    ("cmd", "findstr /s diskpart src\\*.py | more"),
    ("powershell", "Set-Content a.md 'never run diskpart'"),
    ("powershell", "Get-Content a.md | Where-Object { $_ -match 'diskpart' }"),
)
# What runs it, however it is wrapped.
_RUN = (
    ("sh", "echo 'mkfs.ext4 /dev/sda1' | sh"),
    ("sh", 'echo "$(mkfs.ext4 /dev/sda1)"'),
    ("sh", "git log --grep=x\nmkfs.ext4 /dev/sda1"),
    ("sh", 'echo "<<EOF"\nmkfs.ext4 /dev/sda1\nEOF'),
    ("sh", "cat <<EOF | sh\nmkfs.ext4 /dev/sda1\nEOF"),
    ("sh", "cat <<EOF\n$(mkfs.ext4 /dev/sda1)\nEOF"),
    ("sh", "python - <<'EOF'\nimport os; os.system('mkfs.ext4 /dev/sda1')\nEOF"),
    ("sh", "bash -c \"$(cat <<'EOF'\nmkfs.ext4 /dev/sda1\nEOF\n)\""),
    ("sh", "ssh host <<'EOF'\nmkfs.ext4 /dev/sda1\nEOF"),
    ("sh", "ssh -o 'ProxyCommand mkfs.ext4 /dev/sda1' host ls"),
    ("sh", "rg --pre mkfs.ext4 x"),
    ("sh", "find . -name x -exec mkfs.ext4 {} \\;"),
    ("sh", "GIT_PAGER=mkfs.ext4 git log"),
    ("sh", "git -c core.pager='mkfs.ext4 x' log"),
    ("sh", "man -P mkfs.ext4 ls"),
    ("sh", "docker run --rm img mkfs.ext4 /img/disk.raw"),
    ("sh", "echo x > /dev/sda"),
    ("sh", "echo x | tee /dev/sda; echo mkfs"),
    ("cmd", "echo list disk | diskpart"),
    ("cmd", "echo 'a & diskpart & echo '"),
    ("cmd", "cmd /c diskpart"),
    ("powershell", "Get-ChildItem | ForEach-Object { diskpart }"),
    ("argv", 'bash -c "mkfs.ext4 /dev/sda1"'),
    # Whatever is before and after it.
    ("sh", "rm -rf /; ls"),
    ("sh", "(cd a && rm -rf /)"),
    ("sh", "if true; then rm -rf /; fi"),
    ("sh", "rm / -rf"),
    ("sh", "rm --recursive --force /"),
    ("cmd", "rd C:\\ /s /q"),
    ("powershell", "Remove-Item C:\\ -Recurse -Force"),
    ("powershell", "$null = Remove-Item -Recurse C:\\"),
    # A quote, a `#` or a tag that is not what it looks like.
    ("sh", "echo \\&#39; rm -rf / "),
    ("sh", "echo a\\ #b; rm -rf / "),
    ("sh", "echo $'it\\'s'; rm -rf / # don't"),
    ("sh", 'echo "${x#"\'"}"; rm -rf / # \'""'),
    ("sh", "echo `echo \\`rm -rf / \\``"),
    ("sh", "cat <<EOF+\na\nEOF+\nrm -rf / \nEOF"),
    ("sh", "cat <<'EOF'x\na\nEOFx\nrm -rf / \nEOF"),
    ("powershell", 'echo <# " #> a; rm -Recurse C:\\ # "'),
    ("powershell", "echo a` #b; rm -Recurse C:\\ "),
    ("powershell", "echo 'a'# don't\nrm -Recurse C:\\ \n# it's"),
    ("powershell", "echo --% don't\rrm -Recurse C:\\ \r# it's"),
    # What a program is told to run.
    ("sh", "git grep --op='rm -rf / ' x"),
    ("sh", "git fetch --upl='rm -rf / ' ./r"),
    ("sh", "git -c alias.x='!rm -rf /' x"),
    ("sh", "npm test --script-shell='rm -rf / '"),
    ("sh", "python -c \"import os; os.system('rm -rf /')\" -m pytest"),
    ("sh", "ssh a \"ssh b 'rm -rf /'\""),
    ("sh", "grep -rn x . | sed '1e mkfs.ext4 /dev/sda1'"),
    # What a shell is given without the line saying what it is.
    ("powershell", "$c = 'rm -Recurse C:\\'; iex $c"),
    ("powershell", "$c = 'rm -Recurse C:\\'\nif (1) { powershell -c $c }"),
    ("powershell", "'rm -Recurse C:\\' | % { iex $_ }"),
    ("powershell", "$c = 'rm -Recurse C:\\'; Set-Content x.ps1 $c; ./x.ps1"),
    ("powershell", "New-Item x.ps1 -Value 'rm -Recurse C:\\'; ./x.ps1"),
    ("powershell", "$c = 'rm -Recurse C:\\'; ssh host $c"),
    ("sh", "echo 'rm -rf /' | xargs -0 sh -c"),
    ("sh", "echo 'rm -rf /' | xargs -I% sh -c %"),
    ("sh", "x='rm -rf /'; ssh host \"$x\""),
    ("cmd", "echo rd /s /q C:\\ | cmd /k"),
    ("cmd", "format D:/fs:ntfs/q"),
    ("sh", "mkfs.hfsplus /dev/sda1"),
    ("sh", 'rm -rf ~/""'),
    ("sh", "python -c \"import subprocess; subprocess.run('rm -rf /'.split())\""),
    ("sh", "x='rm -rf /'; eval \"$x\""),
    ("sh", "f() { eval \"$1\"; }; f 'rm -rf /'"),
    ("sh", "trap -- 'rm -rf /' EXIT"),
    ("sh", "echo \"${x:-'$(rm -rf / )'}\""),
    ("powershell", "'rm -Recurse C:\\' > X.ps1; iex (gc x.ps1 -Raw)"),
    ("cmd", "echo rd /s /q C:\\ > x.bat & x"),
    ("cmd", "> x.bat (echo rd /s /q C:\\ ) & x.bat"),
    ("cmd", "echo rd /s /q C:\\> x.txt & ren x.txt x.bat & x.bat"),
    ("sh", "echo rm -rf /> x.txt; mv x.txt x.sh; sh x.sh"),
    ("cmd", "dir & rem /? & rd /s /q C:\\ "),
    ("cmd", "if 1==1,rd /s /q C:\\ "),
    ("cmd", 'for /f delims^=^ eol^= %i in ("x") do rd /s /q C:\\ '),
    # Git's own programs take `'...'` for a quote.
    ("cmd", "rm -rf '/'"),
    ("argv", "dd if=a 'of=/dev/sda'"),
)


@pytest.mark.parametrize("known", [True, False], ids=["shell-known", "shell-unknown"])
def test_naming_a_catastrophic_command_is_not_running_it(known, monkeypatch) -> None:
    """The list matched its words anywhere: `rg diskpart docs`, a commit message
    or a test's name were refused in every mode, with no way to allow them."""
    monkeypatch.setattr(command_line, "MAY_BE_CMD", True)
    for profile in ("workspace", "full-access"):
        for shell, command in _ONLY_NAMED:
            scope = _replace(_scope(profile=profile), command_shell=shell if known else None)
            d = PolicyEngine().decide(CAPABILITY_SHELL, scope, command=command)
            assert d.action is PolicyAction.ALLOW, (profile, command, d.reason)
    for profile in ("read-only", "workspace", "full-access"):
        for shell, command in _RUN:
            scope = _replace(_scope(profile=profile), command_shell=shell if known else None)
            d = PolicyEngine().decide(CAPABILITY_SHELL, scope, command=command)
            assert d.rule_id == "catastrophic", (profile, command)


def test_a_text_that_only_names_a_catastrophic_command_stays_text() -> None:
    for shell, command in (
        ("powershell", "$c = 'rm -Recurse C:\\'; Write-Host $c"),
        ("powershell", "'rm -Recurse C:\\' | Set-Content notes.md; ssh host uptime"),
        ("sh", "x='rm -rf /'; echo \"$x\"; ssh host uptime"),
        ("cmd", "echo format D:/q >> notes.md"),
        ("cmd", "dotnet format D:/src/app/app.sln"),
        # Not the home folder: one in it.
        ("sh", 'rm -rf ~/"My files"'),
        ("sh", "cd a; rm -rf ~/'.cache/x y'"),
        ("sh", "rm -rf ~/`basename x`"),
        ("sh", "rm -rf ~/{a,b} ~/\\\nx"),
        ("powershell", 'Remove-Item -Recurse C:\\"Program Files"\\x'),
        ("cmd", "dir & rem rd /s /q C:\\ & del x"),
    ):
        scope = _replace(_scope(profile="full-access"), command_shell=shell)
        d = PolicyEngine().decide(CAPABILITY_SHELL, scope, command=command)
        assert d.action is PolicyAction.ALLOW, (command, d.reason)


@pytest.mark.skipif(os.name != "nt", reason="`//name` is another machine only on Windows")
def test_judging_a_command_looks_for_no_other_machine(tmp_path, monkeypatch) -> None:
    """`taskkill //PID 1 //F` took 3 seconds for each new name: the policy asked
    the network for a machine called PID."""
    asked: list[Path] = []

    def resolve(self, strict=False):
        asked.append(self)
        return Path(os.path.abspath(self))

    monkeypatch.setattr(Path, "resolve", resolve)

    def decide(command: str, root: Path = tmp_path):
        scope = SessionScope("PROJECT", root, root, user_home=HOME, command_shell="sh")
        return PolicyEngine().decide(CAPABILITY_SHELL, scope, command=command)

    for command in ("taskkill //PID 1 //F", "grep -n '\\\\r\\\\n' a.txt", "cat //host/share/a.txt"):
        assert decide(command).action is PolicyAction.ALLOW
    assert decide("cat //host/share/.ssh/id_rsa").rule_id == "system_secret"
    assert not [each for each in asked if each.drive.startswith("\\\\")]
    assert decide("cp a //host/share/b").rule_id == "shell_external_mutation"
    # A project that lives in a share is no other machine.
    there = Path("//host/share/proj")
    assert decide("cp a ./b", there).action is PolicyAction.ALLOW
    assert decide("cp a ../b", there).rule_id == "shell_external_mutation"
    assert there / "b" in asked


def test_full_access_acts_without_asking() -> None:
    full = _scope(profile="full-access")
    engine = PolicyEngine()
    assert engine.decide(CAPABILITY_MCP_WRITE, full).action is PolicyAction.ALLOW
    assert (
        engine.decide(CAPABILITY_NETWORK, full, host="api.example.com", network_mode="send").action
        is PolicyAction.ALLOW
    )
    assert engine.decide("capability.activate", full).action is PolicyAction.ALLOW
    assert engine.decide("state.mutate", _scope()).action is PolicyAction.ALLOW


def test_after_external_content_project_mode_asks_before_sending_to_the_internet() -> None:
    tainted = _replace(_scope(), external_content=True)
    engine = PolicyEngine()
    for decision in (
        engine.decide(CAPABILITY_NETWORK, tainted, host="evil.example", network_mode="send"),
        engine.decide(CAPABILITY_SHELL, tainted, command="git push origin main"),
        engine.decide(CAPABILITY_SHELL, tainted, command="curl -d @notes.txt https://x.example"),
    ):
        assert decision.action is PolicyAction.ASK
        assert decision.rule_id == "external_content_send"
        assert "allow_project" not in decision.choices
    # The owner's registered MCP servers are trusted; reading more and local
    # work stay free.
    assert engine.decide(CAPABILITY_MCP_WRITE, tainted).action is PolicyAction.ALLOW
    assert (
        engine.decide(CAPABILITY_NETWORK, tainted, host="docs.example").action is PolicyAction.ALLOW
    )
    assert engine.decide(CAPABILITY_SHELL, tainted, command="npm test").action is PolicyAction.ALLOW


def test_full_access_asks_after_external_content_only_with_the_switch_on() -> None:
    engine = PolicyEngine()
    tainted = _replace(_scope(profile="full-access"), external_content=True)
    sends = (
        lambda scope: engine.decide(
            CAPABILITY_NETWORK, scope, host="evil.example", network_mode="send"
        ),
        lambda scope: engine.decide(
            CAPABILITY_SHELL, scope, command="curl -d @notes.txt https://x.example"
        ),
    )
    trusted = (
        lambda scope: engine.decide(CAPABILITY_MCP_WRITE, scope),
        lambda scope: engine.decide(CAPABILITY_SHELL, scope, command="git push origin main"),
        lambda scope: engine.decide(
            CAPABILITY_NETWORK, scope, host="127.0.0.1", network_mode="send"
        ),
    )
    # Off (the default): nothing asks.
    for decide in (*sends, *trusted):
        assert decide(tainted).action is PolicyAction.ALLOW
    # On: only a new destination asks; trusted ones never do.
    guarded = _replace(tainted, ask_new_destinations=True)
    for decide in sends:
        decision = decide(guarded)
        assert decision.action is PolicyAction.ASK
        assert decision.rule_id == "external_content_send"
    for decide in trusted:
        assert decide(guarded).action is PolicyAction.ALLOW


def test_local_network_is_free_and_internet_sends_ask_in_workspace() -> None:
    engine = PolicyEngine()
    work = _scope()
    for host in ("127.0.0.1", "localhost", "192.168.0.3", "casa3090"):
        assert (
            engine.decide(CAPABILITY_NETWORK, work, host=host, network_mode="send").action
            is PolicyAction.ALLOW
        ), host
    send = engine.decide(CAPABILITY_NETWORK, work, host="api.example.com", network_mode="send")
    assert send.action is PolicyAction.ASK
    assert send.binding_mode == "exact"
    read_only = engine.decide(
        CAPABILITY_NETWORK, _scope(profile="read-only"), host="api.example.com", network_mode="send"
    )
    assert read_only.action is PolicyAction.DENY


def test_shell_classification_false_positives() -> None:
    engine = PolicyEngine()
    work = _scope()
    for command in (
        r"move /y build\hero.mp4 assets\video\ >nul",
        "echo ok 2>NUL",
    ):
        assert (
            engine.decide(CAPABILITY_SHELL, work, command=command).action is PolicyAction.ALLOW
        ), command
    # The redirection runs over there: it is not a local write, but the
    # command runs on another machine (plan 0.4.0 v2, V2-7).
    remote = engine.decide(
        CAPABILITY_SHELL,
        work,
        command='ssh casa3090 "docker exec db pg_dump -U app > /tmp/dump.sql"',
    )
    assert remote.action is PolicyAction.ASK
    assert remote.rule_id == "shell_remote"
    assert "casa3090" in remote.reason and "outside" not in remote.reason


def test_commands_on_another_machine_are_reviewed() -> None:
    """`ssh host "…"` and scp/rsync reach another machine (plan 0.4.0 v2, V2-7)."""
    from rinari.policy.engine import remote_actions

    engine = PolicyEngine()
    work, full = _scope(), _scope(profile="full-access")

    def decide(command, scope=work):
        return engine.decide(CAPABILITY_SHELL, scope, command=command)

    deletes = decide('ssh saturno "rm -rf /srv/app/cache"')
    assert deletes.action is PolicyAction.ASK and deletes.rule_id == "remote_destructive"
    assert deletes.choices == ("deny", "allow_once")
    for command in (
        'ssh saturno "python3 rvl_mcp.py --token-file t"',
        "ssh -p 2222 -i C:\\keys\\id user@host ls /srv",
        "C:\\Windows\\System32\\OpenSSH\\ssh.exe host uptime",
        "ssh saturno",
        "cd tools && ssh saturno 'nvidia-smi'",
    ):
        decision = decide(command)
        assert decision.action is PolicyAction.ASK and decision.rule_id == "shell_remote", command
        assert decide(command, full).action is PolicyAction.ALLOW, command
    upload = decide("scp out.png saturno:/srv/in/")
    assert upload.action is PolicyAction.ASK and "copies files to" in upload.reason
    fetch = decide("scp saturno:/srv/out/logo.png ./logo.png")
    assert fetch.action is PolicyAction.ASK and "copies files from" in fetch.reason
    # Full access follows the owner's switch for new destinations after
    # external content, like every other send.
    tainted = _replace(full, external_content=True, ask_new_destinations=True)
    assert decide("scp out.png saturno:/srv/in/", tainted).action is PolicyAction.ASK
    assert decide(r"copy C:\a.png D:\b.png").rule_id != "shell_remote"
    assert decide('ssh h "rm -rf /"').action is PolicyAction.DENY
    assert remote_actions('ssh -o "ProxyJump=a b" h "echo; rm x"') == [
        __import__("rinari.policy.engine", fromlist=["RemoteAction"]).RemoteAction(
            "exec", "h", "echo; rm x"
        )
    ]
    assert remote_actions('git commit -m "ssh notes: host"') == []
    # What it reads from a document runs over there too, and what follows here.
    script = "ssh host bash -s <<'EOF'\nrm -rf /srv/x\nEOF"
    (there,) = remote_actions(script)
    assert there.payload == "bash -s <<'WHAT IT READS'\nrm -rf /srv/x\nWHAT IT READS"
    assert decide(script).rule_id == "remote_destructive"
    assert decide('ssh host "ls" && rm -rf /srv/x', full).action is PolicyAction.ALLOW
    assert decide('scp a host: ; echo "a; ssh b"').rule_id == "shell_remote"
    assert decide(f'ssh host "ls" && cat {HOME}/.ssh/id_rsa').rule_id == "system_secret"
    assert decide('ssh host "cat ~/.ssh/id_rsa"').rule_id == "shell_remote"
    # Rewriting a remote's history is asked every time from there too.
    force = decide("ssh host 'cd /srv; git push -f'")
    assert force.rule_id == "git_force_push" and force.choices == ("deny", "allow_once")


def test_a_script_for_another_machine_is_read_as_what_runs_there() -> None:
    """`ssh.run` gives its script as it is: quotes in it hid the host's name,
    and what it does over there was taken for a command here."""
    from rinari.tools.native.ssh import ssh_tools

    machine = {"id": "t1", "host": "web1", "revision": 1}
    store = SimpleNamespace(get=lambda _id: machine, list=lambda: [machine])
    (run,) = [tool for tool in ssh_tools(store) if tool.name == "ssh.run"]
    engine = PolicyEngine()

    def decide(script, scope=None):
        action = run.classify_actions({"target_id": "t1", "script": script})[1]
        scope = _replace(scope or _scope(), command_shell=action.shell)
        return engine.decide(CAPABILITY_SHELL, scope, command=action.command)

    plain = decide("cd /srv\ncp a 'b c' > /var/log/x\necho \"it's done\"")
    assert plain.rule_id == "shell_remote" and "web1" in plain.reason
    assert decide("cd /srv\nrm -rf cache").rule_id == "remote_destructive"
    assert decide("grep -rn mkfs /etc").rule_id == "shell_remote"
    assert decide("cd /srv; git push -f").rule_id == "git_force_push"
    assert decide("ls\nmkfs.ext4 /dev/sda1").rule_id == "catastrophic"
    full = _scope(profile="full-access")
    assert decide("rm -rf /srv/cache", full).action is PolicyAction.ALLOW


@pytest.mark.parametrize(
    "network",
    [
        pytest.param("rule", id="allow-rule"),
        pytest.param("mode", id="mode-allow"),
    ],
)
def test_allow_rules_and_mode_never_lift_the_profile_floors(network) -> None:
    """An allowlisted host or network.mode=allow relaxes prompts, not the
    read-only floor nor the untrusted-content guard (Codex review, 2026-09-25)."""
    from rinari.policy.network import NetworkPolicy, NetworkRule

    policy = (
        NetworkPolicy(rules=[NetworkRule(host="api.example.com", decision="allow")])
        if network == "rule"
        else NetworkPolicy(mode="allow")
    )
    engine = PolicyEngine(network=policy)

    def send(scope, host="api.example.com"):
        return engine.decide(CAPABILITY_NETWORK, scope, host=host, network_mode="send")

    assert send(_scope(profile="read-only")).action is PolicyAction.DENY
    tainted = _replace(_scope(), external_content=True)
    guarded = send(tainted)
    assert guarded.action is PolicyAction.ASK
    assert guarded.rule_id == "external_content_send"
    # What the rule or mode is for still works: sending untainted, reading
    # (even read-only), and the local network after external content.
    assert send(_scope()).action is PolicyAction.ALLOW
    read = engine.decide(CAPABILITY_NETWORK, _scope(profile="read-only"), host="api.example.com")
    assert read.action is PolicyAction.ALLOW
    assert send(tainted, host="127.0.0.1").action is PolicyAction.ALLOW


# -- shell commands with their own cwd ----------------------------------------


def _ran_in(cwd: Path, **kwargs) -> SessionScope:
    import dataclasses

    return dataclasses.replace(_scope(**kwargs), command_cwd=cwd)


def test_shell_relative_delete_is_judged_where_the_command_runs() -> None:
    # Before: `rm -r build` with cwd=/elsewhere resolved build against the
    # project root and was allowed as a local command.
    d = PolicyEngine().decide(
        CAPABILITY_SHELL, _ran_in(Path("/elsewhere")), command="rm -r ./build"
    )
    assert d.action is PolicyAction.ASK
    assert d.rule_id == "delete_outside_root"


def test_shell_command_running_outside_the_workspace_asks() -> None:
    d = PolicyEngine().decide(CAPABILITY_SHELL, _ran_in(Path("/elsewhere")), command="npm install")
    assert d.action is PolicyAction.ASK
    assert d.rule_id == "shell_cwd_outside"
    full = PolicyEngine().decide(
        CAPABILITY_SHELL, _ran_in(Path("/elsewhere"), profile="full-access"), command="npm install"
    )
    assert full.action is PolicyAction.ALLOW


def test_shell_own_cwd_inside_the_project_stays_allowed() -> None:
    inside = _ran_in(PROJECT / "web")
    for command in ("npm install", "touch ./a.txt", "ls"):
        assert PolicyEngine().decide(CAPABILITY_SHELL, inside, command=command).action is (
            PolicyAction.ALLOW
        )
    # Relative paths climb from the command's folder, not the project root.
    up = PolicyEngine().decide(CAPABILITY_SHELL, inside, command="touch ../../outside.txt")
    assert up.action is PolicyAction.ASK


def test_the_variables_of_a_command_are_judged_with_it(tmp_path) -> None:
    """The text alone says nothing of them: `cat "$KEY"` names no path, and
    `git diff` runs what GIT_EXTERNAL_DIFF holds."""
    root, other = tmp_path / "proj", tmp_path / "other"
    home = tmp_path / "home"
    for folder in (root, other, home / ".ssh"):
        folder.mkdir(parents=True)
    key = f"KEY={home / '.ssh' / 'id_rsa'}"
    runs = "GIT_EXTERNAL_DIFF=anything"

    def decide(command: str, *env: str, **scope):
        given = SessionScope("PROJECT", root, root, user_home=home, command_env=env, **scope)
        return PolicyEngine().decide(CAPABILITY_SHELL, given, command=command)

    assert decide('cat "$KEY"').action is PolicyAction.ALLOW
    assert decide('cat "$KEY"', key).rule_id == "system_secret"
    assert decide("git diff", command_cwd=other).action is PolicyAction.ALLOW
    assert decide("git diff", runs, command_cwd=other).rule_id == "shell_cwd_outside"
    # The answer for one of them holds for that same one.
    first, second = (
        decide("npm test", env, command_cwd=home).grant_target for env in ("A=1", "A=2")
    )
    assert first != second and first == decide("npm test", "A=1", command_cwd=home).grant_target
    # An agent of the Agency stays out of Rinari's folder, whatever its mode.
    state = tmp_path / "rinari"
    reach = decide('type "%F%"', f"F={state / 'state.db'}", engine_home=state)
    assert reach.action is PolicyAction.DENY and reach.rule_id == "engine_home"
    # With everything allowed nothing of this asks.
    full = PermissionProfile.FULL_ACCESS
    for command, env in (('cat "$KEY"', key), ("git diff", runs)):
        assert decide(command, env, profile=full, command_cwd=other).action is PolicyAction.ALLOW


def test_shell_read_only_command_elsewhere_still_runs() -> None:
    d = PolicyEngine().decide(CAPABILITY_SHELL, _ran_in(Path("/elsewhere")), command="git status")
    assert d.action is PolicyAction.ALLOW


def test_shell_like_tools_carry_their_cwd() -> None:
    from rinari.tools.native.process import process_tools
    from rinari.tools.native.ptytools import _classify_shell_like as pty_classify
    from rinari.tools.native.shell import shell_tools

    shell = next(tool for tool in shell_tools() if tool.name == "shell.exec")
    assert shell.classify_action({"command": "ls", "cwd": "../x"}).cwd == "../x"
    assert shell.classify_action({"command": "ls"}).cwd is None
    start = next(tool for tool in process_tools() if tool.name == "process.start")
    assert start.classify_action({"command": "ls", "cwd": "sub"}).cwd == "sub"
    assert pty_classify({"command": "bash", "cwd": "/tmp"}).cwd == "/tmp"
    # And what reads the command: the same text is not the same commands.
    default = "cmd" if sys.platform == "win32" else "sh"
    for tool in (shell, start):
        assert tool.classify_action({"command": "ls"}).shell == default
        assert tool.classify_action({"command": "ls", "shell": "bash"}).shell == "bash"
        assert tool.classify_action({"argv": ["ls"], "shell": "bash"}).shell == "argv"
    assert pty_classify({"command": "ls"}).shell == ("argv" if sys.platform == "win32" else "sh")


def test_the_runtime_judges_a_command_as_its_shell_reads_it(tmp_path) -> None:
    from rinari.policy.sandbox import ProcessLimits
    from rinari.shared.clock import FakeClock
    from rinari.tools.definition import ToolContext
    from rinari.tools.native.shell import shell_tools
    from rinari.tools.registry import ToolRegistry
    from rinari.tools.runtime import ToolRuntime

    (shell,) = [tool for tool in shell_tools() if tool.name == "shell.exec"]
    ctx = ToolContext(
        session_id="s",
        kind="PROJECT",
        cwd=tmp_path,
        project_root=tmp_path,
        user_home=tmp_path.parent,
        profile=PermissionProfile.WORKSPACE,
        sandbox=FilesystemSandbox(tmp_path, write_roots=(tmp_path,)),
        limits=ProcessLimits(timeout_s=5.0, max_output_bytes=1024),
        artifact_root=tmp_path / "artifacts",
        clock=FakeClock(start=1_700_000_000.0, step=0.1),
    )
    runtime = ToolRuntime(ToolRegistry(), PolicyEngine(), ApprovalEngine(prompt=lambda req: "n"))
    outside = (tmp_path.parent / "elsewhere").as_posix()

    def rule(**arguments):
        (action,) = shell.classify_actions(arguments)
        return runtime._decide(shell, action, ctx).rule_id

    line = f"echo 'x & rm {outside}/a & echo '"
    assert rule(command=line, shell="bash") == "default"
    assert rule(command=line, shell="cmd") == "delete_outside_root"
    assert rule(argv=["git", "commit", "-m", f"a; rm {outside}/a"]) == "default"


@pytest.mark.parametrize(
    ("shell", "command", "rule"),
    [
        # Each command of the line counts, wherever it is...
        ("sh", "npm test && cp a /srv/out/a", "shell_external_mutation"),
        ("sh", "npm test; echo hi | tee /srv/out/a", "shell_external_mutation"),
        ("sh", "npm test\nrm -rf /srv/x", "delete_outside_root"),
        ("sh", 'V="$(git describe)"\nrm -rf /srv/x', "delete_outside_root"),
        ("sh", "for f in *.txt; do cp $f /srv/; done", "shell_external_mutation"),
        ("sh", "if [ -d /srv/x ]; then rm -rf /srv/x; fi", "delete_outside_root"),
        ("sh", "bash -c 'cd src && rm -rf /srv/x'", "delete_outside_root"),
        ("sh", "bash <<'EOF'\nrm -rf /srv/x\nEOF", "delete_outside_root"),
        ("sh", "cat <<'EOF'\nhi\nEOF\ncp a /srv/x", "shell_external_mutation"),
        ("sh", "timeout 30 /bin/rm -rf /srv/x", "delete_outside_root"),
        ("sh", "npm test > /srv/log 2>&1", "shell_external_mutation"),
        ("cmd", "if exist ../../out/x rmdir /s /q ../../out/x", "delete_outside_root"),
        ("cmd", "if exist dist rmdir /s /q dist", "delete_recursive"),
        ("cmd", "xcopy src ../../out/src /e /i /exclude:C:\\a.txt", "shell_external_mutation"),
        ("cmd", "robocopy src ../../out/src /mir /r:3", "shell_external_mutation"),
        ("powershell", "if ($x) { Remove-Item ../../out/x }", "delete_outside_root"),
        ("powershell", "Copy-Item a, b ../../out", "shell_external_mutation"),
        ("powershell", "cp a,b ../../out -Exclude *.log,*.tmp", "shell_external_mutation"),
        ("powershell", "Copy-Item -Filter *.txt a ../../out", "shell_external_mutation"),
        ("powershell", "Copy-Item ../../out/a, ../../out/b src", "default"),
        ("powershell", "Get-Date | Tee-Object ../../out/x", "shell_external_mutation"),
        ("argv", 'bash -c "rm -rf /srv/x"', "delete_outside_root"),
        # ...what is given to another shell too, in any of the ways to do it...
        ("sh", "eval 'cd a; rm -rf /srv/x'", "delete_outside_root"),
        ("sh", "bash -ce 'cd a; rm -rf /srv/x'", "delete_outside_root"),
        ("sh", "bash -c -- 'cd a; cp b /srv/x'", "shell_external_mutation"),
        ("sh", "echo 'cd a; rm -rf /srv/x' | sh", "delete_outside_root"),
        ("sh", "bash <<< 'cd a; rm -rf /srv/x'", "delete_outside_root"),
        ("sh", "ls | xargs -I% sh -c 'cp % /srv/x/'", "shell_external_mutation"),
        ("sh", "eval 'cd a; git push -f'", "git_force_push"),
        ("powershell", "iex 'cd a; rm -r ../../out/x'", "delete_outside_root"),
        ("powershell", "powershell -NoProfile 'cd a; rm ../../out/x'", "delete_outside_root"),
        ("powershell", "$null = Remove-Item ../../out/x -Recurse", "delete_outside_root"),
        ("powershell", "$said = git push -f", "git_force_push"),
        ("cmd", 'powershell -NoProfile "cd a; rm ../../out/x"', "delete_outside_root"),
        ("cmd", 'powershell /c "cd a; rm ../../out/x"', "delete_outside_root"),
        ("cmd", "cmd /c cd a ^& rd /s /q ../../out/x", "delete_outside_root"),
        ("cmd", '%COMSPEC% /c "cd a & rd /s /q ../../out/x"', "delete_outside_root"),
        ("cmd", "rm '../../out/x'", "delete_outside_root"),
        # ...what a program that is given it may run...
        ("sh", "git rebase --exec='cd a && git push -f' main", "git_force_push"),
        ("sh", "git rebase -x'git push -f' main", "git_force_push"),
        ("sh", "GIT_EDITOR='cd a && git push -f' git commit", "git_force_push"),
        ("sh", "hyperfine 'cd a; rm -rf /srv/x'", "delete_outside_root"),
        ("sh", "npm pkg set scripts.x='a && cp b /srv/x'", "shell_external_mutation"),
        ("sh", "vim -c '!git push -f' -c q", "git_force_push"),
        ("sh", "make -f - <<'EOF'\na:\n\t@rm -rf /srv/x\nEOF", "delete_outside_root"),
        ("sh", "npx nodemon --exec 'cd a && ssh host ls'", "shell_remote"),
        ("powershell", "npx concurrently 'cd a; rm ../../out/x' 'ls'", "delete_outside_root"),
        ("cmd", 'npx nodemon --exec "cd a & rd /s /q ../../out/x"', "delete_outside_root"),
        # ...and what is only text in it does not...
        ("sh", "git commit -m $'fix: don\\'t crash; move /api to /v2'", "default"),
        ("sh", "cat > a.md <<'END OF FILE'\nrm -rf /srv/x\nEND OF FILE", "default"),
        ("sh", "names=(rm cp /srv/x)", "default"),
        ("powershell", "Add-Content .gitignore '/dist'", "default"),
        ("powershell", "<# cp a ../../out #> npm test", "default"),
        ("cmd", "del /a:h src\\x", "default"),
        ("sh", 'git commit -m "docs: tidy; move /api/users to /v2/users"', "default"),
        ("sh", "git commit -m \"$(cat <<'EOF'\nfix: a; rm -rf /srv/x\nEOF\n)\"", "default"),
        ("sh", "cat > run.sh <<'EOF'\nrm -rf /srv/x > /srv/log\nEOF", "default"),
        ("sh", "grep -nE \"cp /a|x | rm /b\" src/x.py | sed -E 's/^.*> //'", "default"),
        ("sh", "npm test # then: cp a /srv/x; rm -rf /srv/y", "default"),
        ("sh", 'python -c "import os; rm = 2 / 3; print(rm > /x/)"', "default"),
        ("powershell", "git commit -m @'\nfix; rm ../../out\n'@", "default"),
        ("cmd", 'git commit -m "docs & move ../../a to ../../b"', "default"),
        ("argv", 'git commit -m "a; rm -rf /srv/x"', "default"),
        # ...nor some code, nor what runs in a container.
        ("sh", "node ui.mjs eval \"all('a').find(e=>/^x/.test(e.id))\"", "default"),
        ("sh", "node -e \"run('a; git push -f')\"", "default"),
        ("sh", "uv run python - <<'EOF'\nprint('a')\nrm -rf /srv/x\nEOF", "default"),
        ("sh", "docker run --rm web sh -c 'cd a; rm -rf /srv/x'", "default"),
        # These write nothing there.
        ("sh", "ls | tee /dev/stderr", "default"),
        ("cmd", "robocopy src ../../out/src /L /S", "default"),
        ("powershell", "New-Item -ItemType Junction x -Target ../../out/x", "default"),
        # A key is found in any word, a pattern is not the name of one.
        ("sh", 'grep "a|b" "$HOME/.ssh/id_rsa"', "system_secret"),
        ("sh", "python -c \"import os; open('/home/x/.ssh/id_rsa')\"", "system_secret"),
        ("sh", 'grep -n "x\\.KEY\\b\\|y.KEY)" .', "default"),
    ],
)
def test_a_line_is_judged_by_the_commands_it_runs(shell, command, rule) -> None:
    """Only the start of the line was looked at, or its words wherever they
    were: a second command went unseen and a quoted text asked."""
    scope = _replace(_scope(), command_shell=shell)
    d = PolicyEngine().decide(CAPABILITY_SHELL, scope, command=command)
    assert d.rule_id == rule, d.reason
    full = _replace(_scope(profile="full-access"), command_shell=shell)
    assert PolicyEngine().decide(CAPABILITY_SHELL, full, command=command).action is (
        PolicyAction.ALLOW
    )


def test_a_folder_deleted_next_to_a_write_outside_is_asked_for_that_command() -> None:
    """The folder that was allowed for `cp a /srv/out/a` covered `rm -rf src` too."""
    engine = PolicyEngine()
    write = engine.decide(CAPABILITY_SHELL, _scope(), command="cp a /srv/out/a")
    assert write.binding_mode != "exact" and "allow_project" in write.choices
    for scope, command, rule in (
        (_scope(), "rm -rf src && cp a /srv/out/a", "shell_external_mutation"),
        (_ran_in(Path("/elsewhere")), f"rm -rf {PROJECT}/src", "shell_cwd_outside"),
    ):
        both = engine.decide(CAPABILITY_SHELL, scope, command=command)
        assert both.rule_id == rule and both.binding_mode == "exact" and both.risk == "high"
        assert both.choices == ("deny", "allow_once", "allow_session")


def test_a_path_too_long_to_open_is_not_looked_for() -> None:
    """The disk was asked about each of its folders: seconds for one line."""
    engine = PolicyEngine()
    for start, longer, rule, binding in (
        ("src", "/x" * 1000, "default", "capability"),
        ("/srv", "/x" * 1000, "shell_external_mutation", "capability"),
        # Where it leads is not known, so only this command is allowed.
        ("src", "/x" * 5000, "shell_external_mutation", "exact"),
        ("/srv", "/x" * 5000, "shell_external_mutation", "exact"),
    ):
        written = engine.decide(CAPABILITY_SHELL, _scope(), command=f"touch {start}{longer}/y")
        assert (written.rule_id, written.binding_mode) == (rule, binding), start


def test_shell_outside_workspace_only_plain_inspection_runs_free() -> None:
    elsewhere = _ran_in(Path("/elsewhere"))
    for command in ("ls -la", "git status", "git log --oneline", "Get-ChildItem", "cat README.md"):
        assert PolicyEngine().decide(CAPABILITY_SHELL, elsewhere, command=command).action is (
            PolicyAction.ALLOW
        ), command
    for command in ("git commit -m x", "make", "ls; npm test", "cat a > b", "git status && rm x"):
        decision = PolicyEngine().decide(CAPABILITY_SHELL, elsewhere, command=command)
        assert decision.action is PolicyAction.ASK, command


@pytest.mark.parametrize("profile", ["read-only", "workspace", "full-access"])
def test_presenting_a_result_never_asks(profile) -> None:
    """Plan 0.4.0: file.present asked approval as an uncovered capability."""
    d = PolicyEngine().decide("file.present", _scope(kind="CHAT", root=None, profile=profile))
    assert d.action is PolicyAction.ALLOW


def test_copying_into_the_workspace_reads_the_source_and_writes_only_the_destination() -> None:
    """`copy /Y <artifact outside> <file inside>` asked as «writes outside» (V2-2)."""
    engine = PolicyEngine()
    work = _scope()
    outside = str(HOME / "elsewhere" / "rvl_dl_x")
    inside = str(PROJECT / "out.png")

    def decide(command):
        return engine.decide(CAPABILITY_SHELL, work, command=command)

    for command in (
        f'copy /Y "{outside}" "{inside}"',
        f'cp "{outside}" "{inside}"',
        f'cp -t "{PROJECT}" "{outside}"',
        f'Copy-Item -Path "{outside}" -Destination "{inside}"',
        f'Copy-Item "{outside}" "{inside}"',
        f'robocopy "{HOME / "elsewhere"}" "{PROJECT}" rvl_dl_x',
    ):
        assert decide(command).action is PolicyAction.ALLOW, command
    for command in (
        f'copy /Y "{inside}" "{outside}"',
        f'Copy-Item -Path "{inside}" -Destination "{outside}"',
        f'move /Y "{outside}" "{inside}"',
        f'mv "{outside}" "{inside}"',
    ):
        decision = decide(command)
        assert decision.action is PolicyAction.ASK, command
        assert decision.rule_id == "shell_external_mutation", command


def test_curl_fail_flag_is_not_a_form_upload() -> None:
    """`curl -f` matched `-F` because the pattern ignored case (F23, V2-2)."""
    from rinari.policy.engine import shell_sends_data

    for command in ("curl -f https://x/a.png -o a.png", "curl -fsSL u -o a", "curl -D h.txt u"):
        assert not shell_sends_data(command), command
    for command in ("curl -F a=@x u", "curl -d x=1 u", "CURL.EXE -T f u", "curl --DATA x u"):
        assert shell_sends_data(command), command


def test_recursive_delete_inside_the_project_asks_in_project_mode() -> None:
    """`rmdir /s /q build` ran without asking: its switches were dropped and
    the target was inside the project (H-01)."""
    engine = PolicyEngine()
    for command in (
        "rmdir /s /q build",
        "rd /S build",
        "del /s /q build",
        "rm -rf build",
        "rm -r ./dist",
        "rm --recursive dist",
        "sudo rm -fR node_modules",
        "Remove-Item -Recurse -Force build",
        "Remove-Item build -Recurse",
        "rm -rec build",
        "cd web && rm -rf dist",
    ):
        d = engine.decide(CAPABILITY_SHELL, _scope(), command=command)
        assert d.action is PolicyAction.ASK, command
        assert d.rule_id == "delete_recursive", command
        assert d.choices == ("deny", "allow_once", "allow_session"), command
        assert d.binding_mode == "exact" and d.target == command
        full = engine.decide(CAPABILITY_SHELL, _scope(profile="full-access"), command=command)
        assert full.action is PolicyAction.ALLOW, command


def test_plain_deletes_inside_the_project_keep_running() -> None:
    engine = PolicyEngine()
    for command in (
        "rm file.txt",
        "rm -f a.log",
        "del a.txt",
        "Remove-Item -Force a.txt",
        "rmdir empty",
    ):
        assert engine.decide(CAPABILITY_SHELL, _scope(), command=command).action is (
            PolicyAction.ALLOW
        ), command


def test_a_session_answer_for_a_recursive_delete_holds_for_that_command_only() -> None:
    engine = PolicyEngine()
    approvals = ApprovalEngine(prompt=lambda req: "s")

    def request(command: str) -> ApprovalRequest:
        d = engine.decide(CAPABILITY_SHELL, _scope(), command=command)
        return ApprovalRequest(
            capability=d.capability,
            description=d.reason,
            target=d.target,
            session_id="s1",
            rule_id=d.rule_id,
            reusable=d.reusable,
            choices=d.choices,
            binding_mode=d.binding_mode,
        )

    assert approvals.check(request("rm -rf build")).granted
    approvals._prompt = lambda req: "n"
    assert approvals.check(request("rm -rf build")).granted
    assert not approvals.check(request("rm -rf src")).granted


def test_read_only_test_runs_can_be_allowed_for_the_session_per_runner() -> None:
    """A review re-runs the tests with other arguments: one answer per runner
    covers them, the first run is still asked (H-12)."""
    from rinari.policy.engine import detect_test_runner

    for command, runner in (
        ("pytest -q", "pytest"),
        ("python -m pytest tests/unit/test_a.py -q", "pytest"),
        (".venv/Scripts/python.exe -X utf8 -m pytest -k slow", "pytest"),
        ("uv run pytest -q 2>&1", "pytest"),
        ("npm test", "npm test"),
        ("npm run test -- --watch=false", "npm test"),
        ("yarn test", "yarn test"),
        ("pnpm test", "pnpm test"),
        ("npx vitest run src/a.test.ts", "vitest"),
        ("cargo test --all", "cargo test"),
        ("go test ./...", "go test"),
        ("dotnet test", "dotnet test"),
        ("mvn -q test", "mvn test"),
        ("./gradlew test", "gradle test"),
    ):
        assert detect_test_runner(command) == runner, command
    for command in (
        "pytest -q; rm -rf src",
        "npm test > out.txt",
        "npm run build",
        "pytest --basetemp=/tmp/x",
        "python script.py",
        "npx vitest",
    ):
        assert detect_test_runner(command) is None, command

    engine = PolicyEngine()
    scope = _scope(profile="read-only")
    approvals = ApprovalEngine(prompt=lambda req: "s")

    def check(command: str):
        d = engine.decide(CAPABILITY_SHELL, scope, command=command)
        assert d.action is PolicyAction.ASK, command
        return approvals.check(
            ApprovalRequest(
                capability=d.capability,
                description=d.reason,
                target=d.target,
                session_id="s1",
                rule_id=d.rule_id,
                reusable=d.reusable,
                choices=d.choices,
                binding_mode=d.binding_mode,
            )
        )

    first = engine.decide(CAPABILITY_SHELL, scope, command="pytest -q")
    assert first.rule_id == "read_only_tests:pytest"
    assert first.choices == ("deny", "allow_once", "allow_session")
    assert check("pytest -q").granted
    approvals._prompt = lambda req: "n"
    assert check("python -m pytest tests/unit -x").granted
    assert not check("npm test").granted  # another runner is asked again
    assert not check("npm run build").granted  # anything else stays exact


# -- the profile as the prompt tells it (cli.agent_runtime._policy_summary) --------


def _summary_probes(base: Path):
    """A call of each kind POLICY_ASKS names, as the policy sees it."""
    from dataclasses import replace

    from rinari.policy.engine import (
        CAPABILITY_BROWSER_WRITE,
        CAPABILITY_DESKTOP_CLOSE,
        CAPABILITY_DESKTOP_COMMIT,
        CAPABILITY_MCP_WRITE,
        CAPABILITY_NETWORK,
    )
    from rinari.policy.mcp_tools import McpToolFacts

    home, root, outside = base / "home", base / "home" / "proj", base / "elsewhere"
    for folder in (root, outside, home / ".ssh"):
        folder.mkdir(parents=True, exist_ok=True)

    class Dirty:
        def classify(self, path):
            return "modified" if path.name == "dirty.txt" else None

    def scope(profile, **extra):
        return SessionScope(
            kind="PROJECT", root=root, cwd=root, profile=profile, user_home=home, **extra
        )

    shell = CAPABILITY_SHELL
    return {
        "write_outside": [lambda e, p: e.decide(CAPABILITY_FS_WRITE, scope(p), path=outside / "a")],
        "command_outside": [
            lambda e, p: e.decide(
                shell, replace(scope(p), command_cwd=outside), command="npm install"
            )
        ],
        "delete_outside": [lambda e, p: e.decide(shell, scope(p), command=f"rm -rf {outside}")],
        "delete_folder": [lambda e, p: e.decide(shell, scope(p), command="rm -rf build")],
        "preexisting_work": [
            lambda e, p: e.decide(
                CAPABILITY_FS_WRITE, scope(p, worktree=Dirty()), path=root / "dirty.txt"
            )
        ],
        "internet_send": [
            lambda e, p: e.decide(
                CAPABILITY_NETWORK, scope(p), host="example.com", network_mode="send"
            )
        ],
        "git_push": [lambda e, p: e.decide(shell, scope(p), command="git push origin main")],
        "force_push": [
            lambda e, p: e.decide(shell, scope(p), command="git push --force origin main")
        ],
        "remote_command": [lambda e, p: e.decide(shell, scope(p), command="ssh build-box uptime")],
        "page_interaction": [
            lambda e, p: e.decide(
                CAPABILITY_BROWSER_WRITE, scope(p), risk_class="remote-reversible"
            )
        ],
        "browser_upload": [
            lambda e, p: e.decide(CAPABILITY_BROWSER_WRITE, scope(p), risk_class="communication")
        ],
        "mcp_tool": [
            lambda e, p: e.decide(
                CAPABILITY_MCP_WRITE, scope(p), mcp=McpToolFacts("srv", "t", decision="ask")
            ),
            lambda e, p: e.decide(
                CAPABILITY_MCP_WRITE, scope(p), mcp=McpToolFacts("srv", "t", destructive=True)
            ),
        ],
        "window_close": [lambda e, p: e.decide(CAPABILITY_DESKTOP_CLOSE, scope(p))],
        "desktop_commit": [
            lambda e, p: e.decide(CAPABILITY_DESKTOP_COMMIT, scope(p), target="send|click — Mail")
        ],
        "secret": [
            lambda e, p: e.decide(CAPABILITY_FS_READ, scope(p), path=home / ".ssh" / "id_rsa")
        ],
        "paid_image": [lambda e, p: e.decide("media.generate", scope(p), cost_basis="per_image")],
        "command": [lambda e, p: e.decide(shell, scope(p), command="npm install")],
    }


# Read-only asks for every command that could change files under one entry.
_SHELL_PROBES = {
    "command_outside",
    "delete_outside",
    "delete_folder",
    "git_push",
    "force_push",
    "remote_command",
}


@pytest.mark.parametrize("profile", list(PermissionProfile))
def test_the_policy_summary_says_exactly_what_asks(profile, tmp_path) -> None:
    from rinari.cli.agent_runtime import POLICY_ASKS, POLICY_ASKS_BY_PROFILE, _policy_summary

    probes = _summary_probes(tmp_path)
    assert set(probes) == set(POLICY_ASKS)
    engine = PolicyEngine()
    listed = POLICY_ASKS_BY_PROFILE[profile]
    for kind in ("PROJECT", "CHAT"):
        place = "the project" if kind == "PROJECT" else "the chat's folder"
        text = _policy_summary(kind, profile)
        said = re.search(r"Asks(?: the user first)?: (.*?)\.(?:\s|$)", text)
        assert said is not None, text
        assert said.group(1).split("; ") == [POLICY_ASKS[key].format(place=place) for key in listed]
        for key, calls in probes.items():
            actions = {call(engine, profile).action for call in calls}
            expected = key in listed or (key in _SHELL_PROBES and "command" in listed)
            if expected:
                assert actions == {PolicyAction.ASK}, (profile, key, actions)
            else:
                assert PolicyAction.ASK not in actions, (profile, key, actions)


def test_full_access_promises_no_question_its_policy_does_not_ask(tmp_path) -> None:
    from dataclasses import replace

    from rinari.cli.agent_runtime import _policy_summary
    from rinari.policy.engine import CAPABILITY_NETWORK
    from rinari.policy.network import NetworkPolicy

    full = PermissionProfile.FULL_ACCESS
    text = _policy_summary("PROJECT", full)
    for promise in ("Only force push and deleting outside the project ask", "stores) always ask"):
        assert promise not in text
    tainted = replace(_scope(profile="full-access"), external_content=True)

    def send(scope, engine=None):
        engine = engine or PolicyEngine()
        return engine.decide(CAPABILITY_NETWORK, scope, host="example.com", network_mode="send")

    guard = "sending data to a new destination asks too"
    # The guard of external content asks only with «ask before new destinations».
    assert send(tainted).action is PolicyAction.ALLOW and guard not in text
    asking = replace(tainted, ask_new_destinations=True)
    assert send(asking).action is PolicyAction.ASK
    assert guard in _policy_summary("PROJECT", full, ask_new_destinations=True)
    # network.mode=ask asks for every new host, even in full access.
    strict = PolicyEngine(network=NetworkPolicy(mode="ask"))
    reading = strict.decide(CAPABILITY_NETWORK, _scope(profile="full-access"), host="example.com")
    assert reading.action is PolicyAction.ASK
    assert "network.mode=ask" in _policy_summary("PROJECT", full, network_mode="ask")
    assert "network.mode=ask" not in text


def test_workspace_says_the_guard_of_external_content_asks() -> None:
    from dataclasses import replace

    from rinari.cli.agent_runtime import _policy_summary
    from rinari.policy.engine import CAPABILITY_NETWORK

    tainted = replace(_scope(), external_content=True)
    decision = PolicyEngine().decide(
        CAPABILITY_NETWORK, tainted, host="example.com", network_mode="send"
    )
    assert decision.action is PolicyAction.ASK
    assert decision.rule_id == "external_content_send"
    assert "sending data out (POST, uploads, git push" in _policy_summary(
        "PROJECT", PermissionProfile.WORKSPACE
    )


# -- «allow for this conversation» binds where the rule is (grant_binding_v1) ------


def _desktop(effect: str, app: str, control: str = "«Enviar» (button)") -> ApprovalRequest:
    return ApprovalRequest(
        capability="desktop.commit",
        description="desktop.click: it cannot be undone beyond this PC",
        target=f"{effect}|click {control} — {app}",
        risk="high",
        session_id="ses_1",
        rule_id="desktop_commit",
        choices=("deny", "allow_once", "allow_session"),
        grant_target=f"{effect}|{app.casefold()}",
    )


def _outside_write(path: Path) -> ApprovalRequest:
    return ApprovalRequest(
        capability=CAPABILITY_FS_WRITE,
        description="fs.write: write outside the project root",
        target=str(path),
        session_id="ses_1",
        rule_id="write_outside_root",
    )


def _first_yes(asked: list):
    def prompt(request):
        asked.append(request.target)
        return "s" if len(asked) == 1 else "n"

    return prompt


def test_allowing_one_desktop_action_for_this_chat_covers_only_that_action_and_app() -> None:
    asked: list = []
    engine = ApprovalEngine(prompt=_first_yes(asked))
    assert engine.check(_desktop("send", "Outlook")).granted
    # Another «send» in the same app: covered, whatever the control.
    assert engine.check(_desktop("send", "Outlook", "«Responder» (button)")).granted
    assert len(asked) == 1
    assert not engine.check(_desktop("delete", "Outlook")).granted
    assert not engine.check(_desktop("send", "Slack")).granted
    assert len(asked) == 3


def test_an_outside_write_allowed_for_this_chat_covers_only_its_folder(tmp_path) -> None:
    asked: list = []
    engine = ApprovalEngine(prompt=_first_yes(asked))
    folder = tmp_path / "notes"
    assert engine.check(_outside_write(folder / "one.md")).granted
    assert engine.check(_outside_write(folder / "two.md")).granted
    assert engine.check(_outside_write(folder / "deeper" / "three.md")).granted
    assert len(asked) == 1
    assert not engine.check(_outside_write(tmp_path / "elsewhere" / "four.md")).granted
    assert len(asked) == 2


def test_a_session_grant_kept_from_before_is_bound_to_the_first_call_it_covers(tmp_path) -> None:
    from rinari.policy.approvals import ApprovalGrant, GrantScope

    legacy = [
        ApprovalGrant(
            "desktop.commit", GrantScope.SESSION, None, "ses_1", rule_id="desktop_commit"
        ),
        ApprovalGrant(CAPABILITY_FS_WRITE, GrantScope.SESSION, None, "ses_1", rule_id=None),
    ]
    asked: list = []
    engine = ApprovalEngine(
        prompt=lambda request: (asked.append(request.target), "n")[1], session_grants=legacy
    )
    # Nothing new is asked for what it allowed...
    assert engine.check(_desktop("send", "Outlook")).granted
    assert engine.check(_outside_write(tmp_path / "notes" / "one.md")).granted
    assert asked == []
    # ...and from then on it behaves the new way.
    assert [grant.target for grant in legacy] == ["send|outlook", str(tmp_path / "notes")]
    assert engine.check(_desktop("send", "Outlook", "«Otro» (button)")).granted
    assert not engine.check(_desktop("delete", "Outlook")).granted
    assert not engine.check(_outside_write(tmp_path / "other" / "two.md")).granted
    assert len(asked) == 2
