import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("docx")
from docx import Document

from box_agent.tools.skill_loader import SkillLoader


SKILLS_DIR = Path(__file__).resolve().parents[1] / "box_agent" / "skills"
SCRIPT = SKILLS_DIR / "document-skills" / "docx" / "scripts" / "create_simple_docx.py"


@pytest.fixture
def creator():
    spec = importlib.util.spec_from_file_location("create_simple_docx", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.create_document


def test_simple_word_preserves_chinese_text_without_tables_or_manual_page_breaks(tmp_path, creator):
    output = tmp_path / "李白介绍.docx"
    paragraphs = ["李白（701—762），字太白，号青莲居士。", "代表作包括《静夜思》。\n诗句中的 < 与 & 应原样保留。"]

    receipt = creator({"title": "李白介绍", "paragraphs": paragraphs}, output)

    document = Document(output)
    assert [paragraph.text for paragraph in document.paragraphs] == ["李白介绍", *paragraphs]
    assert document.core_properties.title == "李白介绍"
    assert not document.tables
    assert not document.element.xpath('.//w:br[@w:type="page"]')
    assert receipt["path"] == str(output)
    assert receipt["validation"] == "package_and_text"
    assert receipt["size_bytes"] == output.stat().st_size
    assert list(tmp_path.iterdir()) == [output]


@pytest.mark.parametrize("existing", [b"", b"another task's document"])
def test_simple_word_preserves_existing_output(tmp_path, creator, existing):
    output = tmp_path / "介绍.docx"
    output.write_bytes(existing)

    with pytest.raises(FileExistsError):
        creator({"title": "介绍", "paragraphs": ["正文"]}, output)

    assert output.read_bytes() == existing


@pytest.mark.parametrize("payload", [
    [], {"title": "", "paragraphs": ["正文"]},
    {"title": "介绍", "paragraphs": "正文"},
    {"title": "介绍", "paragraphs": []},
    {"title": "介绍", "paragraphs": ["正文", None]},
])
def test_simple_word_rejects_invalid_input_before_creating_output(tmp_path, creator, payload):
    with pytest.raises(ValueError):
        creator(payload, tmp_path / "介绍.docx")

    assert list(tmp_path.iterdir()) == []


def test_simple_word_cli_keeps_input_and_reports_verified_output(tmp_path):
    tmp_path = tmp_path / "Word task with spaces"
    tmp_path.mkdir()
    source = tmp_path / "content.json"
    source.write_text(json.dumps({"title": "介绍", "paragraphs": ["第一段", "第二段"]}), encoding="utf-8")
    output = tmp_path / "介绍.docx"

    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(source), str(output)],
        capture_output=True, text=True, check=False,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["validation"] == "package_and_text"
    assert source.exists()
    assert [paragraph.text for paragraph in Document(output).paragraphs] == ["介绍", "第一段", "第二段"]


def test_word_skill_resolves_simple_creator_for_builtin_loading():
    loader = SkillLoader(SKILLS_DIR)
    loader.discover_skills()

    assert "docx" in {skill.name for skill in loader.filter_by_query("介绍一下李白，存到word文件里")}
    assert str(SCRIPT) in loader.get_skill("docx").content
    for filename in ("default_styles.json", "default_styles.cjs"):
        assert str(SCRIPT.with_name(filename)) in loader.get_skill("docx").content
