"""
Test Skill Loader
"""

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from box_agent.tools.skill_loader import Skill, SkillLoader


@pytest.mark.parametrize(("value", "visible"), [
    (None, True), (False, False), (True, True), ("false", True), (0, True),
])
def test_user_visibility_only_hides_explicit_boolean_false(tmp_path, value, visible):
    directory = tmp_path / "method"
    directory.mkdir()
    metadata = "" if value is None else f"metadata:\n  user_visible: {json.dumps(value)}\n"
    path = directory / "SKILL.md"
    path.write_text(f"---\nname: method\ndescription: A method\n{metadata}---\nBody\n")
    loader = SkillLoader(tmp_path, skill_settings_path=tmp_path / "settings.json")
    loader.discover_skills()

    skill = loader.get_skill("method")
    assert skill is not None
    assert skill.user_visible is visible
    assert skill.to_metadata_dict()["user_visible"] is visible
    assert loader.list_skills_metadata()[0]["user_visible"] is visible
    assert not skill.disabled


def test_internal_skills_do_not_compete_for_generic_recommendation_slots(tmp_path):
    loader = SkillLoader(tmp_path, skill_settings_path=tmp_path / "settings.json")
    loader.loaded_skills = {
        "topic-engine": Skill(name="topic-engine", description="topic", content="engine",
                              metadata={"user_visible": False}),
        "router": Skill(name="router", description="topic", content="entry",
                        required_skills=["topic-engine"]),
    }

    assert [skill.name for skill in loader.filter_by_query("topic", max_skills=1)] == ["router"]
    for query in (None, "topic"):
        prompt = loader.get_skills_metadata_prompt(query)
        assert '"name": "router"' in prompt
        assert '"name": "topic-engine"' not in prompt
    assert loader.get_skill("topic-engine") is not None
    assert set(loader.list_skills()) == {"router", "topic-engine"}


def test_internal_skills_can_be_explicitly_always_on_without_bypassing_filters(tmp_path):
    loader = SkillLoader(tmp_path, skill_settings_path=tmp_path / "settings.json")
    loader.loaded_skills["engine"] = Skill(
        name="engine", description="topic", content="body", metadata={"user_visible": False}
    )

    assert loader.filter_by_query("topic") == []
    assert [skill.name for skill in loader.filter_by_query("", always_on=frozenset({"engine"}))] == ["engine"]
    assert loader.filter_by_query("topic", always_on=frozenset({"engine"}),
                                  skill_filter=lambda skill: False) == []


def test_search_skills_enumerates_without_selector_cap_or_dependency_expansion(tmp_path):
    loader = SkillLoader(tmp_path, skill_settings_path=tmp_path / "settings.json")
    loader.loaded_skills = {
        f"entry-{i:02d}": Skill(name=f"entry-{i:02d}", description="shared topic", content="")
        for i in range(55)
    }
    loader.loaded_skills["entry-00"].related_skills = ["unrelated"]
    loader.loaded_skills["unrelated"] = Skill(name="unrelated", description="other", content="")

    assert len(loader.search_skills("")) == 56
    matches = loader.search_skills("shared")
    assert [skill.name for skill in matches] == [f"entry-{i:02d}" for i in range(55)]


def test_selector_refreshes_same_name_description_after_disk_reload(tmp_path):
    from box_agent.tools.skill_loader import SkillSelector

    directory = tmp_path / "demo"
    directory.mkdir()
    create_test_skill(directory, "demo", "old description", "body")
    loader = SkillLoader(tmp_path, skill_settings_path=tmp_path / "settings.json")
    loader.discover_skills()
    selector = SkillSelector(loader)
    selector.bind("base " + selector.SLOT)
    assert "old description" in selector.update("demo")

    create_test_skill(directory, "demo", "new longer description", "body")
    update = selector.update("demo")

    assert loader.get_skill("demo").description == "new longer description"
    assert update is not None
    assert "new longer description" in update
    assert "old description" not in update


def create_test_skill(skill_dir: Path, name: str, description: str, content: str):
    """Create a test skill"""
    skill_file = skill_dir / "SKILL.md"
    skill_content = f"""---
name: {name}
description: {description}
---

{content}
"""
    skill_file.write_text(skill_content, encoding="utf-8")


def test_load_valid_skill():
    """Test loading a valid skill"""
    with tempfile.TemporaryDirectory() as tmpdir:
        skill_dir = Path(tmpdir) / "test-skill"
        skill_dir.mkdir()

        create_test_skill(
            skill_dir,
            "test-skill",
            "A test skill",
            "This is a test skill content.",
        )

        loader = SkillLoader(tmpdir)
        skill = loader.load_skill(skill_dir / "SKILL.md")

        assert skill is not None
        assert skill.name == "test-skill"
        assert skill.description == "A test skill"
        assert "This is a test skill content" in skill.content


