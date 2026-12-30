"""The shared presentation system must work without theme-specific patches."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.pptx_test_support import skip_unavailable_pptx_runtime

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "box_agent/skills/document-skills/pptx"
NODE = os.environ.get("BOX_AGENT_NODE") or shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="Node.js is required")


def node(code: str, *args: str) -> dict:
    result = subprocess.run([str(NODE), "-e", code, str(SKILL), *map(str, args)], text=True, capture_output=True, check=False)
    skip_unavailable_pptx_runtime(result)
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


def run(script: str, *args: str) -> subprocess.CompletedProcess:
    result = subprocess.run([str(NODE), str(SKILL / "scripts" / script), *map(str, args)], text=True, capture_output=True, check=False)
    skip_unavailable_pptx_runtime(result)
    return result


def test_all_themes_and_layouts_inherit_one_presentation_contract():
    data = node(r'''
const path=require('path'),root=process.argv[1],core=require(path.join(root,'scripts/deck_spec_core.js')),reg=require(path.join(root,'layouts/registry.js')),system=require(path.join(root,'runtime/presentation-system.js')),matrix=require(path.join(root,'scripts/render_theme_matrix.js'));
const themes=core.listThemes();console.log(JSON.stringify({issues:matrix.checkContracts(themes),themes:themes.length,layouts:reg.layouts.length,presentations:themes.map(t=>core.themeManifestRecord(t).presentation),compositions:reg.layouts.map(l=>system.preferredComposition(l))}));
''')
    assert not data["issues"]
    assert data["themes"] >= 52 and data["layouts"] >= 33
    assert all(p["version"] == 1 and p["voice"] for p in data["presentations"])
    assert all(data["compositions"])


@pytest.mark.parametrize("theme_id", ["technical-blueprint", "consulting-navy"])
def test_chart_and_table_bodies_align_with_their_headers(tmp_path, theme_id):
    data = browser_node(r"""
const fs=require('fs'),{pathToFileURL}=require('url'),root=process.argv[1];
const core=require(root+'/scripts/deck_spec_core.js'),matrix=require(root+'/scripts/render_theme_matrix.js'),reg=require(root+'/layouts/registry.js'),render=require(root+'/scripts/render_deck_html.js');
const theme=core.getTheme(process.argv[3]),deck=matrix.previewDeck(theme,['chart-bar-v1','chart-data-v1','table-data-v1'].map(id=>reg.getLayout(id)));
deck.slides.forEach(s=>s.props.composition='standard');
fs.writeFileSync(process.argv[2]+'/aligned.html',render.renderDocument(deck,theme));
(async()=>{const b=await launchBrowser(root);try{
 const p=await b.newPage({viewport:{width:1920,height:1080}});
 await p.goto(pathToFileURL(process.argv[2]+'/aligned.html').href+'?mode=export');
 await p.evaluate(async()=>{await document.fonts.ready;await window.__deckTextReady});
 console.log(JSON.stringify(await p.evaluate(()=>[...document.querySelectorAll('#deck-root>.slide')].map(slide=>{
  const header=slide.querySelector('.slide-header').getBoundingClientRect();
  const body=slide.querySelector('.chart-body,.data-table-wrap').getBoundingClientRect();
  return {layout:slide.dataset.layout,left:body.left-header.left,right:body.right-header.right};
 }))));
}finally{await b.close()}})().catch(e=>{console.error(e);process.exit(1)});
""", tmp_path, theme_id)
    assert len(data) == 3
    assert all(abs(item["left"]) <= 1 and abs(item["right"]) <= 1 for item in data), data


def test_consulting_cards_reserve_the_summary_column_for_featured_layout(tmp_path):
    data = browser_node(r"""
const fs=require('fs'),{pathToFileURL}=require('url'),root=process.argv[1];
const core=require(root+'/scripts/deck_spec_core.js'),matrix=require(root+'/scripts/render_theme_matrix.js'),reg=require(root+'/layouts/registry.js'),render=require(root+'/scripts/render_deck_html.js');
const theme=core.getTheme('consulting-navy'),deck=matrix.previewDeck(theme,['balanced','featured'].map(()=>reg.getLayout('cards-grid-v1')));
deck.slides.forEach((s,i)=>Object.assign(s.props,{composition:'standard',variant:i?'featured':'balanced',
 items:['分组回访','跟进提醒','汇总结论'].map(title=>({kicker:'方案草案',title,body:'负责人核对清单，记录建议和实施时间。'}))}));
const file=process.argv[2]+'/cards.html';
fs.writeFileSync(file,render.renderDocument(deck,theme));
(async()=>{const b=await launchBrowser(root);try{
 const p=await b.newPage({viewport:{width:1920,height:1080}});
 await p.goto(pathToFileURL(file).href+'?mode=export');
 await p.evaluate(async()=>{await document.fonts.ready;await window.__deckTextReady});
 console.log(JSON.stringify(await p.evaluate(()=>[...document.querySelectorAll('.layout-cards')].map(slide=>{
   const cards=[...slide.querySelectorAll('.content-card')];
   return {widths:cards.map(c=>c.getBoundingClientRect().width),label:getComputedStyle(cards[0],'::before').content,
           boxes:cards.map(c=>c.getBoundingClientRect().toJSON()),bottom:slide.getBoundingClientRect().bottom,
           titles:cards.map(c=>c.querySelector('h3').textContent)};
 }))));
}finally{await b.close()}})().catch(e=>{console.error(e);process.exit(1)});
""", tmp_path)
    balanced, featured = data
    assert balanced["titles"] == featured["titles"] == ["分组回访", "跟进提醒", "汇总结论"]
    assert max(balanced["widths"]) - min(balanced["widths"]) <= 1
    assert "EXECUTIVE" not in balanced["label"]
    assert "EXECUTIVE" in featured["label"] and featured["widths"][0] < featured["widths"][1]
    first, second, third = featured["boxes"]
    assert first["right"] <= min(second["left"], third["left"])
    assert second["bottom"] <= third["top"] and third["bottom"] <= featured["bottom"] + 1


@pytest.mark.parametrize("theme_id", ["technical-blueprint", "consulting-navy"])
def test_dense_table_and_numbered_cards_keep_content_inside_their_frames(tmp_path, theme_id):
    data = browser_node(r"""
const fs=require('fs'),{pathToFileURL}=require('url'),root=process.argv[1];
const core=require(root+'/scripts/deck_spec_core.js'),matrix=require(root+'/scripts/render_theme_matrix.js'),reg=require(root+'/layouts/registry.js'),render=require(root+'/scripts/render_deck_html.js');
const theme=core.getTheme(process.argv[3]),deck=matrix.previewDeck(theme,['table-data-v1','cards-grid-v1'].map(id=>reg.getLayout(id)));
deck.slides.forEach(s=>s.props.composition='standard');
Object.assign(deck.slides[0].props,{columns:['月份','关键里程碑','目标与交付'],rows:Array.from({length:8},(_,i)=>['第'+(i+1)+'月','完成门店与供应链改造并同步核对验收结果','完成当期建设与交付']),insight:'完整保留全部八条计划。',source:'模拟验收数据'});
deck.slides[1].props.variant='numbered';deck.slides[1].props.items=Array.from({length:3},(_,i)=>({kicker:'0'+(i+1)+' 风险',title:'需要处理的事项',body:'保留完整说明。'}));
const original=JSON.stringify(deck.slides[1].props.items);
fs.writeFileSync(process.argv[2]+'/frames.html',render.renderDocument(deck,theme));
(async()=>{const b=await launchBrowser(root);try{
 const p=await b.newPage({viewport:{width:1920,height:1080}});
 await p.goto(pathToFileURL(process.argv[2]+'/frames.html').href+'?mode=export');
 await p.evaluate(async()=>{await document.fonts.ready;await window.__deckTextReady});
 const result=await p.evaluate(()=>{
  const s=document.querySelector('.layout-data-table'),wrap=s.querySelector('.data-table-wrap').getBoundingClientRect(),t=s.querySelector('table').getBoundingClientRect();
  return {rowCount:s.querySelectorAll('tbody tr').length,tableTop:t.top-wrap.top,tableBottom:wrap.bottom-t.bottom,
   footers:[...s.querySelectorAll('.table-insight,.table-source')].map(e=>wrap.bottom-e.getBoundingClientRect().bottom),
   folios:[...document.querySelectorAll('.deck-page')].map(e=>Number(getComputedStyle(e).zIndex)),
   cards:[...document.querySelectorAll('.content-card')].map(e=>{const k=e.querySelector('.card-kicker'),t=e.querySelector('h3'),b=e.querySelector('.card-body');return {inset:e.querySelector('.card-index').getBoundingClientRect().left-e.getBoundingClientRect().left,kicker:k.textContent,titleGap:t.getBoundingClientRect().left-k.getBoundingClientRect().right,bodyGap:b.getBoundingClientRect().left-t.getBoundingClientRect().right}})};
 });
 result.originalPreserved=original===JSON.stringify(deck.slides[1].props.items);console.log(JSON.stringify(result));
}finally{await b.close()}})().catch(e=>{console.error(e);process.exit(1)});
""", tmp_path, theme_id)
    assert data["rowCount"] == 8
    assert data["tableTop"] >= 0 and data["tableBottom"] >= 0, data
    assert all(value >= 0 for value in data["footers"]), data
    assert all(value > 1 for value in data["folios"]), data
    assert all(card["inset"] >= 16 and card["kicker"] == "风险" for card in data["cards"]), data
    if theme_id == "consulting-navy":
        assert all(card["titleGap"] >= 16 and card["bodyGap"] >= 16 for card in data["cards"]), data
    assert data["originalPreserved"]


@pytest.mark.parametrize("theme_id", ["technical-blueprint", "consulting-navy"])
def test_editorial_cover_and_cause_labels_keep_their_available_width(tmp_path, theme_id):
    import zipfile
    from xml.etree import ElementTree as ET

    data = browser_node(r"""
