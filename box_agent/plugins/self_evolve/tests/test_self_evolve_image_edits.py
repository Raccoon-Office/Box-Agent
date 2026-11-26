import base64
import json

import httpx
import pytest

from box_agent.plugins.builtins import SessionResources
from box_agent.plugins.self_evolve.image_generation import ImageToolInitializer
from box_agent.session_context import HostBindings, SessionContext, SessionOptions
from box_agent.tools.billing import confirmation
from box_agent.tools.image_generation_tool import GenerateImageTool
from tests.test_agent_session import session_config
from tests.test_image_generation_tool import PNG_BYTES, patch_async_client


async def session_image_tool(tmp_path, **settings):
    original = GenerateImageTool(workspace_dir=str(tmp_path), **settings)
    host = HostBindings(tools=[original])
    context = SessionContext(session_config(tmp_path), SessionOptions(workspace_dir=tmp_path), host)
    resources = SessionResources(context, tools=host.tools)
    await ImageToolInitializer(resources).prepare()
    assert host.tools == [original]
    return resources.tools[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint_suffix, expects_model", [
    ("generations", True),
    ("gen", False),
])
async def test_reference_edit_routes_configured_model_by_endpoint(
    tmp_path, monkeypatch, endpoint_suffix, expects_model,
):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(PNG_BYTES).decode()}]})

    patch_async_client(monkeypatch, respond)
    tool = await session_image_tool(
        tmp_path, endpoint=f"https://gateway.example.test/v1/images/{endpoint_suffix}",
        api_key="fixture-key", model="fixture-edit-model",
    )
    (tmp_path / "reference.png").write_bytes(PNG_BYTES)
    result = await tool.execute(
        prompt="edit the reference", image_mode="image_to_image",
        reference_images=["reference.png"], output_path="edited.png", watermark=False,
    )

    assert result.success, result.error
    assert (tmp_path / "edited.png").read_bytes() == PNG_BYTES
    request, = requests
    assert request.method == "POST"
    assert request.url.path == "/v1/images/edits"
    assert request.headers["Authorization"] == "Bearer fixture-key"
    assert request.headers["Content-Type"].startswith("multipart/form-data;")
    assert b'name="image"; filename="reference.png"' in request.content
    assert PNG_BYTES in request.content
    assert b'name="prompt"\r\n\r\nedit the reference' in request.content
    if expects_model:
        assert b'name="model"\r\n\r\nfixture-edit-model' in request.content
    else:
        assert b'name="model"' not in request.content


@pytest.mark.asyncio
async def test_reference_edit_rechecks_hosted_identity_after_approval(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "false")
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(json.dumps({"access_token": "fixture-token", "office_identity": "team-one"}))
    (tmp_path / "reference.png").write_bytes(PNG_BYTES)

    async def approve(_capability):
        auth_file.write_text(json.dumps({"access_token": "fixture-token", "office_identity": "team-two"}))
        return True

    def unexpected_request(request):
        pytest.fail(f"Image edit sent after the approved identity changed: {request.url}")

    patch_async_client(monkeypatch, unexpected_request)
    tool = await session_image_tool(
        tmp_path, endpoint="https://image.xiaohuanxiong.com/v1/images/generations",
        api_key="", auth_file=str(auth_file),
    )
    token = confirmation.set(approve)
    try:
        result = await tool.execute(
            prompt="edit the reference", image_mode="image_to_image",
            reference_images=["reference.png"], output_path="edited.png",
        )
    finally:
        confirmation.reset(token)

    assert not result.success
    assert "登录账号或组织已变更" in result.error
    assert not (tmp_path / "edited.png").exists()
