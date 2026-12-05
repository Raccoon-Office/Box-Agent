"""Page citations are not quantitative claims; timelines are structured displays."""
import json
import subprocess

import pytest

from tests.test_pptx_controlled_deck import _write_outline, NODE, SCRIPTS_DIR

pytestmark = pytest.mark.skipif(NODE is None, reason="Node.js is required for outline validation")
SCRIPT = SCRIPTS_DIR / "validate_outline.js"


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