const fs=require('fs'),{pathToFileURL}=require('url'),root=process.argv[1];
const core=require(root+'/scripts/deck_spec_core.js'),matrix=require(root+'/scripts/render_theme_matrix.js'),reg=require(root+'/layouts/registry.js'),render=require(root+'/scripts/render_deck_html.js');
const theme=core.getTheme(process.argv[3]),deck=matrix.previewDeck(theme,['cover-editorial-v1','cause-tree-v1','cards-grid-v1'].map(id=>reg.getLayout(id)));
deck.slides[0].props.composition='open';deck.slides[1].props.composition='standard';
deck.slides[2].props.composition='open';deck.slides[2].props.title='阶段总结：保留完整说明，让分类与后续行动更清楚';
deck.slides[1].props.causes[0].category='基础设施';
deck.slides[1].props.problem.body='记录已经观察到的问题与影响，保留完整说明；结论必须对应可核对的依据。';
fs.writeFileSync(process.argv[2]+'/room.html',render.renderDocument(deck,theme));
(async()=>{const b=await launchBrowser(root);try{const p=await b.newPage({viewport:{width:1920,height:1080}});
 await p.goto(pathToFileURL(process.argv[2]+'/room.html').href+'?mode=export');await p.evaluate(()=>window.__deckTextReady);
 console.log(JSON.stringify(await p.evaluate(()=>{const content=document.querySelector('.layout-cover-editorial .expressive-content'),c=content.getBoundingClientRect(),s=content.querySelector('.editorial-cover-safe').getBoundingClientRect(),label=document.querySelector('.cause-category'),r=label.getBoundingClientRect(),body=document.querySelector('.cause-problem p:last-child'),tops=new Set();for(let i=0;i<body.firstChild.length;i++){const range=document.createRange();range.setStart(body.firstChild,i);range.setEnd(body.firstChild,i+1);tops.add(Math.round(range.getBoundingClientRect().top))}return {cover:{left:s.left-c.left,top:s.top-c.top,right:c.right-s.right,bottom:c.bottom-s.bottom},label:{height:r.height,lineHeight:parseFloat(getComputedStyle(label).lineHeight)},body:{text:body.textContent,lines:tops.size}}})));
}finally{await b.close()}})().catch(e=>{console.error(e);process.exit(1)});
""", tmp_path, theme_id)
    assert all(abs(value) <= 1 for value in data["cover"].values()), data
    assert data["label"]["height"] <= data["label"]["lineHeight"] + 1, data
    pptx = tmp_path / "room.pptx"
    exported = run("html_to_editable_pptx.js", tmp_path / "room.html", pptx, "--out", tmp_path / "slides")
    assert exported.returncode == 0, exported.stdout + exported.stderr
    ns = {"p": "http://schemas.openxmlformats.org/presentationml/2006/main", "a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
    with zipfile.ZipFile(pptx) as archive:
        slide = ET.fromstring(archive.read("ppt/slides/slide2.xml"))
        body = next(s for s in slide.findall(".//p:sp", ns)
                    if "".join(t.text or "" for t in s.findall(".//a:t", ns)).replace(" ", "") == data["body"]["text"].replace(" ", ""))
        assert body.find("p:txBody/a:bodyPr", ns).attrib["wrap"] == "none"
        assert len(body.findall("p:txBody/a:p", ns)) == 1
        assert len(body.findall(".//a:br", ns)) == data["body"]["lines"] - 1
        assert body.find(".//a:spcBef", ns) is None
        narrative = ET.fromstring(archive.read("ppt/slides/slide3.xml"))
        title = next(s for s in narrative.findall(".//p:sp", ns)
                     if "阶段总结" in "".join(t.text or "" for t in s.findall(".//a:t", ns)))
        assert title.find("p:txBody/a:bodyPr", ns).attrib["wrap"] == "none"
        assert len(title.findall("p:txBody/a:p", ns)) == 1
        assert title.findall(".//a:br", ns)
        assert title.find(".//a:spcBef", ns) is None


def test_density_depends_on_content_and_does_not_mutate_it():
    data = node(r'''
const path=require('path'),root=process.argv[1],r=require(path.join(root,'layouts/registry.js')),s=require(path.join(root,'runtime/presentation-system.js'));
const layout=r.getLayout('cards-grid-v1'),props=r.createEditorProps(layout.id),before=JSON.stringify(props),short=s.measureContent(props,layout.fields),stable=before===JSON.stringify(props);
props.title='信息完整性与内容容量检查'.repeat(4);props.items=Array.from({length:6},()=>({title:'需要完整保留的业务要求'.repeat(3),body:'针对关键场景明确边界并保留全部信息。'.repeat(5)}));
console.log(JSON.stringify({short,stable,long:s.measureContent(props,layout.fields)}));
''')
    assert data["short"]["density"] == "sparse"
    assert data["long"]["density"] == "dense"
    assert data["stable"]


TABLE_ROWS = [
    ["电网侧", "现有装机占比超50%", "系统需求、顶峰能力"],
    ["电网侧独立储能", "2030约1.4亿千瓦目标", "地方清单与容量收入"],
    ["新能源基地", "2030约5000万—6000万千瓦目标", "消纳与通道可靠容量"],
    ["创新应用", "园区、绿电直连、虚拟电厂", "用能协同与交易"],
    ["工商业储能", "峰谷价差与需量管理", "电价政策与负荷"],
]
TABLE_PROPS = {
    "eyebrow": "应用场景", "title": "电网侧核心，创新场景扩容",
    "subtitle": "存量占比与2030规划目标分列，不能相加。",
    "columns": ["场景", "已知方向或目标", "投资核验重点"],
    "insight": "以需求和可调度能力决定部署，不以规划值替代项目经济性。",
    "source": "来源：国家能源局政策解读", "variant": "comparison", "composition": "open",
}


def test_short_tables_with_four_or_more_rows_are_not_sparse():
    """The sparse table scale fits three rows; more short rows must not use it."""
    data = node(r'''
const path=require('path'),root=process.argv[1],r=require(path.join(root,'layouts/registry.js')),s=require(path.join(root,'runtime/presentation-system.js'));
const layout=r.getLayout('table-data-v1'),base=JSON.parse(process.argv[2]),rows=JSON.parse(process.argv[3]);
console.log(JSON.stringify([3,4,5].map(n=>s.measureContent({...base,rows:rows.slice(0,n)},layout.fields,layout.id))));
''', json.dumps(TABLE_PROPS, ensure_ascii=False), json.dumps(TABLE_ROWS, ensure_ascii=False))
    three, four, five = data
    assert three["density"] == "sparse"
    assert four["characters"] <= 240 and five["characters"] <= 240
    assert four["density"] != "sparse" and five["density"] != "sparse"


def test_short_heatmap_with_four_rows_keeps_its_density():
    """The multi-row rule is for the data table's scale only; heatmaps are unchanged."""
    data = node(r'''
const path=require('path'),root=process.argv[1],r=require(path.join(root,'layouts/registry.js')),s=require(path.join(root,'runtime/presentation-system.js'));
const layout=r.getLayout('heatmap-matrix-v1'),props=r.createEditorProps(layout.id);
const three=s.measureContent(props,layout.fields,layout.id);
const four=s.measureContent({...props,rows:[...props.rows,["风险四","待补充","待补充","待补充"]]},layout.fields,layout.id);
console.log(JSON.stringify({three,four}));
''')
    assert data["three"]["density"] == "sparse"
    assert data["four"]["density"] == "sparse"


@pytest.mark.parametrize("row_count", [3, 4, 5])
def test_open_table_rows_fit_without_overflow(tmp_path, row_count):
    html_path = tmp_path / "table.html"
    node(r'''
const fs=require('fs'),path=require('path'),root=process.argv[1],core=require(path.join(root,'scripts/deck_spec_core.js')),matrix=require(path.join(root,'scripts/render_theme_matrix.js')),reg=require(path.join(root,'layouts/registry.js')),render=require(path.join(root,'scripts/render_deck_html.js'));
const theme=core.getTheme('consulting-navy'),deck=matrix.previewDeck(theme,[reg.getLayout('table-data-v1')]);
deck.slides[0].props={...deck.slides[0].props,...JSON.parse(process.argv[3]),rows:JSON.parse(process.argv[4])};
fs.writeFileSync(process.argv[2],render.renderDocument(deck,theme));console.log('{}');
''', html_path, json.dumps(TABLE_PROPS, ensure_ascii=False), json.dumps(TABLE_ROWS[:row_count], ensure_ascii=False))
    qa = tmp_path / "qa.json"
    result = run("html_self_check.js", html_path, "--dom-to-pptx", "--report", qa)
    if not qa.exists():
        skip_unavailable_pptx_runtime(result)
    report = json.loads(qa.read_text())
    overflow = [m for m in report.get("issues", []) + report.get("warnings", []) if "overflow" in m]
    assert overflow == []


@pytest.mark.parametrize(("theme_id", "composition", "variant"), [
    ("technical-blueprint", "open", "ledger"),
    ("consulting-navy", "open", "comparison"),
    ("technical-blueprint", "standard", "ledger"),
    ("consulting-navy", "standard", "comparison"),
    ("block-frame", "standard", "ledger"),
    ("block-frame", "open", "comparison"),
    ("factory-floor", "standard", "gantt"),
    ("tasting-menu", "open", "ledger"),
])
def test_maximum_short_table_rows_fit_without_losing_content(tmp_path, theme_id, composition, variant):
    html_path = tmp_path / "table.html"
    data = browser_node(r'''
const fs=require('fs'),path=require('path'),{pathToFileURL}=require('url'),root=process.argv[1];
const core=require(root+'/scripts/deck_spec_core.js'),matrix=require(root+'/scripts/render_theme_matrix.js'),reg=require(root+'/layouts/registry.js'),render=require(root+'/scripts/render_deck_html.js');
const theme=core.getTheme(process.argv[3]),deck=matrix.previewDeck(theme,[reg.getLayout('table-data-v1')]);
Object.assign(deck.slides[0].props,{eyebrow:'表格',title:'容量检查',subtitle:'保留全部十二行数据。',insight:'每行均为独立记录，不得删除。',source:'来源：用户提供的模拟资料',composition:process.argv[4],variant:process.argv[5],columns:['甲','乙','丙'],rows:Array.from({length:12},()=>['甲','乙','丙'])});
const validation=core.validateAndNormalizeDeck(deck);if(!validation.ok)throw Error(validation.issues.join('\n'));
fs.writeFileSync(process.argv[2],render.renderDocument(deck,theme));
(async()=>{const b=await launchBrowser(root);try{const p=await b.newPage({viewport:{width:1920,height:1080}});
 await p.goto(pathToFileURL(process.argv[2]).href+'?mode=export');await p.evaluate(()=>window.__deckTextReady);
 console.log(JSON.stringify(await p.evaluate(()=>{const s=document.querySelector('#deck-root>.slide'),r=s.getBoundingClientRect(),rows=[...s.querySelectorAll('tbody tr')];return {rowCount:rows.length,cells:rows.map(row=>row.textContent),bottom:rows.at(-1).getBoundingClientRect().bottom-r.top,height:r.height}})));
}finally{await b.close()}})().catch(e=>{console.error(e);process.exit(1)});
''', html_path, theme_id, composition, variant)
    assert data["rowCount"] == 12
    assert all("".join(text.split()) == "甲乙丙" for text in data["cells"])
    assert data["bottom"] <= data["height"], data
    qa = tmp_path / "qa.json"
    checked = run("html_self_check.js", html_path, "--dom-to-pptx", "--report", qa)
    report = json.loads(qa.read_text())
    overflow = [item for item in report["issues"] + report["warnings"]
                if "overflow" in item or "outside the slide" in item]
    assert checked.returncode == 0, checked.stdout + checked.stderr
    assert not overflow, overflow


