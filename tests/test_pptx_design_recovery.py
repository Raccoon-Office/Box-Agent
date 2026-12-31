"""A failed designer cannot erase the content-backed delivery floor."""
import json
import hashlib
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
import pytest
from tests.test_pptx_design_plan import SKILL, design_case, record_response, run, write, scaffold


def fresh(root, outline):
    outline['tone'] = 'New recovery case'
    write(root / 'outline.json', outline)
    result = run('design_plan.js', 'prepare', 'outline.json', cwd=root)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_ppt_fast_discovers_both_roles_or_keeps_fallback_when_disabled(design_case, enabled):
    from acp import text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from box_agent.schema import StreamEvent
    from tests.test_acp import DoneLLM, DummyConn, discover_tool, invoke_discovered_tool

    root, outline, _, _ = design_case
    handoff = fresh(root, outline)
    instructions = (SKILL / "SKILL.md").read_text()
    assert '{"tool_names":["sub_agent"]}' in instructions and "lookup_required" in instructions
    review = json.loads(instructions.split("#### Independent content review")[1].split("```json")[1].split("```")[0])
    review["task"] = f"Review {root / 'outline.json'} using {SKILL / 'references/content-review-role.md'}"
    roles = [("review", review), ("design", handoff["designer_task"])]
    children, lookups = [], []

    class RoleLLM(DoneLLM):
        async def generate_stream(self, messages, tools=None, **kwargs):
            names = {t.name for t in tools}
            is_child = kwargs.get("call_kind") == "subagent_step"
            if is_child:
                assert {"read_file", "search_files"} <= names
                children.append(next(m.content for m in messages if m.role == "user"))
            elif not lookups:
                assert "sub_agent" not in names and {"tool_search", "call_tool"} <= names
                search = next((m for m in messages if m.name == "tool_search" and m.role == "tool"), None)
                if search is None:
                    yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[discover_tool("sub_agent")])
                    return
                lookups.append(json.loads(search.content))
            if not is_child and lookups[0].get("tools") and len(children) < len(roles):
                role, args = roles[len(children)]
                call = invoke_discovered_tool(messages, "sub_agent", role, **args)
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[call])
                return
            async for event in super().generate_stream(messages, tools, **kwargs):
                yield event

    config = Config(llm=LLMConfig(api_key="test"), agent=AgentConfig(max_steps=12),
                    tools=ToolsConfig(enable_sub_agent=enabled, enable_mcp=False))
    host = BoxACPAgent(DummyConn(), config, RoleLLM(), [], "system")
    try:
        session = await host.new_session(str(root), [])
        response = await host.prompt(
            session_id=session.session_id, prompt=[text_block("Review and design the presentation")],
        )
        assert response.stopReason == "end_turn"
    finally:
        await host.aclose()
    if enabled:
        assert lookups[0]["tools"][0]["name"] == "sub_agent"
        assert len(children) == 2
        assert "content-review-role.md" in children[0] and handoff["designer_brief"] in children[1]
    else:
        assert lookups == [{"total": 0, "activate": 0, "error": "No matching tools for sub_agent."}]
        assert lookups[0]["error"] in instructions
        assert not children
        result = run("design_plan.js", "accept", "design_input.json", cwd=root)
        assert json.loads(result.stdout)["status"] == "degraded"
        assert (root / "fallback.html").exists()


def decision(count=3):
    return {'theme_id':'studio','visual_requirements':{'canvas':'solid','heading':'standard','display_font':'sans-serif','body_font':'sans-serif','shadow':'none','allow_plain_fallback':True},'slides':[{'layout_id':'cards-grid-v1'}]*count}


def test_prepare_already_produces_editable_content(design_case):
    root, outline, _, _ = design_case
    html = (root/'fallback.html').read_text()
    assert 'contenteditable="true"' in html
    assert outline['slides'][0]['bullets'][0] in html
    assert (root/'index.html').exists()
    from box_agent.artifact_publication import delivery_scope
    from box_agent.tools.engine.artifact_results import _detect_tool_artifacts, _snapshot_workspace_signatures
    assert delivery_scope(root/'index.html', root) == root
    assert _detect_tool_artifacts('prepare', 'bash', '[index.html]', None, {},
                                  _snapshot_workspace_signatures(str(root)), str(root)) == []


