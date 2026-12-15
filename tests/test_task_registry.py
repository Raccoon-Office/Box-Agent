import json
import os
from pathlib import Path

from box_agent.acp import _artifact_envelope
from box_agent.events import ArtifactEvent
from box_agent.task_context import TaskContext, normalize_task_id
from box_agent.task_registry import begin_task, finish_task, register_artifact_revision


def _artifact(path: Path, *, rel_path: str = "report.md") -> ArtifactEvent:
    return ArtifactEvent(
        tool_call_id="tool-1",
        kind="document",
        filename=path.name,
        rel_path=rel_path,
        abs_path=str(path),
        uri=path.as_uri(),
        size=path.stat().st_size,
        produced_at="2026-08-21T00:00:00+00:00",
    )


def test_task_id_normalization_rejects_path_traversal() -> None:
    assert normalize_task_id(" task-1 ") == "task-1"
    assert normalize_task_id("../task-1") is None


def test_registry_keeps_artifact_id_stable_and_versions_content(tmp_path: Path) -> None:
    output = tmp_path / "output" / "tasks" / "task-1"
    output.mkdir(parents=True)
    file_path = output / "report.md"
    context = TaskContext(session_id="session-1", task_id="task-1", turn_id="turn-1")

    file_path.write_text("first", encoding="utf-8")
    first = register_artifact_revision(
        tmp_path,
        context,
        _artifact(file_path),
    )
    file_path.write_text("second", encoding="utf-8")
    second = register_artifact_revision(
        tmp_path,
        TaskContext(session_id="session-1", task_id="task-1", turn_id="turn-2"),
        _artifact(file_path),
    )
    finish_task(
        tmp_path,
        context,
        execution_status="completed",
    )

    assert first.artifact_id == second.artifact_id
    assert first.artifact_revision_id != second.artifact_revision_id
    record = json.loads(Path(second.manifest_path).read_text(encoding="utf-8"))
    assert record["schema_version"] == 3
    assert record["execution_status"] == "completed"
    assert "delivery_status" not in record
    assert len(record["artifacts"][0]["revisions"]) == 2


def test_registry_reads_legacy_record_without_reinterpreting_delivery_status(
    tmp_path: Path,
) -> None:
    context = TaskContext(session_id="session-1", task_id="task-1", turn_id="turn-2")
    path = tmp_path / ".box-agent" / "task-registry" / "tasks" / "task-1.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "session_id": "session-1",
                "task_id": "task-1",
                "current_turn_id": "turn-1",
                "execution_status": "paused",
                "delivery_status": "waiting_for_user",
                "artifacts": [],
            }
        ),
        encoding="utf-8",
    )

    begin_task(tmp_path, context)

    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["schema_version"] == 3
    assert record["execution_status"] == "running"
    assert "delivery_status" not in record


def test_artifact_envelope_exposes_canonical_lineage(tmp_path: Path) -> None:
    file_path = tmp_path / "report.md"
    file_path.write_text("content", encoding="utf-8")
    artifact = _artifact(file_path)
    context = TaskContext(session_id="session-1", task_id="task-1", turn_id="turn-1")
    lineage = register_artifact_revision(
        tmp_path,
        context,
        artifact,
    )

    payload = _artifact_envelope(
        artifact,
        session_id=context.session_id,
        task_id=context.task_id,
        turn_id=context.turn_id,
        lineage=lineage,
    )

    assert payload["artifact_id"] == lineage.artifact_id
    assert payload["artifact_revision_id"] == lineage.artifact_revision_id
    assert payload["task_id"] == "task-1"


def test_presentation_edits_are_scoped_to_the_current_revision_and_session(tmp_path):
    from box_agent.task_registry import changed_presentation_files

    ctx = TaskContext("s", "deck", "first")
    html, pptx = tmp_path / "index.html", tmp_path / "report.pptx"
    for file in (html, pptx, tmp_path / "notes.md"):
        file.write_text("100")
        register_artifact_revision(tmp_path, ctx, _artifact(file, rel_path=file.name))
    (tmp_path / "notes.md").write_text("120")
    pptx.touch()
    assert not changed_presentation_files(tmp_path, ctx)
    pptx.write_text("120")
    assert changed_presentation_files(tmp_path, ctx) == ["report.pptx"]
    assert not changed_presentation_files(tmp_path, TaskContext("other", "deck", "next"))
    html.write_text("130")
    conflict = changed_presentation_files(tmp_path, ctx)
    assert "report.pptx" in conflict and "index.html" in conflict
    # The active revision can return to a previously registered version.
    register_artifact_revision(tmp_path, ctx, _artifact(pptx, rel_path=pptx.name))
    pptx.write_text("100")
    register_artifact_revision(tmp_path, ctx, _artifact(pptx, rel_path=pptx.name))
    assert "report.pptx" not in changed_presentation_files(tmp_path, ctx)