def test_duplicating_at_the_page_limit_preserves_a_valid_saved_deck(tmp_path):
    data = browser_node(r'''
const fs=require('fs'),path=require('path'),{pathToFileURL}=require('url'),root=process.argv[1];
const core=require(root+'/scripts/deck_spec_core.js'),matrix=require(root+'/scripts/render_theme_matrix.js'),reg=require(root+'/layouts/registry.js'),render=require(root+'/scripts/render_deck_html.js');
const theme=core.getTheme('consulting-navy'),deck=matrix.previewDeck(theme,Array.from({length:39},()=>reg.getLayout('cards-grid-v1'))),html=path.join(process.argv[2],'index.html');
deck.slides[0].id='s'.repeat(64);
fs.writeFileSync(html,render.renderDocument(deck,theme));
(async()=>{const b=await launchBrowser(root);try{const p=await b.newPage({viewport:{width:1440,height:900}});
 await p.addInitScript(()=>Object.defineProperty(navigator,'webdriver',{configurable:true,get:()=>false}));
 await p.goto(pathToFileURL(html).href);await p.evaluate(()=>window.__deckTextReady);
 await p.locator('[data-toolbar-menu]').filter({has:p.locator('[data-action="duplicate"]')}).locator('[data-toolbar-menu-trigger]').click();
 const duplicate=p.locator('[data-action="duplicate"]');await duplicate.click();
 const after=await p.evaluate(()=>window.__deckRuntime.getDocument().slides.length),disabled=await duplicate.isDisabled();
 await duplicate.evaluate(button=>{button.disabled=false;button.click()});
 const guarded=await p.evaluate(()=>window.__deckRuntime.getDocument().slides.length),saved=path.join(process.argv[2],'saved.html');
 fs.writeFileSync(saved,await p.evaluate(()=>window.__deckRuntime.serializeHtml()));await p.goto(pathToFileURL(saved).href);await p.evaluate(()=>window.__deckTextReady);
 const reopened=await p.evaluate(()=>window.__deckRuntime.getDocument());
 console.log(JSON.stringify({after,disabled,guarded,reopened:reopened.slides.length,valid:core.validateAndNormalizeDeck(reopened).ok}));
}finally{await b.close()}})().catch(e=>{console.error(e);process.exit(1)});
''', tmp_path)
    assert data == {"after": 40, "disabled": True, "guarded": 40, "reopened": 40, "valid": True}


def test_future_theme_inherits_geometry_colors_and_sketch_without_id_css(tmp_path):
    html_path = tmp_path / "future.html"
    data = node(r'''
const fs=require('fs'),path=require('path'),root=process.argv[1],core=require(path.join(root,'scripts/deck_spec_core.js')),matrix=require(path.join(root,'scripts/render_theme_matrix.js')),render=require(path.join(root,'scripts/render_deck_html.js')),reg=require(path.join(root,'layouts/registry.js'));
const theme=structuredClone(core.getTheme('sketch-whiteboard'));theme.id='future-workshop-brand';theme.name='Future workshop';theme.selection.visual_dna_ids=[theme.id];theme.palette.primary='#5C486C';theme.palette.primary_soft='#EAE4EF';
const chosen=['cards-grid-v1','timeline-horizontal-v1','closing-next-steps-v1'].map(id=>reg.getLayout(id));const deck=matrix.previewDeck(theme,chosen);fs.writeFileSync(process.argv[2],render.renderDocument(deck,theme));console.log(JSON.stringify({issues:matrix.checkContracts([theme],chosen)}));
''', html_path)
    assert not data["issues"]
    html = html_path.read_text()
    assert 'data-deck-voice="sketch"' in html
    assert 'data-deck-runtime="sketch-runtime"' in html
    assert 'data-presentation-density="sparse"' in html
    qa = tmp_path / "qa.json"
    result = run("html_self_check.js", html_path, "--report", qa)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not json.loads(qa.read_text())["warnings"]
    runtime = tmp_path / "runtime.json"
    result = run("probe_deck_runtime.js", html_path, "--report", runtime)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(runtime.read_text())["editor"]["componentContrast"]["failureCount"] == 0


def test_new_theme_styles_are_validated_and_presentation_css_has_no_theme_id_rules():
    data = node(r'''
const path=require('path'),root=process.argv[1],c=require(path.join(root,'scripts/deck_spec_core.js')),m=require(path.join(root,'scripts/render_theme_matrix.js'));const t=structuredClone(c.getTheme('blue-professional'));t.id='future';t.style.heading='unregistered-heading';console.log(JSON.stringify({issues:m.checkContracts([t])}));
''')
    assert any("future.style.heading" in issue for issue in data["issues"])
    css = (SKILL / "runtime/presentation-system.css").read_text()
    assert "data-deck-theme=" not in css and "data-deck-theme-id=" not in css


@pytest.mark.parametrize("overflow", [False, True])
def test_qa_distinguishes_internal_connector_overflow_from_clipped_text(tmp_path, overflow):
    html = tmp_path / "index.html"
    content = "正文必须保持完整，不能被裁掉。" * (60 if overflow else 1)
    html.write_text(f'''<!doctype html><html><style>.slide{{width:1920px;height:1080px;position:relative;box-sizing:border-box}}.node{{position:absolute;left:100px;top:100px;width:400px;height:180px;padding:20px;border:1px solid;font:24px/1.5 sans-serif;box-sizing:border-box}}.node::after{{content:"";position:absolute;right:-30px;top:30px;width:24px;height:24px;border:2px solid}}</style><section class="slide"><div class="node">{content}</div></section></html>''')
    qa = tmp_path / "qa.json"
    run("html_self_check.js", html, "--report", qa)
    report = json.loads(qa.read_text())
    warnings = report["issues"] + report["warnings"]
    assert any("text/content overflow" in warning for warning in warnings) is overflow


def test_shared_palette_can_supply_accessible_text_on_middle_gray():
    result = node(r'''
const path=require('path'),m=require(path.join(process.argv[1],'scripts/design_contract_core.js'));const color=m.readableForeground('#777777','#888888');console.log(JSON.stringify({color,contrast:m.contrastRatio(color,'#777777')}));
''')
    assert result["contrast"] >= 4.5


def test_editor_recomputes_density_and_preserves_saved_content(tmp_path):
    html = tmp_path / "index.html"
    node(r'''
const fs=require('fs'),path=require('path'),root=process.argv[1],core=require(path.join(root,'scripts/deck_spec_core.js')),matrix=require(path.join(root,'scripts/render_theme_matrix.js')),reg=require(path.join(root,'layouts/registry.js')),render=require(path.join(root,'scripts/render_deck_html.js'));
const theme=core.getTheme('sketch-whiteboard'),deck=matrix.previewDeck(theme,[reg.getLayout('cards-grid-v1')]);fs.writeFileSync(process.argv[2],render.renderDocument(deck,theme));console.log('{}');
''', html)
    result = node(r'''
const fs=require('fs'),path=require('path'),os=require('os'),Module=require('module'),{pathToFileURL}=require('url'),root=process.argv[1],host=require(path.join(root,'scripts/playwright_host.js'));host.ensurePlaywrightBrowsersPath();
const prefix=process.env.BOX_AGENT_NODE_PREFIX||process.env.BOX_AGENT_RUNTIME_PREFIX||(process.platform==='darwin'?path.join(os.homedir(),'Library/Application Support/office-raccoon'):process.platform==='win32'?path.join(process.env.APPDATA||os.homedir(),'office-raccoon'):path.join(os.homedir(),'.config/office-raccoon'));process.env.NODE_PATH=[path.join(prefix,'node_modules'),process.env.NODE_PATH].filter(Boolean).join(path.delimiter);Module._initPaths();const{chromium}=require('playwright');
(async()=>{const b=await chromium.launch(host.chromiumLaunchOptions(chromium,{headless:true}).options);try{const p=await b.newPage({viewport:{width:1440,height:900}});await p.addInitScript(()=>Object.defineProperty(navigator,'webdriver',{configurable:true,get:()=>false}));await p.goto(pathToFileURL(process.argv[2]).href);await p.evaluate(()=>window.__deckTextReady);
const state=()=>p.evaluate(()=>({concepts:document.querySelectorAll('#deck-root [data-sketch-role="concept-circle"]').length,density:document.querySelector('#deck-root > .slide').dataset.presentationDensity,font:parseFloat(getComputedStyle(document.querySelector('#deck-root .open-point-body')).fontSize),document:window.__deckRuntime.getDocument()}));const before=await state();await p.locator('[data-action="edit"]').click();const body=p.locator('#deck-root .open-point-body').first();const text='围绕关键使用场景记录观察证据并明确下一次验证的边界。'.repeat(3);await body.fill(text);await body.press('Tab');const after=await state();const save=path.join(path.dirname(process.argv[2]),'saved.html');fs.writeFileSync(save,await p.evaluate(()=>window.__deckRuntime.serializeHtml()));await p.goto(pathToFileURL(save).href);await p.evaluate(()=>window.__deckTextReady);const reopened=await state();console.log(JSON.stringify({before,after,reopened,text}));}finally{await b.close()}})().catch(e=>{console.error(e);process.exit(1)});
''', html)
    assert result["before"]["density"] == "sparse"
    assert result["before"]["concepts"] > 0
    assert result["after"]["density"] != "sparse"
    assert result["after"]["font"] < result["before"]["font"]
    assert result["after"]["document"] == result["reopened"]["document"]
    assert result["after"]["document"]["slides"][0]["props"]["items"][0]["body"] == result["text"]
    assert result["reopened"]["density"] == result["after"]["density"]


def test_matrix_automatically_includes_a_new_registered_layout():
    result = node(r'''
const path=require('path'),root=process.argv[1],reg=require(path.join(root,'layouts/registry.js')),core=require(path.join(root,'scripts/deck_spec_core.js')),matrix=require(path.join(root,'scripts/render_theme_matrix.js'));
const source=reg.getLayout('cards-grid-v1'),extra={...source,id:'future-parallel-layout',editor:{...source.editor,label:'未来新增布局'}};reg.layouts.push(extra);
const theme=core.getTheme('blue-professional'),deck=matrix.previewDeck(theme);const validated=core.validateAndNormalizeDeck(deck);console.log(JSON.stringify({count:deck.slides.length,last:deck.slides.at(-1),valid:validated.ok,issues:validated.issues,contracts:matrix.checkContracts([theme])}));
''')
    assert result["valid"], result["issues"]
    assert not result["contracts"]
    assert result["last"]["layout_id"] == "future-parallel-layout"
    assert result["last"]["props"]["composition"] == "open"
    assert result["count"] >= 34


def test_short_copy_balances_lines_without_orphan_character(tmp_path):
    html = tmp_path / "copy.html"
    node(r'''
const fs=require('fs'),path=require('path'),root=process.argv[1],core=require(path.join(root,'scripts/deck_spec_core.js')),matrix=require(path.join(root,'scripts/render_theme_matrix.js')),reg=require(path.join(root,'layouts/registry.js')),render=require(path.join(root,'scripts/render_deck_html.js'));const theme=core.getTheme('blue-professional'),deck=matrix.previewDeck(theme,[reg.getLayout('cards-grid-v1')]);fs.writeFileSync(process.argv[2],render.renderDocument(deck,theme));console.log('{}');
''', html)
    report = tmp_path / "qa.json"
    result = run("html_self_check.js", html, "--report", report)
    assert result.returncode == 0, result.stdout + result.stderr
    data = json.loads(report.read_text())
    subtitle = next(t for t in data["typography"] if t["path"] == "subtitle")
    assert subtitle["state"] == "fit"
    assert len(subtitle["lines"][-1].strip("。 ，")) >= 2
    assert "".join(subtitle["lines"]) == "并列讨论产品、服务和协作三个方向。"


