"""Regressions from the minimal Forbidden City brief in the desktop client."""
import json
import os
import re
import sys

import pytest
from PIL import Image

from tests.test_pptx_design_regressions import js, render_case, render, probe
from tests.test_pptx_html_export import _export_svg_background
from tests.test_pptx_controlled_deck import _run


@pytest.mark.parametrize('primary', ['#8F1D22', '#F1EE2E'])
@pytest.mark.parametrize('layout', ['image-full-bleed-v1', 'cover-hero-v1'])
def test_dark_image_cover_uses_readable_palette_color_without_changing_inner_pages(tmp_path, primary, layout):
    contract = js(tmp_path, r'''
const root=process.argv[2],c=require(root+'/scripts/design_contract_core.js');
console.log(JSON.stringify(c.frozenPaletteContract(null,{background:'#F4F0E8',text:'#24333A',primary:process.argv[3],accent:'#B2764A',secondary:'#E3BE58',accent_usage:'sparse'},'cultural exhibit',[])));
''', primary)
    deck_path, deck = render_case(tmp_path, [layout, 'comparison-two-column-v1'], 'biennale-yellow')
    Image.new('RGB', (1920, 1080), '#241111').save(tmp_path/'background.png')
    deck['design_contract'] = contract
    deck['slides'][0]['layout_id'] = layout
    deck['slides'][0]['background'] = {'src':'background.png','alt':'Palace concept','treatment':'wash-dark','fit':'cover'}
    deck['slides'][0]['props'] = (dict(eyebrow='建筑与生活', title='故宫：读懂一座城', body='穿过宫门，读懂建筑与生活', caption='AI概念视觉')
                                if layout == 'image-full-bleed-v1' else
                                dict(eyebrow='建筑与生活', title='故宫：读懂一座城', subtitle='穿过宫门，读懂建筑与生活', meta='AI概念视觉', hero=None, media_side='right', composition='open'))
    data = probe(render(tmp_path, deck_path, deck))
    assert data['editor']['componentContrast']['failureCount'] == 0
    assert data['editor']['paletteCompliance']['failures'] == []
    assert data['editor']['palette']['primary'] == primary


@pytest.mark.parametrize('count', [4, 5, 6])
def test_multi_row_metrics_do_not_use_an_oversized_sparse_type_scale(tmp_path, count):
    deck_path, deck = render_case(tmp_path, ['kpi-grid-v1'], 'biennale-yellow')
    slide = deck['slides'][0]
    slide['props'] = dict(eyebrow='宫城尺度', title='先把它当作一座城',
                          subtitle='城墙、护城河、四门与分区，共同构成一座边界清晰、秩序严整的宫城。',
                          variant='ledger', composition='open',
                          items=[dict(label='南北长度', value='961米', detail='从午门方向延伸至神武门方向') for _ in range(count)])
    html = render(tmp_path, deck_path, deck)
    assert 'data-presentation-density="regular"' in html.read_text()
    report = tmp_path / 'html-check.json'
    check = _run('html_self_check.js', str(html), '--report', str(report))
    assert check.returncode == 0, check.stdout + check.stderr
    assert not any('overflow' in warning for warning in json.loads(report.read_text())['warnings'])


def test_diagram_drops_template_authoring_help_but_keeps_a_custom_note(tmp_path):
    deck_path, deck = render_case(tmp_path, ['technical-diagram-v1'], 'biennale-yellow')
    help_text = deck['slides'][0]['props']['note']
    assert 'DiagramSpec' in help_text
    def visible_note():
        html = render(tmp_path, deck_path, deck).read_text()
        return re.search(r'<p[^>]*class="technical-diagram-note"[^>]*>(.*?)</p>', html, re.S).group(1)
    assert help_text not in visible_note()
    custom = '宫门与院落的序列，体现空间从开放到封闭的转变。'
    deck['slides'][0]['props']['note'] = custom
    assert custom in visible_note()


def test_timeline_decoration_survives_hidden_text_ancestors_without_revealing_hidden_shapes(tmp_path):
    background = _export_svg_background(tmp_path, '''<div class="graphic"><p>Native route label</p>
      <span style="position:absolute;left:0;top:40px;width:300px;height:8px;background:#ff0000"></span>
      <span style="position:absolute;left:40px;top:60px;width:24px;height:24px;background:#00ff00;border-radius:50%"></span>
      <span style="visibility:hidden;position:absolute;left:100px;top:100px;width:40px;height:40px;background:#ff00ff"></span>
    </div>''')
    assert background.getpixel((200, 203)) == (255, 0, 0)
    assert background.getpixel((152, 232)) == (0, 255, 0)
    assert background.getpixel((220, 280)) == (255, 255, 255)