def test_presentation_notice_skips_unsafe_missing_and_unrelated_files(tmp_path):
    from box_agent.task_registry import changed_presentation_files

    root = tmp_path / "workspace"
    root.mkdir()
    ctx = TaskContext("s", "t", "1")
    outside = tmp_path / "other.pptx"
    outside.write_text("100")
    (root / "link.pptx").symlink_to(outside)
    for name in ("../other.pptx", "link.pptx", "missing.pptx", "other/page.html", str(outside)):
        register_artifact_revision(root, ctx, _artifact(outside, rel_path=name))
    outside.write_text("120")
    (root / "other").mkdir()
    (root / "other/page.html").write_text("120")
    assert not changed_presentation_files(root, ctx)


def test_presentation_checks_only_reread_changed_files(tmp_path, monkeypatch):
    from box_agent.task_registry import changed_presentation_files

    ctx = TaskContext("s", "deck", "first")
    deck, html = tmp_path / "report.pptx", tmp_path / "index.html"
    for path in (deck, html):
        path.write_bytes(b"100")
        register_artifact_revision(tmp_path, ctx, _artifact(path, rel_path=path.name))

    reads = []
    original_open = Path.open

    def track_open(path, mode="r", *args, **kwargs):
        if mode == "rb" and path in (deck, html):
            reads.append(path)
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", track_open)
    assert changed_presentation_files(tmp_path, ctx) == []
    next_turn = TaskContext("s", "deck", "next")
    assert changed_presentation_files(tmp_path, next_turn) == []
    assert reads == [deck, html]

    # Office can replace a file with another of the same size and modification time.
    previous = deck.stat()
    replacement = tmp_path / "new.pptx"
    replacement.write_bytes(b"120")
    os.utime(replacement, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    replacement.replace(deck)
    assert changed_presentation_files(tmp_path, next_turn) == [deck.name]
    assert changed_presentation_files(tmp_path, TaskContext("s", "deck", "later")) == [deck.name]
    assert reads == [deck, html, deck]

    # A new delivery changes the baseline even when the file stays the same.
    register_artifact_revision(tmp_path, next_turn, _artifact(deck, rel_path=deck.name))
    assert changed_presentation_files(tmp_path, next_turn) == []


def test_presentation_read_failure_is_retried_on_next_turn(tmp_path, monkeypatch):
    from box_agent.task_registry import changed_presentation_files

    ctx = TaskContext("s", "deck", "first")
    deck = tmp_path / "report.pptx"
    deck.write_bytes(b"original")
    register_artifact_revision(tmp_path, ctx, _artifact(deck, rel_path=deck.name))
    deck.write_bytes(b"edited")
    original_open = Path.open

    def locked(path, *args, **kwargs):
        if path == deck:
            raise PermissionError
        return original_open(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", locked)
        assert changed_presentation_files(tmp_path, ctx) == []
    assert changed_presentation_files(tmp_path, ctx) == [deck.name]


def test_presentation_saved_during_hashing_is_checked_again(tmp_path, monkeypatch):
    from box_agent import task_registry

    ctx = TaskContext("s", "deck", "first")
    deck = tmp_path / "report.pptx"
    deck.write_bytes(b"original")
    register_artifact_revision(tmp_path, ctx, _artifact(deck, rel_path=deck.name))
    deck.write_bytes(b"editing")
    original_hash = task_registry._content_sha256

    def save_during_read(path):
        digest = original_hash(path)
        path.write_bytes(b"finished")
        return digest

    with monkeypatch.context() as patch:
        patch.setattr(task_registry, "_content_sha256", save_during_read)
        assert task_registry.changed_presentation_files(tmp_path, ctx) == []
    assert task_registry.changed_presentation_files(tmp_path, ctx) == [deck.name]
