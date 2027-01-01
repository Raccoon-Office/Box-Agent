"""Regressions for offline paper decks stuck in advisory and layout repair loops."""
import base64
import json
import os
import zipfile
import xml.etree.ElementTree as ET

import pytest

from tests.test_pptx_controlled_deck import _run
from tests.test_pptx_design_regressions import js, render_case, render
from tests.test_pptx_design_plan import design_case, scaffold


def test_managed_pptx_commands_use_literal_runtime_references():
    from pathlib import Path
    skill = Path(__file__).resolve().parents[1] / "box_agent/skills/document-skills/pptx"
    for path in (skill / "SKILL.md", skill / "references/qa.md"):
        text = path.read_text(encoding="utf-8")
        assert '${BOX_AGENT_PYTHON:-' not in text
        assert '${BOX_AGENT_NODE:-' not in text
    assert '"$BOX_AGENT_PYTHON" scripts/validate_pptx_package.py' in (skill / "SKILL.md").read_text()


def source_env(text):
    return {**os.environ, "BOX_AGENT_SOURCE_TEXT_B64": base64.b64encode(text.encode()).decode()}


def test_visual_enums_survive_truth_checks_while_visible_claims_are_checked(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_SOURCE_TEXT_B64", base64.b64encode(
        "技术分享。只使用我提供的事实。".encode()).decode())
    result = js(tmp_path, r'''
const t=require(process.argv[2]+'/scripts/validate_deck_truth.js');
const deck={truth_contract:{mode:'source_bound',source_facts:['技术分享']},slides:[{
 id:'slide-01',layout_id:'cards-grid-v1',props:{variant:'featured',title:'技术分享',
 items:[{title:'featured award',body:'未经来源证实的获奖信息'}]}}]};
console.log(JSON.stringify({check:t.validateSourceBoundDeck(deck),clean:t.sanitizeStrictSourceDeck(deck)}));
''')
    diagnostics = result['check']['issues'] + result['check']['warnings']
    assert not any('.variant:' in issue for issue in diagnostics)
    assert any('.items.0.title:' in issue for issue in diagnostics)
    assert result['clean']['deck']['slides'][0]['props']['variant'] == 'featured'
    assert result['clean']['deck']['slides'][0]['props']['items'][0]['title'] == '待补充'


@pytest.mark.parametrize(('label', 'value', 'fact', 'backed'), [
    ('准确率 (%)', '82.79', '准确率为 82.79%', True),
    ('准确率 (%)', '0.8279', '准确率为 82.79%', False),
    ('准确率 (%)', '82.79', '耗时为 82.79 秒', False),
    ('耗时（秒）', '82.79', '准确率为 82.79%', False),
])
def test_bar_chart_matches_percent_only_with_displayed_unit(tmp_path, label, value, fact, backed):
    result = js(tmp_path, r'''
const t=require(process.argv[2]+'/scripts/validate_deck_truth.js');
console.log(JSON.stringify(t.validateSourceBoundDeck({truth_contract:{mode:'source_bound',source_facts:[],research_facts:[process.argv[5]]},slides:[{
 id:'slide-01',layout_id:'chart-bar-v1',props:{series_label:process.argv[3],items:[{label:'方法甲',value:process.argv[4]}]}}]})));
''', label, value, fact)
    assert (not any('.items.0.value:' in issue for issue in result['issues'] + result['warnings'])) is backed


def test_fact_additions_preserve_content_and_are_idempotent(tmp_path):
    env = source_env('论文介绍。准确率为 82.79%。')
    deck_path, deck = render_case(tmp_path, ['cards-grid-v1'])
    deck['truth_contract'] = {'mode': 'source_bound', 'source_facts': ['论文介绍'], 'research_facts': [], 'assumptions': []}
    deck_path.write_text(json.dumps(deck))
    patch = tmp_path / 'facts.json'
    patch.write_text(json.dumps({'truth_contract': {
        'add_source_facts': ['准确率为 82.79%'],
        'add_research_facts': ['论文 Table A: 方法甲准确率为 82.79%'],
    }}))
    for _ in range(2):
        result = _run('apply_deck_patch.js', str(deck_path), str(patch), env=env)
        assert result.returncode == 0, result.stdout + result.stderr
        report = json.loads(result.stdout)
        assert report['patched_slides'] == []
        assert report['blocking'] is False
    actual = json.loads(deck_path.read_text())
    assert actual['truth_contract']['source_facts'] == ['论文介绍', '准确率为 82.79%']
    assert actual['truth_contract']['research_facts'] == ['论文 Table A: 方法甲准确率为 82.79%']
    actual.pop('truth_contract')
    deck.pop('truth_contract')
    assert actual == deck