def test_theme_patch_cannot_change_page_count_or_colors(design_case):
    root, outline, _, _ = design_case
    fresh(root, outline)
    record_response(root, decision())
    first=run('design_plan.js','accept','design_input.json',cwd=root)
    assert first.returncode != 0
    patch_path=Path(json.loads(first.stderr)['correction_file'])
    assert json.loads(patch_path.read_text())['editable_fields']==['theme_id']
    corrected=decision(4)
    corrected.update(theme_id='blue-professional',palette={'background':'#000000','text':'#FFFFFF','primary':'#FF0000','accent':'#FF0000','secondary':'#FF0000','accent_usage':'dominant'})
    record_response(root,corrected)
    result=run('design_plan.js','accept','design_input.json',cwd=root)
    assert result.returncode == 0, result.stderr
    plan=json.loads((root/'design_plan.json').read_text())
    assert len(plan['slides'])==3
    assert plan['palette']['background']=='#F4EFE4'
    assert scaffold(root).returncode==0


def record_correction(root, packet_path, update, *, read_result=None):
    sid = record_response(root, {}, read_brief=False)
    log = Path(os.environ['BOX_AGENT_HOME']) / 'sessions' / hashlib.sha256(sid.encode()).hexdigest() / 'session.jsonl'
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    for row in rows:
        if row['type'] == 'user/message':
            row['data']['content'] = f'Read {packet_path} and correct the reported fields'
        if row['type'] == 'assistant/message':
            row['data']['message']['content'] = json.dumps(update)
    count = len(packet_path.read_text().splitlines())
    receipt = read_result.raw_output if read_result else {
        'context_resource': {'resource_id': str(packet_path),
                             'content_version': hashlib.sha256(packet_path.read_bytes()).hexdigest(),
                             'start_line': 1, 'end_line': count, 'total_lines': count}}
    rows.insert(2, {'type': 'tool/result', 'data': {'result': {'success': True, 'rawOutput': receipt}}})
    log.write_text('\n'.join(json.dumps(row) for row in rows) + '\n')