def test_export_qa_accepts_native_table_padding_but_still_flags_badges(tmp_path):
    html = tmp_path / "table.html"
    html.write_text('''<!doctype html><html><style>.slide{width:1920px;height:1080px;position:relative}table{position:absolute;left:100px;top:100px}th,td{padding:20px;background:#183C56;color:white}.badge{position:absolute;left:100px;top:500px;padding:20px;background:#183C56;color:white}</style><section class="slide"><table><tr><th>PASS</th><td>READY</td></tr></table><div class="badge">PASS</div></section></html>''')
    qa = tmp_path / "qa.json"
    run("html_self_check.js", html, "--dom-to-pptx", "--report", qa)
    warnings = json.loads(qa.read_text())["warnings"]
    padding = [w for w in warnings if "short background text uses vertical padding" in w]
    assert len(padding) == 1
    assert "div.badge" in padding[0]


def test_brief_triples_earn_a_larger_scale_only_with_header_room():
    result = node(r'''
const path=require('path'),root=process.argv[1],r=require(path.join(root,'layouts/registry.js')),s=require(path.join(root,'runtime/presentation-system.js'));const l=r.getLayout('cards-grid-v1'),p=r.createEditorProps(l.id);p.items=[{title:'事实',body:'已观察现象'},{title:'猜测',body:'未验证解释'},{title:'方案',body:'准备尝试动作'}];const brief=s.measureContent(p,l.fields);p.subtitle='说明文字占据更多空间，需要给主体保留实际可用的空间。'.repeat(4);const longHeader=s.measureContent(p,l.fields);console.log(JSON.stringify({brief,longHeader}));
''')
    assert result["brief"]["briefItems"]
    assert not result["longHeader"]["briefItems"]


def test_matrix_rejects_theme_ids_that_escape_its_output_directory():
    result = node(r'''
const path=require('path'),root=process.argv[1],core=require(path.join(root,'scripts/deck_spec_core.js')),matrix=require(path.join(root,'scripts/render_theme_matrix.js'));const theme=structuredClone(core.getTheme('blue-professional'));theme.id='../outside';console.log(JSON.stringify({issues:matrix.checkContracts([theme])}));
''')
    assert any("path separators" in issue for issue in result["issues"])


def browser_node(code: str, *args: str) -> dict:
    return node(r'''
function launchBrowser(root) {
  const os=require('os'),path=require('path'),Module=require('module');
  const prefix=process.env.BOX_AGENT_NODE_PREFIX||process.env.BOX_AGENT_RUNTIME_PREFIX||(process.platform==='darwin'?path.join(os.homedir(),'Library/Application Support/office-raccoon'):process.platform==='win32'?path.join(process.env.APPDATA||os.homedir(),'office-raccoon'):path.join(os.homedir(),'.config/office-raccoon'));
  process.env.NODE_PATH=[path.join(prefix,'node_modules'),process.env.NODE_PATH].filter(Boolean).join(path.delimiter);Module._initPaths();
  const host=require(root+'/scripts/playwright_host.js');host.ensurePlaywrightBrowsersPath();
  const {chromium}=host.loadPlaywright();return chromium.launch(host.chromiumLaunchOptions(chromium,{headless:true}).options);
}
''' + code, *args)


@pytest.mark.parametrize("theme_id", ["block-frame", "8-bit-orbit", "sketch-whiteboard"])
@pytest.mark.parametrize("frozen", [False, True])
def test_full_bleed_washes_keep_copy_readable_and_the_image_visible(tmp_path, theme_id, frozen):
    from PIL import Image

    html = tmp_path / "image-washes.html"
    data = browser_node(r'''
const fs=require('fs'),path=require('path'),{pathToFileURL}=require('url'),root=process.argv[1];
const core=require(root+'/scripts/deck_spec_core.js'),matrix=require(root+'/scripts/render_theme_matrix.js'),reg=require(root+'/layouts/registry.js'),renderer=require(root+'/scripts/render_deck_html.js');
const theme=core.getTheme(process.argv[3]),deck=matrix.previewDeck(theme,[reg.getLayout('image-full-bleed-v1')]);
const image='data:image/svg+xml;base64,'+Buffer.from('<svg xmlns="http://www.w3.org/2000/svg" width="1920" height="1080"><rect width="1920" height="1080" fill="white"/></svg>').toString('base64');
deck.slides=['wash-light','wash-dark'].map((treatment,i)=>{const s=structuredClone(deck.slides[0]);s.id='slide-'+(i+1);s.background={src:image,alt:'White image tests the darkest ink and wash combination',treatment};return s});
if(process.argv[4]==='true')deck.design_contract=require(root+'/scripts/design_contract_core.js').frozenPaletteContract(null,{background:'#F4F0E8',text:'#24333A',primary:'#8F1D22',accent:'#B2764A',secondary:'#E3BE58',accent_usage:'sparse'},'image wash regression',[]);
fs.writeFileSync(process.argv[2],renderer.renderDocument(deck,theme));
(async()=>{const browser=await launchBrowser(root);try{
const page=await browser.newPage({viewport:{width:1920,height:1080}});await page.goto(pathToFileURL(process.argv[2]).href+'?mode=export');await page.evaluate(async()=>{await document.fonts.ready;await window.__deckTextReady});
const colors=await page.locator('#deck-root > .slide').evaluateAll(slides=>slides.map(slide=>[...slide.querySelectorAll('.image-full-bleed-copy :is(h1,.eyebrow,.lead,.image-caption)')].filter(e=>e.textContent.trim()).map(e=>getComputedStyle(e).color.match(/[\d.]+/g).slice(0,3).map(Number))));
for(let i=0;i<2;i++)await page.locator('#deck-root > .slide').nth(i).screenshot({path:path.join(path.dirname(process.argv[2]),'wash-'+i+'.png')});
console.log(JSON.stringify({colors}));}finally{await browser.close()}})().catch(e=>{console.error(e);process.exit(1)});
''', html, theme_id, str(frozen).lower())

    def luminance(rgb):
        channels = [v / 255 for v in rgb]
        return sum(weight * (v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4)
                   for v, weight in zip(channels, [.2126, .7152, .0722]))

    for i, colors in enumerate(data["colors"]):
        assert colors
        with Image.open(tmp_path / f"wash-{i}.png") as screenshot:
            background = screenshot.convert("RGB").getpixel((880, 100))
            for foreground in colors:
                levels = sorted([luminance(foreground), luminance(background)])
                assert (levels[1] + .05) / (levels[0] + .05) >= 4.5
            if i == 1:
                assert luminance(screenshot.convert("RGB").getpixel((1700, 100))) > luminance(background) + .2
    report = tmp_path / "runtime.json"
    result = run("probe_deck_runtime.js", html, "--report", report)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not json.loads(report.read_text())["editor"]["paletteCompliance"]["failures"]


def test_embedded_preview_picker_and_playback_fit_narrow_viewports(tmp_path):
    html = tmp_path / "embedded.html"
    data = browser_node(r'''
const fs=require('fs'),path=require('path'),{pathToFileURL}=require('url'),root=process.argv[1];
const core=require(root+'/scripts/deck_spec_core.js'),matrix=require(root+'/scripts/render_theme_matrix.js'),reg=require(root+'/layouts/registry.js'),renderer=require(root+'/scripts/render_deck_html.js');
const theme=core.getTheme('research-notebook'),deck=matrix.previewDeck(theme,[reg.getLayout('cover-hero-v1'),reg.getLayout('cards-grid-v1')]);fs.writeFileSync(process.argv[2],renderer.renderDocument(deck,theme));
(async()=>{const browser=await launchBrowser(root);try{const page=await browser.newPage();await page.addInitScript(()=>Object.defineProperty(navigator,'webdriver',{configurable:true,get:()=>false}));const results=[];
for(const width of [320,375,520,1100]){
await page.setViewportSize({width,height:800});await page.goto(pathToFileURL(process.argv[2]).href);await page.evaluate(async()=>{await document.fonts.ready;await window.__deckTextReady});
const editor=await page.evaluate(()=>{const r=document.querySelector('#deck-root > .slide').getBoundingClientRect();const t=document.querySelector('.deck-toolbar');return {left:r.left,right:r.right,toolbarOverflow:t.scrollWidth>t.clientWidth+1}});
await page.locator('[data-toolbar-menu="design"] [data-toolbar-menu-trigger]').click();await page.locator('[data-action="layout"]').click();
const picker=await page.locator('#deck-layout-picker').evaluate(e=>{const r=e.getBoundingClientRect();return {left:r.left,right:r.right,items:[...e.querySelectorAll('.deck-layout-option')].map(b=>({overflow:b.scrollWidth>b.clientWidth+1,copyWidth:b.querySelector('.layout-option-copy').getBoundingClientRect().width}))}});
await page.locator('[data-layout-action="close"]').click();await page.locator('[data-action="present"]').click();
const playback=await page.locator('.deck-present-controls').evaluate(e=>{const r=e.getBoundingClientRect();return {left:r.left,right:r.right,overflow:e.scrollWidth>e.clientWidth+1}});
results.push({width,editor,picker,playback});await page.locator('[data-present-action="exit"]').click();
}
console.log(JSON.stringify({results}));}finally{await browser.close()}})().catch(e=>{console.error(e);process.exit(1)});
''', html)
    for result in data["results"]:
        for region in [result["editor"], result["picker"], result["playback"]]:
            assert region["left"] >= 0
            assert region["right"] <= result["width"]
        assert not result["editor"]["toolbarOverflow"]
        assert not result["playback"]["overflow"]
        assert result["picker"]["items"]
        assert all(not item["overflow"] and item["copyWidth"] >= 70 for item in result["picker"]["items"])


