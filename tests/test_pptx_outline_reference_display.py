"""Page citations are not quantitative claims; timelines are structured displays."""
import base64
import json
import os
import subprocess

import pytest

from tests.test_pptx_controlled_deck import _write_outline, NODE, SCRIPTS_DIR

pytestmark = pytest.mark.skipif(NODE is None, reason="Node.js is required for outline validation")
SCRIPT = SCRIPTS_DIR / "validate_outline.js"


@pytest.mark.parametrize(('prompt_text', 'page_count', 'accepted'), [
    ('', 1, True),
    ('', 2, True),
    ('第1页：服务对象。第2页：办理流程。请保留原顺序。', 2, True),
    ('制作不超过10页的PPT', 8, True),
    ('制作不超过10页的PPT', 11, False),
    ('制作至少5页的PPT', 6, True),
    ('制作至少5页的PPT', 4, False),
    ('最多十页', 9, True),
    ('不超过2页', 1, True),
    ('不超过2页', 2, True),
    ('不超过2页', 3, False),
    ('资料原文共120页，请提炼成一份汇报PPT。', 8, True),
    ('资料原文共一百二十页，请提炼成一份汇报PPT。', 8, True),
    ('资料原文共一千零五页，请提炼成一份汇报PPT。', 8, True),
    ('资料原文共一万二十页，请提炼成一份汇报PPT。', 8, True),
    ('资料原文共一百二十至一百三十页，请提炼成一份汇报PPT。', 8, True),
    ('制作二十页PPT', 20, True),
    ('制作二十页PPT', 19, False),
    ('Make at most 10 slides', 8, True),
    ('Make at least 5 slides', 6, True),
    ('至少5页，不超过10页', 11, False),
    ('制作5页PPT', 5, True),
    ('制作5页PPT', 4, False),
    ('制作5-10页PPT', 8, True),
    ('制作5-10页PPT', 11, False),
    ('制作30-50页PPT', 41, False),
    ('制作50页PPT', 50, False),
])
def test_outline_honors_page_bounds_without_padding_short_material(
    tmp_path, prompt_text, page_count, accepted,
):
    path = tmp_path / 'outline.json'
    _write_outline(path, page_count=page_count, source_mode='user_provided')
    env = {**os.environ, 'BOX_AGENT_SOURCE_TEXT_B64': base64.b64encode(prompt_text.encode()).decode()}
    result = subprocess.run([NODE, str(SCRIPT), str(path)], env=env, capture_output=True, text=True)
    report = json.loads(result.stdout)
    assert report['ok'] is accepted, result.stdout + result.stderr
    assert result.returncode == (0 if accepted else 1)


@pytest.mark.parametrize(('page_count', 'options', 'message'), [
    (2, ['--min-slides', '3'], 'expected at least 3'),
    (41, ['--max-slides', '50'], 'expected at most 40'),
])
def test_explicit_options_preserve_minimum_and_global_capacity(tmp_path, page_count, options, message):
    path = tmp_path / 'outline.json'
    _write_outline(path, page_count=page_count, source_mode='user_provided')
    result = subprocess.run(
        [NODE, str(SCRIPT), str(path), *options],
        env={**os.environ, 'BOX_AGENT_SOURCE_TEXT_B64': ''}, capture_output=True, text=True,
    )
    assert result.returncode == 1
    assert message in result.stdout


@pytest.mark.parametrize('visual', ['横向时间轴', '渠道变迁时间线'])
def test_history_can_use_a_timeline_without_being_rewritten_as_a_chart(tmp_path, visual):
    path = tmp_path / 'outline.json'
    outline = _write_outline(path, page_count=3, source_mode='user_provided')
    outline['slides'][1].update(title='市场内容渠道史', message='传播渠道伴随媒介演进。',
        bullets=['1996 年出现术语', '1998 年设置岗位', '1999 年给出定义'],
        visual=visual, layout='时间线', evidence=[])
    path.write_text(json.dumps(outline, ensure_ascii=False))
    result = subprocess.run([NODE, str(SCRIPT), str(path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize('citation', ['PDF 第1–3、5页', 'PDF 第2-4页', 'PDF 第1、3、5页', 'pages 1–3, 5'])
@pytest.mark.parametrize('real_values', [False, True])
def test_page_ranges_do_not_create_metrics_but_real_values_still_require_display(tmp_path, citation, real_values):
    path = tmp_path / 'outline.json'
    outline = _write_outline(path, page_count=3, source_mode='user_provided')
    outline['slides'][1].update(title='ROI 工作复盘', message='按目标决定如何度量。',
        bullets=(['上期收入 500 万元', '本期收入 800 万元'] if real_values else ['识别客户需求', '保持供给节奏'])
            + ['来源：' + citation], visual='三条行动原则与摘要卡', layout='摘要', evidence=[])
    path.write_text(json.dumps(outline, ensure_ascii=False))
    result = subprocess.run([NODE, str(SCRIPT), str(path)], capture_output=True, text=True)
    report = json.loads(result.stdout)
    flagged = any('appears data-heavy but visual does not name' in issue for issue in report['issues'])
    assert flagged is real_values
    assert result.returncode == (1 if real_values else 0), result.stdout + result.stderr
