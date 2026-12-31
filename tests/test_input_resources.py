"""Prepared file links reach the model; bad references never consume a turn."""
import asyncio
from copy import deepcopy
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from acp.schema import ResourceContentBlock

from box_agent.input_resources import normalize_file_inputs, verify_input_versions
from box_agent.tools.permissions import CapabilityPolicy, GrantStore, PermissionEngine
from box_agent.injections import InjectionManager
from tests.acp_helpers import acp_params
from tests.test_acp_history_edit import CaptureLLM, adapter, edit, request


def link(path: Path, **fields):
    return {"type": "resource_link", "uri": path.as_uri(), "name": path.name,
            "mimeType": "text/csv", **fields}


def model_file_context(messages):
    user = next(m.content for m in messages if m.role == "user")
    text = user if isinstance(user, str) else "".join(block["text"] for block in user if block["type"] == "text")
    facts, _ = json.JSONDecoder().raw_decode(text[text.index('{"files":'):])
    return text, facts["files"]


def test_all_files_keep_names_and_encoded_paths_without_duplicate_entries(tmp_path):
    punctuation = "%#" if os.name == "nt" else "%#?"
    paths = [tmp_path / f"资料 {index}{punctuation}.csv" for index in range(9)]
    for path in paths:
        path.write_text("id,value\n1,37\n")
    files = normalize_file_inputs([*[link(path) for path in paths], link(paths[0])], tmp_path)
    assert len(files) == 9
    assert [item["name"] for item in files] == [path.name for path in paths]
    assert [item["path"] for item in files] == [str(path) for path in paths]
    assert files[-1]["mimeType"] == "text/csv"


@pytest.mark.parametrize("uri", [
    "https://example.com/file.csv", "file://remote-host/file.csv", "file:relative.csv",
    "file://user:pass@server/share/file.csv", "file://server:123/share/file.csv",
    "file://./share/file.csv", "file://server/../file.csv", "file://server/share/../file.csv",
    "file:///tmp/../file.csv", "file:///tmp/%2e%2e/file.csv", "file:///tmp/%FF.csv",
    "file:///tmp/%ZZ.csv", "file:///tmp/%00.csv", "file:///tmp/a.csv?query=1",
    "file:///tmp/a.csv#fragment", "file:///tmp/a%5cb.csv", "file:///tmp/a\nb.csv",
])
def test_invalid_or_remote_uris_are_explicitly_rejected(tmp_path, uri):
    with pytest.raises(ValueError, match="INVALID_INPUT_RESOURCE"):
        normalize_file_inputs([link(tmp_path / "x", uri=uri)], tmp_path)


@pytest.mark.skipif(os.name == "nt", reason="Non-Windows hosts reject UNC authorities")
def test_unc_host_is_not_a_local_path_even_with_full_access(tmp_path):
    with pytest.raises(ValueError, match="unsupported_uri"):
        normalize_file_inputs([link(tmp_path / "x", uri="file://nas/share/a.docx")],
                              tmp_path, allow_full_access=True)


@pytest.mark.parametrize("space", ["%20", "%09", "%E3%80%80"])
def test_unc_host_rejects_encoded_whitespace_before_io(tmp_path, monkeypatch, space):
    block = link(tmp_path / "a.docx", uri=f"file://nas{space}box/share/a.docx")
    monkeypatch.setattr(Path, "resolve", lambda *a, **kw: pytest.fail("unexpected network lookup"))
    with pytest.raises(ValueError, match="unsupported_uri"):
        normalize_file_inputs([block], tmp_path, allow_full_access=True)


