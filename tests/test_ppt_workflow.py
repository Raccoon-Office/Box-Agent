"""The PPT workflow preserves source/plan contracts while batching deterministic work."""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT=Path(__file__).resolve().parents[1]/'box_agent/skills/presentation-design/skills/sn-ppt-dsl'


@pytest.fixture
def workflow(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT/'scripts'))
    spec=importlib.util.spec_from_file_location('ppt_workflow_under_test',ROOT/'scripts/workflow.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    return module


def task(tmp_path,w):
    source=tmp_path/'facts.md';source.write_text('本轮仅为小范围试行。',encoding='utf-8')
    spec=tmp_path/'request.json'
    w.save(spec,{'workspace':str(tmp_path),'topic':'workflow','pages':2,'query':'制作两页汇报',
                 'audience':'业务评审','depth':'draft','sources':['facts.md']})
    deck=Path(w.prepare(spec)['deck_dir'])
    (deck/'outline.md').write_text('# 汇报\n\n## 整体思路\n解释范围，再给下一步。\n\n## 第 1 页：小范围试行\n核对材料。\n\n## 第 2 页：安排复核\n说明下一步。',encoding='utf-8')
    w.save(deck/'visual-plan.json',{'style_id':'wine-editorial','page_visuals':[
        {'page':1,'recipe':'statement'},{'page':2,'recipe':'statement'}]})
    return deck


def commit(w,deck,previous=None):
    snapshot=w.binding.inspect_inputs(deck)
    return w.commit_plan(deck,approved_outline=snapshot['outline_sha256'],
                         approved_contract=snapshot['contract_sha256'],previous_revision=previous)


def fill(w,deck):
    content=w.read(deck/'content-skeleton.json')
    for page in content['pages']:
        page['notes']=['保留材料给出的试行范围。']
        page['subtitle']='本轮小范围验证，随后复核证据。'
    w.save(deck/'content.json',content)
    return content


def reviewed(w,deck):
    receipt=w.prepare_review(deck)
    w.save(deck/'qa/semantic-review.json',{'review_id':receipt['review_id'],'decision':'pass','findings':[]})


def test_prepare_records_input_bytes_and_commit_preserves_existing_content(tmp_path,workflow):
    w=workflow;deck=task(tmp_path,w)
    assert w.read(deck/'qa/input-hashes.json')['inputs/facts.md']==w.digest(deck/'inputs/facts.md')
    first=commit(w,deck)
    fill(w,deck);before=(deck/'content.json').read_bytes()
    second=commit(w,deck,first['revision'])
    assert first['revision']==second['revision']
    assert (deck/'content.json').read_bytes()==before
    assert w.read(deck/'content-skeleton.json')['theme']=='editorial'
    assert w.read(deck/'qa/page-jobs.json')['style_id']=='wine-editorial'
    assert 'generic_contracts' in first and 'authoring_hints' in first


@pytest.mark.parametrize('mutation',['count','foreign_template','missing_page'])
def test_invalid_visual_plan_fails_before_freezing(tmp_path,workflow,mutation):
    w=workflow;deck=task(tmp_path,w)
    if mutation=='count':
        pack=w.read(deck/'task_pack.json');pack['params']['page_count']=3;w.save(deck/'task_pack.json',pack)
    else:
        plan=w.read(deck/'visual-plan.json')
        if mutation=='foreign_template':plan['page_visuals'][0].update(recipe='template',template_id='thermal-study.thresholds')
        else:plan['page_visuals'].pop()
        w.save(deck/'visual-plan.json',plan)
    with pytest.raises(ValueError):commit(w,deck)
    assert not (deck/'qa/outline-binding.json').exists()


@pytest.mark.parametrize('mutation',['material','outline','visual_plan','recipe','id','profile'])
def test_changed_plan_inputs_or_actual_layout_cannot_silently_produce(tmp_path,workflow,mutation):
    w=workflow;deck=task(tmp_path,w);commit(w,deck);content=fill(w,deck)
    if mutation=='material':(deck/'inputs/facts.md').write_text('改成全范围。',encoding='utf-8')
    elif mutation=='outline':
        p=deck/'outline.md';p.write_text(p.read_text(encoding='utf-8').replace('安排复核','已经完成'),encoding='utf-8')
    elif mutation=='visual_plan':
        plan=w.read(deck/'visual-plan.json');plan['page_visuals'][0]['recipe']='evidence';w.save(deck/'visual-plan.json',plan)
    else:
        if mutation=='profile':content['design']['body_font']='Arial'
        else:content['pages'][0][mutation]='cover' if mutation=='recipe' else 'other-id'
        w.save(deck/'content.json',content)
    with pytest.raises(ValueError):w.require_plan(deck,deck/'content.json')


def test_stale_approval_and_revision_are_rejected(tmp_path,workflow):
    w=workflow;deck=task(tmp_path,w);snapshot=w.binding.inspect_inputs(deck)
    p=deck/'outline.md';p.write_text(p.read_text(encoding='utf-8').replace('安排复核','下一轮复核'),encoding='utf-8')
    with pytest.raises(ValueError,match='approved snapshot'):
        w.commit_plan(deck,approved_outline=snapshot['outline_sha256'],approved_contract=snapshot['contract_sha256'])
    first=commit(w,deck)
    with pytest.raises(ValueError,match='修订已过期'):commit(w,deck)
    assert commit(w,deck,first['revision'])['revision']==first['revision']


def test_produce_calls_existing_compiler_and_returns_review_work_without_duplicate_preview(tmp_path,workflow,monkeypatch):
    w=workflow;deck=task(tmp_path,w);r=commit(w,deck);fill(w,deck);reviewed(w,deck);calls=[]
    def produce(d,source,revision,preview):
        calls.append(('produce',revision,preview))
        return {'ok':True,'build':{'output':str(d/'presentation.pptx')}}
    def dsl(command,*args):
        calls.append((command,));return {'ok':True,'pptx_sha256':'abc','inspect_batches':[{'inspect_paths':['a.jpg','b.jpg']}],
            'observations':[{'page':1,'status':'','finding':'','evidence_image':'a.jpg'},
                            {'page':2,'status':'','finding':'','evidence_image':'b.jpg'}]}
    monkeypatch.setattr(w.recipes,'produce',produce);monkeypatch.setattr(w.recipes,'_run_dsl',dsl)
    monkeypatch.setattr(w,'artifact_checks',lambda *a:{'slides':2})
    result=w.produce(deck,deck/'content.json')
    assert calls==[('produce',r['revision'],True),('review-plan',)]
    assert result['inspect_images_calls']==[{'image_paths':['a.jpg','b.jpg'],'strategy':'native'}]
    assert result['observations_template']['review_ticket']=='abc'
    assert 'finish' in result['finish_command']


def test_opt_in_template_wrapping_preserves_locked_title_and_rejects_overflow(workflow):
    w=workflow
    title='园区蓄冷调度策略在高温和受限工况下的削峰效果、舒适边界与验证方案'
    attrs={'fontSize':'37','fontFamily':'Noto Sans SC','bold':'true','wrap':'true'}
    lines=w.recipes._template_fit(title,761,150,attrs,3,'title')
    assert ''.join(lines)==title and 1<len(lines)<=3
    with pytest.raises(w.templates.TemplateError):
        w.recipes._template_fit(title,761,150,{**attrs,'wrap':'false'},3,'title')
    with pytest.raises(w.templates.TemplateError):
        w.recipes._template_fit(title,150,45,attrs,3,'title')


def test_preview_failure_resumes_current_pptx_without_rebuilding(tmp_path,workflow,monkeypatch):
    w=workflow;deck=task(tmp_path,w);commit(w,deck);fill(w,deck);reviewed(w,deck)
    pptx=deck/'presentation.pptx';pptx.write_bytes(b'current test artifact')
    w.save(deck/'qa/production-error.json',{'production_stage':'preview','pptx_sha256':w.digest(pptx),
        'content_sha256':w.digest(deck/'content.json')})
    calls=[]
    def dsl(command,*args):
        calls.append(command)
        return {'ok':True,'current_source':{'status':'current'},'pptx_sha256':'abc','inspect_batches':[],'observations':[]}
    monkeypatch.setattr(w.recipes,'_run_dsl',dsl)
    monkeypatch.setattr(w,'artifact_checks',lambda *a:{'slides':2})
    monkeypatch.setattr(w.recipes,'produce',lambda *a,**k:pytest.fail('unexpected rebuild'))
    assert w.produce(deck,deck/'content.json')['ok']
    assert calls==['verify','preview','review-plan']


def test_family_without_generic_profile_requires_explicit_matching_design(tmp_path,workflow):
    w=workflow;deck=task(tmp_path,w)
    plan=w.read(deck/'visual-plan.json');plan['style_id']='forest-atlas';w.save(deck/'visual-plan.json',plan)
    with pytest.raises(ValueError,match='lacks a complete-deck'):commit(w,deck)
    plan['recipe_design']={'theme':'editorial'};w.save(deck/'visual-plan.json',plan)
    commit(w,deck)
    assert w.read(deck/'content-skeleton.json')['theme']=='editorial'


def test_semantic_review_is_invalidated_by_note_or_evidence_changes(tmp_path,workflow):
    w=workflow;deck=task(tmp_path,w);commit(w,deck);content=fill(w,deck);reviewed(w,deck)
    w.require_semantic_review(deck)
    content['pages'][0]['notes']=['改成未经材料支持的全面实施。'];w.save(deck/'content.json',content)
    with pytest.raises(ValueError,match='changed since independent review'):w.require_semantic_review(deck)


def test_automatic_semantic_review_requires_matching_host_child_receipt(tmp_path,workflow,monkeypatch):
    w=workflow;deck=task(tmp_path,w);commit(w,deck);fill(w,deck);reviewed(w,deck)
    import semantic_review as sr
    identity={'session_id':'session','acp_session_id':'acp','turn_id':'turn'}
    monkeypatch.setattr(sr.review_trace,'automatic_review',lambda p:True)
    monkeypatch.setattr(sr.review_trace,'active_user_request',lambda p:identity)
    trace=tmp_path/'host.jsonl';trace.write_text('',encoding='utf-8')
    monkeypatch.setattr(sr.review_trace,'_trace_path',lambda:trace)
    report=w.read(deck/'qa/semantic-review.json')
    with pytest.raises(ValueError,match='completed read-only'):w.require_semantic_review(deck)
    common={**identity,'schema_version':'box-agent-session-trace/v1','tool_call_id':'child'}
    request={**common,'event':'tool.request','data':{'tool_name':'sub_agent','arguments':{
        'task':report['review_id'],'required_tools':['read_file'],'files':[str(deck/'qa/semantic-review-bundle.json')]}}}
    response={**common,'event':'tool.response','data':{'tool_name':'sub_agent','success':True,'content':'```json\n'+json.dumps(report)+'\n```'}}
    trace.write_text(json.dumps(request)+'\n'+json.dumps(response)+'\n',encoding='utf-8')
    (deck/'qa/semantic-review.json').unlink()
    w.require_semantic_review(deck)
    assert w.read(deck/'qa/semantic-review.json')==report
    response['turn_id']='other';trace.write_text(json.dumps(request)+'\n'+json.dumps(response)+'\n',encoding='utf-8')
    with pytest.raises(ValueError,match='completed read-only'):w.require_semantic_review(deck)


def test_placeholder_title_is_rejected_before_binding(tmp_path,workflow):
    w=workflow;deck=task(tmp_path,w)
    p=deck/'outline.md';p.write_text(p.read_text(encoding='utf-8').replace('小范围试行','封面'),encoding='utf-8')
    with pytest.raises(ValueError,match='page-role'):commit(w,deck)
    assert not (deck/'qa/outline-binding.json').exists()


def test_review_bundle_is_not_created_until_media_and_capacity_pass(tmp_path,workflow):
    w=workflow;deck=task(tmp_path,w);commit(w,deck);content=fill(w,deck)
    content['pages'][0]['subtitle']='长'*1000;w.save(deck/'content.json',content)
    with pytest.raises(ValueError):w.prepare_review(deck)
    assert not (deck/'qa/semantic-review-snapshot.json').exists()


def test_json_formatting_does_not_repeat_semantic_review(tmp_path,workflow):
    w=workflow;deck=task(tmp_path,w);commit(w,deck);fill(w,deck);reviewed(w,deck)
    content=w.read(deck/'content.json');(deck/'content.json').write_text(json.dumps(content,ensure_ascii=True,sort_keys=True),encoding='utf-8')
    w.require_semantic_review(deck)


def test_prepare_does_not_nest_a_second_task_inside_an_existing_task(tmp_path,workflow):
    w=workflow;deck=task(tmp_path,w);spec=deck/'nested.json'
    w.save(spec,{'workspace':str(deck),'topic':'duplicate','pages':2,'query':'test','audience':'test','depth':'draft'})
    with pytest.raises(ValueError,match='never inside an existing'):w.prepare(spec)


def test_finish_rejects_stale_short_observations_before_recording(tmp_path,workflow,monkeypatch):
    w=workflow;deck=task(tmp_path,w);commit(w,deck);fill(w,deck);reviewed(w,deck)
    (deck/'presentation.pptx').write_bytes(b'current file')
    w.save(deck/'qa/next-review.json',{'pptx_sha256':w.digest(deck/'presentation.pptx'),'observations':[]})
    w.save(deck/'observations.json',{'review_ticket':'stale','observations':[]})
    with pytest.raises(ValueError,match='different PPTX'):w.finish(deck,deck/'observations.json')
    assert not (deck/'qa/observations-committed.json').exists()


def test_semantic_bundle_keeps_full_content_in_one_bounded_text_read(tmp_path,workflow):
    w=workflow;deck=task(tmp_path,w);commit(w,deck);content=fill(w,deck)
    receipt=w.prepare_review(deck)
    text=(deck/'qa/semantic-review-bundle.json').read_text(encoding='utf-8')
    assert len(text.splitlines())==1
    assert json.loads(text)['content']==content
    assert receipt['sub_agent_call']['files']==[str(deck/'qa/semantic-review-bundle.json')]


@pytest.mark.parametrize('locks',[{'1':'需要完整保留的原标题'},[{'page':1,'title':'需要完整保留的原标题'}],['第1页：需要完整保留的原标题']])
def test_prepare_normalizes_internal_topic_and_explicit_title_lock_forms(tmp_path,workflow,locks):
    w=workflow;spec=tmp_path/'request.json'
    w.save(spec,{'workspace':str(tmp_path),'topic':'中文主题/目录','pages':2,'query':'保留标题','audience':'评审',
                 'depth':'draft','locked_titles':locks})
    result=w.prepare(spec);deck=Path(result['deck_dir']);pack=w.read(deck/'task_pack.json')
    assert deck.name.startswith('deck_')
    assert pack['task_contract']['locked_title_sha256']['1']==w.sha256('需要完整保留的原标题'.encode()).hexdigest()


def test_produce_requests_only_pending_pages_after_verified_visual_reuse(tmp_path,workflow,monkeypatch):
    w=workflow;deck=task(tmp_path,w);commit(w,deck);fill(w,deck);reviewed(w,deck)
    monkeypatch.setattr(w.recipes,'produce',lambda *a,**k:{'ok':True,'build':{'output':str(deck/'presentation.pptx')},
        'preview':{'pending_pages':[2],'fix_pages':[]}})
    monkeypatch.setattr(w.recipes,'_run_dsl',lambda *a:{'ok':True,'pptx_sha256':'abc','observations':[
        {'page':1,'status':'','finding':'','evidence_image':'a.jpg'}, {'page':2,'status':'','finding':'','evidence_image':'b.jpg'}]})
    monkeypatch.setattr(w,'artifact_checks',lambda *a:{'slides':2})
    result=w.produce(deck,deck/'content.json')
    assert result['reused_visual_pages']==[1]
    assert result['inspect_images_calls']==[{'image_paths':['b.jpg'],'strategy':'native'}]
    assert [row['page'] for row in result['observations_template']['observations']]==[2]


def test_edit_start_records_real_new_request_without_changing_content(tmp_path,workflow,monkeypatch):
    w=workflow;deck=task(tmp_path,w);commit(w,deck);fill(w,deck)
    before=(deck/'content.json').read_bytes()
    monkeypatch.setattr(w.recipes,'_run_dsl',lambda *a:{'ok':True,'edit_request':{'id':'new-turn'}})
    monkeypatch.setattr(w,'host_input',lambda p:{'id':'new-turn','query':'只修改第二页讲稿','started_at':'2026-11-27T00:00:00+00:00'})
    assert w.start_edit(deck)['ok']
    assert (deck/'content.json').read_bytes()==before
    assert w.read(deck/'qa/current-edit-request.json')['query']=='只修改第二页讲稿'
    assert 'qa/current-edit-request.json' in w.semantic_inputs(deck)


def test_derived_chart_input_is_visible_to_review_and_changes_invalidate_it(tmp_path,workflow):
    w=workflow;deck=task(tmp_path,w)
    plan=w.read(deck/'visual-plan.json');plan['page_visuals'][1]['recipe']='chart';w.save(deck/'visual-plan.json',plan)
    commit(w,deck);content=w.read(deck/'content-skeleton.json')
    for page in content['pages']:page['notes']=['核对本页数据。']
    chart=content['pages'][1];chart.pop('data');chart['data_ref']={'path':'derived.json'}
    w.save(deck/'derived.json',{'categories':['甲','乙'],'series':[{'name':'记录','values':[1,2]}]})
    w.save(deck/'content.json',content);reviewed(w,deck)
    bundle=w.read(deck/'qa/semantic-review-bundle.json')
    assert bundle['chart_inputs'][0]['series'][0]['values']==[1,2]
    w.save(deck/'derived.json',{'categories':['甲','乙'],'series':[{'name':'记录','values':[1,3]}]})
    with pytest.raises(ValueError,match='changed since independent review'):w.require_semantic_review(deck)


def test_recipes_body_lines_prevents_cjk_widow_and_keeps_numeric_units_unbroken(workflow):
    r = workflow.recipes
    # 7 CJK chars in a ~6-char box: must pull 1 char down to avoid 1-char widow ("入")
    lines_cjk = r._body_lines('本轮为合成输入', width=124, size=18, label='card.heading')
    assert len(lines_cjk) == 2
    assert len(lines_cjk[-1].strip()) >= 2

    # Clause ending with 1 CJK char + period ("内。"): must pull >=1 char so final line has >=2 CJK chars
    lines_punct = r._body_lines('全部控制在规定范围内。', width=196, size=18, label='card.body')
    assert len(lines_punct) == 2
    assert sum(1 for ch in lines_punct[-1] if '\u4e00' <= ch <= '\u9fff') >= 2

    # Signed numbers + scientific/engineering units and "vs" comparators stay unbroken
    lines_deg = r._body_lines('最大偏差值 2.5 °C', width=136, size=16, label='metric')
    assert any('2.5 °C' in ln for ln in lines_deg)

    lines_vs = r._body_lines('峰值温偏 (1.2 vs 2.0)', width=142, size=15, label='compare')
    assert any('vs 2.0)' in ln for ln in lines_vs)


def test_produce_auto_verifies_clean_recipe_pages_without_inspect_images(tmp_path, workflow, monkeypatch):
    w = workflow
    deck = task(tmp_path, w)
    commit(w, deck)
    fill(w, deck)
    reviewed(w, deck)
    # Expand real recipe XML + recipe-state.json so deterministic provenance check can verify hashes
    w.recipes.expand(deck, deck / 'content.json', w.read(deck / 'qa/page-jobs.json')['revision'])
    pptx = deck / 'presentation.pptx'
    pptx.write_bytes(b'PK-test-pptx')
    prev = deck / 'preview'
    prev.mkdir(exist_ok=True)
    (prev / 'presentation.pdf').write_bytes(b'%PDF-1.4')
    pages_meta = []
    for p in (1, 2):
        img = prev / f'slide_{p:02d}.png'
        jpg = prev / f'slide_{p:02d}.jpg'
        img.write_bytes(f'png-{p}'.encode())
        jpg.write_bytes(f'jpg-{p}'.encode())
        pages_meta.append({
            'page': p, 'file': img.name, 'sha256': w.digest(img),
            'view_file': jpg.name, 'view_sha256': w.digest(jpg),
        })
    (prev / 'contact-sheet.png').write_bytes(b'cs')
    w.save(prev / 'manifest.json', {
        'source_sha256': w.digest(pptx), 'slide_count': 2, 'risk_pages': [],
        'text_verification': {'ok': True},
        'pdf': {'file': 'presentation.pdf', 'sha256': w.digest(prev / 'presentation.pdf')},
        'pages': pages_meta, 'batches': [],
        'contact_sheet': {'file': 'contact-sheet.png', 'sha256': w.digest(prev / 'contact-sheet.png')},
    })
    w.save(deck / 'qa/rendered-text.json', {'ok': True, 'pages': [{'page': 1, 'ok': True}, {'page': 2, 'ok': True}]})
    w.save(deck / 'qa/build.json', {'output': str(pptx), 'verification': {'sha256': w.digest(pptx), 'slides': 2, 'native_charts': 0}})

    def fake_run_dsl(cmd, target, *_):
        if cmd == 'review-plan':
            return {
                'ok': True, 'pptx_sha256': w.digest(pptx),
                'observations': [{'page': p['page'], 'status': '', 'finding': '', 'evidence_image': str(prev / p['view_file'])} for p in pages_meta],
            }
        if cmd == 'verify':
            from review import current_review
            rev = current_review(pptx)
            return {'ok': True, 'sha256': w.digest(pptx), 'slides': 2, 'native_charts': 0, 'current_source': {'status': 'current'}, **rev}
        raise AssertionError(cmd)

    monkeypatch.setattr(w.recipes, 'produce', lambda *a, **k: {'ok': True, 'build': {'output': str(pptx)}, 'preview': {'pending_pages': [1, 2], 'fix_pages': []}})
    monkeypatch.setattr(w.recipes, '_run_dsl', fake_run_dsl)
    monkeypatch.setattr(w, 'artifact_checks', lambda *a: {'slides': 2, 'rendered_text_check': True})

    out = w.produce(deck, deck / 'content.json')
    assert out['ready_to_publish'] is True
    assert out['inspect_images_calls'] == []
    assert out['auto_verified_recipe_pages'] == [1, 2]
    assert len(out['publish_artifact_calls']) >= 1


def _mock_fast_gate_deck(w, deck, monkeypatch):
    pptx = deck / 'presentation.pptx'
    pptx.write_bytes(b'pptx-bytes')
    prev = deck / 'preview'
    prev.mkdir(exist_ok=True)
    (prev / 'presentation.pdf').write_bytes(b'%PDF-1.4')
    pages_meta = []
    for p in (1, 2):
        img = prev / f'slide_{p:02d}.png'
        jpg = prev / f'slide_{p:02d}.jpg'
        img.write_bytes(f'png-{p}'.encode())
        jpg.write_bytes(f'jpg-{p}'.encode())
        pages_meta.append({
            'page': p, 'file': img.name, 'sha256': w.digest(img),
            'view_file': jpg.name, 'view_sha256': w.digest(jpg),
        })
    (prev / 'contact-sheet.png').write_bytes(b'cs')
    w.save(prev / 'manifest.json', {
        'source_sha256': w.digest(pptx), 'slide_count': 2, 'risk_pages': [],
        'text_verification': {'ok': True},
        'pdf': {'file': 'presentation.pdf', 'sha256': w.digest(prev / 'presentation.pdf')},
        'pages': pages_meta, 'batches': [],
        'contact_sheet': {'file': 'contact-sheet.png', 'sha256': w.digest(prev / 'contact-sheet.png')},
    })
    w.save(deck / 'qa/rendered-text.json', {'ok': True, 'pages': [{'page': 1, 'ok': True}, {'page': 2, 'ok': True}]})
    w.save(deck / 'qa/build.json', {'output': str(pptx), 'verification': {'sha256': w.digest(pptx), 'slides': 2, 'native_charts': 0}})

    def fake_run_dsl(cmd, target, *_):
        if cmd == 'review-plan':
            return {
                'ok': True, 'pptx_sha256': w.digest(pptx),
                'observations': [{'page': p['page'], 'status': '', 'finding': '', 'evidence_image': str(prev / p['view_file'])} for p in pages_meta],
            }
        if cmd == 'verify':
            from review import current_review
            rev = current_review(pptx)
            return {'ok': True, 'sha256': w.digest(pptx), 'slides': 2, 'native_charts': 0, 'current_source': {'status': 'current'}, **rev}
        raise AssertionError(cmd)

    def fake_produce(d, c, rev, preview=True):
        w.recipes.expand(d, c, rev)
        return {'ok': True, 'build': {'output': str(pptx)}, 'preview': {'pending_pages': [1, 2], 'fix_pages': []}}

    monkeypatch.setattr(w.recipes, 'produce', fake_produce)
    monkeypatch.setattr(w.recipes, '_run_dsl', fake_run_dsl)
    monkeypatch.setattr(w, 'artifact_checks', lambda *a: {'slides': 2, 'rendered_text_check': True})
    return pptx, prev


def _append_trace_review(trace, identity, sub_agent_call, call_id, report):
    req = {**identity, 'schema_version': 'box-agent-session-trace/v1', 'tool_call_id': call_id, 'event': 'tool.request',
           'data': {'tool_name': 'sub_agent', 'arguments': sub_agent_call}}
    res = {**identity, 'schema_version': 'box-agent-session-trace/v1', 'tool_call_id': call_id, 'event': 'tool.response',
           'data': {'tool_name': 'sub_agent', 'success': True, 'content': json.dumps(report, ensure_ascii=False)}}
    with trace.open('a', encoding='utf-8') as f:
        f.write(json.dumps(req, ensure_ascii=False) + '\n' + json.dumps(res, ensure_ascii=False) + '\n')


def test_semantic_review_round2_hard_error_blocks_until_verified_or_halts_auto_publish(tmp_path, workflow, monkeypatch):
    w = workflow
    deck = task(tmp_path, w)
    commit(w, deck)
    content = fill(w, deck)
    import semantic_review as sr
    identity = {'session_id': 'session', 'acp_session_id': 'acp', 'turn_id': 'turn'}
    monkeypatch.setattr(sr.review_trace, 'automatic_review', lambda p: True)
    monkeypatch.setattr(sr.review_trace, 'active_user_request', lambda p: identity)
    trace = tmp_path / 'host.jsonl'
    trace.write_text('', encoding='utf-8')
    monkeypatch.setattr(sr.review_trace, '_trace_path', lambda: trace)
    _mock_fast_gate_deck(w, deck, monkeypatch)

    # Round 1 returns fix -> produce must block
    r1 = w.prepare_review(deck)
    assert r1['review_round'] == 1 and r1['sub_agent_call'] is not None
    _append_trace_review(trace, identity, r1['sub_agent_call'], 'c1', {
        'review_id': r1['review_id'], 'decision': 'fix',
        'findings': [{'page': 1, 'problem': '需补充范围', 'source': '原件', 'correction': '明确小范围试行'}],
    })
    with pytest.raises(ValueError, match='unresolved findings'):
        w.require_semantic_review(deck)

    # Round 2 STILL returns a hard factual error -> produce MUST block (never auto-publish known factual error!)
    content['pages'][0]['notes'] = ['本轮仅为小范围试行，随后复核证据。']
    w.save(deck / 'content.json', content)
    r2 = w.prepare_review(deck)
    assert r2['review_round'] == 2 and '第2轮终审收敛' in r2['sub_agent_call']['task']
    _append_trace_review(trace, identity, r2['sub_agent_call'], 'c2', {
        'review_id': r2['review_id'], 'decision': 'fix',
        'findings': [{'page': 2, 'problem': '数值阈值算错', 'source': '原件第2条', 'correction': '改为原始阈值'}],
    })
    with pytest.raises(ValueError, match='unresolved findings'):
        w.require_semantic_review(deck)

    # Author fixes the Round-2 hard error -> 1 final verification round is allowed; if it still fails, auto-publish is halted!
    content['pages'][1]['notes'] = ['已修正原始阈值，按原件说明下一步复核。']
    w.save(deck / 'content.json', content)
    r3 = w.prepare_review(deck)
    assert r3['review_round'] == 3 and r3['sub_agent_call'] is not None
    _append_trace_review(trace, identity, r3['sub_agent_call'], 'c3', {
        'review_id': r3['review_id'], 'decision': 'fix',
        'findings': [{'page': 2, 'problem': '仍有硬性口径偏差', 'source': '原件', 'correction': '核对原表'}],
    })
    out_exhausted = w.produce(deck, deck / 'content.json')
    assert out_exhausted['ready_to_publish'] is False
    assert out_exhausted['publish_artifact_calls'] == []
    assert out_exhausted['requires_user_decision'] is True
    assert out_exhausted['semantic_review_decision'] == 'budget_exhausted'
    assert w.read(deck / 'task_pack.json')['state']['status'] == 'partial'

    # Post-budget unreviewed edit ALSO halts automatic publication and never issues unbounded sub_agent calls
    content['pages'][1]['notes'] = ['耗尽预算后的未复核修改。']
    w.save(deck / 'content.json', content)
    r4 = w.prepare_review(deck)
    assert r4['sub_agent_call'] is None and r4['review_budget_exhausted'] is True
    out_unreviewed = w.produce(deck, deck / 'content.json')
    assert out_unreviewed['ready_to_publish'] is False
    assert out_unreviewed['publish_artifact_calls'] == []
    assert out_unreviewed['requires_user_decision'] is True
    assert out_unreviewed['semantic_review_decision'] == 'unreviewed_after_budget_exhausted'


def _write_minimal_text_pdf(path: Path, text: str) -> None:
    stream = f'BT /F1 12 Tf 72 720 Td ({text}) Tj ET'.encode('ascii')
    objs = [
        b'1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n',
        b'2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n',
        b'3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n',
        f'4 0 obj\n<< /Length {len(stream)} >>\nstream\n'.encode('ascii') + stream + b'\nendstream\nendobj\n',
        b'5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n',
    ]
    out = bytearray(b'%PDF-1.4\n')
    offsets = []
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f'xref\n0 {len(objs) + 1}\n0000000000 65535 f \n'.encode('ascii'))
    for off in offsets:
        out.extend(f'{off:010d} 00000 n \n'.encode('ascii'))
    out.extend(f'trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n'.encode('ascii'))
    path.write_bytes(bytes(out))