@pytest.mark.asyncio
async def test_ten_page_correction_is_completely_read_with_default_pagination(design_case):
    from box_agent.tools.file.read_tool import ReadTool
    root, outline, _, plan = design_case
    outline['slides'] = [
        {**outline['slides'][0], 'page': page, 'title': f'Topic {chr(64 + page)}',
         'message': f'Main idea for topic {chr(64 + page)}',
         'bullets': [f'Evidence {kind} for topic {chr(64 + page)}' for kind in ['alpha', 'bravo', 'charlie']]}
        for page in range(1, 11)
    ]
    fresh(root, outline)
    original = {key: plan[key] for key in ['theme_id', 'palette', 'visual_requirements', 'reason']}
    original['slides'] = [{'layout_id': 'cards-grid-v1', 'visual_options': {'composition': 'open'},
                           'subject_expression': f'Show subject relationships on page {page} through its spatial arrangement'}
                          for page in range(1, 11)]
    record_response(root, original)
    initial = run('design_plan.js', 'accept', 'design_input.json', cwd=root)
    assert initial.returncode == 0, initial.stderr
    before = json.loads((root / 'design_plan.json').read_text())
    result = run('design_plan.js', 'correct', 'design_input.json', '--pages', '8', '--issue', 'Unreadable hub text', cwd=root)
    assert result.returncode == 0, result.stderr
    packet_path = Path(json.loads(result.stdout)['correction_file'])
    packet = json.loads(packet_path.read_text())
    assert len(json.dumps(packet, indent=2).splitlines()) > 500  # The previous wire format exceeded one read.
    read = await ReadTool(str(root)).execute(str(packet_path))
    assert read.success and not read.raw_output['has_more']
    assert read.raw_output['selected_line_count'] == read.raw_output['total_lines']
    changed = {'slides': [dict(slide) for slide in original['slides']]}
    changed['slides'][7] = {**changed['slides'][7], 'visual_options': {'composition': 'standard'}}
    record_correction(root, packet_path, changed, read_result=read)
    accepted = run('design_plan.js', 'accept', 'design_input.json', cwd=root)
    assert accepted.returncode == 0, accepted.stderr
    after = json.loads((root / 'design_plan.json').read_text())
    assert after['palette'] == before['palette'] and after['theme_id'] == before['theme_id']
    assert len(after['slides']) == 10
    assert after['slides'][:7] == before['slides'][:7] and after['slides'][8:] == before['slides'][8:]
    assert after['slides'][7]['visual_options']['composition'] == 'standard'


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['unread', 'missing_pages'])
async def test_failed_correction_keeps_valid_accepted_plan_without_neutral_fallback(design_case, failure):
    from box_agent.tools.file.read_tool import ReadTool
    root, _, _, _ = design_case
    assert scaffold(root).returncode == 0
    original_plan = (root / 'design_plan.json').read_bytes()
    original_deck = (root / 'deck.json').read_bytes()
    result = run('design_plan.js', 'correct', 'design_input.json', '--pages', '2', '--issue', 'Unreadable text', cwd=root)
    packet_path = Path(json.loads(result.stdout)['correction_file'])
    # Real pagination leaves the current packet incomplete; provenance must reject it.
    read = await ReadTool(str(root)).execute(str(packet_path), limit=1 if failure == 'unread' else None)
    assert read.success and read.raw_output['has_more'] == (failure == 'unread')
    record_correction(root, packet_path, {'slides': [{'page': 2, 'layout_id': 'cards-grid-v1'}]}, read_result=read)
    failed = run('design_plan.js', 'accept', 'design_input.json', cwd=root)
    assert failed.returncode != 0
    report = json.loads(failed.stderr)
    assert report['status'] == 'correction_failed' and report['terminal']
    assert report['retained_plan'] == str(root / 'design_plan.json')
    assert ('complete current brief' if failure == 'unread' else 'complete original page list') in report['issues'][0]
    assert (root / 'design_plan.json').read_bytes() == original_plan
    assert (root / 'deck.json').read_bytes() == original_deck
    assert run('design_plan.js', 'validate', 'design_plan.json', cwd=root).returncode == 0
    assert json.loads((root / 'qa/design_delivery.json').read_text())['status'] == 'correction_failed'
    prepared = run('design_plan.js', 'prepare', 'outline.json', cwd=root)
    assert json.loads(prepared.stdout)['reusable'] is True
    assert json.loads((root / 'qa/design_delivery.json').read_text()) == report


@pytest.mark.parametrize('field,invalid,corrected', [
    ('visual_profile', {'typography': ['handwritten-title', 'serif-body']},
     {'typography': {'title': 'handwritten', 'body': 'serif'}}),
    # The current catalog has no registered brand profiles; this optional field
    # must be clearable without replacing the rest of the original decision.
    ('profile_id', 'not-registered', None),
])
@pytest.mark.parametrize('response_kind', ['full_read', 'local', 'json_patch', 'still_invalid'])
def test_profile_correction_preserves_other_choices_and_revalidates(
    design_case, field, invalid, corrected, response_kind,
):
    root, outline, _, plan = design_case
    fresh(root, outline)
    original = {key: plan[key] for key in ['theme_id', 'palette', 'visual_requirements', 'reason']}
    original['slides'] = [{key: slide[key] for key in ['layout_id', 'visual_options']} for slide in plan['slides']]
    original[field] = invalid
    record_response(root, original)
    first = run('design_plan.js', 'accept', 'design_input.json', cwd=root)
    assert first.returncode != 0
    packet_path = Path(json.loads(first.stderr)['correction_file'])
    packet = json.loads(packet_path.read_text())
    assert packet['editable_fields'] == [field]
    assert packet['requires_full_read'] is False
    # Extra, otherwise valid changes in a correction must not replace choices
    # that passed validation, including page count and font requirements.
    update = {field: invalid if response_kind == 'still_invalid' else corrected,
              'theme_id': 'scatterbrain', 'slides': original['slides'] * 2,
              'palette': {**original['palette'], 'background': '#FFFFFF'},
              'visual_requirements': {**original['visual_requirements'], 'body_font': 'serif'},
              'reason': 'Unrelated replacement'}
    if response_kind == 'full_read':
        record_response(root, update)
    else:
        if response_kind == 'json_patch':
            update = [{'op': 'replace', 'path': '/' + key, 'value': value} for key, value in update.items()]
        record_correction(root, packet_path, update)
    result = run('design_plan.js', 'accept', 'design_input.json', cwd=root)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    if response_kind == 'still_invalid':
        assert report['status'] == 'degraded' and report['terminal'] is True
        assert f'design_plan.{field}' in report['reason']
        return
    assert report['attempts'] == 2 and 'plan' in report
    accepted = json.loads((root / 'design_plan.json').read_text())
    assert accepted.get(field) == corrected
    expected = {**plan, 'input_hash': json.loads((root / 'design_input.json').read_text())['input_hash']}
    assert {key: value for key, value in accepted.items() if key != field} == expected
    assert json.loads((root / 'qa/design_delivery.json').read_text())['correction_fields'] == [field]
    assert scaffold(root).returncode == 0