@pytest.mark.parametrize(('text', 'field', 'fact'), [
    ('论文介绍。', 'add_source_facts', '捏造准确率 99%'),
    ('只使用我提供的事实。', 'add_research_facts', '外部准确率 99%'),
    ('论文介绍。', 'add_research_facts', '过长' * 200),
])
def test_invalid_fact_additions_leave_deck_unchanged(tmp_path, text, field, fact):
    deck_path, _ = render_case(tmp_path, ['cards-grid-v1'])
    before = deck_path.read_bytes()
    patch = tmp_path / 'facts.json'
    patch.write_text(json.dumps({'truth_contract': {field: [fact]}}))
    result = _run('apply_deck_patch.js', str(deck_path), str(patch), env=source_env(text))
    assert result.returncode == 1
    assert deck_path.read_bytes() == before


@pytest.mark.parametrize('variant', ['numbered', 'featured'])
@pytest.mark.parametrize('count', [5, 6])
def test_dense_card_variants_fit_without_dropping_content(tmp_path, variant, count):
    deck_path, deck = render_case(tmp_path, ['cards-grid-v1'])
    props = deck['slides'][0]['props']
    props.update(title='多路径推理与候选选择', subtitle='根据论文组织方法、实验与工程启示',
                 variant=variant, composition='standard', items=[{
                     'kicker': 'METHOD', 'title': '候选生成与选择策略',
                     'body': '通过不同推理路径构造候选查询，再执行修复与比较。保留各方法的实验设置，结合原文说明适用范围与局限。',
                 } for _ in range(count)])
    html = render(tmp_path, deck_path, deck)
    report_path = tmp_path / 'html-check.json'
    result = _run('html_self_check.js', str(html), '--report', str(report_path))
    report = json.loads(report_path.read_text())
    assert result.returncode == 0, result.stdout + result.stderr
    assert not any('overflow' in issue or 'outside the slide' in issue
                   for issue in report['issues'] + report['warnings'])
    assert json.loads(deck_path.read_text())['slides'][0]['props']['items'] == props['items']


def test_one_authored_highlight_is_not_padded_with_a_change_amount(tmp_path):
    from pptx import Presentation

    path, deck = render_case(tmp_path, ["chart-data-v1"] * 2, "consulting-navy")
    for slide, title, label, value, series, values in [
        (deck["slides"][0], "新增 50 家企业客户，营收同比减少 12 万元", "新增企业客户", "50 家", "营收", ["100", "88"]),
        (deck["slides"][1], "新开 7 家门店，年度收入同比增加 6 万元", "新开门店", "7 家", "年度收入", ["128", "134"]),
    ]:
        slide["props"].update(title=title, chart_type="column", categories=["上年", "本期"],
                              value_suffix="万元", series=[{"name": series, "values": values}],
                              highlights=[{"label": label, "value": value}], presentation="auto",
                              insight=f"本期{series} {values[-1]} 万元")
    source = render(tmp_path, path, deck)
    html = source.read_text().split('<script data-deck-runtime="layout-registry">')[0]
    sections = html.split('<section class="slide layout-chart-data')[1:]
    assert len(sections) == 2
    out = tmp_path / "authored.pptx"
    exported = _run("html_to_editable_pptx.js", str(source), str(out), "--out", str(tmp_path / "previews"))
    assert exported.returncode == 0, exported.stdout + exported.stderr
    actual = Presentation(out)
    assert len(actual.slides) == 2
    for slide, raw, page in zip(deck["slides"], sections, actual.slides):
        props = slide["props"]
        expected = props["highlights"][0]
        assert raw.count('class="chart-traction-kpi"') == 1
        assert "data-derived-highlight" not in raw and "highlights.1." not in raw
        texts = [shape.text for shape in page.shapes if shape.has_text_frame]
        assert all(text in texts and text in raw for text in [props["title"], props["insight"], *expected.values()])
        assert not {"12 万元", "6 万元", "营收 12 万元", "年度收入 6 万元"}.intersection(texts)
        assert texts.count(props["series"][0]["name"]) <= 1  # Chart legend, never an extra summary item.
        chart, = [shape.chart for shape in page.shapes if shape.has_chart]
        assert list(chart.series[0].values) == list(map(int, props["series"][0]["values"]))