def test_load_skill_with_metadata():
    """Test loading a skill with metadata"""
    with tempfile.TemporaryDirectory() as tmpdir:
        skill_dir = Path(tmpdir) / "test-skill"
        skill_dir.mkdir()

        skill_file = skill_dir / "SKILL.md"
        skill_content = """---
name: test-skill
description: A test skill
license: MIT
allowed-tools:
  - read_file
  - write_file
metadata:
  author: Test Author
  version: "1.0"
capabilities: [presentation.authoring]
required_skills: [html-templates]
related-skills: "research-synthesis, research-to-deck-outline"
---

Skill content here.
"""
        skill_file.write_text(skill_content, encoding="utf-8")

        loader = SkillLoader(tmpdir)
        skill = loader.load_skill(skill_file)

        assert skill is not None
        assert skill.name == "test-skill"
        assert skill.license == "MIT"
        assert skill.allowed_tools == ["read_file", "write_file"]
        assert skill.metadata["author"] == "Test Author"
        assert skill.metadata["version"] == "1.0"
        assert skill.required_skills == ["html-templates"]
        assert skill.related_skills == [
            "research-synthesis",
            "research-to-deck-outline",
        ]
        assert skill.capabilities == ["presentation.authoring"]
        metadata = skill.to_metadata_dict()
        assert metadata["allowed_tools"] == ["read_file", "write_file"]
        assert metadata["capabilities"] == ["presentation.authoring"]
        assert "workflow" not in metadata


def test_allowed_tools_are_normalized_and_rendered_as_routing_metadata(tmp_path):
    skill_dir = tmp_path / "tool-routing"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        """---
name: tool-routing
description: Route a small task
allowed_tools: "write_file, read_file read_file"
---

Use the selected tools.
""",
        encoding="utf-8",
    )
    loader = SkillLoader(tmp_path)
    loader.discover_skills()

    skill = loader.get_skill("tool-routing")
    assert skill.allowed_tools == ["read_file", "write_file"]
    prompt = loader.get_skills_metadata_prompt()
    assert '"allowed_tools": ["read_file", "write_file"]' in prompt


def test_load_invalid_skill():
    """A malformed SKILL.md returns a Hermes-style directory-name placeholder
    (broken=True) instead of dropping silently — otherwise the skill author
    can't tell why their skill vanished from ``## Available Skills``."""
    with tempfile.TemporaryDirectory() as tmpdir:
        skill_dir = Path(tmpdir) / "invalid-skill"
        skill_dir.mkdir()

        skill_file = skill_dir / "SKILL.md"
        skill_file.write_text("No frontmatter here!", encoding="utf-8")

        loader = SkillLoader(tmpdir)
        skill = loader.load_skill(skill_file)

        assert skill is not None
        assert skill.name == "invalid-skill"
        assert skill.broken is True
        assert skill.content == ""


def test_discover_skills():
    """Test discovering multiple skills"""
    with tempfile.TemporaryDirectory() as tmpdir:
        # Create multiple skills
        for i in range(3):
            skill_dir = Path(tmpdir) / f"skill-{i}"
            skill_dir.mkdir()
            create_test_skill(
                skill_dir, f"skill-{i}", f"Test skill {i}", f"Content {i}"
            )

        loader = SkillLoader(tmpdir)
        skills = loader.discover_skills()

        assert len(skills) == 3
        assert len(loader.list_skills()) == 3


def test_get_skill():
    """Test getting a loaded skill"""
    with tempfile.TemporaryDirectory() as tmpdir:
        skill_dir = Path(tmpdir) / "test-skill"
        skill_dir.mkdir()
        create_test_skill(skill_dir, "test-skill", "Test", "Content")

        loader = SkillLoader(tmpdir)
        loader.discover_skills()

        skill = loader.get_skill("test-skill")
        assert skill is not None
        assert skill.name == "test-skill"

        # Test non-existent skill
        assert loader.get_skill("nonexistent") is None