def test_binary_attachments_pdf_docx_xlsx_png_and_digest_recovery_end_to_end(tmp_path, workflow, monkeypatch):
    import zipfile
    from PIL import Image

    w = workflow
    pdf_file = tmp_path / 'report.pdf'
    _write_minimal_text_pdf(pdf_file, 'Q3 Pilot Yield: 96.4% across 12 stations')

    docx_file = tmp_path / 'brief.docx'
    docx_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:body>'
        '<w:p><w:r><w:t>小范围试行周期为 14 天。</w:t></w:r></w:p>'
        '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>部门</w:t></w:r></w:p></w:tc>'
        '<w:tc><w:p><w:r><w:t>接口人数</w:t></w:r></w:p></w:tc></w:tr>'
        '<w:tr><w:tc><w:p><w:r><w:t>客服组</w:t></w:r></w:p></w:tc>'
        '<w:tc><w:p><w:r><w:t>3</w:t></w:r></w:p></w:tc></w:tr></w:tbl>'
        '</w:body></w:document>'
    )
    with zipfile.ZipFile(docx_file, 'w') as zf:
        zf.writestr('word/document.xml', docx_xml)

    xlsx_file = tmp_path / 'metrics.xlsx'
    with zipfile.ZipFile(xlsx_file, 'w') as zf:
        zf.writestr('xl/workbook.xml', (
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Summary" sheetId="1" r:id="rId1"/></sheets></workbook>'
        ))
        zf.writestr('xl/_rels/workbook.xml.rels', (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>'
        ))
        zf.writestr('xl/sharedStrings.xml', (
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<si><t>工单总量</t></si></sst>'
        ))
        zf.writestr('xl/worksheets/sheet1.xml', (
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetData><row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1"><v>480</v></c></row></sheetData></worksheet>'
        ))

    png_file = tmp_path / 'chart_ref.png'
    Image.new('RGB', (160, 90), (20, 40, 80)).save(png_file)

    spec = tmp_path / 'request.json'
    w.save(spec, {
        'workspace': str(tmp_path), 'topic': 'bin_inputs', 'pages': 2,
        'query': '根据多格式附件整理试行汇报', 'audience': '业务评审', 'depth': 'draft',
        'sources': ['report.pdf', 'brief.docx', 'metrics.xlsx', 'chart_ref.png'],
    })
    prep = w.prepare(spec)
    deck = Path(prep['deck_dir'])
    raw_hashes = w.read(deck / 'qa/input-hashes.json')
    assert set(raw_hashes) == {'inputs/report.pdf', 'inputs/brief.docx', 'inputs/metrics.xlsx', 'inputs/chart_ref.png'}

    (deck / 'outline.md').write_text('# 试行汇报\n\n## 整体思路\n核对多源证据。\n\n## 第 1 页：小范围试行\n核对周期。\n\n## 第 2 页：工单与良率\n下一步。', encoding='utf-8')
    w.save(deck / 'visual-plan.json', {'style_id': 'wine-editorial', 'page_visuals': [
        {'page': 1, 'recipe': 'statement'}, {'page': 2, 'recipe': 'statement'}]})
    commit(w, deck)
    fill(w, deck)

    # Record a verified image caption in info_pack.json and verify it binds into review_id
    info = w.read(deck / 'info_pack.json')
    info['user_assets']['reference_image_captions']['inputs/chart_ref.png'] = '参考趋势图：峰值出现在周三'
    w.save(deck / 'info_pack.json', info)

    import semantic_review as sr
    identity = {'session_id': 's-bin', 'acp_session_id': 'a-bin', 'turn_id': 't-bin'}
    monkeypatch.setattr(sr.review_trace, 'automatic_review', lambda p: True)
    monkeypatch.setattr(sr.review_trace, 'active_user_request', lambda p: identity)
    trace = tmp_path / 'bin_trace.jsonl'
    trace.write_text('', encoding='utf-8')
    monkeypatch.setattr(sr.review_trace, '_trace_path', lambda: trace)
    _mock_fast_gate_deck(w, deck, monkeypatch)

    r1 = w.prepare_review(deck)
    bundle = w.read(deck / 'qa/semantic-review-bundle.json')
    by_path = {s['path']: s['text'] for s in bundle['sources']}
    assert '96.4%' in by_path['inputs/report.pdf']
    assert '14 天' in by_path['inputs/brief.docx'] and '客服组 | 3' in by_path['inputs/brief.docx']
    assert '工单总量 | 480' in by_path['inputs/metrics.xlsx']
    assert '160x90 PNG' in by_path['inputs/chart_ref.png'] and '峰值出现在周三' in by_path['inputs/chart_ref.png']
    assert w.read(deck / 'qa/input-hashes.json') == raw_hashes

    # Updating image caption changes review_id
    info['user_assets']['reference_image_captions']['inputs/chart_ref.png'] = '参考趋势图：峰值出现在周四'
    w.save(deck / 'info_pack.json', info)
    r2 = w.prepare_review(deck)
    assert r2['review_id'] != r1['review_id']

    _append_trace_review(trace, identity, r2['sub_agent_call'], 'c-bin', {'review_id': r2['review_id'], 'decision': 'pass', 'findings': []})
    out = w.produce(deck, deck / 'content.json')
    assert out['ready_to_publish'] is True and len(out['publish_artifact_calls']) == 2