def test_auto_chart_keeps_authored_highlights_visible_and_editable(tmp_path):
    from pptx import Presentation

    path, deck = render_case(tmp_path, ['chart-data-v1'] * 3, 'consulting-navy')
    highlights = [{"label": "东部", "value": "60.00%", "note": "已办 12 件 / 共 20 件"},
                  {"label": "西部", "value": "80.00%", "note": "已办 8 件 / 共 10 件"}]
    for i, slide in enumerate(deck["slides"]):
        slide["props"].update(chart_type="bar", categories=["东部", "西部"], value_suffix="%",
                              series=[{"name": "办结率", "values": ["60", "80"]}],
                              highlights=highlights if i != 1 else [], presentation="standard" if i == 2 else "auto")
    source = render(tmp_path, path, deck)
    html = source.read_text().split('<script data-deck-runtime="layout-registry">')[0]
    first, blank, manual = html.split('<section class="slide layout-chart-data')[1:]
    assert 'data-native-chart="true"' in first
    for i, item in enumerate(highlights):
        assert f'data-prop-path="highlights.{i}.note"' in first and item["note"] in first
    assert "chart-presentation-standard" in blank and "chart-presentation-standard" in manual
    out = tmp_path / "comparison.pptx"
    exported = _run("html_to_editable_pptx.js", str(source), str(out), "--out", str(tmp_path / "previews"))
    assert exported.returncode == 0, exported.stdout + exported.stderr
    page = Presentation(out).slides[0]
    assert any(shape.has_chart for shape in page.shapes)
    texts = {shape.text: shape for shape in page.shapes if shape.has_text_frame}
    for item in highlights:
        assert item["note"] in texts
        value = texts[item["value"]]
        assert value.width >= 3.8 * value.text_frame.paragraphs[0].runs[0].font.size


def test_required_pptx_overflow_returns_page_correction_and_preserves_draft(tmp_path):
    deck_path, _ = render_case(tmp_path, ['cards-grid-v1'])
    preload = tmp_path / 'overflow.cjs'
    preload.write_text(r'''
const cp=require('child_process'),fs=require('fs'),path=require('path'),original=cp.spawnSync;
cp.spawnSync=function(command,args,options){
 if(args[0].endsWith('html_self_check.js')){
  const report=args[args.indexOf('--report')+1];fs.mkdirSync(path.dirname(report),{recursive:true});
  fs.writeFileSync(report,JSON.stringify({ok:false,issues:['slide-01 div.cards-grid: visible content extends outside the slide bounds.'],warnings:[]}));
  return {status:1,stdout:'',stderr:'overflow'};
 }
 if(args[0].endsWith('html_to_editable_pptx.js'))throw Error('Must not export an overflowing deck');
 return original.call(this,command,args,options);
};
''')
    html = tmp_path / 'index.html'
    result = _run('finalize_controlled_deck.js', str(deck_path), '--out', str(html),
                  '--require-pptx', env={**os.environ, 'NODE_OPTIONS': f'--require={preload}'})
    assert result.returncode == 1, result.stdout + result.stderr
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert report['stage'] == 'html_self_check'
    assert report['ok'] is False and report['blocking'] is True
    assert report['correction_required'] is True
    assert report['render_quality']['affected_pages'] == [1]
    assert '--pages 1' in report['next'] and 'already used' in report['next']
    assert report['delivery_status'] == 'partial' and report['pptx'] is None
    assert html.exists()
    assert json.loads((tmp_path / 'qa/finalization.json').read_text()) == report
    quality = json.loads((tmp_path / 'qa/render_quality.json').read_text())
    assert quality['ok'] is False and quality['advisory'] is False


