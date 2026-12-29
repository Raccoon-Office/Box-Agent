"""Regression coverage for deterministic dashboard fragment assembly."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest


SKILL_DIR = Path(__file__).resolve().parents[1] / "box_agent" / "skills" / "data-dashboard"
MERGER = SKILL_DIR / "scripts" / "merge_dashboard_fragments.js"
TEMPLATE = SKILL_DIR / "assets" / "template.html"
SKILL_INSTRUCTIONS = SKILL_DIR / "SKILL.md"
NODE = os.environ.get("BOX_AGENT_NODE") or shutil.which("node")


def test_dashboard_skill_routes_large_html_to_write_file_chunks() -> None:
    instructions = SKILL_INSTRUCTIONS.read_text(encoding="utf-8")

    assert "write_file" in instructions
    assert "chunk_index=0, final=false" in instructions
    assert "24,000" in instructions
    assert "staged_file_write" not in instructions
    assert "expected_chunks" not in instructions
    assert "禁止把整份 HTML" in instructions
    assert "禁止用 `bash` heredoc" in instructions


def _run_merger(
    tmp_path: Path,
    contract: dict,
    fragments: list[dict],
    *,
    template: Path = TEMPLATE,
    script: Path = MERGER,
) -> subprocess.CompletedProcess[str]:
    if NODE is None:
        pytest.skip("Node.js is required to test the dashboard fragment merger")

    contract_path = tmp_path / "dashboard-contract.json"
    contract_path.write_text(json.dumps(contract), encoding="utf-8")
    fragment_paths = []
    for index, fragment in enumerate(fragments):
        fragment_path = tmp_path / f"fragment-{index}.json"
        fragment_path.write_text(json.dumps(fragment), encoding="utf-8")
        fragment_paths.append(str(fragment_path))

    return subprocess.run(
        [
            str(NODE),
            str(script),
            "--template",
            str(template),
            "--contract",
            str(contract_path),
            "--out",
            str(tmp_path / "dashboard.html"),
            *fragment_paths,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def test_dashboard_fragments_merge_in_contract_order(tmp_path: Path) -> None:
    contract = {
        "title": "经营总览",
        "brand": "Northstar",
        "initialPage": "P2",
        "note": "模拟数据",
        "pages": [
            {"id": "P1", "label": "总览", "group": "概览"},
            {"id": "P2", "label": "趋势", "group": "经营"},
        ],
    }
    fragments = [
        {
            "pageId": "P2",
            "data": {"series": [1, 2]},
            "html": '<section class="page" id="page-P2"><div id="P2-chart" class="chart"></div></section>',
            "renderer": "() => { chart('P2-chart', { series: [] }); }",
            "css": "#page-P2 .chart { height: 420px; }",
        },
        {
            "pageId": "P1",
            "data": {"kpis": [{"label": "GMV", "value": 12}]},
            "html": '<section class="page" id="page-P1"><div id="P1-kpis" class="kpi-grid"></div></section>',
            "renderer": "() => { const d = D.P1; ui.kpis('P1-kpis', d.kpis); }",
            "css": "#page-P1 .kpi-grid { margin-top: 8px; }",
        },
    ]

    result = _run_merger(tmp_path, contract, fragments)

    assert result.returncode == 0, result.stderr
    output = (tmp_path / "dashboard.html").read_text(encoding="utf-8")
    _assert_offline_runtime(output)
    assert "<title>经营总览</title>" in output
    assert "<div class=\"logo\">Northstar" in output
    assert output.index('id="page-P1"') < output.index('id="page-P2"')
    assert output.index('data-page="P1"') < output.index('data-page="P2"')
    assert "P1: {\n  \"kpis\"" in output
    assert "P2: {\n  \"series\"" in output
    assert 'showPage("P2");' in output
    assert "showPage('P1');" not in output
    assert "#page-P1 .kpi-grid" in output
    assert "#page-P2 .chart" in output

    inline_script = output.rsplit("<script>", 1)[1].rsplit("</script>", 1)[0]
    generated_script = tmp_path / "dashboard.js"
    generated_script.write_text(inline_script, encoding="utf-8")
    syntax_check = subprocess.run(
        [str(NODE), "--check", str(generated_script)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert syntax_check.returncode == 0, syntax_check.stderr


@pytest.mark.parametrize("renderer", [
    "() => { const label = 'a\nb'; }",
    "() => { chart('P1-chart', { series: [] });",
])
def test_dashboard_fragments_reject_invalid_javascript_without_replacing_output(
    tmp_path: Path, renderer: str,
) -> None:
    output_path = tmp_path / "dashboard.html"
    output_path.write_text("previous valid dashboard", encoding="utf-8")
    contract = {"title": "Report", "pages": [{"id": "P1", "label": "Overview"}]}
    fragments = [{
        "pageId": "P1",
        "data": {},
        "html": '<section class="page" id="page-P1"></section>',
        "renderer": renderer,
    }]

    result = _run_merger(tmp_path, contract, fragments)

    assert result.returncode == 1
    assert "fragment-0.json.renderer" in result.stderr
    assert "invalid JavaScript syntax" in result.stderr
    assert output_path.read_text(encoding="utf-8") == "previous valid dashboard"


def test_dashboard_fragments_validate_merged_scripts_without_running_them(tmp_path: Path) -> None:
    contract = {"title": "Report", "pages": [{"id": "P1", "label": "Overview"}]}
    fragments = [{
        "pageId": "P1",
        "data": {},
        "html": '<section class="page" id="page-P1"></section>',
        "renderer": "() => { throw new Error('renderer must not run during merge'); }",
    }]
    template_path = tmp_path / "template.html"
    template_text = TEMPLATE.read_text(encoding="utf-8")
    template_path.write_text(template_text, encoding="utf-8")

    valid = _run_merger(tmp_path, contract, fragments, template=template_path)

    assert valid.returncode == 0, valid.stderr
    previous_output = (tmp_path / "dashboard.html").read_text(encoding="utf-8")
    template_path.write_text(
        template_text.replace("<script>", "<script>\nconst broken = ;", 1), encoding="utf-8",
    )

    invalid = _run_merger(tmp_path, contract, fragments, template=template_path)

    assert invalid.returncode == 1
    assert "dashboard.html.script-2" in invalid.stderr
    assert "invalid JavaScript syntax" in invalid.stderr
    assert (tmp_path / "dashboard.html").read_text(encoding="utf-8") == previous_output


def test_dashboard_fragments_reject_shared_css(tmp_path: Path) -> None:
    contract = {
        "title": "经营总览",
        "pages": [{"id": "P1", "label": "总览"}],
    }
    fragments = [
        {
            "pageId": "P1",
            "data": {},
            "html": '<section class="page" id="page-P1"></section>',
            "renderer": "() => {}",
            "css": "body { color: red; }",
        }
    ]

    result = _run_merger(tmp_path, contract, fragments)

    assert result.returncode == 1
    assert "must start with #page-P1 and cannot change shared selectors" in result.stderr


@pytest.mark.parametrize(
    ("html", "renderer", "expected_error"),
    [
        (
            '<section class="page" id="page-P1"><div id="P1-chart"></div><div id="P1-chart"></div></section>',
            "() => {}",
            'contains duplicate id "P1-chart"',
        ),
        (
            '<section class="page" id="page-P1"></section>',
            "() => { D.P1 = {}; }",
            "must not declare shared dashboard state",
        ),
        (
            '<section class="page" id="page-P1"></section>',
            "() => { const D = {}; }",
            "must not declare shared dashboard state",
        ),
        (
            '<section class="page" id="page-P1"></section>',
            "() => { renderers.P1 = () => {}; }",
            "must not declare shared dashboard state",
        ),
        (
            '<section class="page" id="page-P1"></section>',
            "() => { const label = '</SCRIPT>'; }",
            "must not declare shared dashboard state",
        ),
    ],
)
def test_dashboard_fragments_reject_non_isolated_page_content(
    tmp_path: Path,
    html: str,
    renderer: str,
    expected_error: str,
) -> None:
    contract = {"title": "经营总览", "pages": [{"id": "P1", "label": "总览"}]}
    fragments = [
        {
            "pageId": "P1",
            "data": {},
            "html": html,
            "renderer": renderer,
        }
    ]

    result = _run_merger(tmp_path, contract, fragments)

    assert result.returncode == 1
    assert expected_error in result.stderr


def test_dashboard_reuses_web_guidance_without_replacing_design_spec() -> None:
    instructions = SKILL_INSTRUCTIONS.read_text(encoding="utf-8")
    assert 'get_skill(skill_name="html-templates")' in instructions
    assert "跳过模板匹配" in instructions
    assert "references/design-spec.md" in instructions

    web = SKILL_DIR.parent / "html-templates"
    guidance = (web / "SKILL.md").read_text(encoding="utf-8")
    assert "不再做结论卡" in guidance
    assert "桌面和手机" in guidance
    assert "references/web-design.md" in guidance
    assert (web / "references/web-design.md").is_file()
    assert "data-dashboard" in guidance
    for text in (guidance, instructions):
        assert 'get_skill(skill_name="visual-design")' in text
    assert "不用粗色边" in guidance and "sideAccents" in guidance
    assert "去掉彩色侧边框" in instructions and "border-radius:0" in instructions
    assert "标题、图表、表格" in instructions
    assert "Figma" not in (SKILL_DIR / "references/design-spec.md").read_text(encoding="utf-8")


def test_dashboard_template_keeps_metrics_and_insights_unboxed() -> None:
    template = TEMPLATE.read_text(encoding="utf-8")
    for selector in (".kpi", ".card", ".insight"):
        rule = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", template)
        assert rule, selector
        assert not re.search(r"border|background|box-shadow", rule.group(1))
    assert "font-size:0;" not in template


def _package_draft(draft: Path, output: Path, script: Path = MERGER) -> subprocess.CompletedProcess[str]:
    if NODE is None:
        pytest.skip("Node.js is required to package dashboards")
    return subprocess.run(
        [str(NODE), str(script), "--standalone", str(draft), "--out", str(output)],
        cwd=draft.parent, capture_output=True, text=True, check=False,
    )


def _assert_offline_runtime(html: str) -> None:
    vendor = SKILL_DIR / "assets/vendor/echarts"
    assert "cdn.jsdelivr.net" not in html
    assert "<script src=" not in html
    assert "DASHBOARD_RUNTIME:ECHARTS" not in html
    assert html.count('<script data-dashboard-runtime="echarts">') == 1
    for name in ("NOTICE", "LICENSE", "echarts.min.js"):
        assert (vendor / name).read_text(encoding="utf-8").replace("</script", r"<\/script") in html


def test_dashboard_standalone_embeds_shipped_runtime(tmp_path: Path) -> None:
    draft = tmp_path / "草稿.html"
    draft.write_text(TEMPLATE.read_text(encoding="utf-8"), encoding="utf-8")
    output = tmp_path / "export" / "看板.html"
    isolated = shutil.copytree(SKILL_DIR, tmp_path / "isolated")
    result = _package_draft(draft, output, isolated / "scripts" / MERGER.name)
    assert result.returncode == 0, result.stderr
    _assert_offline_runtime(output.read_text(encoding="utf-8"))
    assert draft.read_bytes() == TEMPLATE.read_bytes()


@pytest.mark.parametrize("failure", ["missing-marker", "duplicate-marker", "missing-library"])
def test_dashboard_packaging_error_preserves_output(tmp_path: Path, failure: str) -> None:
    marker = "<!-- DASHBOARD_RUNTIME:ECHARTS -->"
    draft = tmp_path / "draft.html"
    source = TEMPLATE.read_text(encoding="utf-8")
    script = MERGER
    if failure == "missing-library":
        script = tmp_path / "skills/data-dashboard/scripts" / MERGER.name
        script.parent.mkdir(parents=True)
        shutil.copyfile(MERGER, script)
    else:
        source = source.replace(marker, "" if failure == "missing-marker" else marker * 2)
    draft.write_text(source, encoding="utf-8")
    output = tmp_path / "dashboard.html"
    output.write_text("previous dashboard", encoding="utf-8")
    result = _package_draft(draft, output, script)
    assert result.returncode == 1
    assert ("File not found" if failure == "missing-library" else "exactly one") in result.stderr
    assert output.read_text(encoding="utf-8") == "previous dashboard"


@pytest.mark.skipif(os.getenv("DASHBOARD_BROWSER_TESTS") != "1", reason="requires Node Playwright and Chromium")
def test_dashboard_offline_navigation_and_resize(tmp_path: Path) -> None:
    pages = [{"id": "P1", "label": "Overview"}, {"id": "P2", "label": "Detail"}]
    fragments = [
        {
            "pageId": key,
            "html": f'<section class="page" id="page-{key}"><div class="chart" id="{key}-chart"></div></section>',
            "data": {"xAxis": {"data": ["A", "B"]}, "yAxis": {}, "series": [{"type": "bar", "data": [3, 5]}]},
            "renderer": f"() => chart('{key}-chart', D.{key})",
        }
        for key in ("P1", "P2")
    ]
    isolated = shutil.copytree(SKILL_DIR, tmp_path / "isolated")
    result = _run_merger(
        tmp_path, {"title": "Offline", "pages": pages}, fragments,
        template=isolated / "assets/template.html", script=isolated / "scripts" / MERGER.name,
    )
    assert result.returncode == 0, result.stderr
    subprocess.run(
        [str(NODE), "-e", """