@pytest.mark.parametrize('primary', ['#9E2A22', '#F1EE2E'])
def test_accent_surface_keeps_readable_body_ink_under_a_frozen_palette(tmp_path, primary):
    contract = js(tmp_path, r'''
const c=require(process.argv[2]+'/scripts/design_contract_core.js');
console.log(JSON.stringify(c.frozenPaletteContract(null,{background:'#F4F0E6',text:'#211E1B',primary:process.argv[3],accent:'#C79A32',secondary:'#315F68',accent_usage:'sparse'},'palace space',[])));
''', primary)
    deck_path, deck = render_case(tmp_path, ['system-integration-v1'], 'property-atlas')
    deck['design_contract'] = contract
    data = probe(render(tmp_path, deck_path, deck))
    assert data['editor']['componentContrast']['failureCount'] == 0
    assert data['editor']['paletteCompliance']['failures'] == []
    assert data['editor']['palette']['primary'] == primary


def test_confirmed_render_defects_request_only_affected_pages_and_optional_vision_does_not(tmp_path):
    data = js(tmp_path, r'''
const q=require(process.argv[2]+'/scripts/render_quality.js').renderQuality;
console.log(JSON.stringify({bad:q({warnings:['slide-02 span.card-index: text/content overflow detected (xy, 43px).']},{editor:{componentContrast:{failures:[{slide:1,element:'h1',ratio:1.24,text:'故宫'}, {slide:3,element:'p',ratio:3.8,text:'Secondary note'}]}}}),
 optional:q({warnings:['Optional vision unavailable']},{warnings:['transparent gradient/image background']})}));
''')
    assert data['bad']['ok'] is False
    assert data['bad']['affected_pages'] == [1, 2]
    assert {issue['kind'] for issue in data['bad']['issues']} == {'unreadable_text','text_overflow'}
    assert data['optional']['ok'] is True


def test_subject_expression_is_preserved_and_invalid_page_expression_is_rejected(tmp_path):
    data = js(tmp_path, r'''
const p=require(process.argv[2]+'/scripts/design_plan_core.js');
const input=p.makeInput({deck_goal:'故宫',slides:[{title:'中轴',message:'空间秩序',bullets:['宫门','宫殿']}]},'故宫');
const d={theme_id:'biennale-yellow',palette:{background:'#F4F0E8',text:'#24333A',primary:'#8F1D22',accent:'#B2764A',secondary:'#E3BE58',accent_usage:'sparse'},reason:'Palace spatial order',slides:[{layout_id:'timeline-horizontal-v1',subject_expression:'沿宫门至宫殿的空间路线组织节点，表现故宫中轴递进'}]};
d.visual_requirements={canvas:'any',heading:'any',display_font:'any',body_font:'any',shadow:'any',allow_plain_fallback:true};
const plan=p.canonicalPlan(d,input);d.slides[0].subject_expression='红色';
let error;try{p.canonicalPlan(d,input)}catch(e){error=e.message}
console.log(JSON.stringify({plan,error}));
''')
    assert '中轴递进' in data['plan']['slides'][0]['subject_expression']
    assert 'subject_expression' in data['error']


