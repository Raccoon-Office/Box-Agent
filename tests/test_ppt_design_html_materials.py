"""Read downloaded HTML material through the installed Skill's real CLI."""

from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from tests.skill_bundles import requires_bundle

pytestmark = requires_bundle("presentation-design")


SCRIPT = (Path(__file__).resolve().parents[1] / "box_agent/skills/presentation-design"
          / "skills/sn-ppt-design-entry/scripts/parse_user_docs.py")


def run_parser(tmp_path, files, *, output=None):
    project = tmp_path / "独立项目's & files"
    project.mkdir(exist_ok=True)
    traps = project / "scripts"
    traps.mkdir(exist_ok=True)
    (traps / "parse_user_docs.py").write_text(
        "raise SystemExit('project script must not run')", encoding="utf-8")
    command = [sys.executable, "-B", str(SCRIPT), "--files", *map(str, files)]
    if output is not None:
        command += ["--output", str(output)]
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("PYTHONPATH", None)
    result = subprocess.run(command, cwd=project, env=env, capture_output=True,
                            encoding="utf-8", timeout=30)
    assert result.returncode == 0, (result.stdout, result.stderr)
    return json.loads(result.stdout)


@pytest.mark.parametrize("extension", [".html", ".HTM"])
def test_html_cli_preserves_unicode_entities_and_inline_text_order(tmp_path, extension):
    source = tmp_path / ("资料's & 引用" + extension)
    raw = ("\ufeff<!doctype html><html><body>"
           "<h1>品牌 &amp; 价值</h1>"
           "<p>co<strong>oper</strong>ation，中文<span>资料</span> &#x1F680;。</p>"
           "<p>Visit <a href='https://example.invalid/reference'>官方<b>说明</b></a> now.</p>"
           "</body></html>").encode("utf-8")
    source.write_bytes(raw)

    payload = run_parser(tmp_path, [source])

    assert payload["errors"] == []
    assert len(payload["documents"]) == 1
    document = payload["documents"][0]
    assert document["path"] == str(source.resolve())
    assert document["type"] == "html"
    assert document["doc_index"] == 0
    assert document["text"].splitlines() == [
        "品牌 & 价值", "cooperation，中文资料 🚀。", "Visit 官方说明 now."]
    assert document["source_hash"] == sha256(raw).hexdigest()
    assert source.read_bytes() == raw


def test_html_cli_omits_non_body_and_non_static_content(tmp_path):
    source = tmp_path / "downloaded.html"
    source.write_text(
        "<html><head><title>HEAD_TITLE</title>"
        "<style>HEAD_STYLE</style><script>HEAD_SCRIPT</script></head><body>"
        "<h1>正文标题</h1>"
        "<script>document.body.textContent = 'SCRIPT_REPLACEMENT';</script>"
        "<style>BODY_STYLE</style>"
        "<template><section>TEMPLATE_TEXT</section>"
        "<template>NESTED_TEMPLATE</template></template>"
        "<noscript><p>NOSCRIPT_FALLBACK</p></noscript>"
        "<!-- COMMENT_TEXT --><p>保留的正文</p></body></html>",
        encoding="utf-8")

    payload = run_parser(tmp_path, [source])

    assert payload["errors"] == []
    assert payload["documents"][0]["text"] == "正文标题\n保留的正文"


@pytest.mark.parametrize("head_open,body_start", [
    ("<head>", "<body><h1>实际正文</h1>"),
    ("<head>", "<h1>实际正文</h1>"),
    ("<head>", "实际正文"),
    ("", "<h1>实际正文</h1>"),
])
def test_html_cli_reads_body_with_optional_head_and_body_tags_omitted(
    tmp_path, head_open, body_start
):
    source = tmp_path / "omitted-head.html"
    source.write_text(
        f"<!doctype html><html>{head_open}<title>不进入正文</title>"
        f"<meta charset='utf-8'>{body_start}"
        "<p>第一行<br>第二行</p></body></html>", encoding="utf-8")

    payload = run_parser(tmp_path, [source])

    assert payload["errors"] == []
    assert payload["documents"][0]["text"] == "实际正文\n第一行\n第二行"


def test_html_cli_keeps_table_rows_and_cells_readable_in_document_order(tmp_path):
    source = tmp_path / "table.htm"
    source.write_text(
        "<main><p>表前说明</p><table><caption>经营指标</caption>"
        "<thead><tr><th>项目</th><th>数值 &amp; 口径</th></tr></thead>"
        "<tbody><tr><td>收<strong>入</strong></td><td>12&nbsp;万元</td></tr>"
        "<tr><td>样本</td><td>8 家</td></tr></tbody></table>"
        "<p>表后结论</p></main>", encoding="utf-8")

    payload = run_parser(tmp_path, [source])

    assert payload["errors"] == []
    document = payload["documents"][0]
    assert document["text"].splitlines() == [
        "表前说明", "经营指标", "项目\t数值 & 口径", "收入\t12 万元",
        "样本\t8 家", "表后结论"]
    # Static HTML tables are preserved in text, not fabricated as native tables.
    assert document["tables"] == []


def test_html_cli_identifies_static_extraction_without_claiming_rendered_content(tmp_path):
    source = tmp_path / "source-only.html"
    source.write_text(
        "<body><p>静态说明</p><p style='display:none'>CSS隐藏文本</p>"
        "<img src='https://example.invalid/photo.png' alt='图片内证据'>"
        "<a href='https://example.invalid/target'>链接文字</a>"
        "<script>document.write('动态内容')</script></body>", encoding="utf-8")

    payload = run_parser(tmp_path, [source])

    assert payload["errors"] == []
    document = payload["documents"][0]
    assert document["text"] == "静态说明\nCSS隐藏文本\n链接文字"
    assert document["inherited_images"] == []
    assert document["extraction_method"] == "static_html_body_text"
    limitations = document["extraction_limitations"].lower()
    for boundary in ("utf-8", "script-rendered", "css", "visibility", "image", "link"):
        assert boundary in limitations


def test_html_cli_batches_files_and_reports_missing_inputs_without_losing_valid_material(tmp_path):
    html = tmp_path / "网页.html"
    html.write_text("<p>网页材料</p>", encoding="utf-8")
    text = tmp_path / "说明.txt"
    text.write_text("用户材料\n第二段", encoding="utf-8")
    missing = tmp_path / "不存在.htm"
    output = tmp_path / "输出 & JSON" / "nested" / "材料.json"

    status = run_parser(tmp_path, [html, missing, text], output=output)

    assert status == {
        "status": "ok", "output": str(output.resolve()), "documents": 2, "errors": 1}
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert [(d["doc_index"], d["type"], d["text"]) for d in payload["documents"]] == [
        (0, "html", "网页材料"), (1, "txt", "用户材料\n第二段")]
    assert payload["errors"] == [{"path": str(missing.resolve()), "error": "file not found"}]