def test_get_skills_metadata_prompt():
    """Test generating metadata-only prompt (Progressive Disclosure Level 1)"""
    with tempfile.TemporaryDirectory() as tmpdir:
        # Create test skills with different names to test categorization
        # Use longer content to simulate real skills
        long_content = """
# Detailed Skill Content

This is a comprehensive skill guide with lots of detailed instructions.

## Section 1
Here are detailed instructions for using this skill.

## Section 2
More detailed content and examples.

## Section 3
Even more content to make this realistic.
""" * 3  # Make it substantial

        skills_data = [
            ("pdf", "PDF manipulation toolkit", long_content),
            ("docx", "Document creation tool", long_content),
            ("canvas-design", "Canvas design tool", long_content),
        ]

        for name, desc, content in skills_data:
            skill_dir = Path(tmpdir) / name
            skill_dir.mkdir()
            create_test_skill(skill_dir, name, desc, content)

        loader = SkillLoader(tmpdir)
        loader.discover_skills()

        # Test metadata prompt generation
        metadata_prompt = loader.get_skills_metadata_prompt()

        # Should contain skill names and descriptions
        assert "pdf" in metadata_prompt
        assert "docx" in metadata_prompt
        assert "canvas-design" in metadata_prompt
        assert "PDF manipulation toolkit" in metadata_prompt
        assert "Document creation tool" in metadata_prompt

        # Should contain Progressive Disclosure explanation
        assert "Available Skills" in metadata_prompt

        # Should NOT contain full content (only metadata)
        assert "Detailed Skill Content" not in metadata_prompt
        assert "Section 1" not in metadata_prompt
        assert "Section 2" not in metadata_prompt


def test_nested_document_path_processing():
    """Test processing of nested document references (Level 3+)"""
    with tempfile.TemporaryDirectory() as tmpdir:
        skill_dir = Path(tmpdir) / "test-skill"
        skill_dir.mkdir()

        # Create nested documents
        (skill_dir / "reference.md").write_text("Reference content", encoding="utf-8")
        (skill_dir / "forms.md").write_text("Forms content", encoding="utf-8")

        # Create SKILL.md with nested references
        skill_content = """---
name: test-skill
description: Test skill with nested docs
---

For advanced features, see reference.md.
If you need forms, read forms.md and follow instructions.
"""
        (skill_dir / "SKILL.md").write_text(skill_content, encoding="utf-8")

        loader = SkillLoader(tmpdir)
        skill = loader.load_skill(skill_dir / "SKILL.md")

        assert skill is not None

        # Check that paths are converted to absolute and include instructions
        assert str(skill_dir / "reference.md") in skill.content
        assert str(skill_dir / "forms.md") in skill.content
        assert "use read_file" in skill.content.lower()


def test_script_path_processing():
    """Test processing of script paths in skills"""
    with tempfile.TemporaryDirectory() as tmpdir:
        skill_dir = Path(tmpdir) / "test-skill"
        skill_dir.mkdir()

        # Create scripts directory
        scripts_dir = skill_dir / "scripts"
        scripts_dir.mkdir()
        (scripts_dir / "test_script.py").write_text("# Python script", encoding="utf-8")

        # Create SKILL.md with script reference
        skill_content = """---
name: test-skill
description: Test skill with scripts
---

Run the script: python scripts/test_script.py
"""
        (skill_dir / "SKILL.md").write_text(skill_content, encoding="utf-8")

        loader = SkillLoader(tmpdir)
        skill = loader.load_skill(skill_dir / "SKILL.md")

        assert skill is not None

        # Check that script path is converted to absolute
        assert str((skill_dir / "scripts" / "test_script.py").resolve()) in skill.content