@pytest.mark.parametrize('same_plan', [True, False])
def test_overflow_does_not_request_a_second_correction_for_the_same_plan(tmp_path, same_plan, design_case):
    root, _, _, _ = design_case
    result = scaffold(root)
    assert result.returncode == 0, result.stderr
    deck_path = root / 'deck.json'
    plan_hash = json.loads(deck_path.read_text())['design_plan']['plan_hash']
    (tmp_path / 'qa' / 'design_delivery.json').write_text(json.dumps({
        'status': 'correction_failed', 'terminal': True,
        'plan_hash': plan_hash if same_plan else 'different-plan',
    }))
    preload = tmp_path / 'overflow-terminal.cjs'
    preload.write_text(r'''
const cp=require('child_process'),fs=require('fs'),path=require('path'),original=cp.spawnSync;
cp.spawnSync=function(command,args,options){
 if(args[0].endsWith('validate_deck_spec.js')){
  const report=args[args.indexOf('--report')+1];fs.mkdirSync(path.dirname(report),{recursive:true});
  fs.writeFileSync(report,JSON.stringify({ok:true,issues:[],warnings:[]}));
  return {status:0,stdout:'',stderr:''};
 }
 if(args[0].endsWith('render_deck_html.js')){
  fs.writeFileSync(args[args.indexOf('--out')+1],'<html>draft</html>');
  return {status:0,stdout:'',stderr:''};
 }
 if(args[0].endsWith('html_self_check.js')){
  const report=args[args.indexOf('--report')+1];fs.mkdirSync(path.dirname(report),{recursive:true});
  fs.writeFileSync(report,JSON.stringify({ok:false,issues:['slide-01 div.cards-grid: visible content extends outside the slide bounds.'],warnings:[]}));
  return {status:1,stdout:'',stderr:'overflow'};
 }
 return original.call(this,command,args,options);
};
''')
    result = _run('finalize_controlled_deck.js', str(deck_path), '--out',
                  str(tmp_path / 'index.html'), '--require-pptx',
                  env={**os.environ, 'NODE_OPTIONS': f'--require={preload}'})
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert result.returncode == 1 and report['delivery_status'] == 'partial'
    assert report['correction_required'] is not same_plan
    assert ('already used' in report['next']) if same_plan else ('--pages 1' in report['next'])


def test_dense_featured_cards_export_all_text_to_pptx(tmp_path):
    deck_path, deck = render_case(tmp_path, ['cards-grid-v1'])
    items = [{'kicker': '', 'title': f'方法{index}',
              'body': '完整保留候选生成、执行修复与比较的信息，依据原文说明实验设置和适用范围。'}
             for index in range(6)]
    deck['slides'][0]['props'].update(title='技术分享', subtitle='', variant='featured',
                                    composition='standard', items=items)
    deck_path.write_text(json.dumps(deck))
    result = _run('finalize_controlled_deck.js', str(deck_path), '--out',
                  str(tmp_path / 'index.html'), '--require-pptx')
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert report['ok'] is True and report['blocking'] is False
    assert report['stage'] == 'complete'
    assert json.loads((tmp_path / 'qa/finalization.json').read_text()) == report
    with zipfile.ZipFile(report['pptx']) as package:
        assert package.testzip() is None
        slide = ET.fromstring(package.read('ppt/slides/slide1.xml'))
        text = ''.join(slide.itertext())
        for item in items:
            assert item['title'] in text and item['body'] in text


_STOP_PRELOAD = r'''
const cp=require('child_process'),fs=require('fs'),path=require('path'),original=cp.spawnSync;
const SELF_CHECK=process.env.TEST_SELF_CHECK;
cp.spawnSync=function(command,args,options){
 if(args[0].endsWith('validate_deck_spec.js')){
  const report=args[args.indexOf('--report')+1];fs.mkdirSync(path.dirname(report),{recursive:true});
  fs.writeFileSync(report,JSON.stringify({ok:true,issues:[],warnings:[]}));
  return {status:0,stdout:'',stderr:''};
 }
 if(args[0].endsWith('render_deck_html.js')){
  fs.writeFileSync(args[args.indexOf('--out')+1],'<html>draft</html>');
  return {status:0,stdout:'',stderr:''};
 }
 if(args[0].endsWith('html_self_check.js')){
  const report=args[args.indexOf('--report')+1];fs.mkdirSync(path.dirname(report),{recursive:true});
  const overflow='slide-01 div.cards-grid: visible content extends outside the slide bounds.';
  if(SELF_CHECK==='fail'){
   fs.writeFileSync(report,JSON.stringify({ok:false,issues:[overflow],warnings:[]}));
   return {status:1,stdout:'',stderr:'overflow'};
  }
  fs.writeFileSync(report,JSON.stringify({ok:true,issues:[],warnings:[overflow]}));
  return {status:0,stdout:'',stderr:''};
 }
 if(args[0].endsWith('html_to_editable_pptx.js'))return {status:1,stdout:'',stderr:'Chromium is not installed'};
 return original.call(this,command,args,options);
};
'''