@pytest.mark.parametrize("offset,local", [(1, True), (-1, True), (1, False)])
def test_design_count_correction_realigns_with_outline_and_keeps_palette(design_case, offset, local):
    root, outline, _, plan = design_case
    fresh(root, outline)
    original = {key: plan[key] for key in ("theme_id", "palette", "visual_requirements", "reason")}
    slides = [{"layout_id": s["layout_id"], "visual_options": s["visual_options"]} for s in plan["slides"]]
    original["slides"] = [dict(slides[0]) for _ in range(len(slides) + offset)]
    # Independent errors on an existing page cannot pin a misaligned list to the old length.
    original["slides"][0]["visual_options"] = {"composition": "invalid"}
    record_response(root, original)
    first = run("design_plan.js", "accept", "design_input.json", cwd=root)
    assert first.returncode != 0
    path = Path(json.loads(first.stderr)["correction_file"])
    packet = json.loads(path.read_text())
    assert packet["editable_fields"] == ["slides"]
    assert packet["outline_titles"] == [item["title"] for item in outline["slides"]]
    assert "content_bindings" not in str(packet["issues"])
    assert "composition" in str(packet["issues"])
    update = {"slides": slides, "palette": {**original["palette"], "background": "#FFFFFF"}}
    if local:
        record_correction(root, path, update)
    else:
        record_response(root, update)
    accepted = run("design_plan.js", "accept", "design_input.json", cwd=root)
    assert accepted.returncode == 0, accepted.stderr
    assert "plan" in json.loads(accepted.stdout)
    after = json.loads((root / "design_plan.json").read_text())
    assert after["slides"] == plan["slides"]
    assert after["palette"] == original["palette"]
    assert scaffold(root).returncode == 0


def test_wrong_length_after_realign_uses_outline_fallback(design_case):
    root, outline, _, plan = design_case
    fresh(root, outline)
    original = {key: plan[key] for key in ("theme_id", "palette", "visual_requirements", "reason")}
    original["slides"] = [{"layout_id": "cards-grid-v1"}] * (len(outline["slides"]) + 1)
    record_response(root, original)
    first = run("design_plan.js", "accept", "design_input.json", cwd=root)
    path = Path(json.loads(first.stderr)["correction_file"])
    record_correction(root, path, {"slides": original["slides"][:-2]})
    result = run("design_plan.js", "accept", "design_input.json", cwd=root)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["status"] == "degraded"
    assert "preserve the validated outline page count" in report["reason"]
    assert report["actual_pages"] == len(outline["slides"])
    assert Path(report["artifact"]).is_file()


def test_failed_correction_preserves_outline_page_count_without_inventing_facts(design_case):
    root, outline, _, _ = design_case
    fresh(root,outline)
    record_response(root,decision(4))
    run('design_plan.js','accept','design_input.json',cwd=root)
    record_response(root,{'theme_id':'not-registered','slides':[{}]*4})
    result=run('design_plan.js','accept','design_input.json',cwd=root)
    assert result.returncode==0,result.stderr
    report=json.loads(result.stdout)
    assert report['status']=='degraded' and report['actual_pages']==len(outline['slides'])
    html=Path(report['artifact']).read_text()
    deck=json.loads(Path(report['deck']).read_text())
    assert len(deck['slides'])==report['actual_pages']
    content=json.dumps([slide['props'] for slide in deck['slides']])
    for page in outline['slides']:
        for bullet in page['bullets']:
            assert content.count(bullet)==1


