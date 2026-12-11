"""Layout instructions must not become image search/generation requests."""
import json
import pytest
from tests.test_pptx_controlled_deck import _run, _write_outline


@pytest.mark.parametrize('layout', ['cover-hero-v1', 'cover-editorial-v1'])
def test_plain_training_cover_does_not_require_bitmap_media(tmp_path, layout):
    outline_path = tmp_path / 'outline.json'
    outline = _write_outline(outline_path, page_count=1, source_mode='user_provided')
    outline['deck_goal'] = '为新同事概括用户提供的资料'
    outline['slides'][0].update(title='培训入门', layout='cover',
        visual='封面式双栏：左栏标题与定义，右栏排列五个业务目标标签；页脚来源页码')
    outline_path.write_text(json.dumps(outline, ensure_ascii=False))
    result = _run('inspect_deck_contract.js', layout, '--outline', str(outline_path),
        '--image-mode', 'auto', '--out', str(tmp_path / 'deck.json'))
    assert result.returncode == 0, result.stdout + result.stderr
    plan = json.loads((tmp_path / 'assets/generated/manifest.json').read_text())['image_plan'][0]
    assert plan['decision'] == 'skip' and not plan['required']
    assert plan['acquire_via'] == 'none' and not plan.get('search')


def test_optional_case_slot_without_visual_subject_does_not_create_media_request(tmp_path):
    result = _run('inspect_deck_contract.js', 'cover-hero-v1', 'project-case-study-v1',
        '--title', '入职培训', '--image-mode', 'auto', '--out', str(tmp_path / 'deck.json'))
    assert result.returncode == 0, result.stdout + result.stderr
    plan = json.loads((tmp_path / 'assets/generated/manifest.json').read_text())['image_plan']
    assert all(p['decision'] == 'skip' and not p['required'] for p in plan)


def test_explicit_photo_request_is_still_planned(tmp_path):
    outline_path = tmp_path / 'outline.json'
    outline = _write_outline(outline_path, page_count=1, source_mode='user_provided')
    outline['slides'][0].update(title='对象概览', layout='cover', visual='真实咖啡产区照片与主体特写')
    outline_path.write_text(json.dumps(outline, ensure_ascii=False))
    result = _run('inspect_deck_contract.js', 'cover-hero-v1', '--outline', str(outline_path),
        '--image-mode', 'auto', '--out', str(tmp_path / 'deck.json'))
    assert result.returncode == 0, result.stdout + result.stderr
    plan = json.loads((tmp_path / 'assets/generated/manifest.json').read_text())['image_plan'][0]
    assert plan['decision'] == 'generate' and plan['required']


def test_explicit_photo_in_optional_case_slot_is_still_planned(tmp_path):
    path = tmp_path / 'outline.json'
    outline = _write_outline(path, page_count=2, source_mode='user_provided')
    outline['slides'][0].update(title='对象概览', layout='cover', visual='纯文字编辑式封面')
    outline['slides'][1].update(title='项目环境', layout='project case', visual='真实项目办公场景照片与案例说明')
    path.write_text(json.dumps(outline, ensure_ascii=False))
    result = _run('inspect_deck_contract.js', 'cover-editorial-v1', 'project-case-study-v1',
        '--outline', str(path), '--image-mode', 'auto', '--out', str(tmp_path / 'deck.json'))
    assert result.returncode == 0, result.stdout + result.stderr
    plan = json.loads((tmp_path / 'assets/generated/manifest.json').read_text())['image_plan']
    assert plan[0]['decision'] == 'skip'
    assert plan[1]['decision'] == 'generate' and plan[1]['required']


@pytest.mark.parametrize('visual', [
    '真实项目场景摄影风格的横向项目缩略图（AI 概念视觉），旁边是一句话定位',
    'AI 生成的横向项目缩略图',
    'AI-generated landscape project thumbnail',
])
def test_ai_concept_thumbnails_go_directly_to_generation_on_the_requested_pages(tmp_path, visual):
    path = tmp_path / 'outline.json'
    outline = _write_outline(path, page_count=8, source_mode='user_provided')
    outline['slides'][0].update(layout='cover', visual='纯文字封面')
    for slide in outline['slides'][1:]:
        slide.update(layout='cards', visual='纯文字编辑式卡片')
    for slide in outline['slides'][3:7]:
        slide.update(visual=visual)
    path.write_text(json.dumps(outline, ensure_ascii=False))
    layouts = ['cover-editorial-v1', 'cards-grid-v1', 'cards-grid-v1'] + ['project-case-study-v1'] * 4 + ['cards-grid-v1']
    result = _run('inspect_deck_contract.js', *layouts, '--outline', str(path),
        '--image-mode', 'auto', '--out', str(tmp_path / 'deck.json'))
    assert result.returncode == 0, result.stdout + result.stderr
    rows = json.loads((tmp_path / 'assets/generated/manifest.json').read_text())['image_plan']
    generated = [row for row in rows if row['decision'] == 'generate']
    assert [row['slide'] for row in generated] == [4, 5, 6, 7]
    assert all(row['acquire_via'] == 'ai' and not row.get('search') for row in generated)