@pytest.mark.skipif(os.name != "nt", reason="Windows UNC paths")
@pytest.mark.parametrize("full_access", [False, True])
@pytest.mark.parametrize("host", ["NAS", "法务部.local", "NAS.法务部.local", "xn--zfrr32dvqz.local"])
def test_unc_original_round_trip_and_session_scope(tmp_path, monkeypatch, full_access, host):
    from box_agent.api.input import UserInput
    from box_agent.input_preparation import prepare_user_input

    source = Path(rf"\\{host}\法务部\合同 % #.docx")
    ascii_host = host.lower().encode("idna").decode("ascii")
    uri = f"file://{ascii_host}/" + source.as_uri().split("/", 3)[3]
    alias = str(source).replace(host, host.lower(), 1)
    sample = tmp_path / "sample.docx"
    sample.write_bytes(b"original")
    grants = GrantStore()
    engine = None if full_access else PermissionEngine(CapabilityPolicy(), tmp_path, grant_store=grants)
    if not full_access or host.startswith("xn--"):
        grants.replace_attachment_files([str(source)])
    options = dict(attachment_grants=grants, allow_full_access=full_access)
    # Exercise the native path and grant logic, substituting only SMB filesystem I/O.
    resolve, stat, op = Path.resolve, Path.stat, Path.open
    def local(path):
        if path.drive.startswith("\\\\"):
            assert path == source
            return sample
        return path
    monkeypatch.setattr(Path, "resolve", lambda path, **kw: path if local(path) == sample else resolve(path, **kw))
    monkeypatch.setattr(Path, "stat", lambda path, **kw: stat(local(path), **kw))
    monkeypatch.setattr(Path, "open", lambda path, *a, **kw: op(local(path), *a, **kw))
    block = link(source, uri=uri, mimeType="application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    record, _ = prepare_user_input(UserInput((block,)), tmp_path, engine, **options)
    files = record["context"]["files"]
    assert files[0]["path"] == (alias if full_access else str(source))
    assert verify_input_versions(files, tmp_path, engine, **options) == []
    assert record["resourceImages"] == {}
    image, _ = prepare_user_input(UserInput(({**block, "mimeType": "image/png"},)), tmp_path, engine, **options)
    assert image["resourceImages"] == {uri: 0}
    with pytest.raises(ValueError, match="invalid_path"):
        normalize_file_inputs([link(source, uri="file:////nas/share/a.docx")], tmp_path, engine, **options)
    if not full_access:
        versions = grants.attachment_versions
        original_open = os.open
        monkeypatch.setattr(os, "open", lambda path, *a, **kw: original_open(
            local(path) if isinstance(path, Path) else path, *a, **kw,
        ))
        versions.observe(source)
        assert versions.check_write(source) is None
        sample.write_bytes(b"externally edited")
        assert "ATTACHMENT_EXTERNAL_CHANGED" in versions.check_write(source)
        assert verify_input_versions(files, tmp_path, engine, **options) == [str(source)]
        assert engine.check("filesystem.read", {"path": alias}, tool_name="read_file").allowed
        assert not grants.has_attachment_file_grant(Path(alias.replace("docx", "DOCX")))
        if alias != str(source):
            monkeypatch.setattr(grants.attachment_versions, "check_write", lambda _: None)
            assert not engine.check("filesystem.write", {"path": alias}).allowed
            # SMB can also return the lowercase host while preparing the input.
            monkeypatch.setattr(Path, "resolve", lambda path, **kw: Path(alias) if path == source else resolve(path, **kw))
            assert normalize_file_inputs([block], tmp_path, engine, **options)[0]["path"] == alias
        with pytest.raises(ValueError, match="permission_denied"):
            normalize_file_inputs([link(source.with_name("other.docx"))], tmp_path, engine, **options)
        grants.replace_attachment_files([])
        with pytest.raises(ValueError, match="permission_denied"):
            normalize_file_inputs([block], tmp_path, engine, **options)


@pytest.mark.skipif(os.name != "nt", reason="Windows UNC paths")
@pytest.mark.parametrize("full_access", [False, True])
def test_unregistered_unc_is_only_probed_in_explicit_full_access(tmp_path, monkeypatch, full_access):
    path = Path(r"\\nas\share\file.txt")
    calls = []
    original = Path.resolve

    def offline(target, **kwargs):
        if target.drive.startswith("\\\\"):
            calls.append(str(target))
            raise OSError("offline")
        return original(target, **kwargs)

    monkeypatch.setattr(Path, "resolve", offline)
    with pytest.raises(ValueError, match="offline" if full_access else "permission_denied"):
        normalize_file_inputs([link(path)], tmp_path, allow_full_access=full_access, attachment_grants=GrantStore())
    assert calls == ([str(path)] if full_access else [])


def test_other_session_symlink_hardlink_and_directory_are_rejected(tmp_path):
    owned = tmp_path / "current"
    owned.mkdir()
    other = tmp_path / "other.csv"
    other.write_text("foreign")
    escape = owned / "escape.csv"
    escape.symlink_to(other)
    hardlink = owned / "hard.csv"
    hardlink.hardlink_to(other)
    for path in [other, escape, hardlink, owned, owned / "missing"]:
        with pytest.raises(ValueError, match="INVALID_INPUT_RESOURCE"):
            normalize_file_inputs([link(path)], owned)


def test_permission_policy_and_actual_open_are_both_required(tmp_path, monkeypatch):
    path = tmp_path / "file.csv"
    path.write_text("37")
    deny = SimpleNamespace(check=lambda **_: SimpleNamespace(allowed=False))
    with pytest.raises(ValueError, match="permission_denied"):
        normalize_file_inputs([link(path)], tmp_path, deny)
    def denied(*args, **kwargs):
        raise PermissionError("file not readable")
    monkeypatch.setattr(Path, "open", denied)
    with pytest.raises(ValueError, match="file not readable"):
        normalize_file_inputs([link(path)], tmp_path)


def test_resource_count_limit_does_not_silently_drop_files(tmp_path):
    with pytest.raises(ValueError, match="too_many_files"):
        normalize_file_inputs([link(tmp_path / "a")] * 521, tmp_path)


def test_external_original_requires_session_authorization_and_keeps_its_path(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "original.csv"
    source.write_text("original")
    grants = GrantStore()
    engine = PermissionEngine(CapabilityPolicy(), workspace, grant_store=grants)
    with pytest.raises(ValueError, match="permission_denied"):
        normalize_file_inputs([link(source)], workspace, engine)
    grants.add_filesystem_dir_grant(tmp_path, "prompt")
    files = normalize_file_inputs([link(source)], workspace, engine)
    assert files[0]["path"] == str(source.resolve())
    assert files[0]["uri"] == source.as_uri()
    assert list(workspace.iterdir()) == []
    verify_input_versions(files, workspace, engine)
    source.write_text("changed")
    assert verify_input_versions(files, workspace, engine) == [str(source)]
    grants.clear_prompt_grants()
    with pytest.raises(ValueError, match="INPUT_RESOURCE_VERSION_UNAVAILABLE"):
        verify_input_versions(files, workspace, engine)


def test_external_links_cannot_escape_authorized_directory_or_bypass_file_checks(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    selected = tmp_path / "selected"
    selected.mkdir()
    outside = tmp_path / "unselected.txt"
    outside.write_text("private")
    escape = selected / "escape.txt"
    escape.symlink_to(outside)
    hard = selected / "hard.txt"
    hard.hardlink_to(outside)
    engine = PermissionEngine(CapabilityPolicy(allowed_directories=(str(selected),)), workspace)
    for file in (outside, escape, hard, selected, selected / "missing.txt"):
        with pytest.raises(ValueError, match="INVALID_INPUT_RESOURCE"):
            normalize_file_inputs([link(file)], workspace, engine)


@pytest.mark.parametrize("mode", ["default", "unrestricted_filesystem", "full_access"])
@pytest.mark.asyncio
async def test_external_original_reaches_model_only_in_authorized_session(tmp_path, mode):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "original.txt"
    source.write_text("source content")
    llm = CaptureLLM()
    host = adapter(workspace, llm)
    try:
        allowed = await host.new_session(**acp_params(SimpleNamespace(
            cwd=str(workspace), field_meta={"session_id": "external-authorized",
                "permission_mode": mode,
                "filesystem_policy": {"allowed_directories": [str(tmp_path)]}},
        )))
        denied = await host.new_session(**acp_params(SimpleNamespace(
            cwd=str(workspace), field_meta={"session_id": "external-denied", "permission_mode": "default"},
        )))
        with pytest.raises(ValueError, match="permission_denied"):
            await host.prompt(session_id=denied.session_id, prompt=[link(source)], turnId="retry")
        assert not llm.requests
        await host.prompt(session_id=allowed.session_id, prompt=[link(source)], turnId="accepted")
        text, files = model_file_context(llm.requests[-1])
        assert [item["path"] for item in files] == [str(source.resolve())]
        assert "hardLinkCount" not in text
        assert source.read_text() == "source content"
        assert not (workspace / source.name).exists()
        await host.prompt(session_id=denied.session_id,
                          prompt=[{"type": "text", "text": "still usable"}], turnId="retry")
        assert "still usable" in str(llm.requests[-1])
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_recheck_timeout_withholds_image_without_blocking_summary_or_text(tmp_path, monkeypatch):
    import asyncio
    from threading import BoundedSemaphore, Event
    from box_agent import input_preparation
    from box_agent.api.input import UserInput
    from box_agent.context_input import DefaultContextEngine
    from box_agent.schema import Message
    from box_agent.tools.engine.preparation import prepare_tools
    from tests.test_image_context import RecordingLLM, image_block, image_blocks

    source = tmp_path / "picture.png"
    source.write_bytes(b"source")
    value = UserInput(({"type": "text", "text": "keep this"}, link(source, mimeType="image/png")))
    facts, _ = input_preparation.prepare_user_input(value, tmp_path)
    context = DefaultContextEngine(llm=RecordingLLM())
    context.configure_run()
    message = Message(role="user", content=value.user_text, input_facts=facts)
    facts["images"] = context.image_context.register(message, [image_block("red")], source="user_upload")
    message.input_facts = facts
    request = await context.aprepare_request([message], prepared_tools=prepare_tools([]), token_limit=20000)
    assert image_blocks(request.messages)
    entered, release = Event(), Event()
    original = Path.open

    def stalled(path, *args, **kwargs):
        if path == source:
            entered.set()
            release.wait(5)
        return original(path, *args, **kwargs)

    slots = BoundedSemaphore(1)
    monkeypatch.setattr(input_preparation, "_READ_SLOTS", slots)
    monkeypatch.setattr(input_preparation, "_READ_TIMEOUT", 0.2)
    monkeypatch.setattr(Path, "open", stalled)
    try:
        await request.recheck_inputs()
        assert entered.is_set() and not slots.acquire(blocking=False)
        request.on_committed()
        assert not image_blocks(request.messages) and "keep this" in str(request.messages)
        summary = await context.aprepare_summary([message], RecordingLLM(), preview=True)
        assert not image_blocks(summary) and "keep this" in str(summary)
    finally:
        release.set()
    assert await asyncio.to_thread(slots.acquire, timeout=2)
    slots.release()
    assert not image_blocks(request.messages)


@pytest.mark.parametrize("late", [False, True], ids=["projection", "dispatch"])
def test_unavailable_image_is_not_delivered_with_other_inputs(tmp_path, late):
    from box_agent.api.input import UserInput
    from box_agent.context_input import DefaultContextEngine
    from box_agent.input_preparation import prepare_user_input
    from box_agent.schema import Message
    from box_agent.tools.engine.preparation import prepare_tools
    from tests.test_image_context import RecordingLLM, image_block, image_blocks

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    revoked, kept = tmp_path / "a.png", tmp_path / "b.png"
    for path in (revoked, kept):
        path.write_bytes(b"fixture")
    (tmp_path / "alias.png").hardlink_to(revoked)
    grants = GrantStore()
    grants.replace_attachment_files([str(revoked), str(kept)])
    permission = PermissionEngine(CapabilityPolicy(), workspace, grant_store=grants)
    inline, private, other = image_block("red"), image_block("green"), image_block("blue")
    value = UserInput((
        {"type": "text", "text": "continue with the rest"},
        {"type": "image", "mimeType": inline["media_type"], "data": inline["data"]},
        link(revoked, mimeType="image/png"), link(kept, mimeType="image/png"),
    ))
    facts, images = prepare_user_input(value, workspace, permission, attachment_grants=grants)
    facts["image_result"] = "private description"
    context = DefaultContextEngine(llm=RecordingLLM(), input_permission_engine=permission,
                                   input_attachment_grants=grants)
    context.configure_run()
    message = Message(role="user", content=value.user_text, input_facts=facts)
    facts["images"] = context.image_context.register(message, [*images, private, other], source="user_upload")
    message.input_facts = deepcopy(facts)

    def project():
        return context.prepare_request([message], prepared_tools=prepare_tools([]), token_limit=20000)

    if not late:
        grants.replace_attachment_files([str(kept)])
    request = project()
    assert request.blocked_reason is None
    if late:
        assert len(image_blocks(request.messages)) == 3
        grants.replace_attachment_files([str(kept)])
    request.on_committed()

    def check(messages):
        assert [b["data"] for b in image_blocks(messages)] == [inline["data"], other["data"]]
        assert "private description" not in str([m.content for m in messages])
        assert "continue with the rest" in str(messages)

    check(request.messages)
    check(context.preview_summary([message], RecordingLLM()))
    assert len(request.image_context["selected"]) == 2
    assert "INPUT_RESOURCE_VERSION_UNAVAILABLE" in str(request.messages)
    retry = project()
    assert retry.blocked_reason is None
    check(retry.messages)
    retry.on_committed()
    retry.on_response()
    check(project().messages)
    check(context.prepare_summary([message], RecordingLLM()))
    assert message.input_facts == facts


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["tool", "ordered", "reversed", "partial", "proxy"])
async def test_mixed_sdk_images_withhold_only_revoked_file_at_dispatch(tmp_path, mode):
    from box_agent.agent import Agent
    from box_agent.api import UserInput
    from box_agent.context_input import DefaultContextEngine
    from box_agent.input_images import ImageAttachmentContext
    from box_agent.tools.engine.preparation import prepare_tools
    from tests.test_image_context import RecordingLLM, image_block, image_blocks

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    revoked, kept = tmp_path / "private.png", tmp_path / "kept.png"
    for path in (revoked, kept):
        path.write_bytes(b"fixture")
    (tmp_path / "alias.png").hardlink_to(revoked)
    grants = GrantStore()
    grants.replace_attachment_files([str(revoked), str(kept)])
    permission = PermissionEngine(CapabilityPolicy(), workspace, grant_store=grants)
    agent = Agent(llm_client=CaptureLLM(), system_prompt="system", tools=[], workspace_dir=str(workspace))
    agent._input_permission_engine = permission
    agent._input_attachment_grants = grants
    inline, sidecar, private, other = [image_block(color) for color in ("red", "yellow", "green", "blue")]

    async def prepare(paths, text):
        tool = {"arguments": {"image_paths": paths}} if mode == "tool" else None
        pixels = [private, other]
        if mode == "reversed":
            pixels = [dict(other, source_path=paths[1]), dict(private, source_path=paths[0])]
        elif mode == "partial":
            pixels = [private]
        return ImageAttachmentContext("private caption", pixels, mode != "proxy", tool)

    agent._input_image_preparer = prepare
    value = UserInput((
        {"type": "text", "text": "continue"},
        {"type": "image", "mimeType": inline["media_type"], "data": inline["data"]},
        link(revoked, mimeType="image/png"), link(kept, mimeType="image/png"),
    ))
    await agent.aadd_user_message(value, image_content=[{"type": "text", "text": "label"}, sidecar])
    context = DefaultContextEngine(llm=RecordingLLM(), image_context=agent.image_context,
                                   input_permission_engine=permission, input_attachment_grants=grants)
    context.configure_run()

    def project():
        return context.prepare_request(agent.messages, prepared_tools=prepare_tools([]), token_limit=20000)

    request = project()
    assert len(image_blocks(request.messages)) == {"partial": 3, "proxy": 2}.get(mode, 4)
    grants.replace_attachment_files([str(kept)])
    request.on_committed()
    retained = [inline, sidecar] if mode in ("partial", "proxy") else [inline, sidecar, other]
    expected = sorted(block["data"] for block in retained)
    assert sorted(block["data"] for block in image_blocks(request.messages)) == expected
    assert "private caption" not in str([message.content for message in request.messages])
    request.on_response()
    assert sorted(block["data"] for block in image_blocks(project().messages)) == expected
    positions = agent.messages[-1].input_facts["resourceImages"]
    if mode in ("partial", "proxy"):
        assert not positions
    elif mode == "reversed":
        assert positions == {revoked.as_uri(): 3, kept.as_uri(): 2}
    else:
        assert positions == {revoked.as_uri(): 2, kept.as_uri(): 3}


@pytest.mark.asyncio
@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("source_type", ["link", "legacy", "mixed"])
async def test_revoked_image_does_not_reappear_in_model_or_replayed_history(tmp_path, monkeypatch, native, source_type):
    import base64

    from box_agent.input_images import ImageAttachmentContext
    from tests.test_image_context import image_block, image_blocks

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "photo.png"
    picture = image_block("green")
    source.write_bytes(base64.b64decode(picture["data"]))
    (tmp_path / "alias.png").hardlink_to(source)
    llm = CaptureLLM()
    llm.capabilities = {"image_input": True}
    host = adapter(workspace, llm)
    try:
        sid = (await host.new_session(str(workspace), permissionMode="default")).session_id
        state = host._sessions[sid]
        original = host._run_image_attachment_tool

        async def revoke_after_read(**kwargs):
            result = await original(**kwargs)
            assert result.tool_result["success"]
            state.grant_store.replace_attachment_files([])
            return ImageAttachmentContext("sensitive caption", result.image_content if native else None,
                                          native, result.tool_result)

        monkeypatch.setattr(host, "_run_image_attachment_tool", revoke_after_read)
        prompt = [{"type": "text", "text": "please continue"}]
        if source_type == "link":
            prompt.append(link(source, mimeType="image/png"))
        kept = image_block("red")
        if source_type == "mixed":
            other = workspace / "other.png"
            other.write_bytes(base64.b64decode(kept["data"]))
            prompt.append(link(other, mimeType="image/png"))
        legacy = {"imageAttachmentPaths": [str(source)]} if source_type != "link" else {}
        await host.prompt(sid, prompt, turnId="photo", attachment_file_grants=[str(source)], **legacy)
        assert len(llm.requests) == 1
        assert "INPUT_RESOURCE_VERSION_UNAVAILABLE" in str(llm.requests[0])
        log = state.agent.session_log
        stored = next(m.input_facts for m in log.replay().messages if m.input_facts)
        assert stored["image_result"] == "sensitive caption"
        assert any(e["type"] == "input/adopted" and e["data"].get("withheldImagePaths") == [str(source)]
                   for e in log.events)
    finally:
        await host.aclose()
    restored = adapter(workspace, llm)
    try:
        await restored.load_session(str(workspace), sid)
        await restored.prompt(sid, [{"type": "text", "text": "next"}], turnId="next",
                              attachment_file_grants=[str(source)])
        assert len(llm.requests) == 2
        for messages in llm.requests:
            assert "please continue" in str(messages)
            expected = [kept["data"]] if source_type == "mixed" and native else []
            assert [block["data"] for block in image_blocks(messages)] == expected
            assert "sensitive caption" not in str(messages)
    finally:
        await restored.aclose()


def test_external_reference_rechecks_permission_at_model_adoption(tmp_path):
    from box_agent.api.input import UserInput
    from box_agent.context_input import DefaultContextEngine
    from box_agent.input_preparation import prepare_user_input
    from box_agent.schema import Message
    from box_agent.tools.engine.preparation import prepare_tools

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "original.txt"
    source.write_text("original")
    grants = GrantStore()
    grants.add_filesystem_dir_grant(tmp_path, "prompt")
    permission = PermissionEngine(CapabilityPolicy(), workspace, grant_store=grants)
    facts, _ = prepare_user_input(UserInput((link(source),)), workspace, permission)
    context = DefaultContextEngine(input_permission_engine=permission)
    context.configure_run()
    messages = [Message(role="user", content="read", input_facts=facts)]
    projection = context.prepare_request(messages, prepared_tools=prepare_tools([]), token_limit=20000)
    assert projection.blocked_reason is None
    assert projection.on_committed is not None
    grants.clear_prompt_grants()
    projection.on_committed()
    assert "INPUT_RESOURCE_VERSION_UNAVAILABLE" in str(projection.messages)
    retry = context.prepare_request(messages, prepared_tools=prepare_tools([]), token_limit=20000)
    assert retry.blocked_reason is None
    assert "INPUT_RESOURCE_VERSION_UNAVAILABLE" in str(retry.messages)
    assert not permission.check("filesystem.read", {"path": str(source)}).allowed
    retry.on_committed()
    retry.on_response()
    settled = context.prepare_request(messages, prepared_tools=prepare_tools([]), token_limit=20000)
    assert "INPUT_RESOURCE_VERSION_UNAVAILABLE" not in str(settled.messages)


@pytest.mark.asyncio
@pytest.mark.parametrize("supplement", [False, True])
async def test_missing_accepted_file_keeps_text_and_other_file_changes(tmp_path, supplement):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "missing.txt"
    source.write_text("original")
    source.with_name("alias.txt").hardlink_to(source)
    other = tmp_path / "other.txt"
    other.write_text("one")
    grants = [str(source), str(other)]
    entered, resume = asyncio.Event(), asyncio.Event()

    class PausedLLM(CaptureLLM):
        async def generate_stream(self, messages, tools=None, **kwargs):
            if not self.requests:
                entered.set()
                await resume.wait()
            async for event in super().generate_stream(messages, tools, **kwargs):
                yield event

    llm = PausedLLM()
    host = adapter(workspace, llm)
    try:
        sid = (await host.new_session(str(workspace), permissionMode="default")).session_id
        text = [{"type": "text", "text": "continue without the missing file"}]
        files = [link(source), link(other)]
        first = [{"type": "text", "text": "start"}]
        task = asyncio.create_task(host.prompt(sid, first if supplement else first + files,
                                               turnId="first", attachment_file_grants=grants))
        await asyncio.wait_for(entered.wait(), 10)
        if supplement:
            receipt = await host.ext_method("inject", {
                "sessionId": sid, "injectionId": "extra", "prompt": text + files,
                "_meta": {"attachment_file_grants": grants},
            })
            assert receipt["status"] == "pending"
        else:
            await host.cancel(sid, cancelReason="user", turnId="first")
        source.unlink()
        other.write_text("two")
        resume.set()
        await asyncio.wait_for(task, 10)
        if not supplement:
            await host.prompt(sid, text, turnId="retry", attachment_file_grants=[str(other)])
        request_messages = llm.requests[-1]
        assert "continue without the missing file" in str(request_messages)
        notices = [m.content for m in request_messages if m.name == "file_change_notice"]
        assert len(notices) == 1
        assert "INPUT_RESOURCE_VERSION_UNAVAILABLE" in notices[0] and "missing.txt" in notices[0]
        assert "INPUT_RESOURCE_VERSION_CHANGED" in notices[0] and "other.txt" in notices[0]
        calls = len(llm.requests)
        await host.prompt(sid, text, turnId="next", attachment_file_grants=[str(other)])
        assert len(llm.requests) == calls + 1
        assert not any(m.name == "file_change_notice" for m in llm.requests[-1])
    finally:
        resume.set()
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("keep_second", [True, False])
async def test_queued_image_loss_does_not_load_missing_files_or_shift_other_images(tmp_path, keep_second):
    from box_agent.agent import Agent
    from box_agent.api import UserInput
    from box_agent.input_images import ImageAttachmentContext
    from box_agent.input_preparation import prepare_user_input
    from box_agent.context_input import DefaultContextEngine
    from box_agent.tools.engine.preparation import prepare_tools
    from tests.test_image_context import RecordingLLM, image_block, image_blocks

    agent = Agent(llm_client=CaptureLLM(), system_prompt="system", tools=[], workspace_dir=str(tmp_path))
    files = [tmp_path / "first.png", tmp_path / "second.png"]
    for source in files:
        source.write_bytes(b"fixture")
    inline = image_block()
    value = UserInput((
        {"type": "image", "mimeType": inline["media_type"], "data": inline["data"]},
        *(link(path, mimeType="image/png") for path in files),
    ))
    record, images = prepare_user_input(value, tmp_path)
    files[0].unlink()
    if not keep_second:
        files[1].unlink()
    requested = []

    async def prepare(paths, text):
        requested.extend(paths)
        return ImageAttachmentContext("prepared", [inline])

    agent._input_image_preparer = prepare
    result, _ = await agent._prepare_input_attachments(record, images)
    assert requested == ([str(files[1])] if keep_second else [])
    assert record["resourceImages"] == ({files[1].as_uri(): 1} if keep_second else {})
    assert len(result) == (2 if keep_second else 1)
    assert len(record["context"]["files"]) == 2

    agent.add_user_message(value, input_facts=record, image_content=result)
    engine = DefaultContextEngine(llm=RecordingLLM(), image_context=agent.image_context)
    request = engine.prepare_request(agent.messages, prepared_tools=prepare_tools([]), token_limit=20000)
    assert request.blocked_reason is None
    request.on_committed()
    assert len(image_blocks(request.messages)) == len(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["sync", "async", "service"])
async def test_direct_inputs_use_session_attachment_grants(tmp_path, entry):
    from box_agent.agent import Agent
    from box_agent.agent_service import AgentService
    from box_agent.agent_session import AgentSession
    from box_agent.api import RunRequest
    from box_agent.api.input import UserInput

    target = tmp_path / "selected.txt"
    target.write_text("before")
    alias = tmp_path / "alias.txt"
    alias.hardlink_to(target)
    grants = GrantStore()
    grants.replace_attachment_files([str(target)])
    llm = CaptureLLM()
    agent = Agent(llm_client=llm, system_prompt="system", tools=[], workspace_dir=str(tmp_path))
    session = AgentSession(agent, grant_store=grants)
    try:
        value = UserInput((link(target),), input_id="selected")
        if entry == "service":
            handle = await AgentService().start(RunRequest("run", "session", user_input=value), session=session)
            await handle.result()
            assert llm.requests and "INPUT_RESOURCE_VERSION_UNAVAILABLE" not in str(llm.requests)
        elif entry == "async":
            await agent.aadd_user_message(value)
        else:
            agent.add_user_message(value)
        record = next(m.input_facts for m in agent.messages if m.input_facts)
        assert record["context"]["files"][0]["path"] == str(target)
        with pytest.raises(ValueError, match="not_a_regular_owned_file"):
            agent.add_user_message(UserInput((link(alias),), input_id="unselected"))
    finally:
        await session.aclose()


@pytest.mark.parametrize("mode", ["default", "unrestricted_filesystem", "full_access"])
@pytest.mark.asyncio
async def test_only_selected_hardlink_reaches_model_without_copy(tmp_path, mode):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    other = tmp_path / "other.pdf"
    other.write_bytes(b"%PDF-1.4")
    selected = tmp_path / "selected (2).pdf"
    selected.hardlink_to(other)
    llm = CaptureLLM()
    host = adapter(workspace, llm)
    try:
        sid = (await host.new_session(str(workspace), permissionMode=mode)).session_id
        grants = [str(selected.resolve())]
        with pytest.raises(ValueError, match="not_a_regular_owned_file"):
            await host.prompt(sid, [link(other)], turnId="wrong", attachment_file_grants=grants)
        await host.prompt(sid, [link(selected, mimeType="application/pdf")], turnId="right",
                          attachment_file_grants=grants)
        assert len(llm.requests) == 1
        text, files = model_file_context(llm.requests[-1])
        assert [item["path"] for item in files] == grants
        assert files[0]["hardLinkCount"] == 2
        assert "in-place" in text and "separate copy" in text
        assert other.name not in text
        assert not (workspace / selected.name).exists()
        assert selected.samefile(other)
        state = host._sessions[sid]
        assert state.grant_store.attachment_versions.check_write(selected).startswith("ATTACHMENT_READ_REQUIRED:")
        assert state.grant_store.has_attachment_file_grant(selected)
        assert not state.grant_store.has_attachment_file_grant(other)
        await host.prompt(sid, [{"type": "text", "text": "continue"}], turnId="next",
                          attachment_file_grants=[])
        assert len(llm.requests) == 2
        assert not state.grant_store.has_attachment_file_grant(selected)
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_mixed_files_report_counts_only_for_shared_files_and_one_hint(tmp_path):
    ordinary = tmp_path / "ordinary.txt"
    ordinary.write_text("same content")
    selected = tmp_path / "selected.txt"
    selected.write_text("same content")
    second = tmp_path / "second.txt"
    second.hardlink_to(selected)
    (tmp_path / "unselected.txt").hardlink_to(selected)
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    try:
        sid = (await host.new_session(str(tmp_path))).session_id
        await host.prompt(sid, [link(ordinary), link(selected), link(second)], turnId="mixed",
                          attachment_file_grants=[str(selected), str(second)])
        text, files = model_file_context(llm.requests[-1])
        assert "hardLinkCount" not in files[0]
        assert [item["hardLinkCount"] for item in files[1:]] == [3, 3]
        assert text.count("separate copy") == 1
        assert "unselected.txt" not in text
    finally:
        await host.aclose()


def test_unrestricted_reference_still_checks_file_identity_and_versions(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "original.txt"
    source.write_text("original")
    files = normalize_file_inputs([link(source)], workspace, allow_full_access=True)
    verify_input_versions(files, workspace, allow_full_access=True)
    source.write_text("new content")
    assert verify_input_versions(files, workspace, allow_full_access=True) == [str(source)]
    duplicate = tmp_path / "hard.txt"
    duplicate.hardlink_to(source)
    with pytest.raises(ValueError, match="not_a_regular_owned_file"):
        normalize_file_inputs([link(source)], workspace, allow_full_access=True)


def test_supplement_inherits_unrestricted_session_access_without_granting_other_sessions(tmp_path):
    from box_agent.api.input import UserInput
    from box_agent.injections import submit_user_input

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "original.txt"
    source.write_text("original")
    value = UserInput((link(source),), input_id="supplement")
    agent = SimpleNamespace(workspace_dir=workspace, session_log=None,
                            _input_allow_full_access=True)
    queue = InjectionManager()
    assert submit_user_input(value, agent=agent, queue=queue)["status"] == "pending"
    assert queue.get_nowait().input_facts["context"]["files"][0]["path"] == str(source)
    restricted = SimpleNamespace(workspace_dir=workspace, session_log=None)
    with pytest.raises(ValueError, match="outside_session_workspace"):
        submit_user_input(value, agent=restricted, queue=InjectionManager())


@pytest.mark.asyncio
async def test_model_receives_complete_file_facts_and_user_text_unchanged(tmp_path):
    paths = [tmp_path / f"中文 文件 {index}.txt" for index in range(8)]
    for index, path in enumerate(paths):
        path.write_text(str(index + 17))
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    try:
        session = await host.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path), field_meta={"session_id": "file-test"})))
        text = "Compare all files. <desktop_response_format>literal</desktop_response_format>"
        await host.prompt(session_id=session.session_id, prompt=[{"type": "text", "text": text},
                          *[link(path) for path in paths]], turnId="files",
                          inputContext={"schemaVersion": 1, "userRequest": text})
        model_text = next(str(message.content) for message in llm.requests[0] if message.role == "user")
        facts, _ = json.JSONDecoder().raw_decode(model_text[model_text.index('{"files":'):])
        assert [item["name"] for item in facts["files"]] == [path.name for path in paths]
        assert host._sessions[session.session_id].source_text == text
        assert text in str(next(m.content for m in reversed(llm.requests[-1]) if m.role == "user" and m.source == "user"))
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("revise", [False, True])
async def test_missing_file_cannot_accept_or_revise_history_and_same_id_can_retry(tmp_path, revise):
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    try:
        session = await host.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path), field_meta={"session_id": "file-test"})))
        await host.prompt(**acp_params(request(session, "original", "t1")))
        log = host._sessions[session.session_id].agent.session_log
        path = tmp_path / "missing.txt"
        req = request(session, "replace with file", "t2", edit("t1") if revise else None)
        req.prompt.append(ResourceContentBlock.model_validate(link(path)))
        before = log.path.read_bytes()
        calls_before = len(llm.requests)
        with pytest.raises(ValueError, match="INVALID_INPUT_RESOURCE"):
            await host.prompt(**acp_params(req))
        assert log.path.read_bytes() == before
        assert not log.has_turn_binding("t2")
        assert len(llm.requests) == calls_before
        path.write_text("random-value,73")
        await host.prompt(**acp_params(req))
        assert log.has_turn_binding("t2")
        assert "original" not in str(next(m.content for m in reversed(llm.requests[-1]) if m.role == "user" and m.source == "user"))
        assert path.name in str(next(m.content for m in reversed(llm.requests[-1]) if m.role == "user" and m.source == "user"))
    finally:
        await host.aclose()


