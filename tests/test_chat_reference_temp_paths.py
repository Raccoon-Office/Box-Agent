"""Cleaning up a temp copy or a scratch file must not be read as deleting a chat file.

Regression for benchmark runs where `rm -rf "$TMP"` (TMP from mktemp) and
`rm "$BOX_AGENT_SCRATCH_DIR/test_utils.py"` were refused with
CHAT_REFERENCE_PROTECTED for the workspace's todo.py / utils.py.
"""

from pathlib import Path

import pytest

from box_agent.tools.chat_references import ChatReferences, mutations


def _guard(tmp_path: Path, *names: str) -> ChatReferences:
    guard = ChatReferences(tmp_path)
    for name in names:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("keep")
        guard.retain(path)
    return guard


@pytest.mark.parametrize("command", [
    'TMP=$(mktemp -d)\ncp todo.py "$TMP/todo.py"\ncd "$TMP"\npython3 todo.py list\nrm -rf "$TMP"',
    'TMP="$(mktemp -d "$PWD/.box-agent-scratch/todo-test.XXXXXX")"; cd "$TMP"; rm -rf "$TMP"',
    'T=`mktemp`; echo x > "$T"; rm -f "$T"',
    'rm "$BOX_AGENT_SCRATCH_DIR/test_utils.py"',
    'rm -f "${BOX_AGENT_SCRATCH_DIR}/out.json"',
    'T="$BOX_AGENT_SCRATCH_DIR/todo-test-$$"; mkdir -p "$T"; cp todo.py "$T"/; cd "$T"; rm -rf "$T"',
    'rm -rf "/tmp/todo-$RANDOM"',
])
def test_temp_and_scratch_cleanup_does_not_touch_workspace_chat_files(tmp_path, command):
    guard = _guard(tmp_path, "todo.py", "utils.py")
    denied, _ = guard.check("bash", {"command": command})
    assert denied is None, denied.error


@pytest.mark.parametrize("command", [
    'rm -rf "$X"',                                          # unknown variable
    'TMP=$(mktemp -d); TMP=.; rm -rf "$TMP"',               # reassigned to the workspace
    'rm "$BOX_AGENT_SCRATCH_DIR/../../todo.py"',            # climbs out of scratch
    'TMP=$(mktemp -d "$PWD/x.XXXX"); rm "$TMP/../todo.py"',  # climbs out of a fresh dir
    'T="$BOX_AGENT_SCRATCH_DIR/../.."; rm -rf "$T"',
    'rm todo.py',
])
def test_unsafe_or_unknown_targets_still_protect_chat_files(tmp_path, command):
    guard = _guard(tmp_path, "todo.py")
    denied, _ = guard.check("bash", {"command": command})
    assert denied is not None and "CHAT_REFERENCE_PROTECTED" in denied.error


def test_scratch_cleanup_still_protects_chat_links_inside_scratch(tmp_path):
    guard = _guard(tmp_path, ".box-agent-scratch/abc/report.html")
    denied, _ = guard.check("bash", {"command": 'rm -rf "$BOX_AGENT_SCRATCH_DIR"'})
    assert denied is not None and "report.html" in denied.error


def test_mutation_targets_for_scratch_and_fresh_temp_paths(tmp_path):
    scratch = (tmp_path / ".box-agent-scratch").absolute()
    assert mutations("bash", {"command": 'rm "$BOX_AGENT_SCRATCH_DIR/a.py"'}, tmp_path)[0].path == scratch
    assert mutations("bash", {"command": 'D=$(mktemp -d); rm -rf "$D"'}, tmp_path) == []