def test_unknown_designer_fields_request_and_accept_full_replacement(design_case):
    root, outline, _, plan = design_case
    fresh(root, outline)
    valid = {key: plan[key] for key in ('theme_id', 'palette', 'reason') if key in plan}
    valid['slides'] = [{'layout_id': slide['layout_id'], 'visual_options': slide['visual_options']}
                       for slide in plan['slides']]
    invalid = {**valid, 'subject_expression': 'unrecognized top-level field'}
    invalid['slides'] = [{**slide, 'layout': slide['layout_id']} for slide in valid['slides']]
    record_response(root, invalid)
    first = run('design_plan.js', 'accept', 'design_input.json', cwd=root)
    assert first.returncode != 0
    packet = Path(json.loads(first.stderr)['correction_file'])
    assert json.loads(packet.read_text())['requires_full_read'] is True
    # A complete, independently read replacement can remove unknown fields.
    record_response(root, valid, correction_file=packet)
    result = run('design_plan.js', 'accept', 'design_input.json', cwd=root)
    assert result.returncode == 0, result.stderr
    assert 'plan' in json.loads(result.stdout)


def test_unknown_slide_field_is_corrected_on_the_affected_page(design_case):
    root, outline, _, plan = design_case
    fresh(root, outline)
    valid = {key: plan[key] for key in ('theme_id', 'palette', 'reason') if key in plan}
    valid['slides'] = [{'layout_id': slide['layout_id'], 'visual_options': slide['visual_options']}
                       for slide in plan['slides']]
    invalid = {**valid, 'slides': [dict(slide) for slide in valid['slides']]}
    invalid['slides'][1]['layout'] = 'cards-grid-v1'
    record_response(root, invalid)
    first = run('design_plan.js', 'accept', 'design_input.json', cwd=root)
    assert first.returncode != 0
    packet = Path(json.loads(first.stderr)['correction_file'])
    assert json.loads(packet.read_text())['editable_fields'] == ['slides']
    record_correction(root, packet, {'slides': valid['slides']})
    result = run('design_plan.js', 'accept', 'design_input.json', cwd=root)
    assert result.returncode == 0, result.stderr
    assert 'plan' in json.loads(result.stdout)


def test_missing_response_delivers_fallback_and_preserves_existing_html(design_case):
    root,outline,_,_=design_case
    (root/'index.html').write_text('<html>User edited</html>')
    fresh(root,outline)
    result=run('design_plan.js','accept','design_input.json',cwd=root)
    assert result.returncode==0,result.stderr
    assert json.loads(result.stdout)['status']=='degraded'
    assert (root/'index.html').read_text()=='<html>User edited</html>'
    assert (root/'fallback.html').exists()


def test_degraded_html_exports_required_pptx_without_reauthoring(design_case):
    root, outline, _, _ = design_case
    # Keep a user's saved deck while exporting the separate recovery artifact.
    saved = (root / 'index.html').read_text().replace('Topic A', 'User edited Topic A')
    (root / 'index.html').write_text(saved)
    fresh(root, outline)
    record_response(root, decision(4))
    first = run('design_plan.js', 'accept', 'design_input.json', cwd=root)
    assert first.returncode != 0
    record_response(root, {'theme_id': 'not-registered', 'slides': [{}] * 4})
    accepted = run('design_plan.js', 'accept', 'design_input.json', cwd=root)
    assert accepted.returncode == 0, accepted.stderr
    report = json.loads(accepted.stdout)
    assert report['status'] == 'degraded' and report['terminal'] is True
    primary = Path(report['primary_artifact'])
    html_before = primary.read_bytes()
    assert primary != root / 'index.html'
    preflight = run('check_html_export_env.js', cwd=root)
    assert preflight.returncode == 0, preflight.stdout + preflight.stderr
    pptx = root / 'recovery.pptx'
    exported = run('html_to_editable_pptx.js', primary, pptx, cwd=root)
    assert exported.returncode == 0, exported.stdout + exported.stderr
    validated = subprocess.run(
        [sys.executable, str(SKILL / 'scripts/validate_pptx_package.py'), str(pptx)],
        capture_output=True, text=True,
    )
    assert validated.returncode == 0, validated.stdout + validated.stderr
    with zipfile.ZipFile(pptx) as archive:
        slides = [ET.fromstring(archive.read(name)) for name in archive.namelist()
                  if re.fullmatch(r'ppt/slides/slide\d+\.xml', name)]
    assert len(slides) == report['actual_pages']
    texts = '\n'.join(node.text or '' for slide in slides for node in slide.iter()
                      if node.tag.endswith('}t'))
    for page in outline['slides']:
        for bullet in page['bullets']:
            assert bullet in texts
    assert primary.read_bytes() == html_before
    assert (root / 'index.html').read_text() == saved