@pytest.mark.asyncio
async def test_oversized_66k_chunks_and_210k_digest_recovery_end_to_end(tmp_path, workflow, monkeypatch):
    from box_agent.tools.file.read_tool import MAX_READ_LINES, ReadTool
    from box_agent.tools.sub_agent_capabilities import (
        BATCH_AGGREGATE_MAX_CHARS,
        BATCH_FILE_MAX_CHARS,
        parse_delegation_spec,
    )
    from box_agent.tools.sub_agent_tool import _batch_read_has_full_line_range

    w = workflow
    long_doc = tmp_path / 'long_report.txt'
    long_doc.write_text('核心数据核对：本轮小范围试行覆盖12个站点、良率96.4%。' * 2800, encoding='utf-8')  # ~70,000 CJK chars
    spec = tmp_path / 'request.json'
    w.save(spec, {
        'workspace': str(tmp_path), 'topic': 'long_doc', 'pages': 2,
        'query': '整理长篇试行报告', 'audience': '管理层', 'depth': 'draft',
        'sources': ['long_report.txt'],
    })
    deck = Path(w.prepare(spec)['deck_dir'])
    (deck / 'outline.md').write_text('# 试行报告\n\n## 整体思路\n完整核对。\n\n## 第 1 页：小范围试行\n12站点。\n\n## 第 2 页：安排复核\n下一步。', encoding='utf-8')
    w.save(deck / 'visual-plan.json', {'style_id': 'wine-editorial', 'page_visuals': [
        {'page': 1, 'recipe': 'statement'}, {'page': 2, 'recipe': 'statement'}]})
    commit(w, deck)
    fill(w, deck)

    import semantic_review as sr
    identity = {'session_id': 's-long', 'acp_session_id': 'a-long', 'turn_id': 't-long'}
    monkeypatch.setattr(sr.review_trace, 'automatic_review', lambda p: True)
    monkeypatch.setattr(sr.review_trace, 'active_user_request', lambda p: identity)
    trace = tmp_path / 'long_trace.jsonl'
    trace.write_text('', encoding='utf-8')
    monkeypatch.setattr(sr.review_trace, '_trace_path', lambda: trace)
    _mock_fast_gate_deck(w, deck, monkeypatch)

    # 1) ~70k CJK chars automatically splits into multi-file read_file batch and passes real ReadTool + delegation spec!
    r_chunked = w.prepare_review(deck)
    call_args = r_chunked['sub_agent_call']
    assert len(call_args['files']) >= 3
    parsed_spec = parse_delegation_spec(**call_args)
    assert parsed_spec.strategy == 'batch_files'
    reader = ReadTool(workspace_dir=str(tmp_path))
    agg_chars = 0
    for fpath in call_args['files']:
        res = await reader.execute(path=fpath, offset=1, limit=MAX_READ_LINES)
        assert res.success is True
        meta = res.raw_output
        assert meta['selected_char_count'] <= BATCH_FILE_MAX_CHARS
        assert _batch_read_has_full_line_range(meta, meta['selected_line_count'])
        agg_chars += len(res.content)
    assert agg_chars <= BATCH_AGGREGATE_MAX_CHARS

    _append_trace_review(trace, identity, call_args, 'c-chunk', {'review_id': r_chunked['review_id'], 'decision': 'pass', 'findings': []})
    out_chunked = w.produce(deck, deck / 'content.json')
    assert out_chunked['ready_to_publish'] is True and len(out_chunked['publish_artifact_calls']) == 2

    # 2) >200k chars raises actionable digest hint, and writing hash-bound qa/evidence-digest.json unblocks delivery!
    huge_dir = tmp_path / 'huge_ws'
    huge_dir.mkdir()
    (huge_dir / 'huge.txt').write_text('章节数据：试行站点12个，阈值-15kW。' * 13000, encoding='utf-8')  # >220,000 chars
    huge_spec = huge_dir / 'request.json'
    w.save(huge_spec, {
        'workspace': str(huge_dir), 'topic': 'huge_doc', 'pages': 2,
        'query': '整理超长汇编材料', 'audience': '管理层', 'depth': 'draft',
        'sources': ['huge.txt'],
    })
    deck2 = Path(w.prepare(huge_spec)['deck_dir'])
    (deck2 / 'outline.md').write_text('# 超长汇编\n\n## 整体思路\n核对。\n\n## 第 1 页：小范围试行\n站点。\n\n## 第 2 页：安排复核\n下一步。', encoding='utf-8')
    w.save(deck2 / 'visual-plan.json', {'style_id': 'wine-editorial', 'page_visuals': [
        {'page': 1, 'recipe': 'statement'}, {'page': 2, 'recipe': 'statement'}]})
    commit(w, deck2)
    fill(w, deck2)
    _mock_fast_gate_deck(w, deck2, monkeypatch)

    with pytest.raises(ValueError, match='qa/evidence-digest.json'):
        w.prepare_review(deck2)

    ih = w.read(deck2 / 'qa/input-hashes.json')
    # Mismatched sha256 in digest must be rejected
    w.save(deck2 / 'qa/evidence-digest.json', {
        'source_hashes': {'inputs/huge.txt': '0' * 64},
        'sources': [{'path': 'inputs/huge.txt', 'source_sha256': '0' * 64, 'text': '伪造摘要'}],
    })
    with pytest.raises(ValueError, match='mismatch'):
        w.prepare_review(deck2)

    # Valid source-hash-bound digest unblocks review & delivery while preserving original input-hashes.json
    w.save(deck2 / 'qa/evidence-digest.json', {
        'source_hashes': ih,
        'sources': [{'path': 'inputs/huge.txt', 'source_sha256': ih['inputs/huge.txt'], 'text': '经核对原文摘要：试行站点 12 个，阈值 -15kW，本轮仅为小范围试行。'}],
    })
    r_digest = w.prepare_review(deck2)
    assert len(r_digest['sub_agent_call']['files']) == 1
    assert w.read(deck2 / 'qa/input-hashes.json') == ih
    _append_trace_review(trace, identity, r_digest['sub_agent_call'], 'c-dig', {'review_id': r_digest['review_id'], 'decision': 'pass', 'findings': []})
    out_digest = w.produce(deck2, deck2 / 'content.json')
    assert out_digest['ready_to_publish'] is True and len(out_digest['publish_artifact_calls']) == 2