@pytest.mark.parametrize(('bad_quality', 'correction_used', 'previous_failure', 'export_expected'), [
    (True, False, False, False),
    (True, True, False, False),
    (True, False, True, False),
    (True, True, True, True),
    (False, False, False, True),
])
def test_finalizer_defers_export_during_repairs_but_keeps_terminal_draft_delivery(
    tmp_path, bad_quality, correction_used, previous_failure, export_expected,
):
    from pptx import Presentation

    export = tmp_path / 'controlled-export.pptx'
    sample = Presentation()
    sample.slides.add_slide(sample.slide_layouts[5]).shapes.title.text = 'Test'
    sample.save(export)
    deck_path, _ = render_case(tmp_path, ['cards-grid-v1'])
    qa = tmp_path / 'qa'
    qa.mkdir(exist_ok=True)
    if correction_used:
        (qa / 'design_delivery.json').write_text(json.dumps({
            'status': 'degraded', 'terminal': True, 'deck': str(deck_path),
        }))
    if previous_failure:
        (qa / 'render_quality_progress.json').write_text(json.dumps({
            'deck': str(deck_path),
            'phase': 'after_design_correction' if correction_used else 'before_design_correction',
            'issue_counts': [1],
        }))
    preload = tmp_path / 'quality-stages.cjs'
    preload.write_text(r'''
const fs=require('fs'),path=require('path'),cp=require('child_process'),original=cp.spawnSync;
cp.spawnSync=function(command,args,options){
 if(args[0].endsWith('probe_deck_runtime.js')){
  const failures=process.env.PPT_TEST_BAD_QUALITY==='1'?[{slide:1,element:'h2',ratio:1.25,text:'Unreadable copy'}]:[];
  const report={ok:true,issues:[],warnings:[],editor:{componentContrast:{failureCount:failures.length,failures}}};
  fs.writeFileSync(args[args.indexOf('--report')+1],JSON.stringify(report));
  return {status:0,stdout:JSON.stringify(report),stderr:''};
 }
 if(args[0].endsWith('html_to_editable_pptx.js')){
  fs.writeFileSync(path.join(path.dirname(args[1]),'export-called.txt'),'called');
  fs.copyFileSync(process.env.PPT_TEST_EXPORT,args[2]);
  return {status:0,stdout:JSON.stringify({pptx:args[2],bytes:fs.statSync(args[2]).size,slideCount:1}),stderr:''};
 }
 return original.call(this,command,args,options);
};
''')
    pptx = tmp_path / 'index.pptx'
    pptx.write_bytes(b'previous delivery')
    result = _run('finalize_controlled_deck.js', str(deck_path), '--out',
                  str(tmp_path / 'index.html'), '--require-pptx',
                  env={**os.environ, 'NODE_OPTIONS': f'--require={preload}',
                       'BOX_AGENT_PYTHON': sys.executable, 'PPT_TEST_EXPORT': str(export),
                       'PPT_TEST_BAD_QUALITY': '1' if bad_quality else '0'})
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert (tmp_path / 'export-called.txt').exists() is export_expected
    assert report['pptx'] == (str(pptx) if export_expected else None)
    assert pptx.read_bytes() == (export.read_bytes() if export_expected else b'previous delivery')
    if export_expected:
        assert report['pptx_review']['package'] == 'valid'
    assert report.get('pptx_export_deferred', False) is (not export_expected)
    assert report['ok'] is (not bad_quality)
    assert result.returncode == (1 if bad_quality else 0)
    if not export_expected:
        assert report['delivery_status'] == 'partial'


def test_wording_repair_continues_while_defects_fall_then_hands_off_a_partial_draft(tmp_path):
    data = js(tmp_path, r'''
const r=require(process.argv[2]+'/scripts/render_quality.js'),os=require('os'),fs=require('fs'),path=require('path');
const dir=fs.mkdtempSync(path.join(os.tmpdir(),'rq-'));
const bad=n=>({ok:false,issues:Array.from({length:n},(_, i)=>({page:4,kind:'text_overflow',detail:`d${i}`})),affected_pages:[4]});
const step=n=>{const p=r.trackRepairProgress(dir,'deck.json',bad(n));return {p,next:r.correctionNext(bad(n),true,p)};};
const falling=[3,2,1,1].map(step);
fs.rmSync(path.join(dir,'render_quality_progress.json'));
const capped=[5,4,3,2].map(step);
const passed=r.trackRepairProgress(dir,'deck.json',{ok:true,issues:[],affected_pages:[]});
const fresh=r.trackRepairProgress(dir,'deck.json',bad(2));
const unused=r.correctionNext(bad(2),false,{repair_allowed:false});
console.log(JSON.stringify({falling,capped,passed,fresh,unused,max:r.MAX_WORDING_REPAIR_ROUNDS}));
''')
    falling, capped = data['falling'], data['capped']
    assert [s['p']['repair_allowed'] for s in falling] == [True, True, True, False]
    assert 'Wording repair round 1 of 3' in falling[0]['next']
    assert 'pages 4' in falling[1]['next']
    assert 'did not reduce' in falling[3]['next']
    assert [s['p']['repair_allowed'] for s in capped] == [True, True, True, False]
    assert data['max'] == 3 and 'rounds are used' in capped[3]['next']
    for stop in (falling[3]['next'], capped[3]['next']):
        assert 'outcome partial' in stop and 'do not report blocked' in stop
    assert data['passed'] is None and data['fresh']['issue_counts'] == [2]
    assert 'Do not patch wording again' in data['unused'] and '--pages 4' in data['unused']


