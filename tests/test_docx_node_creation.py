"""Execute the documented CommonJS example inside a real ESM package."""

import json
from pathlib import Path
import re
import shutil
import subprocess

import pytest


GUIDE = Path(__file__).resolve().parents[1] / "box_agent/skills/document-skills/docx/docx-js.md"


def test_commonjs_word_example_preserves_text_inside_an_esm_package(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node runtime is not installed")
    resolved = subprocess.run(
        [node, "-p", "require.resolve('docx')"],
        capture_output=True, text=True, timeout=10,
    )
    if resolved.returncode:
        pytest.skip("The managed docx Node dependency is not available")
    docx = pytest.importorskip("docx")
    package = tmp_path / "ESM 工作目录"
    scratch = package / "scratch"
    scratch.mkdir(parents=True)
    (package / "package.json").write_text('{"type":"module"}', encoding="utf-8")
    output = package / "中文启动纪要.docx"
    expected = ["启动纪要", "负责人：张三；截止：2026-12-05。", "必须保留 < 与 &，以及全部交付内容。"]
    guide = GUIDE.read_text(encoding="utf-8")
    script = re.search(r"```javascript\n(.*?)\n```", guide, re.S).group(1)
    script = script.replace(
        "[/* content */]",
        "[" + ", ".join(f"new Paragraph({json.dumps(text, ensure_ascii=False)})" for text in expected) + "]",
    ).replace('fs.writeFileSync("doc.docx", buffer)', f"fs.writeFileSync({json.dumps(str(output))}, buffer)")
    script_path = scratch / "create-document.cjs"
    script_path.write_text(script, encoding="utf-8")

    result = subprocess.run(
        [node, str(script_path), str(GUIDE.parent / "scripts/default_styles.cjs")],
        cwd=package, capture_output=True, text=True, timeout=20,
    )

    assert result.returncode == 0, result.stderr
    assert [p.text for p in docx.Document(output).paragraphs] == expected
    assert ".cjs" in guide and '"type": "module"' in guide
    assert script_path.exists()
