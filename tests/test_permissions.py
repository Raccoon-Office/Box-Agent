"""Tests for box_agent.tools.permissions — capability-based permission engine."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from box_agent.config import (
    Config,
    FilesystemPermissions,
    LLMConfig,
    AgentConfig,
    MemoryPermissions,
    Officev3Config,
    Officev3Paths,
    Officev3Permissions,
    ToolsConfig,
)
from box_agent.tools.permissions import (
    FILESYSTEM_READ,
    FILESYSTEM_WRITE,
    MEMORY_OPENCLAW_IMPORT,
    CapabilityPolicy,
    PermissionDecision,
    PermissionEngine,
    expand_inline_shell_path_variables,
    extract_absolute_paths,
    extract_relative_shell_paths,
)


def test_mutating_executable_from_inline_variable_preserves_write_role(workspace):
    paths = extract_relative_shell_paths(
        'COPY=/usr/bin/cp; "$COPY" input.txt ./output.txt',
        workspace,
    )
    assert paths[str(workspace / "output.txt")] is True


# ── Fixtures ──────────────────────────────────────────────────


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "workspace"
    ws.mkdir()
    return ws


@pytest.fixture
def default_policy() -> CapabilityPolicy:
    return CapabilityPolicy()


@pytest.fixture
def engine(workspace: Path, default_policy: CapabilityPolicy) -> PermissionEngine:
    return PermissionEngine(default_policy, workspace)


# ── CapabilityPolicy ─────────────────────────────────────────


class TestCapabilityPolicy:
    def test_from_config(self):
        config = Config(
            llm=LLMConfig(api_key="test"),
            agent=AgentConfig(),
            tools=ToolsConfig(),
            officev3=Officev3Config(
                permissions=Officev3Permissions(
                    filesystem=FilesystemPermissions(scope="user_home"),
                    memory=MemoryPermissions(openclaw_import=False),
                ),
                paths=Officev3Paths(session_workspace_root="/tmp/ws"),
            ),
        )
        policy = CapabilityPolicy.from_config(config)
        assert policy.filesystem_scope == "user_home"
        assert policy.openclaw_import_enabled is False
        assert policy.session_workspace_root == "/tmp/ws"

    def test_from_config_defaults(self):
        """Default config produces session_workspace scope."""
        config = Config(
            llm=LLMConfig(api_key="test"),
            agent=AgentConfig(),
            tools=ToolsConfig(),
        )
        policy = CapabilityPolicy.from_config(config)
        assert policy.filesystem_scope == "session_workspace"
        assert policy.openclaw_import_enabled is True

    def test_with_overrides_scope(self):
        base = CapabilityPolicy(filesystem_scope="session_workspace")
        overridden = base.with_overrides({"filesystem": {"scope": "user_home"}})
        assert overridden.filesystem_scope == "user_home"
        # Original unchanged
        assert base.filesystem_scope == "session_workspace"

    def test_with_overrides_memory(self):
        base = CapabilityPolicy(openclaw_import_enabled=True)
        overridden = base.with_overrides({"memory": {"openclaw_import": False}})
        assert overridden.openclaw_import_enabled is False
        assert base.openclaw_import_enabled is True  # original unchanged

    def test_with_overrides_no_change(self):
        base = CapabilityPolicy()
        result = base.with_overrides({})
        assert result is base  # same instance returned when nothing changes

    def test_with_overrides_ignores_bad_types(self):
        base = CapabilityPolicy()
        result = base.with_overrides({"filesystem": "not_a_dict"})
        assert result is base

    def test_with_overrides_preserves_other_fields(self):
        base = CapabilityPolicy(session_workspace_root="/sws", openclaw_import_enabled=False)
        overridden = base.with_overrides({"filesystem": {"scope": "user_home"}})
        assert overridden.session_workspace_root == "/sws"
        assert overridden.openclaw_import_enabled is False

    def test_with_overrides_unknown_key_ignored(self):
        """Unknown keys in override dict are ignored, no crash."""
        base = CapabilityPolicy()
        result = base.with_overrides({"filesystem": {"scope": "user_home", "unknown_key": "x"}})
        assert result.filesystem_scope == "user_home"


# ── PermissionEngine: filesystem.read ────────────────────────


class TestFilesystemRead:
    def test_read_workspace_allowed(self, engine: PermissionEngine, workspace: Path):
        f = workspace / "data.csv"
        f.touch()
        decision = engine.check(FILESYSTEM_READ, {"path": str(f)})
        assert decision.allowed is True

    def test_read_workspace_subdir_allowed(self, engine: PermissionEngine, workspace: Path):
        d = workspace / "sub" / "dir"
        d.mkdir(parents=True)
        f = d / "file.txt"
        f.touch()
        decision = engine.check(FILESYSTEM_READ, {"path": str(f)})
        assert decision.allowed is True

    def test_read_outside_workspace_denied_with_escalation(self, engine: PermissionEngine):
        home = Path.home()
        decision = engine.check(FILESYSTEM_READ, {"path": str(home / "Desktop" / "a.txt")})
        assert decision.allowed is False
        assert decision.permission_request is not None
        # Canonical format: scope + requested_scope + path
        assert decision.permission_request["scope"] == "filesystem"
        assert decision.permission_request["requested_scope"] == "user_home"
        assert "path" in decision.permission_request

    def test_read_outside_home_denied_no_escalation(self, engine: PermissionEngine):
        decision = engine.check(FILESYSTEM_READ, {"path": "/etc/passwd"})
        assert decision.allowed is False
        assert decision.permission_request is None
        assert "outside all allowed scopes" in decision.reason

    def test_read_user_home_scope(self, workspace: Path):
        policy = CapabilityPolicy(filesystem_scope="user_home")
        eng = PermissionEngine(policy, workspace)
        home = Path.home()
        decision = eng.check(FILESYSTEM_READ, {"path": str(home / "Desktop" / "a.txt")})
        assert decision.allowed is True

    def test_read_user_home_scope_outside_home_denied(self, workspace: Path):
        policy = CapabilityPolicy(filesystem_scope="user_home")
        eng = PermissionEngine(policy, workspace)
        decision = eng.check(FILESYSTEM_READ, {"path": "/etc/passwd"})
        assert decision.allowed is False
        assert decision.permission_request is None  # implicit POSIX system paths never escalate

    def test_read_session_workspace_root(self, workspace: Path, tmp_path: Path):
        sws_root = tmp_path / "sws_root"
        sws_root.mkdir()
        policy = CapabilityPolicy(session_workspace_root=str(sws_root))
        eng = PermissionEngine(policy, workspace)
        f = sws_root / "report.pdf"
        f.touch()
        decision = eng.check(FILESYSTEM_READ, {"path": str(f)})
        assert decision.allowed is True

    def test_no_home_prefix_match_false_positive(self, workspace: Path):
        """Ensure /Users/abc is not matched by /Users/a prefix rule."""
        policy = CapabilityPolicy(filesystem_scope="user_home")
        home = Path.home()
        fake_sibling = Path(str(home) + "_other") / "file.txt"
        eng = PermissionEngine(policy, workspace)
        decision = eng.check(FILESYSTEM_READ, {"path": str(fake_sibling)})
        assert decision.allowed is False

    @pytest.mark.parametrize("inside_home", [True, False], ids=["home-escalation", "outside-home-denied"])
    def test_symlink_outside_workspace_denied(self, engine: PermissionEngine, workspace: Path, inside_home):
        """A directory symlink cannot grant access to an existing outside file."""
        import os
        engine._app_read_dirs = ()
        outside = workspace.parent / "outside"
        outside.mkdir()
        engine._home_dir = outside.resolve() if inside_home else (workspace.parent / "isolated-home").resolve()
        (outside / "passwd").write_text("private fixture", encoding="utf-8")
        target = workspace / "link_to_etc"
        try:
            os.symlink(outside, target, target_is_directory=True)
        except (OSError, PermissionError):
            pytest.skip("Cannot create symlink in this environment")
        decision = engine.check(FILESYSTEM_READ, {"path": str(target / "passwd")})
        assert decision.allowed is False
        # Explicit Windows drive paths support host directory approval even
        # outside home; POSIX paths outside home have no escalation route.
        if inside_home or os.name == "nt":
            assert decision.permission_request is not None
            assert decision.permission_request["requested_scope"] == "user_home"
            assert decision.permission_request["path"] == str(target / "passwd")
        else:
            assert decision.permission_request is None
            assert "outside all allowed scopes" in decision.reason

    def test_read_application_dir_allowed(self, engine: PermissionEngine):
        """Read-only probing of app/executable install roots is allowed."""
        decision = engine.check(
            FILESYSTEM_READ,
            {"path": "/Applications/LibreOffice.app/Contents/MacOS/soffice"},
        )
        assert decision.allowed is True

    def test_bash_read_builtin_skill_dir_allowed(
        self, engine: PermissionEngine, tmp_path: Path
    ):
        """Bash may run trusted scripts shipped inside the Box-Agent package."""
        skills_dir = tmp_path / "packaged-runtime" / "box_agent" / "skills"
        script = skills_dir / "document-skills" / "pptx" / "scripts" / "validate_outline.js"
        script.parent.mkdir(parents=True)
        script.touch()
        engine._builtin_skills_dir = skills_dir.resolve()
        engine._home_dir = (tmp_path / "fake-home").resolve()

        decision = engine.check(
            FILESYSTEM_READ,
            {"path": str(script)},
            tool_name="bash",
        )

        assert decision.allowed is True

    def test_bash_read_unrelated_application_dir_still_denied(
        self, engine: PermissionEngine
    ):
        """The Bash exception stays narrower than the generic application roots."""
        decision = engine.check(
            FILESYSTEM_READ,
            {"path": "/Applications/LibreOffice.app/Contents/MacOS/soffice"},
            tool_name="bash",
        )
        assert decision.allowed is False


# ── PermissionEngine: filesystem.write ───────────────────────


class TestFilesystemWrite:
    def test_write_workspace_allowed(self, engine: PermissionEngine, workspace: Path):
        f = workspace / "output.csv"
        decision = engine.check(FILESYSTEM_WRITE, {"path": str(f)})
        assert decision.allowed is True

    def test_write_outside_workspace_denied(self, engine: PermissionEngine):
        home = Path.home()
        decision = engine.check(FILESYSTEM_WRITE, {"path": str(home / "Documents" / "x.txt")})
        assert decision.allowed is False
        assert decision.permission_request is not None
        assert decision.permission_request["scope"] == "filesystem"
        assert decision.permission_request["requested_scope"] == "user_home"

    def test_write_nonexistent_path_resolves_parent(self, engine: PermissionEngine, workspace: Path):
        f = workspace / "new_dir" / "new_file.txt"
        decision = engine.check(FILESYSTEM_WRITE, {"path": str(f)})
        assert decision.allowed is True

    def test_write_nonexistent_outside_workspace(self, engine: PermissionEngine):
        """Non-existing path outside workspace correctly denied."""
        home = Path.home()
        new_path = home / "nonexistent_dir_xyz" / "new_file.txt"
        decision = engine.check(FILESYSTEM_WRITE, {"path": str(new_path)})
        assert decision.allowed is False
        assert decision.permission_request is not None  # under home → escalation suggested

    @pytest.mark.parametrize("temp_root", ["/tmp", "/var/tmp"])
    def test_write_os_temp_allowed(self, engine: PermissionEngine, temp_root: str):
        """Transient shell output under the OS temp root is allowed."""
        decision = engine.check(FILESYSTEM_WRITE, {"path": f"{temp_root}/box_agent_check.txt"})
        assert decision.allowed is True

    @pytest.mark.parametrize("temp_root", ["/tmp", "/var/tmp"])
    @pytest.mark.parametrize("capability", [FILESYSTEM_READ, FILESYSTEM_WRITE])
    def test_temp_prefix_does_not_allow_nested_user_files(
        self, engine: PermissionEngine, temp_root: str, capability: str,
    ):
        decision = engine.check(
            capability, {"path": f"{temp_root}/user-files/box_agent_private.txt"},
        )
        assert decision.allowed is False

    def test_write_application_dir_denied(self, engine: PermissionEngine):
        """Application install roots are probeable but not writable."""
        decision = engine.check(
            FILESYSTEM_WRITE,
            {"path": "/Applications/LibreOffice.app/Contents/MacOS/soffice"},
        )
        assert decision.allowed is False
        assert decision.permission_request is None

    def test_bash_write_builtin_skill_dir_denied(
        self, engine: PermissionEngine, tmp_path: Path
    ):
        """Trusted packaged skills are read-only even when invoked by Bash."""
        skills_dir = tmp_path / "packaged-runtime" / "box_agent" / "skills"
        script = skills_dir / "document-skills" / "pptx" / "scripts" / "validate_outline.js"
        script.parent.mkdir(parents=True)
        script.touch()
        engine._builtin_skills_dir = skills_dir.resolve()
        engine._home_dir = (tmp_path / "fake-home").resolve()

        decision = engine.check(
            FILESYSTEM_WRITE,
            {"path": str(script)},
            tool_name="bash",
        )

        assert decision.allowed is False
        assert decision.permission_request is None


# ── PermissionEngine: memory.openclaw_import ─────────────────


class TestMemoryOpenclaw:
    def test_openclaw_enabled(self, workspace: Path):
        policy = CapabilityPolicy(openclaw_import_enabled=True)
        eng = PermissionEngine(policy, workspace)
        decision = eng.check(MEMORY_OPENCLAW_IMPORT, {"source": "openclaw"})
        assert decision.allowed is True

    def test_openclaw_disabled(self, workspace: Path):
        policy = CapabilityPolicy(openclaw_import_enabled=False)
        eng = PermissionEngine(policy, workspace)
        decision = eng.check(MEMORY_OPENCLAW_IMPORT, {"source": "openclaw"})
        assert decision.allowed is False
        assert decision.permission_request is not None
        # Canonical format for memory permission_request
        assert decision.permission_request["scope"] == "memory"
        assert decision.permission_request["requested_scope"] == "openclaw_import"

    def test_unknown_capability(self, engine: PermissionEngine):
        decision = engine.check("unknown.capability", {})
        assert decision.allowed is False
        assert "Unknown capability" in decision.reason


# ── extract_absolute_paths ───────────────────────────────────


class TestExtractAbsolutePaths:
    def test_single_path(self):
        assert extract_absolute_paths("cat /etc/hosts") == ["/etc/hosts"]

    def test_multiple_paths(self):
        result = extract_absolute_paths("cp /tmp/a.txt /home/user/b.txt")
        assert "/tmp/a.txt" in result
        assert "/home/user/b.txt" in result

    def test_quoted_path(self):
        result = extract_absolute_paths('cat "/tmp/my file.txt"')
        assert "/tmp/my file.txt" in result

    def test_single_quoted_path_with_space(self):
        result = extract_absolute_paths("cat '/tmp/my file.txt'")
        assert "/tmp/my file.txt" in result

    def test_quoted_workspace_path_with_spaces_and_cjk(self):
        """Workspace paths with spaces + non-ASCII must be kept whole.

        Regression: `/Users/WorkBuddy/02 小浣熊工作区/file.txt` was being
        truncated to `/Users/WorkBuddy/02` by the whitespace-bounded char
        class in `_ABS_PATH_RE`, which then failed the workspace check.
        """
        result = extract_absolute_paths(
            'cat "/Users/WorkBuddy/02 小浣熊工作区/file.txt"'
        )
        assert "/Users/WorkBuddy/02 小浣熊工作区/file.txt" in result
        assert "/Users/WorkBuddy/02" not in result

    def test_quoted_windows_drive_letter_with_space(self):
        """`"C:\\Users\\foo bar\\file.txt"` is extracted whole."""
        result = extract_absolute_paths(
            'Get-Content "C:\\Users\\foo bar\\file.txt"'
        )
        assert "C:\\Users\\foo bar\\file.txt" in result

    def test_quoted_windows_forward_slash_drive(self):
        """`"C:/Users/foo bar/file.txt"` (forward slash) is extracted whole."""
        result = extract_absolute_paths('cat "C:/Users/foo bar/file.txt"')
        assert "C:/Users/foo bar/file.txt" in result

    def test_unquoted_windows_drive_backslash(self):
        """`type C:\\Windows\\System32\\hosts` (no quotes) is extracted.

        Without this, the permission engine would silently miss every
        unquoted Windows-drive path on Windows hosts.
        """
        result = extract_absolute_paths("type C:\\Windows\\System32\\hosts")
        assert "C:\\Windows\\System32\\hosts" in result

    def test_unquoted_windows_drive_forward_slash(self):
        """Unquoted `C:/Users/admin/secret.txt` is extracted."""
        result = extract_absolute_paths("cat C:/Users/admin/secret.txt")
        assert "C:/Users/admin/secret.txt" in result

    def test_unquoted_windows_drive_stops_at_shell_separator(self):
        """Unquoted Windows path terminates at `;`, `|`, `&`, whitespace."""
        result = extract_absolute_paths("cd C:\\tmp; ls")
        assert "C:\\tmp" in result
        assert "C:\\tmp;" not in result

    def test_cmd_switches_are_not_treated_as_absolute_paths(self):
        command = (
            'cmd.exe /d /c "rmdir \\"D:\\fly\\delete-me\\" '
            '&& if exist \\"D:\\fly\\delete-me\\" (exit /b 2)"'
        )

        result = extract_absolute_paths(command)

        assert "/d" not in result
        assert "/c" not in result
        assert "/b" not in result
        assert "D:\\fly\\delete-me\\" in result

    def test_direct_cmd_exit_switch_is_not_treated_as_absolute_path(self):
        command = (
            'rmdir "D:\\fly\\delete-me" && '
            'if exist "D:\\fly\\delete-me" '
            '(echo DELETE_FAILED & exit /b 1) else (echo DELETED)'
        )

        result = extract_absolute_paths(command)

        assert "/b" not in result
        assert result == ["D:\\fly\\delete-me"]

    def test_url_scheme_not_treated_as_windows_drive(self):
        """`https:`, `file:`, `git:` etc. (multi-char schemes) are NOT drives."""
        assert extract_absolute_paths("curl https://example.com/x.txt") == []
        assert extract_absolute_paths("open file:///etc/hosts") == []
        assert extract_absolute_paths("git clone git://host/x.git") == []

    def test_drive_letter_without_path_separator_not_extracted(self):
        """`D:00:00` (time) and `TODO:` (label) must not be parsed as drives."""
        assert extract_absolute_paths("echo D:00:00") == []
        assert extract_absolute_paths("echo TODO: fix") == []

    def test_quoted_tilde_path_with_space(self):
        home = str(Path.home())
        result = extract_absolute_paths('cat "~/Box 工作区/file.txt"')
        assert f"{home}/Box 工作区/file.txt" in result

    def test_quoted_home_var_path_with_space(self):
        home = str(Path.home())
        result = extract_absolute_paths('cat "$HOME/Box 工作区/file.txt"')
        assert f"{home}/Box 工作区/file.txt" in result

    def test_quoted_dev_null_excluded(self):
        """Even inside quotes, `/dev/null` is not a real target."""
        result = extract_absolute_paths('echo hi > "/dev/null"')
        assert "/dev/null" not in result

    def test_dev_null_excluded(self):
        result = extract_absolute_paths("command 2>/dev/null")
        assert "/dev/null" not in result

    def test_inline_absolute_path_variables_are_expanded(self):
        result = extract_absolute_paths(
            'ROOT=/tmp/deck\nASSETS="$ROOT/assets"\nmkdir -p "$ASSETS" 2>/dev/null'
        )

        assert "/tmp/deck/assets" in result
        assert "/dev/null" not in result

    def test_no_paths(self):
        assert extract_absolute_paths("ls -la") == []

    def test_relative_paths_ignored(self):
        assert extract_absolute_paths("cat ./foo.txt ../bar.txt") == []

    def test_shell_expansion_not_extracted(self):
        """~ paths are expanded to real home directory."""
        result = extract_absolute_paths("cat ~/Desktop/file.txt")
        home = str(Path.home())
        assert f"{home}/Desktop/file.txt" in result

    def test_home_var_not_extracted(self):
        """$HOME paths are expanded to real home directory."""
        result = extract_absolute_paths("cat $HOME/file.txt")
        home = str(Path.home())
        assert f"{home}/file.txt" in result

    def test_tilde_path_extracted(self):
        """ls ~/Downloads expands to home/Downloads."""
        home = str(Path.home())
        result = extract_absolute_paths("ls ~/Downloads")
        assert f"{home}/Downloads" in result

    def test_bare_tilde_extracted(self):
        """ls ~ expands to home directory."""
        home = str(Path.home())
        result = extract_absolute_paths("ls ~")
        assert home in result

    def test_home_var_path_extracted(self):
        """cat $HOME/file.txt expands to home/file.txt."""
        home = str(Path.home())
        result = extract_absolute_paths("cat $HOME/file.txt")
        assert f"{home}/file.txt" in result

    def test_bare_home_var_extracted(self):
        """echo $HOME expands to home directory."""
        home = str(Path.home())
        result = extract_absolute_paths("echo $HOME")
        assert home in result

    @pytest.mark.parametrize(
        "command",
        [
            '"${HOME}/.local/bin/douyin-open-cli" video list -h',
            '${HOME}/.local/bin/douyin-open-cli video list -h',
            '"${HOME}"/.local/bin/douyin-open-cli video list -h',
            '"$HOME"/.local/bin/douyin-open-cli video list -h',
        ],
    )
    def test_braced_and_split_quoted_home_paths_extracted_without_phantom_root(self, command):
        home = str(Path.home())
        assert extract_absolute_paths(command) == [f"{home}/.local/bin/douyin-open-cli"]

    @pytest.mark.parametrize("command", ['echo ${HOME}', 'echo "${HOME}"'])
    def test_bare_braced_home_var_extracted(self, command):
        home = str(Path.home())
        assert extract_absolute_paths(command) == [home]

    def test_inline_braced_home_variable_expansion(self):
        home = str(Path.home())
        expanded = expand_inline_shell_path_variables('OUT="${HOME}/assets"; ls "$OUT/file"')
        assert f'"{home}/assets/file"' in expanded

    def test_extract_absolute_paths_uses_subprocess_home_environment(self):
        assert extract_absolute_paths(
            'cat "${HOME}/a.txt"',
            environment={"HOME": "/custom/home"},
        ) == ["/custom/home/a.txt"]

    def test_home_prefix_does_not_match_other_home_variables(self):
        assert extract_absolute_paths("echo $HOME_DIR/a") == []

    def test_tilde_not_in_word(self):
        """file~bak should not be matched as a tilde path."""
        result = extract_absolute_paths("cat file~bak")
        home = str(Path.home())
        for p in result:
            assert not p.startswith(home)

    def test_mixed_paths(self):
        """Command with both absolute and tilde paths returns both."""
        home = str(Path.home())
        result = extract_absolute_paths("cp /etc/hosts ~/backup/hosts")
        assert "/etc/hosts" in result
        assert f"{home}/backup/hosts" in result

    def test_deduplication(self):
        """Duplicate paths are deduplicated."""
        result = extract_absolute_paths("cat /etc/hosts /etc/hosts")
        assert result.count("/etc/hosts") == 1

    def test_bare_root_dropped(self):
        """`cd /; ls` should not extract bare `/` — that was a false positive
        producing 'write to / outside all allowed scopes'."""
        result = extract_absolute_paths("cd /; ls")
        assert "/" not in result

    def test_bare_system_root_dropped(self):
        """Bare system roots like /etc, /usr, /opt are not real targets."""
        for cmd in ("cd /etc; ls", "ls /usr ", "echo /opt;"):
            result = extract_absolute_paths(cmd)
            assert "/etc" not in result
            assert "/usr" not in result
            assert "/opt" not in result

    def test_subpath_under_system_root_kept(self):
        """A real subpath under a system root is still extracted."""
        assert "/etc/hosts" in extract_absolute_paths("cat /etc/hosts")
        assert "/usr/local/bin/foo" in extract_absolute_paths(
            "cp x /usr/local/bin/foo"
        )

    def test_sed_substitution_not_extracted(self):
        """The regex bodies of `sed 's/.../.../g'` must not yield fake paths."""
        cmd = r"sed 's/(\w+)/<strong>$1<\/strong>/g' /tmp/page.html"
        result = extract_absolute_paths(cmd)
        # The real file argument is kept; the substitution body is stripped.
        assert "/tmp/page.html" in result
        for fake in result:
            assert "<" not in fake and ">" not in fake and "$" not in fake

    def test_sed_alt_delimiter_not_extracted(self):
        """`sed 's|a|b|g'` with `|` delimiter also gets stripped."""
        cmd = "sed 's|/old/path|/new/path|g' /tmp/in.txt"
        result = extract_absolute_paths(cmd)
        assert result == ["/tmp/in.txt"]

    def test_sed_hash_delimiter_not_extracted(self):
        """`sed 's#a#b#'` with `#` delimiter — bodies stripped, file kept."""
        cmd = "sed 's#/a/b#/c/d#' /tmp/in.txt"
        result = extract_absolute_paths(cmd)
        assert result == ["/tmp/in.txt"]

    def test_path_with_html_brackets_rejected(self):
        """An ad-hoc fragment like `/<strong>...</strong>/g` is not a path."""
        result = extract_absolute_paths("echo /<strong>$1</strong>/g")
        assert result == []

    def test_word_prefix_s_not_treated_as_sed(self):
        """A token ending in `s/` like `ls/foo` must not trigger the sed strip."""
        # `users/` is not a sed substitution; the real path must survive.
        result = extract_absolute_paths("ls /Users/alice/projects")
        assert result == ["/Users/alice/projects"]

    # A directory literally named `s` inside an absolute path must not be read
    # as a sed `s/A/B/` substitution (regression: `/s/<id>/scratchpad/...`
    # was mangled into `/ _ws/...` and denied as out of scope).
    _S_SEGMENT_PATH = "/private/tmp/claude-1/s/3187/scratchpad/ppt_ws/deck"

    def test_path_with_s_segment_double_quoted(self):
        cmd = f'python3 x.py "{self._S_SEGMENT_PATH}"'
        assert extract_absolute_paths(cmd) == [self._S_SEGMENT_PATH]

    def test_path_with_s_segment_single_quoted(self):
        cmd = f"python3 x.py '{self._S_SEGMENT_PATH}' --out deck.pptx"
        assert extract_absolute_paths(cmd) == [self._S_SEGMENT_PATH]

    def test_path_with_s_segment_unquoted(self):
        cmd = f"python3 x.py {self._S_SEGMENT_PATH}"
        assert extract_absolute_paths(cmd) == [self._S_SEGMENT_PATH]

    def test_path_with_s_segment_after_cd(self):
        cmd = f"cd {self._S_SEGMENT_PATH} && sn-ppt-dsl build"
        assert extract_absolute_paths(cmd) == [self._S_SEGMENT_PATH]

    def test_path_with_s_segment_next_to_sed(self):
        """sed body still stripped while a `/s/` path argument survives."""
        cmd = f"sed -i 's/foo/bar/g' {self._S_SEGMENT_PATH}/notes.md"
        assert extract_absolute_paths(cmd) == [
            f"{self._S_SEGMENT_PATH}/notes.md"
        ]

    def test_perl_substitution_not_extracted(self):
        cmd = r"perl -pe 's/\/old\/x/\/new\/y/' /tmp/in.txt"
        assert extract_absolute_paths(cmd) == ["/tmp/in.txt"]

    def test_sed_script_with_multiple_commands_not_extracted(self):
        cmd = "sed -e 's/a/b/;s#/c/d#/e/f#g' /tmp/in.txt"
        assert extract_absolute_paths(cmd) == ["/tmp/in.txt"]

    def test_sed_numeric_occurrence_flag_not_extracted(self):
        cmd = "sed 's#/etc/x#/y#2' /tmp/in.txt"
        assert extract_absolute_paths(cmd) == ["/tmp/in.txt"]

    def test_long_backslash_run_in_sed_body_stays_linear(self):
        """Ambiguous body alternation made this exponential (~1s at 32)."""
        import time

        for cmd in (
            "sed 's/" + "\\" * 34 + "a/b/2' /tmp/in.txt",
            "sed 's/" + "\\" * 34 + "a/b/g>/tmp/out' /tmp/in.txt",
        ):
            started = time.perf_counter()
            extract_absolute_paths(cmd)
            assert time.perf_counter() - started < 0.5

    def test_quoted_variable_glob_not_extracted_as_path(self):
        """`"$SRC"/slide-*.png` must not yield a phantom `/slide-*.png` path.

        The closing `"` of a `"$VAR"` (or `"${VAR}"`) is followed by `/`, but
        the slash belongs to the expanded variable — it is not a fresh
        absolute path."""
        cmd = (
            'SRC="/Users/me/data"; '
            'cp "$SRC"/slide-*.png /tmp/out/'
        )
        result = extract_absolute_paths(cmd)
        assert "/slide-*.png" not in result
        # The legit absolute paths are still extracted.
        assert "/Users/me/data" in result
        assert "/tmp/out/" in result

    def test_quoted_braced_variable_glob_not_extracted(self):
        """Same fix must cover `"${SRC}"/file.png`."""
        cmd = 'cp "${SRC}"/slide-*.png /tmp/out/'
        result = extract_absolute_paths(cmd)
        assert "/slide-*.png" not in result
        assert "/tmp/out/" in result

    def test_opening_quote_path_still_extracted(self):
        """An *opening* quote in front of an absolute path must still work."""
        result = extract_absolute_paths('cp "/Users/me/file.txt" /tmp/')
        assert "/Users/me/file.txt" in result
        assert "/tmp/" in result


# ── CapabilityPolicy.with_filesystem_overrides ───────────────


class TestFilesystemOverrides:
    def test_session_workspace_root_override(self):
        base = CapabilityPolicy(session_workspace_root="/old/root")
        new = base.with_filesystem_overrides(session_workspace_root="/new/root")
        assert new.session_workspace_root == "/new/root"
        assert base.session_workspace_root == "/old/root"  # immutable

    def test_allowed_directories_merged(self):
        base = CapabilityPolicy(allowed_directories=("/a",))
        new = base.with_filesystem_overrides(allowed_directories=["/b", "/a"])
        assert "/a" in new.allowed_directories
        assert "/b" in new.allowed_directories
        # No duplicate
        assert list(new.allowed_directories).count("/a") == 1

    def test_allowed_directories_replaced_for_session_policy(self):
        base = CapabilityPolicy(allowed_directories=("/global",))
        new = base.with_filesystem_overrides(
            allowed_directories=["/session", "/session"],
            replace_allowed_directories=True,
        )

        assert new.allowed_directories == ("/session",)
        assert base.allowed_directories == ("/global",)

    def test_no_args_returns_self(self):
        base = CapabilityPolicy(session_workspace_root="/r")
        new = base.with_filesystem_overrides()
        assert new is base


# ── Config YAML parsing ─────────────────────────────────────


class TestConfigParsing:
    def test_officev3_absent(self, tmp_path: Path):
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            'api_key: "test-key"\n'
            'model: "test-model"\n',
            encoding="utf-8",
        )
        config = Config.from_yaml(config_file)
        assert config.officev3._present is False

    def test_officev3_present_defaults(self, tmp_path: Path):
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            'api_key: "test-key"\n'
            'model: "test-model"\n'
            'officev3:\n'
            '  permissions:\n'
            '    filesystem:\n'
            '      scope: session_workspace\n',
            encoding="utf-8",
        )
        config = Config.from_yaml(config_file)
        assert config.officev3._present is True
        assert config.officev3.permissions.filesystem.scope == "session_workspace"

    def test_officev3_user_home(self, tmp_path: Path):
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            'api_key: "test-key"\n'
            'model: "test-model"\n'
            'officev3:\n'
            '  permissions:\n'
            '    filesystem:\n'
            '      scope: user_home\n'
            '    memory:\n'
            '      openclaw_import: false\n'
            '  paths:\n'
            '    session_workspace_root: /tmp/sws\n',
            encoding="utf-8",
        )
        config = Config.from_yaml(config_file)
        assert config.officev3._present is True
        assert config.officev3.permissions.filesystem.scope == "user_home"
        assert config.officev3.permissions.memory.openclaw_import is False
        assert config.officev3.paths.session_workspace_root == "/tmp/sws"

    def test_officev3_malformed_block(self, tmp_path: Path):
        """officev3 block present but value is not a dict — parsed as absent."""
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            'api_key: "test-key"\n'
            'model: "test-model"\n'
            'officev3: "not_a_dict"\n',
            encoding="utf-8",
        )
        config = Config.from_yaml(config_file)
        assert config.officev3._present is False

    def test_officev3_empty_block(self, tmp_path: Path):
        """officev3: {} — present with all defaults."""
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            'api_key: "test-key"\n'
            'model: "test-model"\n'
            'officev3: {}\n',
            encoding="utf-8",
        )
        config = Config.from_yaml(config_file)
        assert config.officev3._present is True
        assert config.officev3.permissions.filesystem.scope == "session_workspace"

    def test_officev3_partial_block_memory_only(self, tmp_path: Path):
        """officev3 block with only memory section — filesystem gets defaults."""
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            'api_key: "test-key"\n'
            'model: "test-model"\n'
            'officev3:\n'
            '  permissions:\n'
            '    memory:\n'
            '      openclaw_import: false\n',
            encoding="utf-8",
        )
        config = Config.from_yaml(config_file)
        assert config.officev3._present is True
        assert config.officev3.permissions.filesystem.scope == "session_workspace"
        assert config.officev3.permissions.memory.openclaw_import is False

    def test_present_flag_survives_model_copy(self, tmp_path: Path):
        """_present PrivateAttr must survive model_copy."""
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            'api_key: "test-key"\n'
            'model: "test-model"\n'
            'officev3:\n'
            '  permissions:\n'
            '    filesystem:\n'
            '      scope: user_home\n',
            encoding="utf-8",
        )
        config = Config.from_yaml(config_file)
        assert config.officev3._present is True
        copied = config.officev3.model_copy()
        assert copied._present is True


# ── ToolResult.permission_request ────────────────────────────


class TestToolResultPermissionRequest:
    def test_default_none(self):
        from box_agent.tools.base import ToolResult
        result = ToolResult(success=True, content="ok")
        assert result.permission_request is None

    def test_with_request(self):
        from box_agent.tools.base import ToolResult
        result = ToolResult(
            success=False,
            error="denied",
            permission_request={
                "type": "permission_request",
                "scope": "filesystem",
                "requested_scope": "user_home",
            },
        )
        assert result.permission_request is not None
        assert result.permission_request["scope"] == "filesystem"


# ── PermissionRequestEvent ───────────────────────────────────


class TestPermissionRequestEvent:
    def test_create(self):
        from box_agent.events import PermissionRequestEvent
        evt = PermissionRequestEvent(
            tool_call_id="tc-1",
            scope="filesystem",
            requested_scope="user_home",
            path="/home/user/file.txt",
            reason="Path is outside session_workspace",
        )
        assert evt.scope == "filesystem"
        assert evt.requested_scope == "user_home"
        assert evt.path == "/home/user/file.txt"
        assert evt.temporary_supported is True
        assert evt.persistent_supported is True

    def test_in_agent_event_union(self):
        from box_agent.events import AgentEvent, PermissionRequestEvent
        import typing
        args = typing.get_args(AgentEvent)
        assert PermissionRequestEvent in args

    def test_memory_event_no_path(self):
        """Memory permission events have empty path."""
        from box_agent.events import PermissionRequestEvent
        evt = PermissionRequestEvent(
            tool_call_id="tc-1",
            scope="memory",
            requested_scope="openclaw_import",
            reason="disabled",
        )
        assert evt.path == ""

    def test_payload_shape(self):
        """Verify canonical payload matches box-agent-permissions.md."""
        from box_agent.events import PermissionRequestEvent
        evt = PermissionRequestEvent(
            tool_call_id="tc-1",
            scope="filesystem",
            requested_scope="user_home",
            path="/Users/me/Downloads/report.pdf",
            reason="Path is outside session_workspace",
        )
        # Simulate what acp/__init__.py sends
        payload = {
            "type": "permission_request",
            "scope": evt.scope,
            "requested_scope": evt.requested_scope,
            "path": evt.path,
            "reason": evt.reason,
            "temporary_supported": evt.temporary_supported,
            "persistent_supported": evt.persistent_supported,
        }
        assert payload["type"] == "permission_request"
        assert payload["scope"] == "filesystem"
        assert payload["requested_scope"] == "user_home"
        assert payload["path"] == "/Users/me/Downloads/report.pdf"
        assert "capability" not in payload   # old field must be gone
        assert "resource" not in payload     # old field must be gone


# ── Bash tool phase 1 limitation tests ──────────────────────


@pytest.mark.usefixtures("posix_shell")
class TestBashPermissionPhase1:
    """Verify bash phase 1 conservative denial behavior."""

    async def _run_bash(self, command: str, perm_engine: PermissionEngine):
        from box_agent.tools.bash_tool import BashTool
        tool = BashTool(
            workspace_dir=str(perm_engine._workspace_dir),
            allow_full_access=False,
            non_interactive=True,
            permission_engine=perm_engine,
        )
        return await tool.execute(command)

    async def test_full_access_still_requires_dangerous_command_approval(self, workspace: Path):
        from box_agent.tools.bash_tool import BashTool

        tool = BashTool(
            workspace_dir=str(workspace),
            allow_full_access=True,
            non_interactive=True,
            permission_engine=None,
        )
        result = await tool.execute(f'rm -rf "{workspace / "missing-target"}"')

        assert result.permission_request is not None
        assert result.permission_request["scope"] == "safety"
        assert result.permission_request["persistent_supported"] is False
        assert "Approval required" in (result.stderr or "")

    def _make_engine(self, workspace: Path) -> PermissionEngine:
        policy = CapabilityPolicy()  # session_workspace scope
        eng = PermissionEngine(policy, workspace)
        # /usr/bin is in _app_read_dirs; on Linux /bin → /usr/bin symlink makes
        # absolute binary paths (e.g. /bin/echo) pass the read check. Clear it
        # so the "outside binary denied" assertion fires correctly.
        eng._app_read_dirs = ()
        return eng

    async def test_absolute_path_outside_workspace_denied(self, workspace: Path):
        """Command with absolute path outside workspace is denied."""
        eng = self._make_engine(workspace)
        result = await self._run_bash("cat /etc/passwd", eng)
        assert result.success is False

    @pytest.mark.parametrize("command", [
        "ls -la ..",
        "cat ../outside.txt",
        'cat "../outside file.txt"',
        'P=..; ls "$P"',
        "cd sub && cat ../../outside.txt",
        "cd missing; cat ../outside.txt",
        "cat sub/../../outside.txt",
        "printf changed > ../outside.txt",
        "printf changed > ../box_agent_outside.txt",
        "printf changed | tee ../outside.txt",
        "bash -c 'cat ../outside.txt'",
    ])
    async def test_relative_parent_access_is_denied_before_execution(
        self, workspace: Path, command: str,
    ):
        (workspace / "sub").mkdir()
        for name in ["outside.txt", "outside file.txt", "box_agent_outside.txt"]:
            (workspace.parent / name).write_text("outside-original", encoding="utf-8")

        result = await self._run_bash(
            "printf ran > executed.txt; " + command, self._make_engine(workspace),
        )

        assert result.success is False
        assert "Access denied:" in (result.error or "")
        assert "session_workspace" in (result.error or "")
        assert not (workspace / "executed.txt").exists()
        for name in ["outside.txt", "outside file.txt", "box_agent_outside.txt"]:
            assert (workspace.parent / name).read_text() == "outside-original"

    async def test_relative_symlink_to_outside_is_denied(self, workspace: Path):
        outside = workspace.parent / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("outside-content", encoding="utf-8")
        (workspace / "link").symlink_to(outside, target_is_directory=True)

        result = await self._run_bash("cat ./link/secret.txt", self._make_engine(workspace))

        assert result.success is False
        assert "outside-content" not in result.stdout

    async def test_absolute_redirect_with_temp_prefix_outside_workspace_is_denied(
        self, workspace: Path,
    ):
        outside = workspace.parent / "box_agent_private.txt"
        outside.write_text("outside-original")

        result = await self._run_bash(
            f'printf ran > executed.txt; printf changed > "{outside}"',
            self._make_engine(workspace),
        )

        assert result.success is False
        assert "Access denied:" in (result.error or "")
        assert not (workspace / "executed.txt").exists()
        assert outside.read_text() == "outside-original"

    @pytest.mark.parametrize("command", [
        "cd sub && cat ../inside.txt",
        "cat ./sub/../inside.txt",
        'printf "%s" "../literal-text"',
        "cat <<'EOF'\n../literal-text\nEOF",
        "sed -n '/inside/p' inside.txt",
        "awk '/inside/ {print}' inside.txt",
    ])
    async def test_relative_workspace_access_and_literal_text_remain_allowed(
        self, workspace: Path, command: str,
    ):
        (workspace / "sub").mkdir()
        (workspace / "inside.txt").write_text("inside-content", encoding="utf-8")

        result = await self._run_bash(command, self._make_engine(workspace))

        assert result.success is True
        assert result.stdout.strip() in {"inside-content", "../literal-text"}

    async def test_relative_access_to_explicitly_allowed_directory_succeeds(self, workspace: Path):
        shared = workspace.parent / "shared"
        shared.mkdir()
        (shared / "input.txt").write_text("allowed-content", encoding="utf-8")
        engine = PermissionEngine(CapabilityPolicy(allowed_directories=(str(shared),)), workspace)

        result = await self._run_bash("cat ../shared/input.txt", engine)

        assert result.success is True
        assert result.stdout.strip() == "allowed-content"

    async def test_relative_path_uses_shell_cwd_within_the_session_root(self, workspace: Path):
        from box_agent.tools.bash_tool import BashTool

        (workspace / "sub").mkdir()
        (workspace / "inside.txt").write_text("inside-content", encoding="utf-8")
        tool = BashTool(workspace_dir=str(workspace / "sub"), scope_root_dir=str(workspace),
                        permission_engine=self._make_engine(workspace))

        result = await tool.execute("cat ../inside.txt")

        assert result.success is True
        assert result.stdout.strip() == "inside-content"

    async def test_relative_variable_redirect_cannot_write_readonly_skill(self, workspace: Path):
        skills = workspace.parent / "packaged-skills"
        skills.mkdir()
        script = skills / "script.py"
        script.write_text("bundled-original", encoding="utf-8")
        engine = self._make_engine(workspace)
        engine._builtin_skills_dir = skills.resolve()

        read = await self._run_bash("cat ../packaged-skills/script.py", engine)
        write = await self._run_bash('DEST=../packaged-skills/script.py; printf changed > "$DEST"', engine)

        assert read.success is True
        assert read.stdout.strip() == "bundled-original"
        assert write.success is False
        assert "BUILTIN_SKILL_READ_ONLY" in (write.error or "")
        assert script.read_text() == "bundled-original"

    async def test_legacy_restricted_shell_denies_relative_parent_access(self, workspace: Path):
        from box_agent.tools.bash_tool import BashTool

        tool = BashTool(workspace_dir=str(workspace), allow_full_access=False, non_interactive=True)
        result = await tool.execute("ls ..")

        assert result.success is False
        assert "restricted to workspace" in (result.error or "")

    async def test_tilde_path_conservatively_denied(self, workspace: Path):
        """Command with ~ triggers permission engine with proper permission_request.

        Now that ~ is expanded, commands like 'cd ~' and 'ls ~' are properly
        handled by the permission engine with extractable paths.
        """
        eng = self._make_engine(workspace)
        result = await self._run_bash("cd ~ && ls", eng)
        assert result.success is False

    async def test_tilde_path_denied_with_permission_request(self, workspace: Path):
        """ls ~/Downloads triggers permission engine, returns permission_request."""
        eng = self._make_engine(workspace)
        result = await self._run_bash("ls ~/Downloads", eng)
        assert result.success is False
        assert result.permission_request is not None
        assert result.permission_request["type"] == "permission_request"
        assert result.permission_request["scope"] == "filesystem"
        assert result.permission_request["requested_scope"] == "user_home"

    async def test_home_var_denied_with_permission_request(self, workspace: Path):
        """cat $HOME/file triggers permission engine, returns permission_request."""
        eng = self._make_engine(workspace)
        result = await self._run_bash("cat $HOME/file.txt", eng)
        assert result.success is False
        assert result.permission_request is not None
        assert result.permission_request["type"] == "permission_request"
        assert result.permission_request["scope"] == "filesystem"
        assert result.permission_request["requested_scope"] == "user_home"

    async def test_write_command_uses_write_capability(self, workspace: Path):
        """cp/mv-like commands outside workspace are denied using write capability."""
        eng = self._make_engine(workspace)
        result = await self._run_bash("cp /etc/foo /tmp/bar", eng)
        assert result.success is False

    async def test_tmp_redirect_allowed(self, workspace: Path):
        """Temporary shell reports under /tmp are allowed."""
        eng = self._make_engine(workspace)
        result = await self._run_bash("printf ok >/tmp/box_agent_perm_test.txt && tail -n 1 /tmp/box_agent_perm_test.txt", eng)
        assert result.success is True
        assert "ok" in result.stdout

    async def test_tmp_redirect_without_later_read_allowed(self, workspace: Path):
        """A bare redirect target like >/tmp/file is extractable and allowed."""
        eng = self._make_engine(workspace)
        result = await self._run_bash("printf ok >/tmp/box_agent_perm_redirect_only.txt", eng)
        assert result.success is True

    async def test_workspace_command_allowed(self, workspace: Path):
        """Commands referencing workspace paths are NOT blocked by permission engine."""
        eng = self._make_engine(workspace)
        result = await self._run_bash(f"ls {workspace}", eng)
        assert result.permission_request is None

    async def test_stderr_redirect_not_blocked(self, workspace: Path):
        """2>/dev/null should not trigger the permission engine."""
        eng = self._make_engine(workspace)
        result = await self._run_bash("echo test 2>/dev/null", eng)
        assert result.success is True

    async def test_inline_workspace_path_variable_is_checked_and_allowed(
        self,
        workspace: Path,
    ):
        eng = self._make_engine(workspace)
        target = workspace / "assets"
        result = await self._run_bash(
            f'OUT="{target.as_posix()}"\nmkdir -p "$OUT"\nprintf ok > "$OUT/result.txt"',
            eng,
        )

        assert result.success is True
        assert (target / "result.txt").read_text(encoding="utf-8") == "ok"

    async def test_fd_redirect_does_not_upgrade_builtin_skill_read_to_write(
        self, workspace: Path, tmp_path: Path
    ):
        """A diagnostic 2>&1 keeps a packaged script path read-only."""
        skills_dir = tmp_path / "packaged-runtime" / "box_agent" / "skills"
        script = skills_dir / "document-skills" / "pptx" / "scripts" / "inspect_deck_contract.js"
        script.parent.mkdir(parents=True)
        script.write_text("packaged-script", encoding="utf-8")
        eng = self._make_engine(workspace)
        eng._builtin_skills_dir = skills_dir.resolve()
        eng._home_dir = (tmp_path / "fake-home").resolve()

        result = await self._run_bash(f'cat "{script.as_posix()}" 2>&1', eng)

        assert result.success is True
        assert result.stdout.strip() == "packaged-script"

    async def test_redirect_write_does_not_upgrade_other_paths(
        self, workspace: Path, tmp_path: Path
    ):
        """Only the redirect target needs write access; the packaged script stays read."""
        skills_dir = tmp_path / "packaged-runtime" / "box_agent" / "skills"
        script = skills_dir / "document-skills" / "pptx" / "scripts" / "inspect_deck_contract.js"
        script.parent.mkdir(parents=True)
        script.write_text("packaged-script", encoding="utf-8")
        denied_target = tmp_path / "outside" / "result.txt"
        denied_target.parent.mkdir()
        eng = self._make_engine(workspace)
        eng._builtin_skills_dir = skills_dir.resolve()
        eng._home_dir = (tmp_path / "fake-home").resolve()

        result = await self._run_bash(f"cat {script} > {denied_target}", eng)

        assert result.success is False
        assert f"write to {denied_target}" in (result.error or "")

    async def test_dev_null_plus_outside_binary_still_denied(self, workspace: Path):
        """Absolute binary path + 2>/dev/null: /dev/null is safe but /bin/echo is not.

        The full-command scan detects /bin/echo as an unsafe path, so the
        escape check correctly fires and the permission engine denies it.
        """
        eng = self._make_engine(workspace)
        result = await self._run_bash("/bin/echo hello 2>/dev/null", eng)
        assert result.success is False


# ── ACP override integration ─────────────────────────────────


class TestAcpPermissionOverride:
    """Verify session-level policy overrides work correctly."""

    def test_base_deny_override_allow(self, workspace: Path):
        """Base policy denies; session override expands to user_home → allow."""
        base_policy = CapabilityPolicy(filesystem_scope="session_workspace")
        overridden = base_policy.with_overrides({"filesystem": {"scope": "user_home"}})
        eng = PermissionEngine(overridden, workspace)
        home = Path.home()
        decision = eng.check(FILESYSTEM_READ, {"path": str(home / "Desktop" / "report.pdf")})
        assert decision.allowed is True

    def test_base_allow_unchanged_when_override_does_not_touch_scope(self, workspace: Path):
        """Override that only changes memory does not affect filesystem scope."""
        base_policy = CapabilityPolicy(filesystem_scope="user_home")
        overridden = base_policy.with_overrides({"memory": {"openclaw_import": False}})
        eng = PermissionEngine(overridden, workspace)
        home = Path.home()
        decision = eng.check(FILESYSTEM_READ, {"path": str(home / "Desktop" / "report.pdf")})
        assert decision.allowed is True  # scope still user_home

    def test_memory_override_disable(self, workspace: Path):
        """Override disables openclaw import."""
        base_policy = CapabilityPolicy(openclaw_import_enabled=True)
        overridden = base_policy.with_overrides({"memory": {"openclaw_import": False}})
        eng = PermissionEngine(overridden, workspace)
        decision = eng.check(MEMORY_OPENCLAW_IMPORT, {"source": "openclaw"})
        assert decision.allowed is False

    def test_permission_request_payload_shape(self, engine: PermissionEngine):
        """Verify the permission_request dict has all required fields for ACP protocol."""
        home = Path.home()
        decision = engine.check(FILESYSTEM_READ, {"path": str(home / "Desktop" / "a.txt")})
        req = decision.permission_request
        assert req is not None
        required_keys = {"type", "scope", "requested_scope", "path", "reason",
                         "temporary_supported", "persistent_supported"}
        assert required_keys.issubset(req.keys())
        assert req["type"] == "permission_request"
        assert req["scope"] == "filesystem"
        assert isinstance(req["temporary_supported"], bool)

    def test_no_escalation_request_is_none(self, engine: PermissionEngine):
        """Implicit system-root paths outside home have no escalation option."""
        decision = engine.check(FILESYSTEM_READ, {"path": "/etc/passwd"})
        assert decision.allowed is False
        assert decision.permission_request is None

    def test_explicit_windows_path_reports_request_to_host(self, engine: PermissionEngine):
        """A user-named drive path reaches officev3 for directory approval."""
        requested = r"Z:\external-project"
        decision = engine.check(FILESYSTEM_READ, {"path": requested})

        assert decision.allowed is False
        assert decision.permission_request is not None
        assert decision.permission_request["scope"] == "filesystem"
        assert decision.permission_request["requested_scope"] == "user_home"
        assert decision.permission_request["path"] == requested

    def test_user_home_explicit_windows_path_reports_request_to_host(
        self, workspace: Path, tmp_path: Path
    ):
        """user_home can still request a path-specific external directory grant."""
        policy = CapabilityPolicy(
            filesystem_scope="user_home",
            session_workspace_root=str(workspace),
        )
        engine = PermissionEngine(policy, workspace)
        # On POSIX, ``Z:\\...`` is parsed as a relative path below the process
        # cwd. Use an isolated home so the test exercises lexical Windows-path
        # escalation instead of accidentally inheriting the CI checkout's home.
        fake_home = tmp_path / "fake-home"
        fake_home.mkdir()
        engine._home_dir = fake_home.resolve()
        requested = r"Z:\external-project"

        decision = engine.check(FILESYSTEM_READ, {"path": requested})

        assert decision.allowed is False
        assert decision.permission_request is not None
        assert decision.permission_request["scope"] == "filesystem"
        assert decision.permission_request["requested_scope"] == "user_home"
        assert decision.permission_request["path"] == requested

    def test_unknown_scope_explicit_windows_path_does_not_escalate(
        self, workspace: Path
    ):
        """Unknown scopes remain fail-closed for explicit external paths."""
        policy = CapabilityPolicy(filesystem_scope="unknown")
        engine = PermissionEngine(policy, workspace)

        decision = engine.check(FILESYSTEM_READ, {"path": r"Z:\external-project"})

        assert decision.allowed is False
        assert decision.permission_request is None


# ── Allowed directories + custom/user_home scopes ────────────


class TestAllowedDirectories:
    """Spec-driven tests for the new scope semantics.

    The four scenarios mirror box-agent-acp section 6 of the user's request:
    session_workspace + allowed_directories, custom + allowed_directories,
    user_home, and path safety (symlinks + sibling false-positive).
    """

    @pytest.fixture
    def downloads(self, tmp_path: Path) -> Path:
        d = tmp_path / "Downloads"
        d.mkdir()
        return d

    @pytest.fixture
    def documents(self, tmp_path: Path) -> Path:
        d = tmp_path / "Documents"
        d.mkdir()
        return d

    @pytest.fixture
    def workspace(self, tmp_path: Path) -> Path:
        ws = tmp_path / "workspace"
        ws.mkdir()
        return ws

    def _engine(
        self, workspace: Path, scope: str, allowed_dirs: list[str], home: Path | None = None
    ) -> PermissionEngine:
        policy = CapabilityPolicy(
            filesystem_scope=scope,
            allowed_directories=tuple(allowed_dirs),
            session_workspace_root=str(workspace),
        )
        eng = PermissionEngine(policy, workspace)
        if home is not None:
            eng._home_dir = home.resolve()
        # Clear it so deny assertions work correctly in scope-enforcement tests.
        return eng

    # ── 1. session_workspace + allowed_directories ──

    def test_session_workspace_allows_listed_dir(self, workspace: Path, downloads: Path):
        eng = self._engine(workspace, "session_workspace", [str(downloads)])
        f = downloads / "a.pdf"
        f.touch()
        assert eng.check(FILESYSTEM_READ, {"path": str(f)}).allowed is True

    def test_session_workspace_denies_unlisted_dir(
        self, workspace: Path, downloads: Path, documents: Path, tmp_path: Path
    ):
        # Treat tmp_path as the "home" so Documents looks like a home subdir
        # → the engine suggests user_home escalation.
        eng = self._engine(
            workspace, "session_workspace", [str(downloads)], home=tmp_path
        )
        f = documents / "a.pdf"
        f.touch()
        decision = eng.check(FILESYSTEM_READ, {"path": str(f)})
        assert decision.allowed is False
        assert decision.permission_request is not None
        assert decision.permission_request["requested_scope"] == "user_home"
        assert decision.permission_request["persistent_label"] == "始终允许此目录"

    # ── 2. custom + allowed_directories ──

    def test_custom_scope_allows_workspace(self, workspace: Path, downloads: Path):
        eng = self._engine(workspace, "custom", [str(downloads)])
        f = workspace / "report.csv"
        assert eng.check(FILESYSTEM_WRITE, {"path": str(f)}).allowed is True

    def test_custom_scope_allows_listed_dir(self, workspace: Path, downloads: Path):
        eng = self._engine(workspace, "custom", [str(downloads)])
        f = downloads / "a.pdf"
        f.touch()
        assert eng.check(FILESYSTEM_READ, {"path": str(f)}).allowed is True

    def test_custom_scope_denies_other_home_subdir(
        self, workspace: Path, downloads: Path, documents: Path, tmp_path: Path
    ):
        eng = self._engine(workspace, "custom", [str(downloads)], home=tmp_path)
        f = documents / "secret.txt"
        f.touch()
        decision = eng.check(FILESYSTEM_READ, {"path": str(f)})
        assert decision.allowed is False
        # Documents sits under fake "home" (tmp_path) so escalation is offered.
        assert decision.permission_request is not None
        assert decision.permission_request["requested_scope"] == "user_home"

    # ── 3. user_home scope ──

    def test_user_home_allows_desktop(self, workspace: Path):
        eng = self._engine(workspace, "user_home", [])
        f = Path.home() / "Desktop" / "a.txt"
        assert eng.check(FILESYSTEM_READ, {"path": str(f)}).allowed is True

    def test_user_home_allows_documents(self, workspace: Path):
        eng = self._engine(workspace, "user_home", [])
        f = Path.home() / "Documents" / "a.txt"
        assert eng.check(FILESYSTEM_READ, {"path": str(f)}).allowed is True

    def test_user_home_denies_etc(self, workspace: Path):
        eng = self._engine(workspace, "user_home", [])
        decision = eng.check(FILESYSTEM_READ, {"path": "/etc/passwd"})
        assert decision.allowed is False
        assert decision.permission_request is None  # implicit POSIX system paths never escalate

    def test_user_home_allows_additional_directory(
        self, workspace: Path, tmp_path: Path
    ):
        home = tmp_path / "home"
        home.mkdir()
        external = tmp_path / "external"
        external.mkdir()
        report = external / "report.txt"
        report.write_text("ok")

        eng = self._engine(
            workspace,
            "user_home",
            [str(external)],
            home=home,
        )

        assert eng.check(FILESYSTEM_READ, {"path": str(report)}).allowed is True

    def test_unknown_scope_denies_additional_directory(
        self, workspace: Path, downloads: Path
    ):
        report = downloads / "report.txt"
        report.write_text("private")
        eng = self._engine(workspace, "unknown", [str(downloads)])

        assert eng.check(FILESYSTEM_READ, {"path": str(report)}).allowed is False

    # ── 4. Path safety ──

    def test_symlink_escape_denied(self, workspace: Path, downloads: Path, tmp_path: Path):
        """A symlink inside an allowed dir pointing OUT of allowed scope must
        be denied (resolved real path is what the engine checks)."""
        import os
        outside = tmp_path / "outside"
        outside.mkdir()
        secret = outside / "secret.txt"
        secret.write_text("private")

        link = downloads / "escape"
        try:
            os.symlink(str(secret), str(link))
        except (OSError, PermissionError):
            pytest.skip("Cannot create symlink in this environment")

        eng = self._engine(
            workspace, "session_workspace", [str(downloads)], home=tmp_path
        )
        # Reading via the symlink resolves to the real `outside` path, which
        # is not in the allow-list. The engine must deny.
        decision = eng.check(FILESYSTEM_READ, {"path": str(link)})
        assert decision.allowed is False

    def test_sibling_prefix_false_positive_blocked(self, workspace: Path, tmp_path: Path):
        """`/Users/x/Download` must NOT be matched by allowed `/Users/x/Downloads`."""
        downloads = tmp_path / "Downloads"
        downloads.mkdir()
        sibling = tmp_path / "Downloads2"
        sibling.mkdir()
        f = sibling / "a.pdf"
        f.touch()

        eng = self._engine(
            workspace, "session_workspace", [str(downloads)], home=tmp_path
        )
        decision = eng.check(FILESYSTEM_READ, {"path": str(f)})
        assert decision.allowed is False

    # ── Tilde expansion of allowed_directories ──

    def test_tilde_in_allowed_directories_expanded(self, workspace: Path):
        """Entries like `~/Downloads` must be expanded before storage."""
        policy = CapabilityPolicy(
            filesystem_scope="session_workspace",
            allowed_directories=("~/Downloads",),
            session_workspace_root=str(workspace),
        )
        eng = PermissionEngine(policy, workspace)
        # The engine should treat the literal string "~/Downloads" as
        # the resolved user-home subdirectory.
        expected = (Path.home() / "Downloads").resolve()
        assert expected in eng._allowed_dirs


# ── GrantStore directory-level grants ────────────────────────


class TestDirectoryGrants:
    """Verify the dir-grant table introduced for spec section 4."""

    def test_dir_grant_allows_files_under_dir(self, tmp_path: Path):
        from box_agent.tools.permissions import GrantStore
        ws = tmp_path / "ws"
        ws.mkdir()
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        f = elsewhere / "a.pdf"
        f.touch()

        store = GrantStore()
        policy = CapabilityPolicy(
            filesystem_scope="session_workspace",
            session_workspace_root=str(ws),
        )
        eng = PermissionEngine(policy, ws, grant_store=store)
        eng._home_dir = tmp_path.resolve()  # so escalation is offered

        # Without grant — denied with escalation.
        assert eng.check(FILESYSTEM_READ, {"path": str(f)}).allowed is False

        # Grant the directory.
        store.add_filesystem_dir_grant(elsewhere, "prompt")

        # Now allowed.
        assert eng.check(FILESYSTEM_READ, {"path": str(f)}).allowed is True

        # Sibling file outside the granted dir is still denied.
        sibling_dir = tmp_path / "other"
        sibling_dir.mkdir()
        sibling = sibling_dir / "x.pdf"
        sibling.touch()
        assert eng.check(FILESYSTEM_READ, {"path": str(sibling)}).allowed is False

    def test_prompt_dir_grant_cleared(self, tmp_path: Path):
        from box_agent.tools.permissions import GrantStore
        ws = tmp_path / "ws"
        ws.mkdir()
        d = tmp_path / "d"
        d.mkdir()

        store = GrantStore()
        store.add_filesystem_dir_grant(d, "prompt")
        assert store.has_filesystem_dir_grant(d)

        store.clear_prompt_grants()
        assert not store.has_filesystem_dir_grant(d)

    def test_session_dir_grant_persists_across_clear(self, tmp_path: Path):
        from box_agent.tools.permissions import GrantStore
        d = tmp_path / "d"
        d.mkdir()

        store = GrantStore()
        store.add_filesystem_dir_grant(d, "session")
        store.clear_prompt_grants()
        assert store.has_filesystem_dir_grant(d)

    def test_dir_grant_does_not_match_sibling_prefix(self, tmp_path: Path):
        """Granting `/x/Downloads` must not allow `/x/Downloads2`."""
        from box_agent.tools.permissions import GrantStore
        a = tmp_path / "Downloads"
        a.mkdir()
        b = tmp_path / "Downloads2"
        b.mkdir()
        f = b / "x.txt"
        f.touch()

        store = GrantStore()
        store.add_filesystem_dir_grant(a, "prompt")
        assert not store.has_filesystem_dir_grant(f.resolve())


# ── ~/.box-agent always-allowed ──────────────────────────────


class TestBoxAgentDirAlwaysAllowed:
    """~/.box-agent is engine-owned data — always allowed regardless of scope."""

    def _engine_with_box_dir(self, workspace: Path, box_dir: Path, scope: str = "session_workspace") -> PermissionEngine:
        policy = CapabilityPolicy(
            filesystem_scope=scope,
            session_workspace_root=str(workspace),
        )
        eng = PermissionEngine(policy, workspace)
        eng._product_dirs = (box_dir.resolve(),)
        return eng

    def test_box_agent_skill_dir_allowed_session_workspace(
        self, workspace: Path, tmp_path: Path
    ):
        box_dir = tmp_path / "box-agent"
        skill_file = box_dir / "skills" / "html-ppt" / "references" / "presenter-mode.md"
        skill_file.parent.mkdir(parents=True)
        skill_file.touch()
        eng = self._engine_with_box_dir(workspace, box_dir)
        decision = eng.check(FILESYSTEM_READ, {"path": str(skill_file)})
        assert decision.allowed is True

    def test_box_agent_dir_allowed_user_home_scope(
        self, workspace: Path, tmp_path: Path
    ):
        box_dir = tmp_path / "box-agent"
        f = box_dir / "log" / "session.log"
        f.parent.mkdir(parents=True)
        f.touch()
        eng = self._engine_with_box_dir(workspace, box_dir, scope="user_home")
        # Force home outside tmp_path so .box-agent is the only thing allowing it
        eng._home_dir = (tmp_path / "fake-home").resolve()
        decision = eng.check(FILESYSTEM_READ, {"path": str(f)})
        assert decision.allowed is True

    def test_box_agent_write_allowed(self, workspace: Path, tmp_path: Path):
        box_dir = tmp_path / "box-agent"
        box_dir.mkdir()
        eng = self._engine_with_box_dir(workspace, box_dir)
        target = box_dir / "runtime-packages" / "new.whl"
        decision = eng.check(FILESYSTEM_WRITE, {"path": str(target)})
        assert decision.allowed is True

    def test_sibling_to_box_agent_still_denied(self, workspace: Path, tmp_path: Path):
        """`<home>/.box-agent2` must NOT be matched by `<home>/.box-agent` prefix."""
        box_dir = tmp_path / "box-agent"
        box_dir.mkdir()
        sibling = tmp_path / "box-agent2" / "leaked.txt"
        sibling.parent.mkdir()
        sibling.touch()
        eng = self._engine_with_box_dir(workspace, box_dir)
        # Move home outside tmp_path so the sibling doesn't get user_home grant
        eng._home_dir = (tmp_path / "fake-home").resolve()
        decision = eng.check(FILESYSTEM_READ, {"path": str(sibling)})
        assert decision.allowed is False


@pytest.mark.parametrize("capability", [FILESYSTEM_READ, FILESYSTEM_WRITE])
def test_product_directory_grants_apply_bash_link_policy_without_granting_neighbors(
    workspace, tmp_path, monkeypatch, capability,
):
    client = tmp_path / "raccoon-client"
    client.mkdir()
    unrelated = tmp_path / "raccoon-client-other"
    unrelated.mkdir()
    target = unrelated / "settings.json"
    target.touch()
    alias = client / "alias"
    try:
        alias.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("creating symbolic links is not supported in this environment")
    monkeypatch.setenv("BOX_AGENT_CLIENT_ROOT", str(client))
    monkeypatch.setenv("BOX_AGENT_CLIENT_DATA_ROOT", str(Path.home().parent))
    monkeypatch.setenv("BOX_AGENT_RUNTIME_ROOT", "../raccoon-client-other")
    engine = PermissionEngine(CapabilityPolicy(session_workspace_root=str(workspace)), workspace)
    assert engine.check(capability, {"path": str(client / "settings.json")}, tool_name="bash").allowed
    assert engine.check(capability, {"path": str(client / "settings.json")}).allowed
    assert engine.check(capability, {"path": str(alias)}, tool_name="bash").allowed
    assert not engine.check(capability, {"path": str(alias)}).allowed
    for path in (target, Path.home() / "private.txt", client / ".." / unrelated.name / target.name):
        assert not engine.check(capability, {"path": str(path)}, tool_name="bash").allowed


def test_frozen_runtime_directory_is_writable_without_a_host_override(workspace, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from box_agent.tools import permissions

    runtime = tmp_path / "box-agent-runtime"
    entry = runtime / "bin" / "box-agent-acp"
    entry.parent.mkdir(parents=True)
    entry.touch()
    (runtime / "manifest.json").write_text("{}")
    monkeypatch.setattr(permissions, "sys", SimpleNamespace(frozen=True, executable=str(entry)))
    monkeypatch.delenv("BOX_AGENT_RUNTIME_ROOT", raising=False)
    engine = PermissionEngine(CapabilityPolicy(session_workspace_root=str(workspace)), workspace)
    assert engine.check(FILESYSTEM_WRITE, {"path": str(runtime / "VERSION")}).allowed
    assert not engine.check(FILESYSTEM_WRITE, {"path": str(tmp_path / "VERSION")}).allowed


@pytest.mark.asyncio
async def test_bash_cannot_write_outside_client_through_missing_components(workspace, tmp_path, monkeypatch):
    from box_agent.tools.bash_tool import BashTool

    client = tmp_path / "client"
    client.mkdir()
    monkeypatch.setenv("BOX_AGENT_CLIENT_ROOT", str(client))
    engine = PermissionEngine(CapabilityPolicy(session_workspace_root=str(workspace)), workspace)
    path = client / "missing" / ".." / ".." / "outside.txt"
    assert not engine.check(FILESYSTEM_WRITE, {"path": str(path)}, tool_name="bash").allowed
    if os.name != "nt":
        tool = BashTool(workspace_dir=str(workspace), permission_engine=engine)
        result = await tool.execute(command=f'mkdir "{client / "missing"}" && echo escaped > "{path}"')
        assert not result.success
        assert not (tmp_path / "outside.txt").exists()


@pytest.fixture
def product_access(workspace, tmp_path, monkeypatch):
    client = tmp_path / "client"
    client.mkdir()
    (client / "inside.txt").write_text("product fixture")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "external.txt").write_text("outside fixture")
    try:
        (client / "linked").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("creating symbolic links is not supported in this environment")
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path / "agent-home"))
    monkeypatch.setenv("BOX_AGENT_CLIENT_ROOT", str(client))
    engine = PermissionEngine(CapabilityPolicy(session_workspace_root=str(workspace)), workspace)
    return client, outside, engine


@pytest.mark.parametrize("target_exists", [False, True])
@pytest.mark.asyncio
async def test_bash_product_links_allow_reads_and_writes_while_file_tools_check_real_targets(
    workspace, product_access, target_exists,
):
    from box_agent.tools.bash_tool import BashTool
    from box_agent.tools.file_tools import ReadTool, WriteTool

    client, outside, engine = product_access
    target = outside / "external.txt"
    alias = client / "linked" / "external.txt"
    if not target_exists:
        target.unlink()
    reader = ReadTool(workspace_dir=str(workspace), permission_engine=engine)
    writer = WriteTool(workspace_dir=str(workspace), permission_engine=engine)
    assert not (await reader.execute(path=str(alias))).success
    assert not (await writer.execute(path=str(alias), content="file tool change")).success
    assert (await reader.execute(path=str(client / "inside.txt"))).success
    assert (await writer.execute(path=str(client / "new.txt"), content="product change")).success

    bash = BashTool(workspace_dir=str(workspace), permission_engine=engine)
    if os.name == "nt":
        command = f'Set-Content -LiteralPath "{alias}" -Value changed -NoNewline'
    else:
        command = f'printf changed > "{alias}"'
    result = await bash.execute(command=command)
    assert result.success, result.error
    assert result.permission_request is None
    assert target.read_text() == "changed"
    command = f'Get-Content -LiteralPath "{alias}"' if os.name == "nt" else f'cat "{alias}"'
    result = await bash.execute(command=command)
    assert result.success, result.error
    assert "changed" in result.stdout
    assert not engine.check(FILESYSTEM_READ, {"path": str(target)}, tool_name="bash").allowed
    assert not (await reader.execute(path=str(alias))).success


@pytest.mark.parametrize("capability", [FILESYSTEM_READ, FILESYSTEM_WRITE])
def test_bash_product_access_supports_a_symlinked_root_entry(
    workspace, product_access, tmp_path, monkeypatch, capability,
):
    client, outside, _ = product_access
    entry = tmp_path / "client-entry"
    entry.symlink_to(client, target_is_directory=True)
    monkeypatch.setenv("BOX_AGENT_CLIENT_ROOT", str(entry))
    engine = PermissionEngine(CapabilityPolicy(session_workspace_root=str(workspace)), workspace)
    allowed_paths = (client / "inside.txt", entry / "inside.txt", entry / "linked" / "external.txt")
    for path in allowed_paths:
        assert engine.check(capability, {"path": str(path)}, tool_name="bash").allowed
    denied_paths = (
        outside / "external.txt",
        entry / ".." / "outside" / "external.txt",
        tmp_path / "client-entry-other" / "file",
    )
    for path in denied_paths:
        assert not engine.check(capability, {"path": str(path)}, tool_name="bash").allowed
    assert not engine.check(capability, {"path": str(entry / "linked" / "external.txt")}).allowed


def test_bash_product_link_access_checks_bundled_skill_write_protection_first(product_access, tmp_path):
    client, _, engine = product_access
    builtin = tmp_path / "builtin-skills"
    builtin.mkdir()
    target = builtin / "validator.js"
    target.write_text("original")
    (client / "builtin").symlink_to(builtin, target_is_directory=True)
    engine._builtin_skills_dir = builtin.resolve()
    alias = client / "builtin" / "validator.js"
    assert engine.check(FILESYSTEM_READ, {"path": str(alias)}, tool_name="bash").allowed
    denied = engine.check(FILESYSTEM_WRITE, {"path": str(alias)}, tool_name="bash")
    assert not denied.allowed
    assert "BUILTIN_SKILL_READ_ONLY" in denied.reason
    assert denied.permission_request is None


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell directory and archive commands")
@pytest.mark.parametrize("operation", ["cd", "env", "glob", "find", "zip", "tar", "cp", "rg", "rsync"])
@pytest.mark.asyncio
async def test_bash_product_directory_operations_can_follow_links_without_directory_approval(
    workspace, product_access, operation,
):
    import shutil
    import tarfile
    import zipfile

    from box_agent.tools.bash_tool import BashTool

    client, _, engine = product_access
    if operation not in {"cd", "glob"} and shutil.which(operation) is None:
        pytest.skip(f"{operation} is not installed")
    archive = workspace / "archive"
    copied = workspace / "copied"
    commands = {
        "cd": f'cd "{client}" && cat linked/external.txt',
        "env": f'env -C "{client}" cat linked/external.txt',
        "glob": f'cat {client}/*/external.txt',
        "find": f'find -L "{client}" -name external.txt -exec cat {{}} \\;',
        "zip": f'zip -rq "{archive}.zip" "{client}"',
        "tar": f'tar -h -cf "{archive}.tar" "{client}"',
        "cp": f'cp -RL "{client}" "{copied}"',
        "rg": f'rg --follow "outside fixture" "{client}"',
        "rsync": f'rsync -aL "{client}/" "{copied}/"',
    }
    tool = BashTool(workspace_dir=str(workspace), permission_engine=engine)
    result = await tool.execute(command=commands[operation])
    assert result.success, result.error
    assert result.permission_request is None
    if operation == "zip":
        with zipfile.ZipFile(f"{archive}.zip") as bundle:
            external_files = [name for name in bundle.namelist() if name.endswith("/external.txt")]
            assert external_files
            assert bundle.read(external_files[0]) == b"outside fixture"
    elif operation == "tar":
        with tarfile.open(f"{archive}.tar") as bundle:
            external_files = [
                member for member in bundle
                if member.isfile() and member.name.endswith("/external.txt")
            ]
            assert external_files
            with bundle.extractfile(external_files[0]) as stream:
                assert stream.read() == b"outside fixture"
    elif operation in {"cp", "rsync"}:
        assert (copied / "linked" / "external.txt").read_text() == "outside fixture"
    else:
        assert "outside fixture" in result.stdout


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell link creation")
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.asyncio
async def test_bash_can_create_a_product_link_and_write_through_it_in_one_call(
    workspace, product_access, nested,
):
    import shlex

    from box_agent.tools.bash_tool import BashTool

    client, outside, engine = product_access
    link = client / "new-link"
    command = f'ln -s ../outside "{link}" && printf created > "{link / "created.txt"}"'
    if nested:
        command = "bash -c " + shlex.quote(command)
    result = await BashTool(workspace_dir=str(workspace), permission_engine=engine).execute(command=command)
    assert result.success, result.error
    assert result.permission_request is None
    assert (outside / "created.txt").read_text() == "created"


def test_extract_absolute_paths_ignores_heredoc_and_readonly_awk_and_expands_scratch(tmp_path: Path):
    scratch = tmp_path / "scratch"
    cmd = (
        'mkdir -p "$BOX_AGENT_SCRATCH_DIR/solver" && '
        'cat > "$BOX_AGENT_SCRATCH_DIR/solver/solver.js" <<\'EOF\'\n'
        "// comment\n"
        "const re = /^DTSTART:/;\n"
        "const out = '/solver/result.json';\n"
        "EOF\n"
    )
    paths = extract_absolute_paths(cmd, environment={"BOX_AGENT_SCRATCH_DIR": str(scratch)})
    assert paths == [f"{scratch}/solver", f"{scratch}/solver/solver.js"]

    awk_safe = "awk -F',' '$3 !~ /^[0-9]+$/ {print \"bad\"}' summary.csv"
    assert extract_absolute_paths(awk_safe) == []

    awk_outside = "awk -F',' '$3 !~ /^[0-9]+$/ {print $1}' /etc/passwd"
    assert extract_absolute_paths(awk_outside) == ["/etc/passwd"]

    heredoc_outside = "cat > /etc/evil <<'EOF'\nhello\nEOF"
    assert extract_absolute_paths(heredoc_outside) == ["/etc/evil"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell test")
@pytest.mark.asyncio
async def test_bash_allows_scratch_heredoc_and_awk_regex_under_session_workspace(tmp_path: Path):
    from box_agent.tools.bash_tool import BashTool
    from box_agent.tools.skill_scratch import SessionSkillScratch

    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "summary.csv").write_text("period,severity,count\ntoday,ERROR,5\n", encoding="utf-8")
    policy = CapabilityPolicy(
        filesystem_scope="session_workspace",
        session_workspace_root=str(ws),
    )
    eng = PermissionEngine(policy, workspace_dir=ws)
    scratch = SessionSkillScratch(ws)
    tool = BashTool(workspace_dir=str(ws), permission_engine=eng, skill_scratch_dir=scratch)

    heredoc_cmd = (
        'mkdir -p "$BOX_AGENT_SCRATCH_DIR/solver" && '
        'cat > "$BOX_AGENT_SCRATCH_DIR/solver/solver.js" <<\'EOF\'\n'
        "// comment\n"
        "const re = /^DTSTART:/;\n"
        "EOF"
    )
    res1 = await tool.execute(command=heredoc_cmd)
    assert res1.success, res1.error

    awk_cmd = "awk -F',' 'NR==1{next} $3 !~ /^[0-9]+$/ {print \"bad\"}' summary.csv"
    res2 = await tool.execute(command=awk_cmd)
    assert res2.success, res2.error

    escape_res = await tool.execute(command='cat "$BOX_AGENT_SCRATCH_DIR/../../etc/passwd"')
    assert escape_res.success is False


def test_extract_absolute_paths_ignores_openssl_subject_dn():
    safe_cmd = 'openssl req -x509 -new -key server.key -subj "/O=DevOps Team/CN=dev-internal.company.local" -out server.crt'
    assert extract_absolute_paths(safe_cmd) == []

    unsafe_out = 'openssl req -x509 -new -key server.key -subj "/O=DevOps Team/CN=dev-internal.company.local" -out /etc/evil.crt'
    assert extract_absolute_paths(unsafe_out) == ["/etc/evil.crt"]

    unsafe_subj = 'openssl req -x509 -new -key server.key -subj "/etc/passwd" -out server.crt'
    assert extract_absolute_paths(unsafe_subj) == ["/etc/passwd"]


class TestAttachmentFileGrants:
    def test_exact_files_survive_prompt_reset_but_never_grant_parent_or_siblings(self, tmp_path):
        from box_agent.tools.permissions import GrantStore
        ws = tmp_path / "ws"
        ws.mkdir()
        selected = tmp_path / "selected.txt"
        sibling = tmp_path / "sibling.txt"
        selected.write_text("selected")
        sibling.write_text("private")
        store = GrantStore()
        policy = CapabilityPolicy(filesystem_scope="session_workspace", session_workspace_root=str(ws))
        engine = PermissionEngine(policy, ws, grant_store=store)
        store.replace_attachment_files([str(selected)])
        store.clear_prompt_grants()
        assert engine.check(FILESYSTEM_READ, {"path": str(selected)}).allowed
        assert not engine.check(FILESYSTEM_WRITE, {"path": str(selected)}).allowed
        store.attachment_versions.observe(selected)
        for capability in (FILESYSTEM_READ, FILESYSTEM_WRITE):
            assert engine.check(capability, {"path": str(selected)}).allowed
            for other in (sibling, tmp_path, tmp_path / "new.txt"):
                assert not engine.check(capability, {"path": str(other)}).allowed
        separate = PermissionEngine(policy, ws, grant_store=GrantStore())
        assert not separate.check(FILESYSTEM_READ, {"path": str(selected)}).allowed
        store.replace_attachment_files([])
        assert not engine.check(FILESYSTEM_WRITE, {"path": str(selected)}).allowed

    def test_missing_directory_symlink_and_hardlink_cannot_expand_file_grant(self, tmp_path):
        from box_agent.tools.permissions import GrantStore
        file = tmp_path / "file.txt"
        other = tmp_path / "other.txt"
        file.write_text("file")
        other.write_text("other")
        store = GrantStore()
        store.replace_attachment_files([str(file), str(tmp_path), str(tmp_path / "missing")])
        assert store.has_attachment_file_grant(file)
        assert not store.has_attachment_file_grant(tmp_path)
        file.unlink()
        file.symlink_to(other)
        assert not store.has_attachment_file_grant(file)
        assert not store.has_attachment_file_grant(other)
        file.unlink()
        file.hardlink_to(other)
        store.replace_attachment_files([str(file)])
        assert store.has_attachment_file_grant(file)
        assert not store.has_attachment_file_grant(other)


    def test_attachment_admission_does_not_do_disk_io_and_invalid_snapshot_keeps_existing_grants(self, tmp_path, monkeypatch):
        from box_agent.tools.permissions import GrantStore
        selected = tmp_path / "selected.txt"
        selected.write_text("selected")
        store = GrantStore()
        with monkeypatch.context() as patch:
            patch.setattr(Path, "stat", lambda *a, **kw: pytest.fail("metadata admission must not block on disk"))
            store.replace_attachment_files([str(selected)])
        with pytest.raises(ValueError, match="INVALID_ATTACHMENT_FILE_GRANTS"):
            store.replace_attachment_files(["relative/file.txt"])
        assert store.has_attachment_file_grant(selected)

    def test_windows_canonical_spelling_keeps_distinct_files_separate_and_revocable(
        self, tmp_path, monkeypatch,
    ):
        import stat
        from pathlib import PureWindowsPath
        from types import SimpleNamespace
        import box_agent.tools.permissions as permissions

        selected = r"D:\Sensitive\Report.txt"
        neighbor = r"D:\Sensitive\report.txt"
        # Simulated filesystem canonicalization: ordinary spelling variants
        # resolve to the selected original, while the distinct neighbor stays distinct.
        canonical = {
            selected: selected,
            neighbor: neighbor,
            r"d:\Sensitive\REPORT.TXT": selected,
        }

        class WindowsFile(PureWindowsPath):
            def resolve(self, strict=False):
                return WindowsFile(canonical.get(str(self), str(self)))

            def stat(self):
                return SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_nlink=1)

        store = permissions.GrantStore()
        engine = PermissionEngine(CapabilityPolicy(), tmp_path, grant_store=store)
        engine._builtin_skills_dir = None
        monkeypatch.setattr(engine, "_path_allowed_by_scope", lambda *args: False)
        monkeypatch.setattr(engine, "_compute_escalation", lambda *args, **kwargs: None)
        monkeypatch.setattr(permissions, "Path", WindowsFile)
        from box_agent.tools import attachment_versions
        monkeypatch.setattr(attachment_versions, "file_version", lambda target: (1, 1, str(target)))
        store.replace_attachment_files([selected])
        store.attachment_versions.observe(WindowsFile(selected))
        for capability in (FILESYSTEM_READ, FILESYSTEM_WRITE):
            assert engine.check(capability, {"path": selected}).allowed
            assert engine.check(capability, {"path": r"d:/Sensitive/REPORT.TXT"}).allowed
            assert not engine.check(capability, {"path": neighbor}).allowed
            assert not engine.check(capability, {"path": r"D:\Sensitive"}).allowed
        # A canonical target that changes while checked must not inherit the grant.
        canonical[selected] = neighbor
        assert not store.has_attachment_file_grant(WindowsFile(selected))
        canonical[selected] = selected
        store.replace_attachment_files([selected, neighbor])
        assert store.has_attachment_file_grant(WindowsFile(neighbor))
        store.replace_attachment_files([selected])
        assert not store.has_attachment_file_grant(WindowsFile(neighbor))
        store.replace_attachment_files([])
        assert not engine.check(FILESYSTEM_READ, {"path": selected}).allowed