def test_brand_extractor_ignores_unused_theme_blue_and_enforces_dark_contrast(tmp_path, workflow):
    import zipfile
    import pptx_brand_extractor as pbe
    tpl = tmp_path / 'red_tpl.pptx'
    theme_xml = (
        '<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        '<a:themeElements><a:clrScheme name="Office">'
        '<a:accent1><a:srgbClr val="0070C0"/></a:accent1>'
        '<a:accent2><a:srgbClr val="ED7D31"/></a:accent2>'
        '</a:clrScheme></a:themeElements></a:theme>'
    )
    slide_xml = (
        '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        + ''.join('<a:srgbClr val="D02300"/>' for _ in range(12))
        + '</p:sld>'
    )
    with zipfile.ZipFile(tpl, 'w') as zf:
        zf.writestr('ppt/theme/theme1.xml', theme_xml)
        zf.writestr('ppt/slides/slide1.xml', slide_xml)
    res = pbe.extract_pptx_brand(tpl)
    assert res is not None
    assert res['matched_family_id'] == 'wine-editorial'
    pal = res['extracted_recipe_design']['design']['palette']
    assert pal['highlight'] != 'rgb(0,112,192)'
    def parse_rgb(s):
        return tuple(int(x) for x in s[4:-1].split(','))
    assert pbe._contrast_ratio(parse_rgb(pal['highlight']), parse_rgb(pal['surface_dark'])) >= 4.5
    assert pbe._contrast_ratio(parse_rgb(pal['statement_accent']), parse_rgb(pal['surface_dark'])) >= 4.5


def test_commit_plan_includes_field_char_budgets_and_prepare_has_schema_hint(tmp_path, workflow):
    w = workflow
    source = tmp_path / 'facts.md'
    source.write_text('本轮仅为小范围试行。', encoding='utf-8')
    spec = tmp_path / 'request.json'
    w.save(spec, {'workspace': str(tmp_path), 'topic': 'budget', 'pages': 2, 'query': '制作两页汇报',
                  'audience': '业务评审', 'depth': 'draft', 'sources': ['facts.md']})
    prep = w.prepare(spec)
    assert 'design_schema_hint' in prep
    deck = Path(prep['deck_dir'])
    (deck / 'outline.md').write_text('# 汇报\n\n## 整体思路\n说明。\n\n## 第 1 页：小范围试行\n核对。\n\n## 第 2 页：安排复核\n下一步。', encoding='utf-8')
    w.save(deck / 'visual-plan.json', {'style_id': 'wine-editorial', 'page_visuals': [
        {'page': 1, 'recipe': 'statement'}, {'page': 2, 'recipe': 'statement'}]})
    cp = commit(w, deck)
    assert 'field_char_budgets' in cp['authoring_hints']


def test_adversarial_extraction_and_tamper_guards(tmp_path, workflow, monkeypatch):
    import zipfile
    from PIL import Image

    w = workflow
    # 1. Quote-heavy 70k text (~114k JSON-escaped) splits cleanly within per-file 60k serialized cap
    quote_heavy = '"a","b"\n' * 8750
    slices = w._split_text_for_json_budget(quote_heavy, max_serialized_chars=44_000)
    assert len(slices) >= 3 and ''.join(slices) == quote_heavy
    assert all(len(json.dumps(s, ensure_ascii=False)) <= 44_000 for s in slices)

    # 2. XLSX sparse coordinates (A2=Alpha, C2=900 with B2 absent) preserve empty B2; uncached formula rejected
    sparse_xlsx = tmp_path / 'sparse.xlsx'
    with zipfile.ZipFile(sparse_xlsx, 'w') as zf:
        zf.writestr('xl/workbook.xml', (
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="P&amp;L" sheetId="1" r:id="rId1"/></sheets></workbook>'
        ))
        zf.writestr('xl/_rels/workbook.xml.rels', (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>'
        ))
        zf.writestr('xl/worksheets/sheet1.xml', (
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetData>'
            '<row r="1"><c r="A1" t="inlineStr"><is><t>Name</t></is></c>'
            '<c r="B1" t="inlineStr"><is><t>Profit</t></is></c>'
            '<c r="C1" t="inlineStr"><is><t>Loss</t></is></c></row>'
            '<row r="2"><c r="A2" t="inlineStr"><is><t>Alpha</t></is></c>'
            '<c r="C2"><v>900</v></c></row>'
            '</sheetData></worksheet>'
        ))
    xlsx_txt = w._extract_xlsx_text(sparse_xlsx, 'inputs/sparse.xlsx', 'a' * 64)
    assert 'Row 2: Alpha |  | 900' in xlsx_txt

    uncached_xlsx = tmp_path / 'uncached.xlsx'
    with zipfile.ZipFile(uncached_xlsx, 'w') as zf:
        zf.writestr('xl/workbook.xml', (
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="S1" sheetId="1" r:id="rId1"/></sheets></workbook>'
        ))
        zf.writestr('xl/_rels/workbook.xml.rels', (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>'
        ))
        zf.writestr('xl/worksheets/sheet1.xml', (
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetData><row r="1"><c r="A1"><f>SUM(B1:B5)</f></c></row></sheetData></worksheet>'
        ))
    with pytest.raises(ValueError, match='uncached formula'):
        w._extract_xlsx_text(uncached_xlsx, 'inputs/uncached.xlsx', 'b' * 64)

    # 3. DOCX <w:sdt><w:sdtContent> extracts nested content; corrupt PPTX rejected; >50 PPTX nodes not truncated
    sdt_docx = tmp_path / 'sdt.docx'
    with zipfile.ZipFile(sdt_docx, 'w') as zf:
        zf.writestr('word/document.xml', (
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            '<w:body><w:p><w:r><w:t>Title</w:t></w:r></w:p>'
            '<w:sdt><w:sdtContent><w:p><w:r><w:t>audited loss is 900</w:t></w:r></w:p></w:sdtContent></w:sdt>'
            '</w:body></w:document>'
        ))
    assert 'audited loss is 900' in w._extract_docx_text(sdt_docx, 'inputs/sdt.docx', 'c' * 64)

    corrupt_pptx = tmp_path / 'bad.pptx'
    corrupt_pptx.write_bytes(b'not-a-zip')
    with pytest.raises(ValueError, match='cannot parse PPTX'):
        w._extract_pptx_text(corrupt_pptx, 'inputs/bad.pptx', 'd' * 64)

    many_pptx = tmp_path / 'many.pptx'
    with zipfile.ZipFile(many_pptx, 'w') as zf:
        zf.writestr('ppt/slides/slide1.xml', (
            '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            + ''.join(f'<a:t>FACT_{i}</a:t>' for i in range(55))
            + '</p:sld>'
        ))
    assert 'FACT_54' in w._extract_pptx_text(many_pptx, 'inputs/many.pptx', 'e' * 64)

    # 4. percent_grid rejects fractional counts instead of truncating with int()
    import xml.etree.ElementTree as ET
    errs = []
    checks = w.recipes._PageChecks(errs, 1)
    w.recipes._svg_chart_page(
        ET.Element('body'),
        {'chart_type': 'percent_grid', 'svg_spec': {'options': [{'label': 'A', 'count': 60.9}, {'label': 'B', 'count': 39.1}]}},
        w.recipes._design_theme('editorial', w.recipes.MISSING),
        checks,
        None,
    )
    assert errs and any('整数' in json.dumps(err, ensure_ascii=False) for err in errs)

    # 5. assets/sources.json caption changes invalidate review_id, raw_documents traversal rejected,
    #    and consumed_files hash mismatch rejects temporary bundle tampering!
    img_ws = tmp_path / 'img_ws'
    img_ws.mkdir()
    img_p = img_ws / 'ref.png'
    Image.new('RGB', (40, 40), (10, 20, 30)).save(img_p)
    spec = img_ws / 'request.json'
    w.save(spec, {
        'workspace': str(img_ws), 'topic': 'tamper_guard', 'pages': 2,
        'query': '核对图片与防篡改', 'audience': '管理层', 'depth': 'draft',
        'sources': ['ref.png'],
    })
    deck = Path(w.prepare(spec)['deck_dir'])
    (deck / 'outline.md').write_text('# 汇报\n\n## 整体思路\n核对。\n\n## 第 1 页：小范围试行\n站点。\n\n## 第 2 页：安排复核\n下一步。', encoding='utf-8')
    w.save(deck / 'visual-plan.json', {'style_id': 'wine-editorial', 'page_visuals': [
        {'page': 1, 'recipe': 'statement'}, {'page': 2, 'recipe': 'statement'}]})
    commit(w, deck)
    fill(w, deck)
    ih = w.read(deck / 'qa/input-hashes.json')
    w.save(deck / 'assets/sources.json', [{'sha256': ih['inputs/ref.png'], 'caption': 'Profit is 100'}])
    r_a = w.prepare_review(deck)
    w.save(deck / 'assets/sources.json', [{'sha256': ih['inputs/ref.png'], 'caption': 'Profit is 200'}])
    r_b = w.prepare_review(deck)
    assert r_a['review_id'] != r_b['review_id']

    # Traversing raw_documents.json path rejected
    w.save(deck / 'raw_documents.json', {'documents': [{'path': '../../other-job/ref.png', 'text': 'spoof'}]})
    with pytest.raises(ValueError, match='escaping path'):
        w.prepare_review(deck)
    (deck / 'raw_documents.json').unlink()

    # Temporary bundle tamper + restore rejected via consumed_files sha256 mismatch
    import semantic_review as sr
    identity = {'session_id': 's-tamper', 'acp_session_id': 'a-tamper', 'turn_id': 't-tamper'}
    monkeypatch.setattr(sr.review_trace, 'automatic_review', lambda p: True)
    monkeypatch.setattr(sr.review_trace, 'active_user_request', lambda p: identity)
    trace = tmp_path / 'tamper_trace.jsonl'
    trace.write_text('', encoding='utf-8')
    monkeypatch.setattr(sr.review_trace, '_trace_path', lambda: trace)

    r_ok = w.prepare_review(deck)
    bundle_path = deck / 'qa/semantic-review-bundle.json'
    req = {**identity, 'schema_version': 'box-agent-session-trace/v1', 'tool_call_id': 'c-tamper', 'event': 'tool.request',
           'data': {'tool_name': 'sub_agent', 'arguments': r_ok['sub_agent_call']}}
    res = {**identity, 'schema_version': 'box-agent-session-trace/v1', 'tool_call_id': 'c-tamper', 'event': 'tool.response',
           'data': {
               'tool_name': 'sub_agent', 'success': True,
               'content': json.dumps({'review_id': r_ok['review_id'], 'decision': 'pass', 'findings': []}),
               'raw_output': {'consumed_files': [{'path': str(bundle_path), 'resolved_path': str(bundle_path.resolve()), 'sha256': 'f' * 64}]},
           }}
    trace.write_text(json.dumps(req) + '\n' + json.dumps(res) + '\n', encoding='utf-8')
    with pytest.raises(ValueError, match='completed read-only'):
        w.require_semantic_review(deck)