@pytest.mark.parametrize("theme_id", ["research-notebook", "block-frame", "product-console", "technical-blueprint", "monochrome"])
def test_standard_page_titles_and_charts_use_the_content_left_edge(tmp_path, theme_id):
    html = tmp_path / "standard-spacing.html"
    data = browser_node(r'''
const fs=require('fs'),{pathToFileURL}=require('url'),root=process.argv[1];
const core=require(root+'/scripts/deck_spec_core.js'),matrix=require(root+'/scripts/render_theme_matrix.js'),registry=require(root+'/layouts/registry.js'),renderer=require(root+'/scripts/render_deck_html.js');
const theme=core.getTheme(process.argv[3]),deck=matrix.previewDeck(theme);
deck.slides.forEach(s=>{s.props.composition=registry.getLayout(s.layout_id).fields.composition.default;});
const bar=deck.slides.find(s=>s.layout_id==='chart-bar-v1');bar.props.variant='columns';bar.props.items.forEach((item,i)=>{item.value=String((i+1)*2000)});
fs.writeFileSync(process.argv[2],renderer.renderDocument(deck,theme));
(async()=>{const browser=await launchBrowser(root);try{const page=await browser.newPage({viewport:{width:1920,height:1080}});await page.goto(pathToFileURL(process.argv[2]).href+'?mode=export');await page.evaluate(async()=>{await document.fonts.ready;await window.__deckTextReady});
const result=await page.evaluate(()=>{
const headers=[...document.querySelectorAll('.slide:not(.expressive-slide) .slide-header')].map(h=>{
const title=h.querySelector('h2'),label=h.querySelector('.eyebrow');if(!title)return null;
const t=title.getBoundingClientRect(),r=h.getBoundingClientRect();
let container=title.parentElement;while(getComputedStyle(container).display==='contents')container=container.parentElement;
const style=getComputedStyle(container),availableWidth=style.display==='grid'?parseFloat(style.gridTemplateColumns):container.clientWidth-parseFloat(style.paddingLeft)-parseFloat(style.paddingRight);
return {title:title.textContent,offset:t.left-r.left,width:t.width,availableWidth,labelOffset:label?label.getBoundingClientRect().left-r.left:null,inside:t.right<=r.right+1};}).filter(Boolean);
const charts=[...document.querySelectorAll('.slide:not(.expressive-slide) .chart-body')].map(body=>{
const plot=body.querySelector('.chart-plot'),b=body.getBoundingClientRect(),p=plot.getBoundingClientRect();return {left:p.left-b.left,right:b.right-p.right};});
const frame=document.querySelector('.layout-chart-bar [data-chart-canvas]'),f=frame.getBoundingClientRect();
const clippedLabels=[...frame.querySelectorAll('svg text')].filter(e=>{const r=e.getBoundingClientRect();return r.left<f.left-1||r.right>f.right+1;}).map(e=>e.textContent);
return {headers,charts,clippedLabels};});console.log(JSON.stringify(result));}finally{await browser.close()}})().catch(e=>{console.error(e);process.exit(1)});
''', html, theme_id)
    assert data["headers"]
    assert all(0 <= header["offset"] <= 32 and header["inside"] for header in data["headers"]), data["headers"]
    assert all(header["labelOffset"] is None or abs(header["offset"] - header["labelOffset"]) <= 2 for header in data["headers"])
    for header in data["headers"]:
        assert header["width"] + 1 >= header["availableWidth"], header
    assert data["charts"]
    assert all(chart["left"] <= 64 and chart["right"] <= 64 for chart in data["charts"]), data["charts"]
    assert not data["clippedLabels"], data["clippedLabels"]


@pytest.mark.parametrize("theme_id", ["research-notebook", "block-frame", "signal", "coral", "product-console"])
@pytest.mark.parametrize("composition", ["standard", "open"])
def test_subtitles_and_section_pages_keep_a_continuous_reading_order(tmp_path, theme_id, composition):
    html = tmp_path / "chapter-and-subtitle.html"
    data = browser_node(r'''
const fs=require('fs'),{pathToFileURL}=require('url'),root=process.argv[1];
const core=require(root+'/scripts/deck_spec_core.js'),matrix=require(root+'/scripts/render_theme_matrix.js'),registry=require(root+'/layouts/registry.js'),renderer=require(root+'/scripts/render_deck_html.js');
const theme=core.getTheme(process.argv[3]),mode=process.argv[4],chosen=['chart-bar-v1','kpi-grid-v1','timeline-horizontal-v1','section-marker-v1'].map(id=>registry.getLayout(id));
const deck=matrix.previewDeck(theme,chosen);deck.slides.forEach(s=>{s.props.composition=mode;s.props.subtitle='围绕同一主题，完整呈现关键事实与下一步行动。';});
const section=deck.slides[3];Object.assign(section.props,{number:'01',eyebrow:'阅读计划',title:'从判断走向行动',alignment:'left'});
const centered=structuredClone(section);centered.id='centered';centered.props.alignment='center';deck.slides.push(centered);
const long=structuredClone(section);long.id='long';long.props.title='完整呈现章节信息并明确下一阶段行动'.repeat(4).slice(0,56);long.props.subtitle='保留完整文字，并检验长标题与说明文字在页面中的实际显示效果。'.repeat(5).slice(0,140);deck.slides.push(long);
fs.writeFileSync(process.argv[2],renderer.renderDocument(deck,theme));
(async()=>{const browser=await launchBrowser(root);try{const page=await browser.newPage({viewport:{width:1920,height:1080}});await page.goto(pathToFileURL(process.argv[2]).href+'?mode=export');await page.evaluate(async()=>{await document.fonts.ready;await window.__deckTextReady});
const result=await page.evaluate(()=>{const bounds=e=>{const r=e.getBoundingClientRect();return {left:r.left,right:r.right,top:r.top,bottom:r.bottom,width:r.width,height:r.height}};
const subtitles=[...document.querySelectorAll('.slide-header')].map(h=>{const t=h.querySelector('h2'),s=h.querySelector('.header-note,.lead');return t&&s&&s.textContent.trim()?{title:bounds(t),subtitle:bounds(s)}:null}).filter(Boolean);
const sections=[...document.querySelectorAll('.layout-section')].map(s=>{const n=s.querySelector('.section-number'),t=s.querySelector('.section-copy h1'),p=s.querySelector('.section-copy .lead'),label=s.querySelector('.section-copy .eyebrow');return {id:s.getAttribute('data-slide-id'),center:s.classList.contains('section-center'),slide:bounds(s),number:bounds(n),title:bounds(t),subtitle:bounds(p),label:bounds(label),numberSize:parseFloat(getComputedStyle(n).fontSize),titleSize:parseFloat(getComputedStyle(t).fontSize),marker:getComputedStyle(s.querySelector('.section-mark')).display,overflow:[...s.querySelectorAll('[data-deck-text-fit-state="overflow"]')].map(e=>e.textContent)}});
return {subtitles,sections};});console.log(JSON.stringify(result));}finally{await browser.close()}})().catch(e=>{console.error(e);process.exit(1)});
''', html, theme_id, composition)
    assert data["subtitles"]
    for item in data["subtitles"]:
        assert abs(item["title"]["left"] - item["subtitle"]["left"]) <= 2, item
        assert item["subtitle"]["top"] >= item["title"]["bottom"] - 1, item
    assert len(data["sections"]) == 3
    for i, section in enumerate(data["sections"]):
        assert not section["overflow"], section
        assert section["number"]["height"] > 0 and section["number"]["bottom"] <= section["label"]["top"], section
        assert section["subtitle"]["top"] >= section["title"]["bottom"] - 1, section
        assert section["marker"] == "none"
        if not section["center"]:
            assert abs(section["title"]["left"] - section["number"]["left"]) <= 2, section
            assert abs(section["title"]["left"] - section["subtitle"]["left"]) <= 2, section
        if i < 2:
            assert section["titleSize"] >= 96 and section["numberSize"] >= 64, section


@pytest.mark.parametrize("theme_id", ["research-notebook", "block-frame", "product-console", "technical-blueprint", "signal"])
@pytest.mark.parametrize("composition", ["standard", "open"])
@pytest.mark.parametrize("frozen", [False, True])
def test_heatmaps_and_cause_trees_keep_legible_values_and_connected_branches(tmp_path, theme_id, composition, frozen):
    html = tmp_path / "heatmap-and-causes.html"
    data = browser_node(r'''
const fs=require('fs'),{pathToFileURL}=require('url'),root=process.argv[1];
const core=require(root+'/scripts/deck_spec_core.js'),matrix=require(root+'/scripts/render_theme_matrix.js'),registry=require(root+'/layouts/registry.js'),renderer=require(root+'/scripts/render_deck_html.js');
const theme=core.getTheme(process.argv[3]),mode=process.argv[4],deck=matrix.previewDeck(theme,['heatmap-matrix-v1','cause-tree-v1'].map(id=>registry.getLayout(id)));
deck.slides.forEach(s=>s.props.composition=mode);
if(process.argv[5]==='true')deck.design_contract=require(root+'/scripts/design_contract_core.js').frozenPaletteContract(null,{background:'#FAF9EC',text:'#171715',primary:'#171715',accent:'#741F2A',secondary:'#777269',accent_usage:'sparse'},'heatmap contrast regression',[]);
Object.assign(deck.slides[0].props,{columns:['风险域','数值','基准'],rows:[['一',0,0],['二',25,0],['三',50,0],['四',75,0],['五',100,0],['六','—',0]]});
const heatmap=structuredClone(deck.slides[0]);heatmap.id='negative-values';heatmap.props.rows=[['一',-100,0],['二',-75,0],['三',-50,0],['四',-25,0],['五',0,0]];deck.slides.push(heatmap);
for(const count of [3,5]){const copy=structuredClone(deck.slides[1]);copy.id='branches-'+count;copy.props.causes=Array.from({length:count},(_,i)=>structuredClone(copy.props.causes[i%4]));if(count===5)copy.props.causes.forEach(c=>c.factors.push('验收标准未对齐'));deck.slides.push(copy);}
const dense=structuredClone(deck.slides[0]);dense.id='full-matrix';dense.props.columns=['风险域','概率','影响','成本','覆盖','优先级'];dense.props.rows=Array.from({length:8},(_,i)=>['风险'+(i+1),...Array.from({length:5},(_,j)=>String((i+j)*10)+'%')]);deck.slides.push(dense);
const missing=structuredClone(deck.slides[0]);missing.id='missing-values';missing.props.rows=[['一','25',''],['二','75',null]];deck.slides.push(missing);
fs.writeFileSync(process.argv[2],renderer.renderDocument(deck,theme));
(async()=>{const browser=await launchBrowser(root);try{const page=await browser.newPage({viewport:{width:1920,height:1080}});await page.goto(pathToFileURL(process.argv[2]).href+'?mode=export');await page.evaluate(async()=>{await document.fonts.ready;await window.__deckTextReady});
const result=await page.evaluate(()=>{
const box=e=>{const r=e.getBoundingClientRect();return {left:r.left,right:r.right,top:r.top,bottom:r.bottom,width:r.width,height:r.height}};
const luminance=s=>s.match(/[\d.]+/g).slice(0,3).map(Number).map(c=>c/255).map(v=>v<=.04045?v/12.92:((v+.055)/1.055)**2.4).reduce((a,v,i)=>a+v*[.2126,.7152,.0722][i],0);
const heatmaps=[...document.querySelectorAll('.layout-heatmap-matrix')].map(s=>({header:parseFloat(getComputedStyle(s.querySelector('.heatmap-column-label')).fontSize),legend:parseFloat(getComputedStyle(s.querySelector('.heatmap-legend-label')).fontSize),cells:[...s.querySelectorAll('.heatmap-row .heatmap-cell:nth-child(2)')].map(e=>{const a=luminance(getComputedStyle(e).backgroundColor),b=luminance(getComputedStyle(e.querySelector('span')).color);return {text:e.textContent,level:Number(e.dataset.heatLevel),contrast:(Math.max(a,b)+.05)/(Math.min(a,b)+.05)}})}));
const trees=[...document.querySelectorAll('.layout-cause-tree')].map(s=>({slide:box(s),problem:box(s.querySelector('.cause-problem')),trunk:box(s.querySelector('.cause-trunk')),branches:[...s.querySelectorAll('.cause-branch')].map(e=>{const line=box(e.querySelector('.cause-branch-line')),rail=box(e.querySelector('.cause-branch-rail'));return {box:box(e),category:box(e.querySelector('.cause-category')),categoryFont:parseFloat(getComputedStyle(e.querySelector('.cause-category')).fontSize),font:parseFloat(getComputedStyle(e.querySelector('h3')).fontSize),lineLeft:line.left,lineWidth:line.width,railLeft:rail.left,railHeight:rail.height,railTop:rail.top,railBottom:rail.bottom}})}));
return {heatmaps,trees,overflow:[...document.querySelectorAll('[data-deck-text-fit-state="overflow"]')].map(e=>e.textContent)};
});console.log(JSON.stringify(result));}finally{await browser.close()}})().catch(e=>{console.error(e);process.exit(1)});
''', html, theme_id, composition, str(frozen).lower())
    assert not data["overflow"], data["overflow"]
    assert [cell["text"] for cell in data["heatmaps"][0]["cells"]] == ["0", "25", "50", "75", "100", "—"]
    assert [cell["level"] for cell in data["heatmaps"][0]["cells"][:5]] == [1, 2, 3, 4, 5]
    assert [cell["level"] for cell in data["heatmaps"][1]["cells"]] == [1, 2, 3, 4, 5]
    assert [cell["level"] for cell in data["heatmaps"][3]["cells"]] == [1, 5]
    for heatmap in data["heatmaps"]:
        assert heatmap["header"] >= 22 and heatmap["legend"] >= 20, heatmap
        assert all(cell["contrast"] >= 4.5 for cell in heatmap["cells"]), heatmap["cells"]
    for tree in data["trees"]:
        branches = tree["branches"]
        assert len(branches) in [3, 4, 5]
        assert max(branch["box"]["left"] for branch in branches) - min(branch["box"]["left"] for branch in branches) < 1, branches
        assert abs(tree["trunk"]["right"] - branches[0]["railLeft"]) < 3, tree
        for i, branch in enumerate(branches):
            assert branch["category"]["height"] <= branch["categoryFont"] * 1.35 + 13, branch
            assert abs(branch["lineLeft"] - branch["railLeft"]) < 1 and branch["railHeight"] > 0, branch
            assert abs(branch["lineLeft"] + branch["lineWidth"] - branch["box"]["left"]) < 3, branch
            assert branch["box"]["bottom"] <= tree["slide"]["bottom"] - 48 and branch["font"] >= 25, branch
            if i:
                assert branch["box"]["top"] > branches[i-1]["box"]["bottom"], branches
                assert branch["railTop"] <= branches[i-1]["railBottom"], branches