const {chromium} = require("playwright");
const assert = require("node:assert/strict");
(async () => {
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage({offline: true});
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    page.on("request", request => {
      if (request.resourceType() !== "document") errors.push(request.url());
    });
    await page.goto(process.argv[1]);
    await page.waitForSelector("#P1-chart canvas");
    assert.equal(await page.evaluate(() => echarts.version), "6.0.0");
    await page.click("[data-page=P2]");
    await page.setViewportSize({width: 768, height: 800});
    const fits = id => charts[id].getWidth() === document.getElementById(id).clientWidth;
    await page.waitForFunction(fits, "P2-chart");
    await page.click("[data-page=P1]");
    await page.waitForFunction(fits, "P1-chart");
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
""", (tmp_path / "dashboard.html").as_uri()],
        check=True, timeout=60,
    )


@pytest.mark.parametrize("asset", [
    '<img src="https://example.org/logo.png">',
    '<img srcset="data:image/png;base64,AA== 1x, //example.org/logo.png 2x">',
    '<script src="./chart.js"></script>',
    '<link rel="stylesheet" href="/styles.css">',
    '<svg><use xlink:href="icons.svg#sales"></use></svg>',
    '<style>body{background:url("https://example.org/tile.png")}</style>',
    '<style>@import "theme.css";</style>',
    '<div style="background:url(file:///tmp/chart.png)"></div>',
])
def test_dashboard_rejects_non_embedded_assets_before_writing(tmp_path: Path, asset: str) -> None:
    draft = tmp_path / "draft.html"
    draft.write_text(TEMPLATE.read_text(encoding="utf-8").replace("<body>", "<body>" + asset), encoding="utf-8")
    output = tmp_path / "dashboard.html"
    output.write_text("previous dashboard", encoding="utf-8")
    result = _package_draft(draft, output)
    assert result.returncode == 1
    assert "Inline linked resources" in result.stderr
    assert output.read_text(encoding="utf-8") == "previous dashboard"


def test_dashboard_fragment_allows_sources_but_not_linked_backgrounds(tmp_path: Path) -> None:
    contract = {"title": "Revenue", "pages": [{"id": "P1", "label": "Sales"}]}
    source = "https://example.org/report"
    fragment = {
        "pageId": "P1",
        "html": (
            f'<section class="page" id="page-P1"><a href="{source}">来源</a>{source}'
            '<a href="#page-P1">回到首页</a><svg><use href="#icon"></use></svg>'
            '<img src="data:image/png;base64,AA=="></section>'
        ),
        "css": """#page-P1 {background:url(data:image/png;base64,AA==);filter:url(#shadow)}
                  /* url(example.png) */ #page-P1::before {content:"url(example)"}""",
        "data": {"source": source},
        "renderer": "() => {}",
    }
    result = _run_merger(tmp_path, contract, [fragment])
    assert result.returncode == 0, result.stderr
    output = tmp_path / "dashboard.html"
    original = output.read_text(encoding="utf-8")
    assert f'<a href="{source}">来源</a>' in original
    fragment["css"] = "#page-P1 {background:url(//example.org/banner.png)}"
    result = _run_merger(tmp_path, contract, [fragment])
    assert result.returncode == 1
    assert "Inline linked resources" in result.stderr
    assert output.read_text(encoding="utf-8") == original