def test_stdlib_pdf_fallback_when_pypdf_and_fitz_unavailable(tmp_path, workflow, monkeypatch):
    import sys
    import zlib

    w = workflow
    monkeypatch.setitem(sys.modules, 'pypdf', None)
    monkeypatch.setitem(sys.modules, 'fitz', None)

    s1 = (
        b'q BI /W 1 /H 1 /BPC 8 /CS /G ID \x29\x7b\x7dBT (FAKE) Tj ET\nEI Q '
        b'BT /F1 12 Tf 72 720 Td (Page1 Yield (FY2026: 96.4% ET literal) \\20020m \\05312 stations) Tj ET )'
    )
    s2_comp = zlib.compress(b'BT /F1 12 Tf 72 700 Td [(Page2 ) -20 (Backlog: 480) 10 ( orders)] TJ ET')
    objs = [
        b'1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n',
        b'2 0 obj\n<< /Type /Pages /Kids [3 0 R 5 0 R] /Count 2 >>\nendobj\n',
        b'3 0 obj\n<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>\nendobj\n',
        f'4 0 obj\n<< /Length {len(s1)} >>\nstream\n'.encode('ascii') + s1 + b'\nendstream\nendobj\n',
        b'5 0 obj\n<< /Type /Page /Parent 2 0 R /Contents 6 0 R >>\nendobj\n',
        f'6 0 obj\n<< /Filter /FlateDecode /Length {len(s2_comp)} >>\nstream\n'.encode('ascii') + s2_comp + b'\nendstream\nendobj\n',
    ]
    buf = bytearray(b'%PDF-1.4\n')
    for o in objs:
        buf.extend(o)
    buf.extend(b'trailer\n<< /Root 1 0 R >>\nstartxref\n0\n%%EOF\n')
    pdf_ok = tmp_path / 'two_page.pdf'
    pdf_ok.write_bytes(bytes(buf))

    extracted = w._extract_pdf_text(pdf_ok, 'inputs/two_page.pdf', '1' * 64)
    assert 'FY2026: 96.4% ET literal' in extracted and '€20m' in extracted and '+12 stations' in extracted
    assert 'FAKE' not in extracted
    assert '[Page 2]' in extracted and 'Backlog: 480 orders' in extracted

    # Incremental revision, custom /Differences, and /Subtype /Form must all fail closed with digest recovery hint
    inc_pdf = tmp_path / 'incremental.pdf'
    inc_pdf.write_bytes(bytes(buf) + b'trailer\n<< /Root 1 0 R /Prev 10 >>\nstartxref\n100\n%%EOF\n')
    with pytest.raises(ValueError, match='qa/evidence-digest.json'):
        w._extract_pdf_text(inc_pdf, 'inputs/incremental.pdf', '3' * 64)

    diff_pdf = tmp_path / 'diff.pdf'
    diff_pdf.write_bytes(bytes(buf).replace(b'/Count 2', b'/Count 2 /Differences [65 /nine]'))
    with pytest.raises(ValueError, match='qa/evidence-digest.json'):
        w._extract_pdf_text(diff_pdf, 'inputs/diff.pdf', '4' * 64)

    form_pdf = tmp_path / 'form.pdf'
    form_pdf.write_bytes(bytes(buf) + b'\n7 0 obj\n<< /Type /XObject /Subtype /Form >>\nendobj\n')
    with pytest.raises(ValueError, match='qa/evidence-digest.json'):
        w._extract_pdf_text(form_pdf, 'inputs/form.pdf', '5' * 64)

    # Empty/scanned page 2 must still fail closed under stdlib fallback
    objs_empty = [
        b'1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n',
        b'2 0 obj\n<< /Type /Pages /Kids [3 0 R 5 0 R] /Count 2 >>\nendobj\n',
        b'3 0 obj\n<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>\nendobj\n',
        f'4 0 obj\n<< /Length {len(s1)} >>\nstream\n'.encode('ascii') + s1 + b'\nendstream\nendobj\n',
        b'5 0 obj\n<< /Type /Page /Parent 2 0 R >>\nendobj\n',
    ]
    pdf_scan = tmp_path / 'scanned_p2.pdf'
    pdf_scan.write_bytes(b'%PDF-1.4\n' + b''.join(objs_empty) + b'%%EOF\n')
    with pytest.raises(ValueError, match=r'unextractable/scanned page\(s\) \[2\]'):
        w._extract_pdf_text(pdf_scan, 'inputs/scanned_p2.pdf', '2' * 64)


@pytest.mark.parametrize(
    'output_mode, expected_names',
    [
        ('static_html', ['present.html']),
        ('html_and_pptx', ['present.html', 'presentation.pptx', 'presentation.pdf']),
    ],
)
def test_workflow_static_html_and_dual_output_end_to_end(tmp_path, workflow, monkeypatch, output_mode, expected_names):
    w = workflow
    src = tmp_path / 'facts.md'
    src.write_text('试行站点 12 个，首响达标率 96.4%。', encoding='utf-8')
    spec = tmp_path / f'req_{output_mode}.json'
    w.save(spec, {
        'workspace': str(tmp_path), 'topic': f'out_{output_mode}', 'pages': 2,
        'query': '输出网页汇报', 'audience': '管理层', 'depth': 'draft',
        'output': output_mode, 'sources': ['facts.md'],
    })
    deck = Path(w.prepare(spec)['deck_dir'])
    assert w.read(deck / 'task_pack.json')['choices']['output'] == output_mode

    (deck / 'outline.md').write_text('# 试行汇报\n\n## 整体思路\n核对。\n\n## 第 1 页：小范围试行\n12站点。\n\n## 第 2 页：安排复核\n下一步。', encoding='utf-8')
    w.save(deck / 'visual-plan.json', {'style_id': 'wine-editorial', 'page_visuals': [
        {'page': 1, 'recipe': 'statement'}, {'page': 2, 'recipe': 'statement'}]})
    commit(w, deck)
    fill(w, deck)

    import semantic_review as sr
    identity = {'session_id': f's-{output_mode}', 'acp_session_id': 'a-1', 'turn_id': 't-1'}
    monkeypatch.setattr(sr.review_trace, 'automatic_review', lambda p: True)
    monkeypatch.setattr(sr.review_trace, 'active_user_request', lambda p: identity)
    trace = tmp_path / f'trace_{output_mode}.jsonl'
    trace.write_text('', encoding='utf-8')
    monkeypatch.setattr(sr.review_trace, '_trace_path', lambda: trace)
    _mock_fast_gate_deck(w, deck, monkeypatch)

    rev = w.prepare_review(deck)
    _append_trace_review(trace, identity, rev['sub_agent_call'], 'c-html', {'review_id': rev['review_id'], 'decision': 'pass', 'findings': []})
    out = w.produce(deck, deck / 'content.json')
    assert out['ready_to_publish'] is True
    assert out['html'] == str(deck / 'present.html')
    assert (deck / 'present.html').is_file()
    assert [Path(c['path']).name for c in out['publish_artifact_calls']] == expected_names
    assert w.read(deck / 'task_pack.json')['choices']['output'] == output_mode