def test_design_correction_starts_a_fresh_wording_repair_baseline(tmp_path):
    data = js(tmp_path, r'''
const r=require(process.argv[2]+'/scripts/render_quality.js'),os=require('os'),fs=require('fs'),path=require('path');
const dir=fs.mkdtempSync(path.join(os.tmpdir(),'rq-'));
const bad=n=>({ok:false,issues:Array.from({length:n},(_, i)=>({page:4,kind:'text_overflow',detail:`d${i}`})),affected_pages:[4]});
const track=(n,used)=>r.trackRepairProgress(dir,'deck.json',bad(n),used);
// Before the correction: a failing finalize, then a content-only patch that did not help.
const before=[2,2].map(n=>track(n,false));
// The correction leaves the same two defects: wording repair must still get its rounds.
const after=[2,1].map(n=>track(n,true));
const next=r.correctionNext(bad(2),true,after[0]);
console.log(JSON.stringify({before,after,next}));
''')
    before, after = data['before'], data['after']
    assert before[1]['phase'] == 'before_design_correction' and before[1]['repair_allowed'] is False
    assert after[0]['phase'] == 'after_design_correction'
    assert after[0]['issue_counts'] == [2] and after[0]['round'] == 0
    assert after[0]['repair_allowed'] is True and 'Wording repair round 1 of 3' in data['next']
    assert after[1]['issue_counts'] == [2, 1] and after[1]['repair_allowed'] is True


def test_stop_instruction_exports_the_draft_first_when_the_pptx_is_missing(tmp_path):
    data = js(tmp_path, r'''
const r=require(process.argv[2]+'/scripts/render_quality.js');
const bad={ok:false,issues:[{page:2,kind:'text_overflow',detail:'d'}],affected_pages:[2]};
const stop={repair_allowed:false,improving:false,max_rounds:3};
console.log(JSON.stringify({missing:r.correctionNext(bad,true,stop,{pptxPending:true}),
  delivered:r.correctionNext(bad,true,stop),
  // Wording stopped before the design correction was used.
  preMissing:r.correctionNext(bad,false,stop,{pptxPending:true}),
  preDelivered:r.correctionNext(bad,false,stop)}));
''')
    for missing in (data['missing'], data['preMissing']):
        assert 'has not been produced' in missing
        assert 'html_to_editable_pptx.js' in missing and 'report blocked' in missing
        assert 'the deliverable exists' not in missing
    for delivered in (data['delivered'], data['preDelivered']):
        assert 'outcome partial' in delivered and 'the deliverable exists' in delivered
        assert 'has not been produced' not in delivered
    assert 'design_plan.js correct' in data['preMissing']
    # The hand-off is scoped to a failed or unavailable correction; a successful
    # correction defers to the new finalization.
    for pre in (data['preMissing'], data['preDelivered']):
        succeeds = pre.index('If that correction succeeds, follow only the new finalization')
        scoped = pre.index('Only if the correction is unavailable or fails')
        hand_off = pre.index('outcome partial')
        assert succeeds < scoped < hand_off


@pytest.mark.parametrize("primary", ["#173B63", "#F1EE2E"])
def test_chart_heading_uses_ink_for_its_own_surface(tmp_path, primary):
    contract = js(tmp_path, r"""
const c = require(process.argv[2] + '/scripts/design_contract_core.js');
console.log(JSON.stringify(c.frozenPaletteContract(null, {
  background: '#F4F7FA', text: '#14212D', primary: process.argv[3],
  accent: '#BE7135', secondary: '#406379', accent_usage: 'sparse'
}, 'sales outlook', [])));
""", primary)
    path, deck = render_case(tmp_path, ["chart-data-v1", "table-data-v1"], "consulting-navy")
    deck["design_contract"] = contract
    data = probe(render(tmp_path, path, deck))["editor"]
    assert data["componentContrast"]["failures"] == []
    assert data["paletteCompliance"]["failures"] == []


def test_tight_heading_still_fits_when_native_font_ignores_negative_tracking(tmp_path):
    result = js(tmp_path, r"""
const root = process.argv[2], host = require(root + '/scripts/playwright_host.js');
host.ensurePlaywrightBrowsersPath();
const { chromium } = host.loadPlaywright();
(async () => {
  const browser = await chromium.launch(host.chromiumLaunchOptions(chromium, { headless: true }).options);
  try {
    const page = await browser.newPage();
    await page.setContent('<style>h2{font:64px monospace;width:700px;letter-spacing:-6px}' +
      'h2[data-deck-fit-applied]{font-size:var(--deck-fit-font-size)}</style>' +
      '<section class="slide"><h2 data-deck-text-fit="heading">Annual growth report</h2></section>');
    await page.addScriptTag({ path: root + '/runtime/text-fit.js' });
    console.log(JSON.stringify(await page.evaluate(async () => {
      await window.__deckTextReady;
      const heading = document.querySelector('h2');
      heading.style.letterSpacing = 'normal';
      return {lines: window.__deckTextFit.textLines(heading).length, title: heading.textContent};
    })));
  } finally { await browser.close(); }
})();
""")
    assert result == {"lines": 1, "title": "Annual growth report"}