def test_file_only_supplement_uses_shared_projection_and_identity(tmp_path):
    path = tmp_path / "only.csv"
    path.write_text("81")
    context = {"files": normalize_file_inputs([link(path)], tmp_path)}
    item = {"id": "supplement", "content": "", "input_context": context}
    manager = InjectionManager()
    assert manager.submit(item)
    assert not manager.submit(deepcopy(item))
    changed = deepcopy(item)
    changed["input_context"]["files"][0]["name"] = "another.csv"
    with pytest.raises(ValueError, match="INJECTION_IDEMPOTENCY_CONFLICT"):
        manager.submit(changed)
    messages = []
    manager.apply_next(messages)
    assert "请分析这些文件" in messages[-1].content
    assert path.name in messages[-1].content


def test_next_prompt_can_attach_a_previously_refused_file_before_grants_reset(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "report.csv"
    source.write_text("value\n37")
    target = source.resolve()
    store = GrantStore()
    engine = PermissionEngine(CapabilityPolicy(), workspace, grant_store=store)
    store.deny_prompt_path(target)
    with pytest.raises(ValueError, match="permission_denied"):
        normalize_file_inputs([link(source)], workspace, engine)
    store.replace_attachment_files([str(target)])
    files = normalize_file_inputs([link(source)], workspace, engine)
    assert files[0]["path"] == str(target)
    # Preparing the new input cannot lift the previous turn's tool restriction.
    assert not engine.check("filesystem.read", {"path": str(target)}, "bash").allowed
    store.clear_prompt_grants()
    assert engine.check("filesystem.read", {"path": str(target)}, "read_file").allowed


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["before_preparation", "before_projection"])
async def test_changed_original_reaches_model_and_next_turn(tmp_path, phase, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "original.txt"
    source.write_text("one")
    llm = CaptureLLM()
    host = adapter(workspace, llm)
    try:
        sid = (await host.new_session(str(workspace))).session_id
        state = host._sessions[sid]
        add = state.agent.aadd_user_message

        async def change_during_admission(*args, **kwargs):
            if phase == "before_preparation":
                source.write_text("two")
            await add(*args, **kwargs)
            if phase == "before_projection":
                source.write_text("two")

        with monkeypatch.context() as patch:
            patch.setattr(state.agent, "aadd_user_message", change_during_admission)
            await host.prompt(sid, [{"type": "text", "text": "read file"}, link(source)],
                              turnId="first", attachment_file_grants=[str(source)])
        await host.prompt(sid, [{"type": "text", "text": "continue"}], turnId="second")
        assert len(llm.requests) == 2
        assert "INPUT_RESOURCE_VERSION_CHANGED" in str([m.content for m in llm.requests[0]])
        assert "INPUT_RESOURCE_VERSION_CHANGED" not in str([m.content for m in llm.requests[1]])
        assert "ATTACHMENT_READ_REQUIRED" in state.grant_store.attachment_versions.check_write(source)
        assert source.read_text() == "two"
    finally:
        await host.aclose()


@pytest.mark.parametrize("save", ["in_place", "replace", "symlink"])
def test_save_during_version_scan_preserves_access_boundary(tmp_path, monkeypatch, save):
    import os
    import box_agent.input_resources as resources

    if os.name == "nt" and save != "in_place":
        pytest.skip("Windows does not allow replacing an open file without delete sharing")
    path = tmp_path / "report.txt"
    path.write_text("original")
    other = tmp_path / "other.txt"
    other.write_text("updated")
    real_hash = resources.sha256

    def save_after_open():
        if save == "in_place":
            path.write_text("updated")
        elif save == "replace":
            other.replace(path)
        else:
            path.unlink()
            path.symlink_to(other)
        return real_hash()

    with monkeypatch.context() as patch:
        patch.setattr(resources, "sha256", save_after_open)
        if save == "symlink":
            with pytest.raises(ValueError, match="INVALID_INPUT_RESOURCE"):
                normalize_file_inputs([link(path)], tmp_path)
            return
        files = normalize_file_inputs([link(path)], tmp_path)
    assert verify_input_versions(files, tmp_path) == [str(path)]


@pytest.mark.asyncio
async def test_same_route_compaction_rechecks_images_before_summary_and_retry(tmp_path):
    from box_agent.api import UserInput
    from box_agent.context_input import DefaultContextEngine
    from box_agent.input_preparation import prepare_user_input
    from box_agent.kernel.context_engine import _maybe_summarize
    from box_agent.schema import Message
    from tests.test_context_compaction_recovery import _Summary, _history
    from tests.test_image_context import image_block, image_blocks

    path = tmp_path / "photo.png"
    path.write_bytes(b"fixture")
    facts, _ = prepare_user_input(UserInput((link(path, mimeType="image/png"),)), tmp_path)
    facts["image_result"] = "private caption"
    provider = _Summary([("bad format", "stop"), ("<summary>Done</summary>", "stop")])
    provider.capabilities = {"image_input": True}
    context = DefaultContextEngine(llm=provider)
    context.configure_run()
    message = Message(role="user", content="photo", input_facts=facts)
    message.input_facts["images"] = context.image_context.register(message, [image_block()], source="user_upload")
    history = [*_history(), message]
    prefix = context.preview_summary(history, provider)
    assert image_blocks(prefix)
    path.unlink()
    await _maybe_summarize(provider, history, 20_000, 0, False, force=True,
                           summary_projector=context.prepare_summary, summary_input_token_limit=30_000,
                           summary_request_history=tuple(prefix))
    assert len(provider.requests) == 2
    for request in provider.requests:
        assert not image_blocks(request)
        assert "private caption" not in str([m.content for m in request])


@pytest.mark.parametrize("revoked", [0, 1])
def test_file_images_use_exact_grant_spelling_in_case_sensitive_windows_directories(monkeypatch, revoked):
    import ntpath
    from box_agent.input_preparation import combine_attachment_images
    from box_agent.input_context import unavailable_image_indices

    paths = [r"C:\photos\A.png", r"C:\photos\a.png"]
    files = [{"path": path, "mimeType": "image/png"} for path in paths]
    record = {"blocks": [], "context": {"files": files}, "resourceImages": {}}
    images = [{"type": "input_image", "source_path": path} for path in paths]
    with monkeypatch.context() as patch:
        patch.setattr(os.path, "normcase", ntpath.normcase)
        tagged, _ = combine_attachment_images(record, [], images, paths, True)
    record["images"] = [{"attachmentPath": block["attachment_path"]} for block in tagged]
    assert unavailable_image_indices(record, {paths[revoked]}) == {revoked}