@pytest.mark.parametrize('self_check', ['fail', 'warn_then_export_fails'])
def test_stopped_repair_with_missing_pptx_never_claims_a_delivered_draft(tmp_path, design_case, self_check):
    root, _, _, _ = design_case
    result = scaffold(root)
    assert result.returncode == 0, result.stderr
    deck_path = root / 'deck.json'
    plan_hash = json.loads(deck_path.read_text())['design_plan']['plan_hash']
    qa = tmp_path / 'qa'
    (qa / 'design_delivery.json').write_text(json.dumps({
        'status': 'correction_failed', 'terminal': True, 'plan_hash': plan_hash,
    }))
    preload = tmp_path / 'stop-missing-pptx.cjs'
    preload.write_text(_STOP_PRELOAD)
    html = tmp_path / 'index.html'
    env = {**os.environ, 'NODE_OPTIONS': f'--require={preload}', 'TEST_SELF_CHECK': self_check}
    # The first failing finalization still offers a wording round; the second,
    # with no fewer defects, stops repairing.
    for _ in range(2):
        result = _run('finalize_controlled_deck.js', str(deck_path), '--out', str(html),
                      '--require-pptx', env=env)
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert result.returncode == 1 and report['pptx'] is None, result.stdout + result.stderr
    assert report['stage'] == ('html_self_check' if self_check == 'fail' else 'pptx')
    assert report['render_quality']['ok'] is False
    assert 'did not reduce' in report['next']
    assert 'has not been produced' in report['next']
    assert 'html_to_editable_pptx.js' in report['next'] and 'report blocked' in report['next']
    assert 'the deliverable exists' not in report['next']


@pytest.mark.parametrize("same_plan", [True, False])
def test_finalizer_retains_failed_correction_only_for_the_current_plan(tmp_path, same_plan, design_case):
    root, _, _, _ = design_case
    assert scaffold(root).returncode == 0
    deck_path = root / "deck.json"
    deck = json.loads(deck_path.read_text())
    (tmp_path / "qa").mkdir(exist_ok=True)
    (tmp_path / "qa/design_delivery.json").write_text(json.dumps({
        "status": "correction_failed", "terminal": True,
        "plan_hash": deck["design_plan"]["plan_hash"] if same_plan else "old-plan",
    }))
    preload = tmp_path / "quality-ok.cjs"
    preload.write_text(r"""
const cp = require("child_process"), fs = require("fs"), original = cp.spawnSync;
cp.spawnSync = function(command, args, options) {
  if (args[0].endsWith("render_deck_html.js")) {
    fs.writeFileSync(args[args.indexOf("--out")+1], "<html>deck</html>");
  } else if (args.includes("--report")) {
    fs.writeFileSync(args[args.indexOf("--report")+1], JSON.stringify({ok:true,issues:[],warnings:[]}));
  } else return original.call(this,command,args,options);
  return {status:0,stdout:"",stderr:""};
};
""")
    result = _run("finalize_controlled_deck.js", str(deck_path), "--out", str(tmp_path / "deck.html"),
                  env={**os.environ, "NODE_OPTIONS": f"--require={preload}"})
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert report["ok"] and (tmp_path / "deck.html").exists()
    assert ("design_correction" in report["degraded_stages"]) is same_plan
    quality = json.loads((tmp_path / "qa/render_quality.json").read_text())
    assert quality["next"] == report["next"]
    if same_plan:
        assert report["delivery_status"] == "degraded" and not report["correction_required"]
        assert "partial" in report["next"]
