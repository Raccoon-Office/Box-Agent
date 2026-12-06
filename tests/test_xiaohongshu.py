from __future__ import annotations

import json

import httpx
import pytest

from box_agent.mcp_servers import web_extract
from box_agent.mcp_servers.xiaohongshu import extract_note
from box_agent.mcp_servers import web_extract_server
from mcp.shared.memory import create_connected_server_and_client_session


NOTE_ID = "0123456789abcdef01234567"
URL = f"https://www.xiaohongshu.com/discovery/item/{NOTE_ID}?xsec_source=app_share"


def page(*, layout="noteData", **overrides):
    note = {
        "noteId": NOTE_ID, "title": "示例笔记", "desc": "正文没有操作步骤，操作步骤见配图。",
        "user": {"nickName": "示例作者"}, "time": 1700000000000,
        "interactInfo": {"likedCount": "17", "commentCount": "2"},
        "imageList": [{"url": f"https://images.example.com/{i}.jpg"} for i in range(6)],
        **overrides,
    }
    state = ({"noteData": {"data": {"noteData": note}}} if layout == "noteData"
             else {"note": {"noteDetailMap": {NOTE_ID: {"note": note}}}})
    return "<nav>推荐 登录</nav><script>window.__INITIAL_STATE__=" + json.dumps(state, ensure_ascii=False) + ";</script>"


@pytest.mark.parametrize("layout", ["noteData", "noteDetailMap"])
def test_note_extraction_keeps_text_metadata_and_all_six_images(layout):
    note = extract_note(page(layout=layout), URL)
    assert note["text"] == "正文没有操作步骤，操作步骤见配图。"
    assert note["author"] == "示例作者"
    assert note["published_at_ms"] == 1700000000000
    assert note["interactions"] == {"likedCount": "17", "commentCount": "2"}
    assert note["extraction"] == {
        "transport": "direct_http", "data_source": "window.__INITIAL_STATE__",
        "note_path": "noteData.data.noteData" if layout == "noteData" else f"note.noteDetailMap[{NOTE_ID}].note",
    }
    assert note["image_count"] == 6 and note["images_inspected"] == 0
    assert [image["index"] for image in note["images"]] == list(range(1, 7))


def test_undefined_values_are_read_without_changing_note_text_or_executing_script():
    html = page(desc='文字 undefined 和转义引号 "undefined"')
    html = html.replace('"time": 1700000000000', '"time": undefined')
    note = extract_note(html, URL)
    assert note["text"] == '文字 undefined 和转义引号 "undefined"'
    assert note["published_at_ms"] is None
    assert extract_note('<script>window.__INITIAL_STATE__=alert("not JSON")</script>', URL) is None


def test_unavailable_image_urls_keep_original_count_and_other_readable_images():
    note = extract_note(page(imageList=[{}, {"url": "http://[invalid"}, {
        "infoList": [{"url": "https://images.example.com/third.jpg"}],
    }]), URL)
    assert note["image_count"] == 3
    assert note["images"] == [{"index": 3, "url": "https://images.example.com/third.jpg"}]
    assert note["images_inspected"] == 0


def test_detail_images_are_preferred_over_the_first_degraded_preview():
    note = extract_note(page(imageList=[{
        "url": "https://images.example.com/preview.jpg",
        "infoList": [
            {"imageScene": "WB_PRV", "url": "https://images.example.com/preview.jpg"},
            {"imageScene": "WB_DFT", "url": "https://images.example.com/detail.jpg"},
        ],
    }]), URL)
    assert note["images"] == [{"index": 1, "url": "https://images.example.com/detail.jpg"}]


def test_unrelated_site_or_note_is_not_treated_as_the_requested_note():
    assert extract_note(page(), "https://example.com/explore/" + NOTE_ID) is None
    assert extract_note(page(noteId="ffffffffffffffffffffffff"), URL) is None


@pytest.mark.asyncio
async def test_web_extract_preserves_image_manifest_and_source_evidence_without_text_only_summary(monkeypatch):
    requests = []

    async def fetch(url, timeout):
        requests.append(url)
        return httpx.Response(200, request=httpx.Request("GET", url), text=page(desc="原文" * 3000))

    tool = web_extract.WebExtractTool(llm=None)
    monkeypatch.setattr(web_extract, "_send_public_request", fetch)
    for _ in range(2):
        result = await tool.execute(URL)
        assert result.success
        assert "[Images NOT inspected]" in result.content
        assert '"image_count": 6' in result.content
        assert '"images_inspected": 0' in result.content
        assert "inspect_images" in result.content and "state the coverage explicitly" in result.content
        assert "site's private state schema" in result.content
        assert "No comparative reliability or speed measurement was performed" in result.content
        assert "原文" * 3000 in result.content
        assert "推荐 登录" not in result.content
        assert result.raw_output["summarized"] is False
    assert requests == [URL]


@pytest.mark.asyncio
@pytest.mark.parametrize("html", ["<p>登录后查看更多</p>", page(noteId="ffffffffffffffffffffffff")])
async def test_web_extract_does_not_summarize_login_text_or_a_different_note(monkeypatch, html):
    async def fetch(url, timeout):
        return httpx.Response(200, request=httpx.Request("GET", url), text=html)

    monkeypatch.setattr(web_extract, "_send_public_request", fetch)
    result = await web_extract.WebExtractTool(None).execute(URL)
    assert not result.success
    assert "XIAOHONGSHU_NOTE_UNAVAILABLE" in result.error


@pytest.mark.asyncio
async def test_note_image_handoff_survives_a_real_mcp_connection(monkeypatch):
    async def fetch(url, timeout):
        return httpx.Response(200, request=httpx.Request("GET", url), text=page())

    monkeypatch.setattr(web_extract, "_send_public_request", fetch)
    monkeypatch.setattr(web_extract_server, "_extractor", lambda: web_extract.WebExtractTool(None))
    async with create_connected_server_and_client_session(web_extract_server.mcp) as client:
        result = await client.call_tool("web_extract", arguments={"url": URL})
        assert not result.isError
        content = result.content[0].text
        assert '"image_count": 6' in content and '"images_inspected": 0' in content
        assert "inspect_images" in content and "state the coverage explicitly" in content
        assert all(f"https://images.example.com/{i}.jpg" in content for i in range(6))


@pytest.mark.asyncio
async def test_redirect_to_another_note_does_not_replace_the_requested_source(monkeypatch):
    other = "ffffffffffffffffffffffff"

    async def fetch(url, timeout):
        if url == URL:
            return httpx.Response(302, headers={"location": f"https://www.xiaohongshu.com/explore/{other}"},
                                  request=httpx.Request("GET", url))
        return httpx.Response(200, text=page(noteId=other), request=httpx.Request("GET", url))

    monkeypatch.setattr(web_extract, "_send_public_request", fetch)
    result = await web_extract.WebExtractTool(None).execute(URL)
    assert not result.success and "XIAOHONGSHU_NOTE_UNAVAILABLE" in result.error


@pytest.mark.asyncio
async def test_codec_failure_reports_local_runtime_recovery_without_stripping_link_parameters(monkeypatch):
    async def fetch(url):
        raise LookupError("unknown encoding: idna")

    tool = web_extract.WebExtractTool(None)
    monkeypatch.setattr(tool, "_fetch", fetch)
    result = await tool.execute(URL)
    assert not result.success
    assert result.error.startswith("WEB_FETCH_RUNTIME_ERROR:")
    assert "not evidence of a website access restriction" in result.error
    assert "Do not remove share-link parameters" in result.error