@pytest.mark.parametrize("composition", ["standard", "open"])
def test_cause_tree_export_preserves_lines_and_individual_factor_boxes(tmp_path, composition):
    import io
    import zipfile
    from xml.etree import ElementTree as ET

    from PIL import Image

    html = tmp_path / "cause-tree.html"
    pptx = tmp_path / "cause-tree.pptx"
    data = browser_node(r'''
const fs=require('fs'),{pathToFileURL}=require('url'),root=process.argv[1];
const core=require(root+'/scripts/deck_spec_core.js'),matrix=require(root+'/scripts/render_theme_matrix.js'),registry=require(root+'/layouts/registry.js'),renderer=require(root+'/scripts/render_deck_html.js');
const theme=core.getTheme('research-notebook'),deck=matrix.previewDeck(theme,[registry.getLayout('cause-tree-v1')]);deck.slides[0].props.composition=process.argv[3];
fs.writeFileSync(process.argv[2],renderer.renderDocument(deck,theme));
(async()=>{const b=await launchBrowser(root);try{const page=await b.newPage({viewport:{width:1920,height:1080}});await page.goto(pathToFileURL(process.argv[2]).href+'?mode=export');await page.evaluate(async()=>{await document.fonts.ready;await window.__deckTextReady});
const data=await page.evaluate(()=>{const origin=document.querySelector('.slide').getBoundingClientRect(),box=e=>{const r=e.getBoundingClientRect();return {left:r.left-origin.left,top:r.top-origin.top,right:r.right-origin.left,bottom:r.bottom-origin.top}};
return {points:[...document.querySelectorAll('.cause-branch-line,.cause-branch-rail,.cause-factor-dot')].map(e=>{const r=box(e);return {x:(r.left+r.right)/2,y:(r.top+r.bottom)/2,color:getComputedStyle(e).backgroundColor.match(/[\d.]+/g).slice(0,3).map(Number)}}),factors:[...document.querySelectorAll('.cause-factor-text')].map(e=>({text:e.textContent,branch:box(e.closest('.cause-branch'))}))};});
console.log(JSON.stringify(data));}finally{await b.close()}})().catch(e=>{console.error(e);process.exit(1)});
''', html, composition)
    result = run("html_to_editable_pptx.js", html, pptx, "--out", tmp_path / "slides")
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(data["points"]) == 16
    ns = {"p": "http://schemas.openxmlformats.org/presentationml/2006/main", "a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
    with zipfile.ZipFile(pptx) as archive:
        images = [Image.open(io.BytesIO(archive.read(name))).convert("RGB") for name in archive.namelist() if name.startswith("ppt/media/") and name.endswith(".png")]
        background = max(images, key=lambda image: image.width * image.height)
        for point in data["points"]:
            x, y = round(point["x"] * background.width / 1920), round(point["y"] * background.height / 1080)
            # Fractional CSS coordinates antialias at pixel edges. Sample within
            # one CSS pixel of the midpoint; a missing connector still fails.
            radius = max(1, round(background.width / 1920))
            pixels = [background.getpixel((x + dx, y + dy)) for dx in range(-radius, radius + 1) for dy in range(-radius, radius + 1)]
            assert min(max(abs(a - b) for a, b in zip(pixel, point["color"])) for pixel in pixels) <= 12, point
        size = ET.fromstring(archive.read("ppt/presentation.xml")).find("p:sldSz", ns)
        scale = int(size.attrib["cx"]) / 1920
        slide = ET.fromstring(archive.read("ppt/slides/slide1.xml"))
        shapes = slide.findall(".//p:sp", ns)
        for factor in data["factors"]:
            matches = [shape for shape in shapes if "".join(t.text or "" for t in shape.findall(".//a:t", ns)) == factor["text"]]
            assert len(matches) == 1, factor["text"]
            transform = matches[0].find("p:spPr/a:xfrm", ns)
            off, extent = transform.find("a:off", ns), transform.find("a:ext", ns)
            top = int(off.attrib["y"]) / scale
            bottom = top + int(extent.attrib["cy"]) / scale
            assert top >= factor["branch"]["top"] - 2 and bottom <= factor["branch"]["bottom"] + 2, (factor, top, bottom)



@pytest.mark.parametrize("theme_id", ["research-notebook", "impact-field", "product-console", "block-frame", "monochrome", "technical-blueprint"])
def test_theme_charts_and_page_furniture_leave_content_readable(tmp_path, theme_id):
    data = browser_node(r"""
const fs=require('fs'),{pathToFileURL}=require('url'),root=process.argv[1];
const core=require(root+'/scripts/deck_spec_core.js'),matrix=require(root+'/scripts/render_theme_matrix.js'),reg=require(root+'/layouts/registry.js'),render=require(root+'/scripts/render_deck_html.js');
(async()=>{const browser=await launchBrowser(root);try{const page=await browser.newPage({viewport:{width:1920,height:1080}}),results=[];
for(const mode of ['standard','open']){
 const theme=core.getTheme(process.argv[3]),deck=matrix.previewDeck(theme);
 if(mode==='standard')deck.slides.forEach(s=>s.props.composition=reg.getLayout(s.layout_id).fields.composition.default);
 const file=process.argv[2]+'/'+mode+'.html';fs.writeFileSync(file,render.renderDocument(deck,theme));await page.goto(pathToFileURL(file).href+'?mode=export');await page.evaluate(async()=>{await document.fonts.ready;await window.__deckTextReady;await window.__deckDiagramReady;});
 results.push(await page.evaluate(()=>{
  const overlaps=(a,b)=>a.left<b.right-1&&a.right>b.left+1&&a.top<b.bottom-1&&a.bottom>b.top+1;
  const collisions=[],headers=[],labels=[];
  for(const slide of document.querySelectorAll('#deck-root>.slide')){
   const footer=slide.querySelector('.deck-page'),f=footer.getBoundingClientRect();
   for(const e of slide.querySelectorAll('[data-prop-kind="text"],.chart-body,.data-table-wrap,.composition-frame-edge-bottom'))if(e!==footer&&overlaps(f,e.getBoundingClientRect()))collisions.push({page:slide.dataset.slide,field:e.dataset.propPath||e.className});
   for(const h of slide.querySelectorAll('.slide-header')){const s=getComputedStyle(h),t=h.querySelector('h2');if(t)headers.push({border:parseFloat(s.borderLeftWidth),inset:t.getBoundingClientRect().left-h.getBoundingClientRect().left});}
   for(const e of slide.querySelectorAll('.kpi-label,.comparison-label')){const s=getComputedStyle(e);if(s.backgroundColor!=='rgba(0, 0, 0, 0)')labels.push(parseFloat(s.paddingLeft));}
  }
  const frame=document.querySelector('.layout-chart-bar [data-pptx-chart]'),canvas=frame.querySelector('[data-chart-canvas]'),option=window.echarts.getInstanceByDom(canvas).getOption(),style=getComputedStyle(frame);
  return {collisions,headers,labels,footer:[...document.querySelectorAll('.deck-page')].filter(e=>e.getBoundingClientRect().width).map(e=>({right:e.closest('.slide').getBoundingClientRect().right-e.getBoundingClientRect().right,bottom:e.closest('.slide').getBoundingClientRect().bottom-e.getBoundingClientRect().bottom})),chart:{inset:option.grid[0].left,palette:frame.dataset.chartPaletteLight.split(','),colors:option.series[0].data.map(d=>d.itemStyle.color),valueColor:option.series[0].label.color,text:style.getPropertyValue('--deck-text').trim()}};
 }));
}console.log(JSON.stringify({results}));}finally{await browser.close();}})().catch(e=>{console.error(e);process.exit(1)});
""", tmp_path, theme_id)
    for result in data["results"]:
        assert not result["collisions"], result["collisions"]
        assert all(h["border"] == 0 or h["inset"] >= 12 for h in result["headers"])
        assert all(padding >= 8 for padding in result["labels"])
        assert all(f["right"] == 88 and f["bottom"] == 24 for f in result["footer"])
        chart = result["chart"]
        assert 64 <= chart["inset"] <= 120, chart
        assert len(set(chart["colors"])) == 1 and chart["colors"][0].upper() == chart["palette"][0].upper(), chart
        assert chart["valueColor"].upper() == chart["text"].upper(), chart


def test_chapter_numbers_and_uniform_bars_survive_editable_export(tmp_path):
    import zipfile
    from xml.etree import ElementTree as ET

    html, pptx = tmp_path / "chapter-chart.html", tmp_path / "chapter-chart.pptx"
    data = node(r"""
const fs=require('fs'),root=process.argv[1],core=require(root+'/scripts/deck_spec_core.js'),matrix=require(root+'/scripts/render_theme_matrix.js'),reg=require(root+'/layouts/registry.js'),render=require(root+'/scripts/render_deck_html.js');
const theme=core.getTheme('research-notebook'),deck=matrix.previewDeck(theme,['section-marker-v1','section-marker-v1','chart-bar-v1'].map(id=>reg.getLayout(id)));
deck.slides[0].props.composition='standard';deck.slides[1].props.composition='open';deck.slides.slice(0,2).forEach(s=>s.props.number='01');deck.slides[2].props.composition='standard';
fs.writeFileSync(process.argv[2],render.renderDocument(deck,theme));console.log(JSON.stringify({color:theme.palette.chart[0].slice(1).toUpperCase(),values:deck.slides[2].props.items.map(i=>String(i.value))}));
""", html)
    result = run("html_to_editable_pptx.js", html, pptx, "--out", tmp_path / "slides")
    assert result.returncode == 0, result.stdout + result.stderr
    ns = {"p": "http://schemas.openxmlformats.org/presentationml/2006/main", "a": "http://schemas.openxmlformats.org/drawingml/2006/main", "c": "http://schemas.openxmlformats.org/drawingml/2006/chart"}
    with zipfile.ZipFile(pptx) as archive:
        scale = int(ET.fromstring(archive.read("ppt/presentation.xml")).find("p:sldSz", ns).attrib["cx"]) / 1920
        for page in (1, 2):
            slide = ET.fromstring(archive.read(f"ppt/slides/slide{page}.xml"))
            numbers = [s for s in slide.findall(".//p:sp", ns)
                       if "".join(t.text or "" for t in s.findall(".//a:t", ns)) == "01"
                       and int(s.find(".//a:rPr", ns).attrib["sz"]) > 2000]
            assert len(numbers) == 1
            number = numbers[0]
            assert number.find("p:txBody/a:bodyPr", ns).attrib["wrap"] == "none"
            assert int(number.find("p:spPr/a:xfrm/a:ext", ns).attrib["cx"]) / scale >= 120
            assert number.find(".//a:br", ns) is None
        chart = ET.fromstring(archive.read("ppt/charts/chart1.xml"))
        colors = {c.attrib["val"] for c in chart.findall(".//c:ser//a:srgbClr", ns)}
        assert colors == {data["color"]}, colors
        assert chart.find(".//c:dLbls/c:numFmt", ns).attrib["formatCode"] == "0"
        assert [v.text for v in chart.findall(".//c:val/c:numRef/c:numCache/c:pt/c:v", ns)] == data["values"]



def test_theme_chart_colors_survive_layout_edits_and_saved_html(tmp_path):
    data = browser_node(r"""
const fs=require('fs'),{pathToFileURL}=require('url'),root=process.argv[1],core=require(root+'/scripts/deck_spec_core.js'),matrix=require(root+'/scripts/render_theme_matrix.js'),reg=require(root+'/layouts/registry.js'),render=require(root+'/scripts/render_deck_html.js');
const theme=core.getTheme('impact-field'),deck=matrix.previewDeck(theme,[reg.getLayout('chart-bar-v1')]);fs.writeFileSync(process.argv[2]+'/index.html',render.renderDocument(deck,theme));
(async()=>{const b=await launchBrowser(root);try{const p=await b.newPage({viewport:{width:1920,height:1080}});await p.goto(pathToFileURL(process.argv[2]+'/index.html').href+'?mode=export');await p.evaluate(async()=>{await document.fonts.ready;await window.__deckTextReady});
const before=await p.locator('[data-pptx-chart]').getAttribute('data-chart-palette-light');const changed=await p.evaluate(()=>window.__deckRuntime.setLayoutOption('variant','columns'));const after=await p.locator('[data-pptx-chart]').getAttribute('data-chart-palette-light');
const saved=await p.evaluate(()=>window.__deckRuntime.serializeHtml());fs.writeFileSync(process.argv[2]+'/saved.html',saved);await p.goto(pathToFileURL(process.argv[2]+'/saved.html').href+'?mode=export');const changedAgain=await p.evaluate(()=>window.__deckRuntime.setLayoutOption('variant','horizontal'));const reloaded=await p.locator('[data-pptx-chart]').getAttribute('data-chart-palette-light');
console.log(JSON.stringify({before,after,reloaded,changed,changedAgain}));}finally{await b.close()}})().catch(e=>{console.error(e);process.exit(1)});
""", tmp_path)
    assert data["changed"] and data["changedAgain"]
    assert data["before"] == data["after"] == data["reloaded"]



@pytest.mark.parametrize("theme_id", ["research-notebook", "impact-field", "product-console", "block-frame", "monochrome", "technical-blueprint"])
def test_polished_content_keeps_theme_headers_and_reading_groups_consistent(tmp_path, theme_id):
    data = browser_node(r"""
const fs=require('fs'),{pathToFileURL}=require('url'),root=process.argv[1],core=require(root+'/scripts/deck_spec_core.js'),matrix=require(root+'/scripts/render_theme_matrix.js'),reg=require(root+'/layouts/registry.js'),render=require(root+'/scripts/render_deck_html.js');
(async()=>{const b=await launchBrowser(root);try{const p=await b.newPage({viewport:{width:1920,height:1080}}),results=[];
for(const mode of ['standard','open']){
 const theme=core.getTheme(process.argv[3]),deck=matrix.previewDeck(theme,['cards-grid-v1','comparison-two-column-v1','kpi-grid-v1','chart-bar-v1','heatmap-matrix-v1','cause-tree-v1'].map(id=>reg.getLayout(id)));deck.slides.forEach(s=>s.props.composition=mode);
 const long=structuredClone(deck.slides[0]);long.id='long-cards';long.props.items.forEach(i=>i.body='保留完整的说明文字，明确当前事实、具体措施与下一步观察结果。'.repeat(3));deck.slides.push(long);
 const file=process.argv[2]+'/'+mode+'.html';fs.writeFileSync(file,render.renderDocument(deck,theme));await p.goto(pathToFileURL(file).href+'?mode=export');await p.evaluate(async()=>{await document.fonts.ready;await window.__deckTextReady;await window.__deckDiagramReady;});
 results.push(await p.evaluate(()=>{
  const box=e=>{const r=e.getBoundingClientRect();return {left:r.left,right:r.right,top:r.top,bottom:r.bottom,width:r.width};};
  const slides=[...document.querySelectorAll('#deck-root>.slide')];
  const headers=slides.slice(0,6).map(s=>{const h=s.querySelector('.open-header,.slide-header'),t=h.querySelector('.open-title,h2'),l=h.querySelector('.open-label,.eyebrow'),ts=getComputedStyle(t),ls=getComputedStyle(l);return {color:ts.color,label:{background:ls.backgroundColor,border:ls.border,borderRadius:ls.borderRadius}};});
  const cards=slides.filter(s=>s.classList.contains('layout-cards')).map(s=>[...s.querySelectorAll('.content-card')].map(e=>({card:box(e),label:box(e.querySelector('.card-kicker')),title:box(e.querySelector('h3')),body:box(e.querySelector('.card-body')),background:getComputedStyle(e).backgroundColor})));
  const containers=[...document.querySelectorAll('.kpi-card,.comparison-column')].map(e=>({inset:e.querySelector('[data-prop-kind="text"]').getBoundingClientRect().left-e.getBoundingClientRect().left,transform:getComputedStyle(e).transform}));
  const lists=[...document.querySelectorAll('.open-side')].map(s=>({title:box(s.querySelector('.open-side-title')),item:box(s.querySelector('.open-side-items').firstElementChild)}));
  const tree=document.querySelector('.layout-cause-tree'),lines=tree&&[...tree.querySelectorAll('.cause-trunk,.cause-branch-line,.cause-branch-rail')].map(e=>getComputedStyle(e).backgroundColor);
  return {headers,cards,containers,lists,lines,rootBorder:tree&&getComputedStyle(tree.querySelector('.cause-problem')).borderColor,ink:tree&&getComputedStyle(tree).getPropertyValue('--deck-text').trim(),overflow:[...document.querySelectorAll('[data-deck-text-fit-state="overflow"]')].map(e=>e.textContent)};
 }));
}console.log(JSON.stringify({results}));}finally{await b.close()}})().catch(e=>{console.error(e);process.exit(1)});
""", tmp_path, theme_id)
    standard, opened = data["results"]
    if theme_id == "research-notebook":
        assert standard["containers"]
        assert all(c["inset"] >= 23 and c["transform"] == "none" for c in standard["containers"]), standard["containers"]
    for header in opened["headers"]:
        assert header["color"] == opened["headers"][4]["color"], opened["headers"]
        if theme_id in {"product-console", "block-frame", "technical-blueprint"}:
            assert header["label"] == opened["headers"][4]["label"], opened["headers"]
    assert all(abs(l["title"]["left"]-l["item"]["left"]) <= 1 for l in opened["lists"]), opened["lists"]
    if theme_id == "product-console":
        assert not standard["overflow"], standard["overflow"]
        for cards in standard["cards"]:
            assert max(c["card"]["left"] for c in cards)-min(c["card"]["left"] for c in cards) <= 1, cards
            assert max(c["card"]["width"] for c in cards)-min(c["card"]["width"] for c in cards) <= 1, cards
            assert all(c["body"]["right"] <= c["card"]["right"]+1 for c in cards), cards
    if theme_id == "monochrome":
        for cards in standard["cards"]:
            assert cards[0]["background"] == "rgb(26, 26, 22)"
            assert all(c["label"]["bottom"] <= c["title"]["top"] and abs(c["label"]["left"]-c["title"]["left"]) <= 1 for c in cards), cards
    if theme_id == "block-frame":
        for result in data["results"]:
            assert set(result["lines"]) == {result["rootBorder"]}, result
            assert result["rootBorder"] == "rgb(0, 0, 0)"


def test_editable_comparison_export_keeps_bullets_and_list_spacing(tmp_path):
    import zipfile
    from xml.etree import ElementTree as ET

    html, pptx = tmp_path / "comparison.html", tmp_path / "comparison.pptx"
    data = browser_node(r"""
const fs=require('fs'),{pathToFileURL}=require('url'),root=process.argv[1],core=require(root+'/scripts/deck_spec_core.js'),matrix=require(root+'/scripts/render_theme_matrix.js'),reg=require(root+'/layouts/registry.js'),render=require(root+'/scripts/render_deck_html.js');
const theme=core.getTheme('research-notebook'),deck=matrix.previewDeck(theme,['comparison-two-column-v1','comparison-two-column-v1'].map(id=>reg.getLayout(id)));deck.slides[0].props.composition='standard';deck.slides[1].props.composition='open';fs.writeFileSync(process.argv[2],render.renderDocument(deck,theme));
(async()=>{const b=await launchBrowser(root);try{const p=await b.newPage({viewport:{width:1920,height:1080}});await p.goto(pathToFileURL(process.argv[2]).href+'?mode=export');await p.evaluate(async()=>{await document.fonts.ready;await window.__deckTextReady});const result=await p.evaluate(()=>{const list=document.querySelector('.comparison-column ul'),items=[...document.querySelectorAll('.layout-comparison:not(.expressive-slide) .comparison-column li')];return {gap:(parseFloat(getComputedStyle(list).rowGap)||0)+(parseFloat(getComputedStyle(items[0]).paddingBottom)||0)+(parseFloat(getComputedStyle(items[1]).paddingTop)||0),items:items.map(e=>e.textContent)};});console.log(JSON.stringify(result));}finally{await b.close()}})().catch(e=>{console.error(e);process.exit(1)});
""", html)
    result = run("html_to_editable_pptx.js", html, pptx, "--out", tmp_path / "slides")
    assert result.returncode == 0, result.stdout + result.stderr
    ns = {"p": "http://schemas.openxmlformats.org/presentationml/2006/main", "a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
    with zipfile.ZipFile(pptx) as archive:
        slide = ET.fromstring(archive.read("ppt/slides/slide1.xml"))
        assert [e.attrib["char"] for e in slide.findall(".//a:buChar", ns)] == ["•"] * len(data["items"])
        for paragraph in slide.findall(".//a:p", ns):
            assert len(paragraph.findall("a:pPr", ns)) == 1
            assert paragraph[0].tag == f"{{{ns['a']}}}pPr"
        paragraphs = [p for p in slide.findall(".//a:p", ns) if p.find("a:pPr/a:buChar", ns) is not None]
        assert all(p.find("a:pPr/a:buNone", ns) is None for p in paragraphs)
        assert ["".join(t.text or "" for t in p.findall(".//a:t", ns)).replace("\u200b", "") for p in paragraphs] == data["items"]
        scale = int(ET.fromstring(archive.read("ppt/presentation.xml")).find("p:sldSz", ns).attrib["cx"]) / 1920 * 72 / 914400
        spacing = [float(p.find("a:pPr/a:spcAft/a:spcPts", ns).attrib["val"])/100 for p in paragraphs if p.find("a:pPr/a:spcAft/a:spcPts", ns) is not None]
        assert len(spacing) == 2 and all(abs(v-data["gap"]*scale) < 0.1 for v in spacing), (spacing, data)
        opened = ET.fromstring(archive.read("ppt/slides/slide2.xml"))
        assert not opened.findall(".//a:buChar", ns)



def test_editable_rich_text_lists_keep_one_paragraph_setting_and_marker_style(tmp_path):
    import zipfile
    from xml.etree import ElementTree as ET

    html, pptx = tmp_path / "rich-lists.html", tmp_path / "rich-lists.pptx"
    html.write_text("""<!doctype html><meta charset="utf-8"><style>
.slide{width:1920px;height:1080px;box-sizing:border-box;padding:100px;font:32px/1.5 Arial}
ul,ol{margin:32px 0;padding-left:50px}li::marker{color:#752938;font-size:36px}
.plain{list-style:none;padding-left:0}
</style><section class="slide"><p>正文<strong>加粗</strong><span style="color:#244c80">重点</span></p>
<ul><li><strong>甲</strong>：重要</li><li>乙<span style="color:#244c80">：保留内容</span></li></ul>
<ol><li>步骤<strong>一</strong></li><li>步骤<span>二</span></li></ol>
<ul class="plain"><li>无符号<strong>甲</strong></li><li>无符号<span>乙</span></li></ul></section>""", encoding="utf-8")
    result = run("html_to_editable_pptx.js", html, pptx, "--out", tmp_path / "slides")
    assert result.returncode == 0, result.stdout + result.stderr
    ns = {"p": "http://schemas.openxmlformats.org/presentationml/2006/main", "a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
    with zipfile.ZipFile(pptx) as archive:
        slide = ET.fromstring(archive.read("ppt/slides/slide1.xml"))
        paragraphs = slide.findall(".//a:p", ns)
        for paragraph in paragraphs:
            assert len(paragraph.findall("a:pPr", ns)) == 1
            assert paragraph[0].tag == f"{{{ns['a']}}}pPr"
        bulleted = [p for p in paragraphs if p.find("a:pPr/a:buChar", ns) is not None]
        assert ["".join(t.text or "" for t in p.findall(".//a:t", ns)).replace("\u200b", "") for p in bulleted] == ["甲：重要", "乙：保留内容"]
        for paragraph in bulleted:
            assert paragraph.find("a:pPr/a:buNone", ns) is None
            marker = paragraph.find("a:r/a:rPr/a:solidFill/a:srgbClr", ns)
            assert marker is not None and marker.attrib["val"] == "752938"
        assert len(slide.findall(".//a:buAutoNum", ns)) == 2
        assert any(p.find("a:pPr/a:buNone", ns) is not None and "无符号" in "".join(t.text or "" for t in p.findall(".//a:t", ns)) for p in paragraphs)
        assert any(r.find("a:rPr", ns).attrib.get("b") == "1" and r.find("a:t", ns).text == "甲" for r in slide.findall(".//a:r", ns) if r.find("a:rPr", ns) is not None and r.find("a:t", ns) is not None)


@pytest.mark.parametrize("theme_id,layout_id,mode", [("monochrome", "cards-grid-v1", "standard"), ("product-console", "comparison-two-column-v1", "open")])
def test_editable_card_numbers_and_pill_labels_keep_their_alignment(tmp_path, theme_id, layout_id, mode):
    import zipfile
    from xml.etree import ElementTree as ET

    html, pptx = tmp_path / "alignment.html", tmp_path / "alignment.pptx"
    data = node(r"""
const fs=require('fs'),root=process.argv[1],core=require(root+'/scripts/deck_spec_core.js'),matrix=require(root+'/scripts/render_theme_matrix.js'),reg=require(root+'/layouts/registry.js'),render=require(root+'/scripts/render_deck_html.js');
const theme=core.getTheme(process.argv[3]),deck=matrix.previewDeck(theme,[reg.getLayout(process.argv[4])]);deck.design=core.resolveDeckDesign(matrix.previewDeck(theme),theme);deck.slides[0].props.composition=process.argv[5];fs.writeFileSync(process.argv[2],render.renderDocument(deck,theme));console.log(JSON.stringify({label:deck.slides[0].props.eyebrow}));
""", html, theme_id, layout_id, mode)
    result = run("html_to_editable_pptx.js", html, pptx, "--out", tmp_path / "slides")
    assert result.returncode == 0, result.stdout + result.stderr
    ns = {"p": "http://schemas.openxmlformats.org/presentationml/2006/main", "a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
    with zipfile.ZipFile(pptx) as archive:
        slide = ET.fromstring(archive.read("ppt/slides/slide1.xml"))
        shapes = slide.findall(".//p:sp", ns)
        if theme_id == "monochrome":
            numbers = [s for s in shapes if "".join(t.text or "" for t in s.findall(".//a:t", ns)) in {"01", "02", "03"} and int(s.find(".//a:rPr", ns).attrib.get("sz", "0")) > 1500]
            assert len(numbers) == 3
            assert all(s.find("p:txBody/a:bodyPr", ns).attrib["wrap"] == "none" for s in numbers)
            assert all(int(s.find("p:spPr/a:xfrm/a:ext", ns).attrib["cx"])/12700 >= 2*int(s.find(".//a:rPr", ns).attrib["sz"])/100 for s in numbers)
        else:
            labels = [s for s in shapes if "".join(t.text or "" for t in s.findall(".//a:t", ns)) == data["label"]]
            assert len(labels) == 1
            assert labels[0].find("p:spPr/a:prstGeom", ns).attrib["prst"] == "roundRect"
            assert labels[0].find("p:txBody/a:bodyPr", ns).attrib["anchor"] == "ctr"


@pytest.mark.parametrize("chart_type,series,stacked", [("bar", [[82, 64, 47, 31]], "off"), ("bar", [[-82, -64, 47, 31]], "off"), ("bar", [[82, 64, 47, 31], [21, 42, 36, 18]], "on"), ("column", [[5, 6.18, 6.72, 6.9]], "off")])
def test_editable_bar_and_column_axes_match_rendered_html(tmp_path, chart_type, series, stacked):
    import zipfile
    from xml.etree import ElementTree as ET

    html, pptx = tmp_path / "horizontal.html", tmp_path / "horizontal.pptx"
    data = browser_node(r"""
const fs=require('fs'),{pathToFileURL}=require('url'),root=process.argv[1],core=require(root+'/scripts/deck_spec_core.js'),matrix=require(root+'/scripts/render_theme_matrix.js'),reg=require(root+'/layouts/registry.js'),render=require(root+'/scripts/render_deck_html.js');
const theme=core.getTheme('product-console'),deck=matrix.previewDeck(theme,[reg.getLayout('chart-data-v1')]),values=JSON.parse(process.argv[3]);Object.assign(deck.slides[0].props,{chart_type:process.argv[5],categories:['甲','乙','丙','丁'],series:values.map((v,i)=>({name:'系列'+i,values:v})),stacked:process.argv[4],composition:'open'});
// Authored HTML chart specs can contain negative values; exercise that exporter input directly.
const spec={version:1,type:process.argv[5],categories:deck.slides[0].props.categories,series:deck.slides[0].props.series,stacked:process.argv[4]};
const encoded=JSON.stringify(spec).replace(/&/g,'&amp;').replace(/"/g,'&quot;');
fs.writeFileSync(process.argv[2],render.renderDocument(deck,theme).replace(/data-chart-spec="[^"]*"/,`data-chart-spec="${encoded}"`));
(async()=>{const b=await launchBrowser(root);try{const p=await b.newPage({viewport:{width:1920,height:1080}});await p.goto(pathToFileURL(process.argv[2]).href+'?mode=export');await p.evaluate(async()=>{await document.fonts.ready;await window.__deckTextReady});const axes=await p.evaluate(axis=>{const e=document.querySelector('[data-chart-canvas]'),m=window.echarts.getInstanceByDom(e).getModel(),a=m.getComponent(axis).axis,s=a.scale,t=s.getTicks();return {extent:s.getExtent(),unit:t[1].value-t[0].value,position:a.position};},process.argv[5]==='bar'?'xAxis':'yAxis');console.log(JSON.stringify(axes));}finally{await b.close()}})().catch(e=>{console.error(e);process.exit(1)});
""", html, json.dumps(series), stacked, chart_type)
    assert data["position"] == ("bottom" if chart_type == "bar" else "left")
    if chart_type == "column":
        assert data["extent"][0] == 0
    result = run("html_to_editable_pptx.js", html, pptx, "--out", tmp_path / "slides")
    assert result.returncode == 0, result.stdout + result.stderr
    ns = {"a": "http://schemas.openxmlformats.org/drawingml/2006/main", "c": "http://schemas.openxmlformats.org/drawingml/2006/chart"}
    with zipfile.ZipFile(pptx) as archive:
        chart = ET.fromstring(archive.read("ppt/charts/chart1.xml"))
        cat = chart.find(".//c:catAx", ns)
        val = chart.find(".//c:valAx", ns)
        expected_format = "0" if all(float(v).is_integer() for s in series for v in s) else "General"
        assert chart.find(".//c:dLbls/c:numFmt", ns).attrib["formatCode"] == expected_format
        if chart_type == "bar":
            assert cat.find("c:scaling/c:orientation", ns).attrib["val"] == "maxMin"
            assert cat.find("c:crosses", ns).attrib["val"] == "autoZero"
            assert val.find("c:crosses", ns).attrib["val"] == "max"
            assert val.find("c:axPos", ns).attrib["val"] == "b"
            assert val.find("c:tickLblPos", ns).attrib["val"] == "nextTo"
        else:
            assert val.find("c:axPos", ns).attrib["val"] == "l"
        assert [float(val.find("c:scaling/c:"+key, ns).attrib["val"]) for key in ("min", "max")] == data["extent"]
        assert float(val.find("c:majorUnit", ns).attrib["val"]) == data["unit"]
        assert [[float(v.text) for v in s.findall(".//c:val/c:numRef/c:numCache/c:pt/c:v", ns)] for s in chart.findall(".//c:ser", ns)] == series