def test_outline_validation_failure_still_produces_an_artifact(design_case):
    root,outline,_,_=design_case
    outline['slides'][0]['message']=''
    write(root/'outline.json',outline)
    first=run('design_plan.js','prepare','outline.json',cwd=root)
    assert first.returncode==0,first.stderr
    # Hard issues get one non-terminal repair round before the fallback delivery.
    repair=json.loads(first.stdout)
    assert repair['status']=='outline_needs_fixes' and repair['repair_required'] is True and repair['issues']
    result=run('design_plan.js','prepare','outline.json',cwd=root)
    assert result.returncode==0,result.stderr
    report=json.loads(result.stdout)
    assert report['status']=='degraded'
    assert 'not verified' in report['reason']
    assert Path(report['artifact']).exists()


def test_recovery_keeps_normal_editor_playback_and_serialization(design_case):
    from tests.test_pptx_design_regressions import js
    root,_,_,_=design_case
    data=js(root,r'''
const path=require('path'),os=require('os'),Module=require('module'),{pathToFileURL}=require('url');
const root=process.argv[2],host=require(path.join(root,'scripts/playwright_host.js'));host.ensurePlaywrightBrowsersPath();
const prefix=process.env.BOX_AGENT_NODE_PREFIX||process.env.BOX_AGENT_RUNTIME_PREFIX||(process.platform==='darwin'?path.join(os.homedir(),'Library/Application Support/office-raccoon'):process.platform==='win32'?path.join(process.env.APPDATA||os.homedir(),'office-raccoon'):path.join(os.homedir(),'.config/office-raccoon'));
process.env.NODE_PATH=[path.join(prefix,'node_modules'),process.env.NODE_PATH].filter(Boolean).join(path.delimiter);Module._initPaths();
const {chromium}=require('playwright');
(async()=>{const browser=await chromium.launch(host.chromiumLaunchOptions(chromium,{headless:true}).options);try{
 const page=await browser.newPage({viewport:{width:1440,height:900}});
 await page.addInitScript(()=>Object.defineProperty(navigator,'webdriver',{configurable:true,get:()=>false}));
 await page.goto(pathToFileURL(process.argv[3]).href);await page.evaluate(()=>window.__deckTextReady);

 const result=await page.evaluate(()=>{
   const api=window.__deckRuntime;
   const count=api.getDocument().slides.length;
   api.enterPresentation();const presenting=api.isPresenting();api.exitPresentation();
   api.addSlide('cards-grid-v1');
   const changed=api.setLayoutOption('composition','open');
   return {count,after:api.getDocument().slides.length,presenting,changed,
     saved:api.serializeHtml(),exportButton:!!document.querySelector('[data-action="export-pptx"]')};
 });
 console.log(JSON.stringify(result));
}finally{await browser.close();}})().catch(e=>{console.error(e);process.exit(1)});
''',root/'fallback.html')
    assert data['after']==data['count']+1
    assert data['presenting'] and data['changed'] and data['exportButton']
    assert 'id="deck-document"' in data['saved']
    assert '__deckRuntime' in data['saved']


def test_recovery_preserves_manual_edits_to_both_html_files(design_case):
    root,outline,_,_=design_case
    for name in ['index.html','fallback.html']:
        (root/name).write_text('<html>Manual edit '+name+'</html>')
    fresh(root,outline)
    for name in ['index.html','fallback.html']:
        assert (root/name).read_text()=='<html>Manual edit '+name+'</html>'
    report=json.loads((root/'qa/design_delivery.json').read_text())
    assert Path(report['artifact']).name not in ['index.html','fallback.html']