@pytest.mark.skipif(os.name == "nt", reason="Executes POSIX shell quoting; PowerShell is checked separately")
@pytest.mark.parametrize("interpreter", [
    '"$BOX_AGENT_NODE"', '"$BOX_AGENT_PYTHON"', 'node', 'python', 'python3',
])
@pytest.mark.parametrize("argument", [
    'scripts/check.py', "'scripts/check.py'", '"./scripts/check.py"',
])
def test_loaded_script_command_runs_from_task_directory(tmp_path, interpreter, argument):
    skill_dir = tmp_path / "Application Support" / "O'Brien $HOME `literal`" / "ppt-fast"
    (skill_dir / "scripts").mkdir(parents=True)
    script = skill_dir / "scripts/check.py"
    script.write_text('import sys; print(sys.argv[1])\n')
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text(
        '---\nname: ppt-fast\ndescription: test\n---\n'
        f'```bash\n{interpreter} {argument} --invocation\n```\n'
    )
    skill = SkillLoader(tmp_path).load_skill(skill_file)
    assert skill is not None and not skill.broken
    command = skill.content.splitlines()[1]
    assert command.startswith(interpreter + " ")
    # Use Python for the probe regardless of the documented interpreter; this
    # exercises the generated shell argument without depending on a Node install.
    executable_command = shlex.quote(sys.executable) + command[len(interpreter):]
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    result = subprocess.run(
        ["bash", "-c", executable_command], cwd=task_dir,
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "--invocation"


def test_managed_powershell_script_path_is_literal(tmp_path):
    skill_dir = tmp_path / "O'Brien $HOME" / "ppt-fast"
    (skill_dir / "scripts").mkdir(parents=True)
    script = skill_dir / "scripts/check.js"
    script.write_text("// check\n")
    command = '& "$env:BOX_AGENT_NODE" scripts/check.js --invocation uuid'
    output = SkillLoader(tmp_path)._process_skill_paths(command, skill_dir)
    expected = "'" + str(script.resolve()).replace("'", "''") + "'"
    assert output == '& "$env:BOX_AGENT_NODE" ' + expected + ' --invocation uuid'


@pytest.mark.skipif(os.name == "nt" or not shutil.which("node"), reason="Requires POSIX Bash and Node")
def test_managed_node_status_command_executes_with_quoted_script_filename(tmp_path):
    skill_dir = tmp_path / "Application Support" / "ppt-fast"
    (skill_dir / "scripts").mkdir(parents=True)
    script = skill_dir / "scripts/native status.js"
    script.write_text('console.log(JSON.stringify(process.argv.slice(2)));\n')
    command = '"$BOX_AGENT_NODE" "scripts/native status.js" --invocation fresh-uuid'
    output = SkillLoader(tmp_path)._process_skill_paths(command, skill_dir)
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    result = subprocess.run(
        ["bash", "-c", output], cwd=task_dir,
        env={**os.environ, "BOX_AGENT_NODE": shutil.which("node")},
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == ["--invocation", "fresh-uuid"]


def test_script_expansion_preserves_missing_absolute_and_non_command_paths(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/check.js").write_text("// check\n")
    content = '\n'.join([
        '"$BOX_AGENT_NODE" scripts/missing.js',
        '"$BOX_AGENT_NODE" /already/absolute/check.js',
        '"$BOX_AGENT_NODE" "$SCRIPT_PATH"',
        'mynode scripts/check.js',
        'path/node scripts/check.js',
    ])
    assert SkillLoader(tmp_path)._process_skill_paths(content, tmp_path) == content


@pytest.mark.parametrize("resource", ["parent", "external_symlink", "cyclic_symlink"])
def test_skill_load_keeps_outside_or_unresolvable_script_references_unchanged(tmp_path, resource):
    skill_dir = tmp_path / "skill"
    (skill_dir / "scripts").mkdir(parents=True)
    outside = tmp_path / "outside.py"
    outside.write_text("# outside the Skill\n")
    relative = "scripts/../../outside.py"
    if resource != "parent":
        link = skill_dir / "scripts" / "link.py"
        try:
            link.symlink_to(outside if resource == "external_symlink" else link.name)
        except (OSError, NotImplementedError):
            pytest.skip("Symbolic links are not available")
        relative = "scripts/link.py"
    content = "\n".join([
        f"node {relative}", f"python {relative}", f"python3 './{relative}'",
        f'"$BOX_AGENT_NODE" "{relative}"', f'& "$env:BOX_AGENT_PYTHON" "{relative}"',
        f"`{relative}`",
    ])
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text("---\nname: local-scripts\ndescription: test\n---\n" + content)
    skill = SkillLoader(tmp_path).load_skill(skill_file)
    assert skill is not None and not skill.broken
    assert skill.content.strip() == content


def test_script_symlink_within_skill_still_expands(tmp_path):
    skill_dir = tmp_path / "skill"
    (skill_dir / "scripts").mkdir(parents=True)
    target = skill_dir / "helper.py"
    target.write_text("# still inside the Skill\n")
    link = skill_dir / "scripts" / "link.py"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("Symbolic links are not available")
    command = "python scripts/link.py --probe"
    assert SkillLoader(tmp_path)._process_skill_paths(command, skill_dir) == (
        "python " + shlex.quote(str(target.resolve())) + " --probe"
    )


def test_skill_to_prompt_includes_root_directory():
    """Test that to_prompt includes skill root directory path"""
    with tempfile.TemporaryDirectory() as tmpdir:
        skill_dir = Path(tmpdir) / "test-skill"
        skill_dir.mkdir()

        skill_file = skill_dir / "SKILL.md"
        skill_content = """---
name: test-skill
description: A test skill
---

Skill content here.
"""
        skill_file.write_text(skill_content, encoding="utf-8")

        loader = SkillLoader(tmpdir)
        skill = loader.load_skill(skill_file)

        assert skill is not None

        # Test to_prompt includes root directory
        prompt = skill.to_prompt()
        assert "Skill Root Directory" in prompt
        assert str(skill_dir) in prompt
        assert "All files and references in this skill are relative to this directory" in prompt


def _write_manifest(builtin_dir: Path, names: list[str]) -> None:
    import json

    payload = {
        "schema_version": 1,
        "skills": [{"name": name, "path": f"{name}/SKILL.md"} for name in names],
    }
    (builtin_dir / "_manifest.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )


def test_builtin_manifest_filters_orphan_skills():
    """Orphan SKILL.md (left on disk by a non-deleting installer) is ignored."""
    with tempfile.TemporaryDirectory() as tmpdir:
        builtin_dir = Path(tmpdir) / "builtin"
        builtin_dir.mkdir()

        # Two skills exist on disk; manifest only lists one.
        for name in ("kept", "orphan"):
            sd = builtin_dir / name
            sd.mkdir()
            create_test_skill(sd, name, f"{name} desc", f"{name} content")
        _write_manifest(builtin_dir, ["kept"])

        loader = SkillLoader(sources=[(builtin_dir, "builtin")])
        loader.discover_skills()

        assert loader.get_skill("kept") is not None
        assert loader.get_skill("orphan") is None
        assert set(loader.list_skills()) == {"kept"}


def test_builtin_manifest_availability_requires_platform_and_env_path(
    tmp_path, monkeypatch
):
    builtin_dir = tmp_path / "builtin"
    skill_dir = builtin_dir / "hosted"
    skill_dir.mkdir(parents=True)
    create_test_skill(skill_dir, "hosted", "hosted desc", "hosted content")
    manifest = {
        "schema_version": 1,
        "skills": [
            {
                "name": "hosted",
                "path": "hosted/SKILL.md",
                "availability": {
                    "platforms": ["darwin", "win32"],
                    "required_env_paths": ["HOSTED_CLI_HOME"],
                },
            }
        ],
    }
    (builtin_dir / "_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    cli_home = tmp_path / "cli-home"
    cli_home.mkdir()
    monkeypatch.setenv("HOSTED_CLI_HOME", str(cli_home))
    monkeypatch.setattr("box_agent.tools.skill_loader.sys.platform", "linux")
    loader = SkillLoader(sources=[(builtin_dir, "builtin")])
    assert loader.discover_skills() == []

    monkeypatch.setattr("box_agent.tools.skill_loader.sys.platform", "win32")
    monkeypatch.setenv("HOSTED_CLI_HOME", str(tmp_path / "missing"))
    loader = SkillLoader(sources=[(builtin_dir, "builtin")])
    assert loader.discover_skills() == []

    monkeypatch.setenv("HOSTED_CLI_HOME", str(cli_home))
    loader = SkillLoader(sources=[(builtin_dir, "builtin")])
    assert [skill.name for skill in loader.discover_skills()] == ["hosted"]

    original_exists = Path.exists

    def exists(path, *args, **kwargs):
        if path == cli_home:
            raise PermissionError("host runtime cannot be inspected")
        return original_exists(path, *args, **kwargs)

    monkeypatch.setattr(Path, "exists", exists)
    (builtin_dir / "_manifest.json").write_bytes(b"\xff")
    assert loader.maybe_reload()
    assert loader.get_skill("hosted") is None
    assert [skill["name"] for skill in loader.unavailable_skills_metadata()] == ["hosted"]


def test_builtin_manifest_reload_signature_ignores_resource_files():
    """Builtin reload checks should not stat every bundled resource file."""
    with tempfile.TemporaryDirectory() as tmpdir:
        builtin_dir = Path(tmpdir) / "builtin"
        builtin_dir.mkdir()

        sd = builtin_dir / "kept"
        sd.mkdir()
        create_test_skill(sd, "kept", "kept desc", "kept content")
        asset = sd / "scripts" / "large-bundle.js"
        asset.parent.mkdir()
        asset.write_text("bundle v1", encoding="utf-8")
        _write_manifest(builtin_dir, ["kept"])

        loader = SkillLoader(sources=[(builtin_dir, "builtin")])
        loader.discover_skills()

        asset.write_text("bundle v2 with unrelated resource changes", encoding="utf-8")

        assert loader.maybe_reload() is False
        assert loader.get_skill("kept") is not None


def test_builtin_manifest_reload_detects_listed_skill_change():
    """Changing a manifest-listed SKILL.md should still trigger reload."""
    with tempfile.TemporaryDirectory() as tmpdir:
        builtin_dir = Path(tmpdir) / "builtin"
        builtin_dir.mkdir()

        sd = builtin_dir / "kept"
        sd.mkdir()
        create_test_skill(sd, "kept", "old desc", "old content")
        _write_manifest(builtin_dir, ["kept"])

        loader = SkillLoader(sources=[(builtin_dir, "builtin")])
        loader.discover_skills()

        create_test_skill(sd, "kept", "new desc", "new content that changes size")

        assert loader.maybe_reload() is True
        assert loader.get_skill("kept").description == "new desc"


def test_expert_catalog_uses_builtin_manifest_without_walking_resources(tmp_path, monkeypatch):
    builtin = tmp_path / "builtin"
    package = tmp_path / "package"
    package.mkdir()
    create_test_skill(package, "expert", "expert desc", "expert instructions")
    for name in ("old", "new"):
        directory = builtin / name
        directory.mkdir(parents=True)
        create_test_skill(directory, name, f"{name} desc", f"{name} instructions")
    _write_manifest(builtin, ["old"])
    loader = SkillLoader(sources=[(builtin, "builtin")])
    loader.discover_skills()
    _write_manifest(builtin, ["new"])
    original = Path.rglob

    def rglob(path, pattern, *args, **kwargs):
        assert path != builtin, "the builtin manifest already provides skill paths"
        return original(path, pattern, *args, **kwargs)

    monkeypatch.setattr(Path, "rglob", rglob)
    scoped = loader.with_expert_skill_sources([], skill_directories=[package])

    assert set(scoped.list_skills()) == {"expert", "new"}
    assert set(loader.list_skills()) == {"old"}


def test_bound_expert_skill_reloads_when_directory_listing_is_unavailable(tmp_path, monkeypatch):
    directory = tmp_path / "bound"
    directory.mkdir()
    create_test_skill(directory, "bound", "original", "body")
    original_rglob = Path.rglob

    def rglob(path, *args, **kwargs):
        if path == directory:
            raise PermissionError("directory cannot be listed")
        return original_rglob(path, *args, **kwargs)

    monkeypatch.setattr(Path, "rglob", rglob)
    loader = SkillLoader(sources=[])
    scoped = loader.with_expert_skill_sources(["bound"], skill_directories=[directory])
    assert scoped.get_skill("bound").description == "original"

    create_test_skill(directory, "bound", "updated description", "updated body")

    assert scoped.maybe_reload()
    assert scoped.get_skill("bound").description == "updated description"


def test_user_source_reload_detects_new_skill_without_manifest():
    """User skills remain dynamically discoverable without a manifest."""
    with tempfile.TemporaryDirectory() as tmpdir:
        user_dir = Path(tmpdir) / "user"
        user_dir.mkdir()

        sd = user_dir / "first"
        sd.mkdir()
        create_test_skill(sd, "first", "first desc", "first content")

        loader = SkillLoader(sources=[(user_dir, "user")])
        loader.discover_skills()

        sd = user_dir / "second"
        sd.mkdir()
        create_test_skill(sd, "second", "second desc", "second content")

        assert loader.maybe_reload() is True
        assert set(loader.list_skills()) == {"first", "second"}


def test_user_source_not_filtered_by_manifest():
    """Manifest filtering must only apply to builtin sources, never user."""
    with tempfile.TemporaryDirectory() as tmpdir:
        builtin_dir = Path(tmpdir) / "builtin"
        user_dir = Path(tmpdir) / "user"
        builtin_dir.mkdir()
        user_dir.mkdir()

        # Builtin manifest is empty → all builtin skills are orphans.
        sd = builtin_dir / "builtin-orphan"
        sd.mkdir()
        create_test_skill(sd, "builtin-orphan", "x", "x")
        _write_manifest(builtin_dir, [])

        # User skill must still load even with no manifest there.
        sd = user_dir / "user-skill"
        sd.mkdir()
        create_test_skill(sd, "user-skill", "y", "y")

        loader = SkillLoader(sources=[(user_dir, "user"), (builtin_dir, "builtin")])
        loader.discover_skills()

        assert loader.get_skill("user-skill") is not None
        assert loader.get_skill("builtin-orphan") is None


def test_user_skill_cannot_override_reserved_roadmap_runtime():
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        builtin_dir = root / "builtin"
        user_dir = root / "user"
        builtin_dir.mkdir()
        user_dir.mkdir()

        builtin_skill = builtin_dir / "roadmap"
        builtin_skill.mkdir()
        create_test_skill(
            builtin_skill, "roadmap", "builtin roadmap", "trusted builtin content"
        )
        _write_manifest(builtin_dir, ["roadmap"])

        user_skill = user_dir / "roadmap"
        user_skill.mkdir()
        create_test_skill(user_skill, "roadmap", "user roadmap", "override content")

        loader = SkillLoader(sources=[(user_dir, "user"), (builtin_dir, "builtin")])
        loader.discover_skills()

        roadmap = loader.get_skill("roadmap")
        assert roadmap is not None
        assert roadmap.source == "builtin"
        assert roadmap.content == "trusted builtin content"


def test_skill_settings_disable_filters_loaded_skills():
    """officev3 disabled skills must not be listed or loadable via get_skill."""
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        skills_dir = root / "skills"
        skills_dir.mkdir()

        for name in ("enabled-skill", "disabled-skill"):
            sd = skills_dir / name
            sd.mkdir()
            create_test_skill(sd, name, f"{name} desc", f"{name} content")

        settings_path = root / "skill-settings.json"
        settings_path.write_text(
            '{"disabledSkillNames":["disabled-skill"]}', encoding="utf-8"
        )

        loader = SkillLoader(skills_dir, skill_settings_path=settings_path)
        loader.discover_skills()

        assert loader.get_skill("enabled-skill") is not None
        assert loader.get_skill("disabled-skill") is None
        assert set(loader.list_skills()) == {"enabled-skill"}


def test_skill_settings_can_include_disabled_for_expert_sessions():
    """Expert sessions can opt into disabled skills without changing default filtering."""
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        skills_dir = root / "skills"
        skills_dir.mkdir()

        for name in ("enabled-skill", "disabled-skill"):
            sd = skills_dir / name
            sd.mkdir()
            create_test_skill(sd, name, f"{name} desc", f"{name} content")

        settings_path = root / "skill-settings.json"
        settings_path.write_text(
            '{"disabledSkillNames":["disabled-skill"]}', encoding="utf-8"
        )

        loader = SkillLoader(skills_dir, skill_settings_path=settings_path)
        loader.discover_skills()

        assert loader.get_skill("disabled-skill") is None
        assert loader.get_skill("disabled-skill", include_disabled=True) is not None
        assert set(loader.list_skills()) == {"enabled-skill"}
        assert set(loader.list_skills(include_disabled=True)) == {
            "enabled-skill",
            "disabled-skill",
        }
        assert [s.name for s in loader.filter_by_query("disabled")] == []
        assert [
            s.name
            for s in loader.filter_by_query("disabled", include_disabled=True)
        ] == ["disabled-skill"]


def test_skill_settings_change_triggers_reload():
    """Changing officev3 skill settings should affect the next get_skill path."""
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        skills_dir = root / "skills"
        skills_dir.mkdir()

        sd = skills_dir / "toggle-skill"
        sd.mkdir()
        create_test_skill(sd, "toggle-skill", "toggle desc", "toggle content")

        settings_path = root / "skill-settings.json"
        settings_path.write_text('{"disabledSkillNames":[]}', encoding="utf-8")

        loader = SkillLoader(skills_dir, skill_settings_path=settings_path)
        loader.discover_skills()

        assert loader.get_skill("toggle-skill") is not None

        settings_path.write_text(
            '{"disabledSkillNames":["toggle-skill"]}', encoding="utf-8"
        )

        assert loader.maybe_reload() is True
        assert loader.get_skill("toggle-skill") is None


def test_missing_manifest_falls_back_to_unfiltered():
    """No manifest in builtin dir → behave like before (load everything)."""
    with tempfile.TemporaryDirectory() as tmpdir:
        builtin_dir = Path(tmpdir) / "builtin"
        builtin_dir.mkdir()

        sd = builtin_dir / "any-skill"
        sd.mkdir()
        create_test_skill(sd, "any-skill", "x", "x")
        # no _manifest.json written

        loader = SkillLoader(sources=[(builtin_dir, "builtin")])
        loader.discover_skills()

        assert loader.get_skill("any-skill") is not None


@pytest.mark.parametrize("content", [b"not json {", b"\xff", b'{"unrecognized": []}'])
def test_malformed_manifest_without_cache_only_hides_builtins(tmp_path, content):
    builtin = tmp_path / "builtin"
    user = tmp_path / "user"
    skill_dir = builtin / "on-demand"
    skill_dir.mkdir(parents=True)
    user.mkdir()
    create_test_skill(skill_dir, "on-demand", "x", "x")
    create_test_skill(user, "personal", "x", "x")
    (builtin / "_manifest.json").write_bytes(content)
    loader = SkillLoader(sources=[(user, "user"), (builtin, "builtin")])

    loader.discover_skills()

    assert loader.list_skills() == ["personal"]

    _write_manifest(builtin, ["on-demand"])
    assert loader.maybe_reload()
    assert set(loader.list_skills()) == {"personal", "on-demand"}


def test_builtin_manifest_loads_after_access_recovers_with_unchanged_metadata(tmp_path, monkeypatch):
    builtin = tmp_path / "builtin"
    directory = builtin / "kept"
    directory.mkdir(parents=True)
    create_test_skill(directory, "kept", "x", "x")
    manifest = builtin / "_manifest.json"
    _write_manifest(builtin, ["kept"])
    original_read = Path.read_text
    clock = [0.0]
    monkeypatch.setattr("box_agent.tools.skill_loader.perf_counter", lambda: clock[0])

    def read_text(path, *args, **kwargs):
        if path == manifest:
            raise PermissionError("manifest is temporarily locked")
        return original_read(path, *args, **kwargs)

    loader = SkillLoader(sources=[(builtin, "builtin")])
    with monkeypatch.context() as locked:
        locked.setattr(Path, "read_text", read_text)
        loader.discover_skills()
        assert loader.get_skill("kept") is None
        # The next scan records the signature of the restricted source.
        loader.maybe_reload()

    assert not loader.maybe_reload()
    clock[0] = 60.0
    assert loader.maybe_reload()
    assert loader.get_skill("kept") is not None


def test_legacy_builtin_discovery_recovers_after_manifest_metadata_failure(tmp_path, monkeypatch):
    builtin = tmp_path / "builtin"
    directory = builtin / "legacy"
    directory.mkdir(parents=True)
    create_test_skill(directory, "legacy", "x", "x")
    manifest = builtin / "_manifest.json"
    original_stat = Path.stat
    clock = [0.0]
    monkeypatch.setattr("box_agent.tools.skill_loader.perf_counter", lambda: clock[0])

    def stat(path, *args, **kwargs):
        if path == manifest:
            raise PermissionError("manifest metadata is temporarily unavailable")
        return original_stat(path, *args, **kwargs)

    loader = SkillLoader(sources=[(builtin, "builtin")])
    with monkeypatch.context() as locked:
        locked.setattr(Path, "stat", stat)
        loader.discover_skills()
        assert loader.list_skills() == []
        loader.maybe_reload()

    clock[0] = 60.0
    assert loader.maybe_reload()
    assert loader.list_skills() == ["legacy"]


def test_missing_manifest_keeps_previously_valid_empty_allowlist(tmp_path):
    builtin = tmp_path / "builtin"
    directory = builtin / "on-demand"
    directory.mkdir(parents=True)
    create_test_skill(directory, "on-demand", "x", "x")
    _write_manifest(builtin, [])

    loader = SkillLoader(sources=[(builtin, "builtin")])
    assert loader.discover_skills() == []

    (builtin / "_manifest.json").unlink()
    assert loader.maybe_reload()
    assert loader.list_skills() == []


@pytest.mark.skipif(os.name == "nt" or not shutil.which("node"), reason="Requires POSIX Bash and Node")
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("suffix", ["", " && echo done", " --extra"])
def test_loaded_status_command_binds_only_exact_pending_invocation(tmp_path, native, suffix):
    import hashlib
    import time
    import uuid

    skill_dir = tmp_path / "O'Brien $HOME `literal`" / "pptx"
    script = skill_dir / "scripts/native_delegation_status.js"
    script.parent.mkdir(parents=True)
    source = Path(__file__).resolve().parents[1] / "box_agent/skills/document-skills/pptx/scripts" / script.name
    shutil.copyfile(source, script)
    workspace = tmp_path / "task"
    workspace.mkdir()
    home = tmp_path / "runtime"
    marker, session_id = str(uuid.uuid4()), str(uuid.uuid4())
    now = int(time.time() * 1000)
    command = SkillLoader(tmp_path)._process_skill_paths(
        f'"$BOX_AGENT_NODE" scripts/{script.name} --invocation {marker}', skill_dir,
    )
    names = ["bash", "sub_agent"] if native else ["bash"]
    records = [
        {"type": "session", "version": 1, "id": session_id, "cwd": str(workspace)},
        {"type": "request/header", "seq": 1, "time": now, "data": {
            "turn": 1, "step": 1, "header": {"tools": [
                {"name": name, "input_schema": {"type": "object"}} for name in names
            ]},
        }},
        {"type": "tool/call", "seq": 2, "time": now, "data": {
            "turn": 1, "step": 1, "callId": "call-current", "name": "bash",
            "arguments": {"command": command + suffix},
        }},
    ]
    log = home / "sessions" / hashlib.sha256(session_id.encode()).hexdigest() / "session.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text("".join(json.dumps(row) + "\n" for row in records))
    before = log.read_bytes()
    result = subprocess.run(
        ["bash", "-c", command], cwd=workspace,
        env={**os.environ, "BOX_AGENT_NODE": shutil.which("node"), "BOX_AGENT_HOME": str(home),
             "BOX_AGENT_WORKSPACE_DIR": str(workspace)},
        capture_output=True, text=True, timeout=20, check=True,
    )
    receipt = json.loads(result.stdout)
    assert receipt["status"] == ("unknown" if suffix else "present" if native else "absent")
    if not suffix:
        assert receipt["call_id"] == "call-current"
        assert receipt["session_id"] == session_id
    assert log.read_bytes() == before
    assert list(workspace.iterdir()) == []