def test_legacy_static_html_deck_continuation_and_dual_pptx_export(tmp_path, workflow, monkeypatch):
    import base64
    from io import BytesIO
    import shutil
    import zipfile
    import xml.etree.ElementTree as ET
    from PIL import Image

    w = workflow
    deck = tmp_path / 'legacy_standard_deck'
    (deck / 'slides').mkdir(parents=True)
    (deck / 'assets').mkdir(parents=True)
    Image.new('RGB', (120, 80), (24, 64, 128)).save(deck / 'assets' / 'hero.png')
    Image.new('RGB', (160, 96), (16, 140, 96)).save(deck / 'assets' / 'css_chart.png')
    Image.new('RGB', (100, 60), (200, 120, 20)).save(deck / 'assets' / 'inline_bg.png')
    Image.new('RGB', (64, 64), (90, 90, 90)).save(deck / 'assets' / 'unused.png')
    (deck / 'base.css').write_text(
        'body { font-family: sans-serif; color: #0f172a; }\n'
        '.hidden { display: none; }\n'
        '.chart-panel { background-image: url("assets/css_chart.png"); }\n'
        '.overridden-panel { background-image: url("assets/unused.png"); }\n'
        'div.only-div-bg { background-image: url("assets/unused.png"); }\n',
        encoding='utf-8',
    )
    (deck / 'outline.md').write_text('# 旧静态项目续作\n\n## 第 1 页：试行总览\n\n## 第 2 页：工单核对\n', encoding='utf-8')
    (deck / 'speech.md').write_text('## 第 1 页\n开场说明 12 个站点。\n\n## 第 2 页\n核对客服组 480 单。\n', encoding='utf-8')
    (deck / 'task_pack.json').write_text(json.dumps({
        'schema_version': 'ppt_task_v2',
        'deck_id': 'legacy_standard_deck',
        'deck_dir': str(deck),
        'ppt_mode': 'standard',
        'choices': {'output': 'static_html', 'static_postprocess': ['pptx'], 'design_richness': 'rich'},
        'state': {'status': 'complete', 'artifacts': {}},
    }, ensure_ascii=False), encoding='utf-8')

    inline_buf = BytesIO()
    Image.new('RGB', (48, 36), (180, 60, 40)).save(inline_buf, format='PNG')
    inline_data_uri = 'data:image/png;base64,' + base64.b64encode(inline_buf.getvalue()).decode('ascii')
    css_data_buf = BytesIO()
    Image.new('RGB', (48, 36), (120, 40, 170)).save(css_data_buf, format='PNG')
    css_data_uri = 'data:image/png;base64,' + base64.b64encode(css_data_buf.getvalue()).decode('ascii')

    s1_html = (
        '<!DOCTYPE html><html><head><link rel="stylesheet" href="../base.css"></head>'
        '<body><h1>试行总览</h1><h2>首轮覆盖 12 个站点</h2>'
        '<aside class="notes">备注甲<br>备注乙</aside>'
        '<p>良率达到 96.4%</p><img src="../assets/hero.png" onclick="alert(1)"/>'
        f'<img src="{inline_data_uri}"/>'
        '<svg class="hidden"><rect width="20" height="20"/></svg>'
        '<script>window.evil = true;</script></body></html>'
    )
    s2_html = (
        '<!DOCTYPE html><html><head><link rel="stylesheet" href="../base.css"></head>'
        '<body><h1>工单核对</h1>'
        '<div class="chart-panel">CSS 样式表图表</div>'
        '<div style="background: url(\'../assets/inline_bg.png\') !important; background: none;">内联 !important 背景图</div>'
        f'<div style="background-image: url(\'{css_data_uri}\');">CSS data-URI 背景图</div>'
        '<div class="overridden-panel" style="background: none;">已取消背景</div>'
        '<div></div><p class="only-div-bg">复合选择器不误中</p>'
        '<table><tr><th>组别</th><th>单量</th></tr>'
        '<tr><td>客服组</td><td>480</td></tr></table>'
        '<table><tr><td>SECOND_TABLE_FACT_77</td></tr></table>'
        '<p>下周二复核积压阈值。</p></body></html>'
    )
    (deck / 'slides' / 'slide_01.html').write_text(s1_html, encoding='utf-8')
    (deck / 'slides' / 'slide_02.html').write_text(s2_html, encoding='utf-8')

    edit_info = w.start_edit(deck)
    assert edit_info['mode'] == 'legacy_html'

    # Edit slide 2 in place without migrating to XML
    updated_s2 = s2_html.replace('480', '512')
    (deck / 'slides' / 'slide_02.html').write_text(updated_s2, encoding='utf-8')

    # Path traversal, srcset beacon, and escaped CSS @import/url() in legacy HTML must all be rejected
    for bad_snippet in (
        s1_html.replace('../assets/hero.png', '../../escape.png'),
        s1_html.replace('</body>', '<img srcset="https://evil.invalid/x.png 1x"></body>'),
        s1_html.replace('</head>', '<style>@\\69mport "https://evil.invalid/a.css";</style></head>'),
        s1_html.replace('</head>', '<style>.x{background:u\\72l(https://evil.invalid/b.png)}</style></head>'),
    ):
        (deck / 'slides' / 'slide_01.html').write_text(bad_snippet, encoding='utf-8')
        with pytest.raises(ValueError):
            w.continue_legacy_html(deck, export_pptx=False)
    (deck / 'slides' / 'slide_01.html').write_text(s1_html, encoding='utf-8')

    # Visible <svg> (including visibility:visible inside visibility:hidden parent) must be rejected in dual mode
    for unconv_svg in (
        updated_s2.replace('</body>', '<svg><path d="M0 0 L10 10"/></svg></body>'),
        updated_s2.replace('</body>', '<div style="visibility:hidden"><svg style="visibility:visible"><rect width="10" height="10"/></svg></div></body>'),
    ):
        (deck / 'slides' / 'slide_02.html').write_text(unconv_svg, encoding='utf-8')
        with pytest.raises(ValueError, match='无法保真转换'):
            w.continue_legacy_html(deck, export_pptx=True)
    (deck / 'slides' / 'slide_02.html').write_text(updated_s2, encoding='utf-8')

    # HTML-only rebuild works cleanly
    res_html = w.continue_legacy_html(deck, export_pptx=False)
    assert res_html['ready_to_publish'] is True
    assert [Path(c['path']).name for c in res_html['publish_artifact_calls']] == ['present.html']
    present_text = (deck / 'present.html').read_text(encoding='utf-8')
    assert 'sandbox=""' in present_text and 'Content-Security-Policy' in present_text
    assert 'window.evil' not in present_text and 'onclick=' not in present_text
    assert 'data:image/png;base64,' in present_text
    assert '备注甲 备注乙' in present_text and '良率达到 96.4%' in present_text
    assert (deck / 'slides' / 'slide_02.html').read_text(encoding='utf-8') == updated_s2
    assert not list((deck / 'slides').glob('slide_*.xml'))

    # Dual HTML + PPTX export runs UNCONDITIONALLY (verifying both default renderer and pure-Python OOXML fallback!)
    import static_html

    for force_fallback in (False, True):
        if force_fallback:
            monkeypatch.setattr(static_html, '_can_use_node_renderer', lambda: False)
        res_dual = w.continue_legacy_html(deck)  # Auto-detects static_postprocess=['pptx'] from task_pack.json!
        assert res_dual['ready_to_publish'] is True
        assert [Path(c['path']).name for c in res_dual['publish_artifact_calls']] == ['present.html', 'presentation.pptx']
        pptx_out = deck / 'presentation.pptx'
        assert pptx_out.is_file()
        with zipfile.ZipFile(pptx_out) as zf:
            s1_xml = zf.read('ppt/slides/slide1.xml').decode('utf-8')
            s2_xml = zf.read('ppt/slides/slide2.xml').decode('utf-8')
            # Slide 1 has 2 images (<img hero.png> + <img data:image/png>)
            assert len(ET.fromstring(s1_xml).findall('.//{http://schemas.openxmlformats.org/presentationml/2006/main}pic')) == 2
            # Slide 2 has 3 visible CSS background images (css_chart.png + !important inline_bg.png + css data-URI) and NOT unused.png!
            assert len(ET.fromstring(s2_xml).findall('.//{http://schemas.openxmlformats.org/presentationml/2006/main}pic')) == 3
            media_colors = set()
            for n in zf.namelist():
                if n.startswith('ppt/media/') and not n.endswith('/'):
                    with Image.open(BytesIO(zf.read(n))) as m_im:
                        rgb_im = m_im.convert('RGB')
                        media_colors.add(rgb_im.getpixel((rgb_im.width // 2, rgb_im.height // 2)))
            assert (16, 140, 96) in media_colors and (200, 120, 20) in media_colors and (120, 40, 170) in media_colors
            assert (90, 90, 90) not in media_colors
            if force_fallback:
                theme_el = ET.fromstring(zf.read('ppt/theme/theme1.xml'))
                ns_a = {'a': 'http://schemas.openxmlformats.org/drawingml/2006/main'}
                assert [len(theme_el.find('.//a:' + lst, ns_a)) for lst in ('fillStyleLst', 'lnStyleLst', 'effectStyleLst', 'bgFillStyleLst')] == [3, 3, 3, 3]
            assert '96.4%' in s1_xml
            assert '512' in s2_xml and '客服组' in s2_xml and 'SECOND_TABLE_FACT_77' in s2_xml
            assert len(ET.fromstring(s2_xml).findall('.//{http://schemas.openxmlformats.org/drawingml/2006/main}tbl')) == 1
            assert 'ppt/notesSlides/notesSlide1.xml' in zf.namelist()
        pack_after = w.read(deck / 'task_pack.json')
        assert pack_after['ppt_mode'] == 'standard'
        assert pack_after['choices']['static_postprocess'] == ['pptx']

    # Continuing a deck that ONLY has present.html (no slides/ directory) must also succeed cleanly and preserve deckMeta notes!
    only_present_deck = tmp_path / 'only_present_deck'
    only_present_deck.mkdir()
    raw_pres_with_note = (deck / 'present.html').read_text(encoding='utf-8').replace(
        '"notes":["备注甲 备注乙"]',
        '"notes":["DO_NOT_LOSE_SOURCE_NOTE_392"]',
    )
    # Strip <aside class="notes"> inside srcdoc so deckMeta.slides[].notes is the sole source of truth!
    raw_pres_with_note = raw_pres_with_note.replace('备注甲', '').replace('备注乙', '')
    (only_present_deck / 'present.html').write_text(raw_pres_with_note, encoding='utf-8')
    res_from_present = w.continue_legacy_html(only_present_deck, export_pptx=False)
    assert res_from_present['ready_to_publish'] is True and res_from_present['slide_count'] == 2
    assert 'DO_NOT_LOSE_SOURCE_NOTE_392' in (only_present_deck / 'present.html').read_text(encoding='utf-8')


def test_review_regressions_pptx_order_docx_breaks_pdf_symbol_and_legacy_fidelity(tmp_path, workflow, monkeypatch):
    import shutil
    import sys
    import zipfile
    import xml.etree.ElementTree as ET
    import static_html

    w = workflow

    # 1. PPTX slide order from sldIdLst + notes mapping via slide _rels (not filename/index!)
    pptx_in = tmp_path / 'reordered_notes.pptx'
    with zipfile.ZipFile(pptx_in, 'w') as zf:
        zf.writestr(
            'ppt/presentation.xml',
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<p:sldIdLst>'
            '<p:sldId id="256" r:id="rIdSecondFile"/>'
            '<p:sldId id="257" r:id="rIdFirstFile"/>'
            '</p:sldIdLst></p:presentation>',
        )
        zf.writestr(
            'ppt/_rels/presentation.xml.rels',
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rIdSecondFile" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide2.xml"/>'
            '<Relationship Id="rIdFirstFile" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide1.xml"/>'
            '</Relationships>',
        )
        zf.writestr(
            'ppt/slides/slide1.xml',
            '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>LATER_PAGE_BODY</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>',
        )
        zf.writestr(
            'ppt/slides/slide2.xml',
            '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>OPENING_PAGE_BODY</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>',
        )
        # Only slide1.xml (which is Slide 2 in presentation order!) has notesSlide1.xml attached via _rels
        zf.writestr(
            'ppt/slides/_rels/slide2.xml.rels',
            '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>',
        )
        zf.writestr(
            'ppt/slides/_rels/slide1.xml.rels',
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rIdN1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/notesSlide" Target="../notesSlides/notesSlide1.xml"/>'
            '</Relationships>',
        )
        zf.writestr(
            'ppt/notesSlides/notesSlide1.xml',
            '<p:notes xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            '<p:cSld><p:spTree>'
            '<p:sp><p:nvSpPr><p:cNvPr id="2" name="Body"/><p:cNvSpPr/><p:nvPr><p:ph type="body" idx="1"/></p:nvPr></p:nvSpPr><p:txBody><a:p><a:r><a:t>NOTE_FOR_LATER_PAGE_ONLY</a:t></a:r></a:p></p:txBody></p:sp>'
            '<p:sp><p:nvSpPr><p:cNvPr id="3" name="Num"/><p:cNvSpPr/><p:nvPr><p:ph type="sldNum" idx="10"/></p:nvPr></p:nvSpPr><p:txBody><a:p><a:r><a:t>99</a:t></a:r></a:p></p:txBody></p:sp>'
            '</p:spTree></p:cSld></p:notes>',
        )
    pptx_txt = w._extract_pptx_text(pptx_in, 'inputs/reordered_notes.pptx', 'a' * 64)
    assert 'Slide 1: OPENING_PAGE_BODY\n' in pptx_txt
    assert 'Slide 2: LATER_PAGE_BODY [Notes: NOTE_FOR_LATER_PAGE_ONLY]' in pptx_txt

    # 2. DOCX <w:br/> and <w:tab/> preserved without concatenating 10 and 20 into 1020
    docx_in = tmp_path / 'breaks.docx'
    with zipfile.ZipFile(docx_in, 'w') as zf:
        zf.writestr(
            'word/document.xml',
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            '<w:body><w:p><w:r><w:t>10</w:t><w:br/><w:t>20</w:t><w:tab/><w:t>30</w:t></w:r></w:p></w:body>'
            '</w:document>',
        )
    docx_txt = w._extract_docx_text(docx_in, 'inputs/breaks.docx', 'b' * 64)
    assert '10\n20\t30' in docx_txt
    assert '1020' not in docx_txt

    # 3. PDF /BaseFont /Symbol must fail closed in stdlib fallback rather than decoding Greek alpha (a) as 'a = 10'
    monkeypatch.setitem(sys.modules, 'pypdf', None)
    monkeypatch.setitem(sys.modules, 'fitz', None)
    sym_stream = b'BT /F1 12 Tf 72 720 Td (a = 10) Tj ET'
    sym_objs = [
        b'1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n',
        b'2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n',
        b'3 0 obj\n<< /Type /Page /Parent 2 0 R /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n',
        f'4 0 obj\n<< /Length {len(sym_stream)} >>\nstream\n'.encode('ascii') + sym_stream + b'\nendstream\nendobj\n',
        b'5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Symbol >>\nendobj\n',
    ]
    sym_pdf = tmp_path / 'symbol_font.pdf'
    sym_pdf.write_bytes(b'%PDF-1.4\n' + b''.join(sym_objs) + b'trailer\n<< /Root 1 0 R >>\nstartxref\n0\n%%EOF\n')
    with pytest.raises(ValueError, match='qa/evidence-digest.json'):
        w._extract_pdf_text(sym_pdf, 'inputs/symbol_font.pdf', 'c' * 64)

    # 4. Legacy HTML <canvas> and ECharts <script> rejected in BOTH HTML-only and dual modes
    chart_deck = tmp_path / 'legacy_canvas_deck'
    (chart_deck / 'slides').mkdir(parents=True)
    for bad_chart_html in (
        '<!DOCTYPE html><html><body><h1>趋势图</h1><canvas id="c" width="600" height="300"></canvas>'
        '<script>const ctx=document.getElementById("c").getContext("2d");ctx.fillRect(0,0,50,50);</script></body></html>',
        '<!DOCTYPE html><html><body><h1>ECharts</h1><div id="main" style="width:600px;height:400px;"></div>'
        '<script>echarts.init(document.getElementById("main")).setOption({series:[]});</script></body></html>',
    ):
        (chart_deck / 'slides' / 'slide_01.html').write_text(bad_chart_html, encoding='utf-8')
        for want_p in (False, True):
            with pytest.raises(ValueError, match='动态图表|画布|<canvas>'):
                w.continue_legacy_html(chart_deck, export_pptx=want_p)

    # 5. Legacy speech.md in old sn-ppt-standard formats (# 第 01 页｜... and # Slide 02 | ...) + stripping ## 参考资料（不朗读）
    pos_deck = tmp_path / 'legacy_red_positioned'
    (pos_deck / 'slides').mkdir(parents=True)
    (pos_deck / 'speech.md').write_text(
        '# 项目演讲稿\n\n'
        '# 第 01 页｜核心告警总览\n\n'
        '## 讲述内容\n\n'
        '第一页聚焦高优红色状态块。\n\n'
        '## 参考资料（不朗读）\n\n'
        '- DO_NOT_SPEAK_REF_CN\n\n'
        '# Slide 02 | Recovery Plan\n\n'
        '## Spoken script\n\n'
        'Explain the English recovery milestone.\n\n'
        '## Sources (not spoken)\n\n'
        '- DO_NOT_SPEAK_REF_EN\n',
        encoding='utf-8',
    )
    (pos_deck / 'slides' / 'slide_01.html').write_text(
        '<!DOCTYPE html><html><head><style>'
        ':root { --theme-red: #dc2626; }'
        'body { margin: 0; width: 1600px; height: 900px; background: var(--theme-red); color: #ffffff; position: relative; }'
        '.hero-title { position: absolute; left: 100px; top: 80px; width: 900px; font-size: 52px; font-weight: 700; color: #ffffff; }'
        '.status-box { position: absolute; left: 100px; top: 260px; width: 420px; height: 110px; background: #991b1b; color: #fef2f2; border: 2px solid #fecaca; border-radius: 12px; padding: 20px; font-size: 28px; }'
        '</style></head><body>'
        '<h1 class="hero-title">核心告警总览</h1>'
        '<div class="status-box">状态：一级响应运行中</div>'
        '</body></html>',
        encoding='utf-8',
    )
    (pos_deck / 'slides' / 'slide_02.html').write_text(
        '<!DOCTYPE html><html><body style="background: navy; color: white;">'
        '<h1>Recovery Plan</h1><p>All 12 nodes online.</p></body></html>',
        encoding='utf-8',
    )

    real_can_use_node = static_html._can_use_node_renderer
    for force_fb in (False, True):
        monkeypatch.setattr(static_html, '_can_use_node_renderer', (lambda: False) if force_fb else real_can_use_node)
        dual_out = w.continue_legacy_html(pos_deck, export_pptx=True)
        assert dual_out['ready_to_publish'] is True
        pres_html_txt = (pos_deck / 'present.html').read_text(encoding='utf-8')
        assert '第一页聚焦高优红色状态块。' in pres_html_txt
        assert 'Explain the English recovery milestone.' in pres_html_txt
        assert 'DO_NOT_SPEAK_REF_CN' not in pres_html_txt and 'DO_NOT_SPEAK_REF_EN' not in pres_html_txt

        with zipfile.ZipFile(pos_deck / 'presentation.pptx') as zf:
            s1_xml = zf.read('ppt/slides/slide1.xml').decode('utf-8')
            s2_xml = zf.read('ppt/slides/slide2.xml').decode('utf-8')
            n1_xml = zf.read('ppt/notesSlides/notesSlide1.xml').decode('utf-8')
            n2_xml = zf.read('ppt/notesSlides/notesSlide2.xml').decode('utf-8')
            # Red background (#DC2626), dark-red status card (#991B1B), white title (#FFFFFF), NOT light-gray F8FAFC!
            assert 'DC2626' in s1_xml.upper()
            assert '991B1B' in s1_xml.upper()
            assert 'FFFFFF' in s1_xml.upper()
            assert 'F8FAFC' not in s1_xml.upper()
            # Slide 2 preserves navy (#000080) and white (#FFFFFF)
            assert '000080' in s2_xml.upper() and 'FFFFFF' in s2_xml.upper()
            # Verify positioned coordinates scaled from 1600x900 -> 960x540 (left=100*0.6=60, top=80*0.6=48 and 260*0.6=156)
            s1_root = ET.fromstring(s1_xml)
            ns_a = '{http://schemas.openxmlformats.org/drawingml/2006/main}'
            offs = [(int(o.get('x', '0')) // 12700, int(o.get('y', '0')) // 12700) for o in s1_root.findall(f'.//{ns_a}off') if int(o.get('x', '0')) > 0]
            assert any(abs(x - 60) <= 2 and abs(y - 48) <= 2 for x, y in offs), offs
            assert any(abs(x - 60) <= 2 and abs(y - 156) <= 16 for x, y in offs), offs
            assert '第一页聚焦高优红色状态块。' in n1_xml and 'DO_NOT_SPEAK_REF_CN' not in n1_xml
            assert 'Explain the English recovery milestone.' in n2_xml and 'DO_NOT_SPEAK_REF_EN' not in n2_xml

    # 6. Unconvertible 2D CSS Grid / Flex / Gradient (even with fallback color) / nested Flex inside positioned box fail closed!
    flex_deck = tmp_path / 'legacy_flex_deck'
    (flex_deck / 'slides').mkdir(parents=True)
    for unconv_html in (
        '<!DOCTYPE html><html><body><h1>双栏对比</h1><div style="display: flex; gap: 24px;"><div>左栏指标 A</div><div>右栏指标 B</div></div></body></html>',
        '<!DOCTYPE html><html><body style="width:1600px;height:900px;position:relative"><div style="position:absolute;left:50px;top:50px;width:600px;height:300px"><div style="display:flex"><div>A</div><div>B</div></div></div></body></html>',
        '<!DOCTYPE html><html><body style="background:#fff linear-gradient(red,blue)"><h1>Gradient</h1><p>Text</p></body></html>',
    ):
        (flex_deck / 'slides' / 'slide_01.html').write_text(unconv_html, encoding='utf-8')
        assert w.continue_legacy_html(flex_deck, export_pptx=False)['ready_to_publish'] is True
        with pytest.raises(ValueError, match='无法保真转换|Flex|渐变'):
            w.continue_legacy_html(flex_deck, export_pptx=True)

    # 7. Aliased ESM echarts import rejected in BOTH HTML-only and dual modes
    (chart_deck / 'slides' / 'slide_01.html').write_text(
        '<h1>Revenue</h1><div id="chart" style="width:600px;height:400px"></div>'
        '<script type="module">import * as chartEngine from "https://cdn.jsdelivr.net/npm/echarts@5.6.0/+esm";'
        'chartEngine.setOption({series:[]});</script>',
        encoding='utf-8',
    )
    for want_p in (False, True):
        with pytest.raises(ValueError, match='动态图表|画布'):
            w.continue_legacy_html(chart_deck, export_pptx=want_p)

    # 8. Nested absolute positioning preserves accumulated parent offset (400+50=450 -> 270, 200+50=250 -> 150)
    nested_pos_deck = tmp_path / 'nested_pos_deck'
    (nested_pos_deck / 'slides').mkdir(parents=True)
    (nested_pos_deck / 'speech.md').write_text(
        '## 1\nSPEAK_NUMERIC_HEADING_1\n## Sources (not spoken)\n### Internal report\nDO_NOT_SPEAK_NESTED_REF\n',
        encoding='utf-8',
    )
    (nested_pos_deck / 'slides' / 'slide_01.html').write_text(
        '<!DOCTYPE html><html><body style="margin:0;width:1600px;height:900px;position:relative">'
        '<div style="position:absolute;left:400px;top:200px;width:600px;height:400px">'
        '<p style="margin:0;position:absolute;left:50px;top:50px;width:300px;height:100px">Nested child</p>'
        '</div></body></html>',
        encoding='utf-8',
    )
    nested_res = w.continue_legacy_html(nested_pos_deck, export_pptx=True)
    assert nested_res['ready_to_publish'] is True
    with zipfile.ZipFile(nested_pos_deck / 'presentation.pptx') as zf:
        ns1_root = ET.fromstring(zf.read('ppt/slides/slide1.xml'))
        ns_a = '{http://schemas.openxmlformats.org/drawingml/2006/main}'
        n_offs = [(int(o.get('x', '0')) // 12700, int(o.get('y', '0')) // 12700) for o in ns1_root.findall(f'.//{ns_a}off') if int(o.get('x', '0')) > 0]
        assert any(abs(x - 270) <= 2 and abs(y - 150) <= 2 for x, y in n_offs), n_offs
        nn1 = zf.read('ppt/notesSlides/notesSlide1.xml').decode('utf-8')
        assert 'SPEAK_NUMERIC_HEADING_1' in nn1 and 'DO_NOT_SPEAK_NESTED_REF' not in nn1 and 'Internal report' not in nn1

    # 9. PDF #XX hex-escaped /Symb#6Fl and Strict OOXML PPTX sldIdLst
    sym_hex_pdf = tmp_path / 'symbol_hex.pdf'
    sym_hex_pdf.write_bytes(sym_pdf.read_bytes().replace(b'/Symbol', b'/Symb#6Fl'))
    with pytest.raises(ValueError, match='qa/evidence-digest.json'):
        w._extract_pdf_text(sym_hex_pdf, 'inputs/symbol_hex.pdf', 'd' * 64)

    strict_pptx = tmp_path / 'strict_order.pptx'
    with zipfile.ZipFile(pptx_in, 'r') as zin, zipfile.ZipFile(strict_pptx, 'w') as zout:
        for item_info in zin.infolist():
            raw_part = zin.read(item_info.filename)
            if item_info.filename == 'ppt/presentation.xml':
                raw_part = (
                    raw_part.replace(
                        b'http://schemas.openxmlformats.org/presentationml/2006/main',
                        b'http://purl.oclc.org/ooxml/presentationml/main',
                    ).replace(
                        b'http://schemas.openxmlformats.org/officeDocument/2006/relationships',
                        b'http://purl.oclc.org/ooxml/officeDocument/relationships',
                    )
                )
            zout.writestr(item_info.filename, raw_part)
    strict_txt = w._extract_pptx_text(strict_pptx, 'inputs/strict_order.pptx', 'e' * 64)
    assert strict_txt.index('Slide 1: OPENING_PAGE_BODY') < strict_txt.index('Slide 2: LATER_PAGE_BODY')

    # 10. Pre-existing presentation.pptx & present.html MUST NOT be overwritten if a source mutates mid-build!
    toctou_deck = tmp_path / 'toctou_preserve_existing_pptx'
    (toctou_deck / 'slides').mkdir(parents=True)
    (toctou_deck / 'slides' / 'slide_01.html').write_text('<!DOCTYPE html><html><body><h1>初始版本</h1></body></html>', encoding='utf-8')
    precious_pptx_bytes = b'USER_HAND_EDITED_EXISTING_PPTX_DO_NOT_CLOBBER_991'
    precious_html_bytes = b'<!-- USER_EXISTING_PRESENT_HTML_991 -->'
    (toctou_deck / 'presentation.pptx').write_bytes(precious_pptx_bytes)
    (toctou_deck / 'present.html').write_bytes(precious_html_bytes)

    orig_build_stage = static_html._build_legacy_pptx_to_stage

    def _mutating_build_stage(parsed_slides, *, stage_temp, deck_canvas, cleanup_warnings):
        out_res = orig_build_stage(
            parsed_slides,
            stage_temp=stage_temp,
            deck_canvas=deck_canvas,
            cleanup_warnings=cleanup_warnings,
        )
        # Simulate concurrent user/process editing slide_01.html after PPTX finished rendering!
        (toctou_deck / 'slides' / 'slide_01.html').write_text(
            '<!DOCTYPE html><html><body><h1>并发修改版本</h1></body></html>',
            encoding='utf-8',
        )
        return out_res

    monkeypatch.setattr(static_html, '_build_legacy_pptx_to_stage', _mutating_build_stage)
    with pytest.raises(ValueError, match='构建期间发生变化'):
        w.continue_legacy_html(toctou_deck, export_pptx=True)
    assert (toctou_deck / 'presentation.pptx').read_bytes() == precious_pptx_bytes
    assert (toctou_deck / 'present.html').read_bytes() == precious_html_bytes
    assert not (toctou_deck / 'deliveries').exists()
    monkeypatch.setattr(static_html, '_build_legacy_pptx_to_stage', orig_build_stage)

    # 11. 1920x1080 and non-16:9 (1200x900 4:3) legacy canvases preserve unclipped iframe viewport, aspect-ratio, and PPTX geometry!
    hd_deck = tmp_path / 'legacy_1920x1080_deck'
    (hd_deck / 'slides').mkdir(parents=True)
    (hd_deck / 'base.css').write_text(
        ':root { --canvas-w: 1920px; --canvas-h: 1080px; }\n'
        '.slide { width: var(--canvas-w); height: var(--canvas-h); position: relative; background: #0f172a; color: #ffffff; }\n',
        encoding='utf-8',
    )
    (hd_deck / 'slides' / 'slide_01.html').write_text(
        '<!DOCTYPE html><html><head><link rel="stylesheet" href="../base.css"></head>'
        '<body><div class="slide">'
        '<h1 style="position:absolute;left:120px;top:90px;width:900px;">1080P 全高清画布</h1>'
        '<div style="position:absolute;left:1680px;top:960px;width:200px;height:80px;background:#1e40af;color:#ffffff;">右下角无裁切块</div>'
        '</div></body></html>',
        encoding='utf-8',
    )
    hd_res = w.continue_legacy_html(hd_deck, export_pptx=True)
    assert hd_res['ready_to_publish'] is True
    assert hd_res['canvas'] == {'width': 1920, 'height': 1080}
    hd_html = (hd_deck / 'present.html').read_text(encoding='utf-8')
    assert 'width="1920" height="1080"' in hd_html
    assert '--stage-w: 1920;' in hd_html and '--stage-h: 1080;' in hd_html
    assert 'Math.min(rect.width / cw, rect.height / ch)' in hd_html
    assert 'rect.width / 1600' not in hd_html
    with zipfile.ZipFile(hd_deck / 'presentation.pptx') as zf:
        hd_s1 = ET.fromstring(zf.read('ppt/slides/slide1.xml'))
        ns_a = '{http://schemas.openxmlformats.org/drawingml/2006/main}'
        hd_offs = [(int(o.get('x', '0')) // 12700, int(o.get('y', '0')) // 12700) for o in hd_s1.findall(f'.//{ns_a}off') if int(o.get('x', '0')) > 0]
        # 1680 * (960/1920) = 840, 960 * (540/1080) = 480
        assert any(abs(x - 840) <= 2 and abs(y - 480) <= 2 for x, y in hd_offs), hd_offs

    # Continuing standalone 1920x1080 present.html preserves 1920x1080 canvas!
    hd_standalone = tmp_path / 'hd_standalone_only_present'
    hd_standalone.mkdir()
    shutil.copy2(hd_deck / 'present.html', hd_standalone / 'present.html')
    hd_sa_res = w.continue_legacy_html(hd_standalone, export_pptx=False)
    assert hd_sa_res['canvas'] == {'width': 1920, 'height': 1080}
    assert 'width="1920" height="1080"' in (hd_standalone / 'present.html').read_text(encoding='utf-8')

    # Non-16:9 (1200x900 4:3) legacy project preserves 4:3 stage aspect-ratio AND 4:3 PPTX sldSz!
    four_three_deck = tmp_path / 'legacy_1200x900_deck'
    (four_three_deck / 'slides').mkdir(parents=True)
    (four_three_deck / 'base.css').write_text(
        ':root { --canvas-w: 1200px; --canvas-h: 900px; }\n'
        '.slide { width: 1200px; height: 900px; position: relative; background: #1e293b; color: #f8fafc; }\n',
        encoding='utf-8',
    )
    (four_three_deck / 'slides' / 'slide_01.html').write_text(
        '<!DOCTYPE html><html><head><link rel="stylesheet" href="../base.css"></head>'
        '<body><div class="slide">'
        '<h1 style="position:absolute;left:90px;top:60px;width:800px;">4:3 传统投影画布</h1>'
        '<div style="position:absolute;left:90px;top:780px;width:480px;height:80px;background:#334155;color:#ffffff;">底部 860px 区域可见</div>'
        '</div></body></html>',
        encoding='utf-8',
    )
    ft_res = w.continue_legacy_html(four_three_deck, export_pptx=True)
    assert ft_res['ready_to_publish'] is True
    assert ft_res['canvas'] == {'width': 1200, 'height': 900}
    ft_html = (four_three_deck / 'present.html').read_text(encoding='utf-8')
    assert 'width="1200" height="900"' in ft_html
    assert '--stage-w: 1200;' in ft_html and '--stage-h: 900;' in ft_html
    with zipfile.ZipFile(four_three_deck / 'presentation.pptx') as zf:
        pres_el = ET.fromstring(zf.read('ppt/presentation.xml'))
        ns_p = '{http://schemas.openxmlformats.org/presentationml/2006/main}'
        sld_sz = pres_el.find(f'{ns_p}sldSz')
        assert int(sld_sz.get('cx')) == 960 * 12700
        assert int(sld_sz.get('cy')) == 720 * 12700

    # 12. Commit rollback removes newly created present.html / qa/static-html.json / deliveries/ on mid-commit failure
    rollback_deck = tmp_path / 'rollback_mid_commit_deck'
    (rollback_deck / 'slides').mkdir(parents=True)
    (rollback_deck / 'slides' / 'slide_01.html').write_text('<!DOCTYPE html><html><body><h1>原子回滚验证</h1></body></html>', encoding='utf-8')
    locked_pptx_bytes = b'LOCKED_EXISTING_PPTX_BYTES_771'
    (rollback_deck / 'presentation.pptx').write_bytes(locked_pptx_bytes)
    orig_atomic_write = static_html.outline_binding._atomic_write

    def _fail_on_pub_plan(target_p, data_b):
        if target_p.name == 'publication-plan.json':
            raise PermissionError('simulated lock writing publication-plan.json')
        return orig_atomic_write(target_p, data_b)

    monkeypatch.setattr(static_html.outline_binding, '_atomic_write', _fail_on_pub_plan)
    with pytest.raises(PermissionError, match='publication-plan.json'):
        w.continue_legacy_html(rollback_deck, export_pptx=True)
    monkeypatch.setattr(static_html.outline_binding, '_atomic_write', orig_atomic_write)
    assert not (rollback_deck / 'present.html').exists()
    assert (rollback_deck / 'presentation.pptx').read_bytes() == locked_pptx_bytes
    assert not (rollback_deck / 'qa' / 'static-html.json').exists()
    assert not (rollback_deck / 'qa' / 'publication-plan.json').exists()
    assert not (rollback_deck / 'deliveries').exists()

    # Also verify rollback when presentation.pptx itself is locked on replace AFTER present.html was written!
    def _fail_on_pptx_replace(target_p, data_b):
        if target_p.name == 'presentation.pptx':
            raise PermissionError('simulated Windows lock on presentation.pptx')
        return orig_atomic_write(target_p, data_b)

    monkeypatch.setattr(static_html.outline_binding, '_atomic_write', _fail_on_pptx_replace)
    with pytest.raises(PermissionError, match='presentation.pptx'):
        w.continue_legacy_html(rollback_deck, export_pptx=True)
    monkeypatch.setattr(static_html.outline_binding, '_atomic_write', orig_atomic_write)
    assert not (rollback_deck / 'present.html').exists()
    assert (rollback_deck / 'presentation.pptx').read_bytes() == locked_pptx_bytes
    assert not (rollback_deck / 'deliveries').exists()

    # 13. Component-scoped --w/--h, .slide .card, .slide-header, and unspecified multi-page positioned extents + 4:3 image crop
    from io import BytesIO
    from PIL import Image

    edge_deck = tmp_path / 'legacy_component_css_and_shared_canvas'
    (edge_deck / 'slides').mkdir(parents=True)
    (edge_deck / 'slides' / 'slide_01.html').write_text(
        '<!DOCTYPE html><html><head><style>'
        '.card { --w: 400px; --h: 300px; width: 400px; height: 300px; background: #e2e8f0; }'
        '.slide .card { width: 400px; height: 300px; }'
        '.slide-header { width: 1600px; height: 120px; }'
        '</style></head><body>'
        '<div class="card">单卡片不应篡改画布尺寸</div>'
        '</body></html>',
        encoding='utf-8',
    )
    (edge_deck / 'slides' / 'slide_02.html').write_text(
        '<!DOCTYPE html><html><body style="margin:0;position:relative">'
        '<h1 style="position:absolute;left:80px;top:60px;width:420px;">短标题定位页</h1>'
        '</body></html>',
        encoding='utf-8',
    )
    (edge_deck / 'slides' / 'slide_03.html').write_text(
        '<!DOCTYPE html><html><body style="margin:0;position:relative">'
        '<h1 style="position:absolute;left:80px;top:60px;width:1360px;">宽标题定位页共享同一默认画布</h1>'
        '</body></html>',
        encoding='utf-8',
    )
    edge_res = w.continue_legacy_html(edge_deck, export_pptx=True)
    assert edge_res['ready_to_publish'] is True
    assert edge_res['canvas'] == {'width': 1600, 'height': 900}

    # Non-16:9 (1200x900) center-crops 2:1 image in square frame instead of stretching outer bands!
    wide_img = Image.new('RGB', (200, 100), (0, 0, 255))
    for px_x in range(50, 150):
        for px_y in range(100):
            wide_img.putpixel((px_x, px_y), (220, 38, 38))
    wide_img_path = four_three_deck / 'slides' / 'banner_2x1.png'
    wide_img.save(wide_img_path, format='PNG')
    (four_three_deck / 'slides' / 'slide_01.html').write_text(
        '<!DOCTYPE html><html><head><link rel="stylesheet" href="../base.css"></head>'
        '<body><div class="slide">'
        '<h1 style="position:absolute;left:90px;top:60px;width:800px;">4:3 方形裁切图片验证</h1>'
        '<img src="banner_2x1.png" style="position:absolute;left:90px;top:220px;width:240px;height:240px;" />'
        '</div></body></html>',
        encoding='utf-8',
    )
    ft_crop_res = w.continue_legacy_html(four_three_deck, export_pptx=True)
    assert ft_crop_res['ready_to_publish'] is True
    with zipfile.ZipFile(four_three_deck / 'presentation.pptx') as zf:
        cropped_bytes = zf.read('ppt/media/image1.png')
    with Image.open(BytesIO(cropped_bytes)) as cropped_im:
        cw_px, ch_px = cropped_im.size
        assert abs(cw_px - ch_px) <= 2, (cw_px, ch_px)
        left_edge_rgb = cropped_im.convert('RGB').getpixel((4, ch_px // 2))
        assert left_edge_rgb[0] > 180 and left_edge_rgb[2] < 80, left_edge_rgb

    # 14. Multi-heading (h1/h2/h3/h4) + styled cards preserve ALL headings in DOM order AND cover text-align:center + padding-top!
    mh_deck = tmp_path / 'legacy_multi_heading_and_cover_deck'
    (mh_deck / 'slides').mkdir(parents=True)
    (mh_deck / 'slides' / 'slide_01.html').write_text(
        '<!DOCTYPE html><html><body style="text-align:center; padding-top:300px; background:#0f172a; color:#ffffff;">'
        '<h1>2026 年度经营复盘</h1>'
        '<h2>核心增长与组织提效</h2>'
        '</body></html>',
        encoding='utf-8',
    )
    (mh_deck / 'slides' / 'slide_02.html').write_text(
        '<!DOCTYPE html><html><body>'
        '<h1>Title</h1>'
        '<h2>Subtitle</h2>'
        '<h3>Important result 99 percent</h3>'
        '<p style="background:#eeeeee; padding:12px;">Details</p>'
        '<div style="background:#dbeafe; border:1px solid #93c5fd; padding:12px;">'
        '<h4>Grouped Card Heading</h4>'
        '<p>Grouped Card Body</p>'
        '</div>'
        '</body></html>',
        encoding='utf-8',
    )
    (mh_deck / 'slides' / 'slide_03.html').write_text(
        '<!DOCTYPE html><html><body>'
        '<h1 style="background:#991b1b; color:#ffffff; padding:12px;">SINGLE_STYLED_H1_88</h1>'
        '<h2 style="background:#eeeeee; padding:8px;">SECTION_ABOVE_TABLE_88</h2>'
        '<table><tr><th>Metric</th></tr><tr><td>TABLE_CELL_88</td></tr></table>'
        '<p>AFTER_TABLE_PARA_88</p>'
        '</body></html>',
        encoding='utf-8',
    )
    for force_fb_mh in (False, True):
        monkeypatch.setattr(static_html, '_can_use_node_renderer', (lambda: False) if force_fb_mh else real_can_use_node)
        mh_res = w.continue_legacy_html(mh_deck, export_pptx=True)
        assert mh_res['ready_to_publish'] is True
        with zipfile.ZipFile(mh_deck / 'presentation.pptx') as zf:
            mh_s1 = zf.read('ppt/slides/slide1.xml').decode('utf-8')
            mh_s2 = zf.read('ppt/slides/slide2.xml').decode('utf-8')
            mh_s3 = zf.read('ppt/slides/slide3.xml').decode('utf-8')
            assert 'Important result 99 percent' in mh_s2
            assert 'Grouped Card Heading' in mh_s2 and 'Grouped Card Body' in mh_s2
            assert mh_s2.index('Subtitle') < mh_s2.index('Important result 99 percent') < mh_s2.index('Details') < mh_s2.index('Grouped Card Heading')
            assert 'EEEEEE' in mh_s2.upper() and 'DBEAFE' in mh_s2.upper()
            assert mh_s3.count('SINGLE_STYLED_H1_88') == 1
            assert mh_s3.index('SINGLE_STYLED_H1_88') < mh_s3.index('SECTION_ABOVE_TABLE_88') < mh_s3.index('TABLE_CELL_88') < mh_s3.index('AFTER_TABLE_PARA_88')
            # Cover slide preserves text-align:center (algn="ctr") and padding-top:300px (~180pt on 540pt canvas, NOT 22pt!)
            assert 'algn="ctr"' in mh_s1
            mh_s1_root = ET.fromstring(mh_s1)
            ns_a = '{http://schemas.openxmlformats.org/drawingml/2006/main}'
            s1_ys = [int(o.get('y', '0')) // 12700 for o in mh_s1_root.findall(f'.//{ns_a}off') if int(o.get('y', '0')) > 0]
            assert any(160 <= y_pt <= 200 for y_pt in s1_ys), s1_ys
