"""Independent readback should help the next step without overriding tool results."""

from pathlib import Path
import runpy
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from box_agent.tools.engine.delivery_review import DeliveryReview
from box_agent.tools.engine.presentation_review import PresentationReview
from box_agent.tools.skill_loader import SkillLoader
from box_agent.tools.skill_tool import GetSkillTool


SKILLS = Path(__file__).parents[1] / "box_agent/skills"


@pytest.mark.parametrize("text", [
    "分组 39 + 42 + 19 = 100，工期两周。", "归还 21 件，剩余 79 件。", "年度 R24 单量与 1 个月前相同。",
    "W14 单量为 100，第一组 39 件、第二组 42 件，合计 81 件。", "0.1+0.2=0.3，实际 79 件由100−21推得。",
])
def test_supported_numbers_and_partial_expressions_need_no_repair(tmp_path, text):
    review = PresentationReview()
    review.source("共100件，分为 A 39、B 42、C 19。归还21件，计划工期两周。")
    outline = tmp_path / "outline.md"
    outline.write_text(text)
    assert review.check(outline) == ""


def test_slide_and_notes_readback_spans_runs_but_not_paragraphs(tmp_path):
    review = PresentationReview()
    review.source("产量 270 台，退回 43 台。")
    path = tmp_path / "report.pptx"
    with ZipFile(path, "w") as z:
        z.writestr("ppt/slides/slide1.xml", "<s><p><t>1</t></p><p><t>270 台</t></p></s>")
        z.writestr("ppt/notesSlides/notesSlide1.xml",
                   "<s><p><t>270 − </t><t>43 = 224 台，工期三周</t></p></s>")
        z.writestr("ppt/slideMasters/slideMaster1.xml", "<s><t>35台</t></s>")
        _write_slide_order(z, (1, 2, 3), notes_on=3)
    hint = review.check(path)
    assert "第3页备注" in hint and "227" in hint and "三周" in hint
    assert "第1页" not in hint and "35台" not in hint


def _write_slide_order(deck, order, *, notes_on=None):
    ids = "".join(f'<sldId id="{255+i}" r:id="s{i}"/>' for i in order)
    rels = "".join(f'<Relationship Id="s{i}" Type="urn:r/slide" Target="slides/slide{i}.xml"/>'
                   for i in sorted(order))
    deck.writestr("ppt/presentation.xml",
                  f'<presentation xmlns:r="urn:r"><sldIdLst>{ids}</sldIdLst></presentation>')
    deck.writestr("ppt/_rels/presentation.xml.rels", f"<Relationships>{rels}</Relationships>")
    for i in order:
        name = f"ppt/slides/slide{i}.xml"
        if name not in deck.namelist():
            deck.writestr(name, "<s/>")
    if notes_on:
        deck.writestr(f"ppt/slides/_rels/slide{notes_on}.xml.rels",
                      '<Relationships><Relationship Id="n" Type="urn:r/notesSlide" '
                      'Target="../notesSlides/notesSlide1.xml"/></Relationships>')


@pytest.mark.parametrize("order", [(1, 2, 3), (3, 1, 2)])
def test_presentation_uses_slide_order_and_notes_relationships(tmp_path, order):
    path = tmp_path / "ordered.pptx"
    with ZipFile(path, "w") as deck:
        deck.writestr(f"ppt/slides/slide{order[0]}.xml", "<s><p><t>99-30=60</t></p></s>")
        deck.writestr("ppt/notesSlides/notesSlide1.xml", "<s><p><t>25+11=30</t></p></s>")
        deck.writestr("ppt/notesSlides/notesSlide2.xml", "<s><p><t>10+12=21</t></p></s>")
        _write_slide_order(deck, order, notes_on=order[2])
    hint = PresentationReview().check(path)
    assert "第3页备注 25+11=36" in hint and "第1页备注" not in hint
    assert "第1页 99-30=69" in hint and "10+12" not in hint


def test_unavailable_or_unrelated_files_dont_fail_a_tool_or_read_more_materials(tmp_path):
    review = DeliveryReview()
    review.pending.add(tmp_path / "missing.html")
    deck = tmp_path / "corrupt.pptx"
    deck.write_bytes(b"invalid zip")
    review.pending.add(deck)
    review.observe(SimpleNamespace(name="read_file", arguments={"path": "output.md"}),
                   None, "发货 333 件", str(tmp_path), {str(tmp_path / "output.md")})
    assert not review.presentation.amounts
    assert "未能" in review.flush(str(tmp_path), [], {})[0]
    assert not review.pending


def test_disabled_browser_skill_never_suggests_its_script(tmp_path):
    loader = SkillLoader(sources=[(SKILLS, "builtin")])
    loader.discover_skills()
    html = tmp_path / "demo.html"
    html.write_text('<input type=range><script>requestAnimationFrame(draw)</script>')
    review = DeliveryReview()
    review.pending.add(html)
    tools = {"bash": object(), "get_skill": GetSkillTool(loader, allowed_skill_names=frozenset())}
    assert not review.flush(str(tmp_path), [], tools)


def test_motion_probe_separates_final_jumps_from_slow_capture_and_still_frames():
    findings = runpy.run_path(str(SKILLS / "browser-use/scripts/check_motion.py"))["findings"]
    record = dict(first=0, last=9, end=9, distance=720, sceneWidth=900, frames=900,
                  outside=0, maxMove=5, jump={"ms": 17})
    assert findings(record) == []
    assert "跳变" in findings(dict(record, maxMove=190))[0]
    assert "采样间隔" in findings(dict(record, maxMove=190, jump={"ms": 120}))[0]
    assert "越出" in findings(dict(record, outside=4))[0]
    assert len(findings(dict(record, distance=0, last=0))) == 2


def test_streaks_recomputed_from_unique_consecutive_source_periods(tmp_path):
    review = PresentationReview()
    review.source("完成率 Q1 70%、Q2 69%、Q3 60%、Q4 65%。")
    outline = tmp_path / "outline.md"
    outline.write_text("连续四季度低于 70%。")
    assert "最长连续3" in review.check(outline)
    outline.write_text("连续三季度低于70%。")
    assert review.check(outline) == ""
    review.source("另一区域 Q1 65%、Q2 51%、Q3 52%、Q4 69%。")
    outline.write_text("连续四季度低于70%。")
    assert review.check(outline) == ""  # Multiple source series, no confident attribution.


def test_period_check_handles_ties_and_does_not_infer_missing_months(tmp_path):
    review = PresentationReview()
    outline = tmp_path / "outline.md"
    outline.write_text("连续3个月超过80%")
    review.source("M5 88% M6 80% M8 90%")
    assert review.check(outline) == ""
    review.source("M2 88% M3 80% M4 90%")
    assert "最长连续1" in review.check(outline)


def test_motion_uses_frame_displacement_not_distance_over_the_whole_route():
    findings = runpy.run_path(str(SKILLS / "browser-use/scripts/check_motion.py"))["findings"]
    frame = dict(first=0, last=15000, end=15000, min=0, frames=1501, distance=1800,
                 sceneWidth=900, outside=0, maxMove=48, jump={"ms": 9})
    assert "跳变" in findings(frame)[0]
    assert "范围" in findings(dict(frame, maxMove=2), [0, 15])[0]
    assert findings(dict(frame, maxMove=2), [0, 15000]) == []
    invalid = dict(frame, maxMove=2, invalidTransform={"time": 500, "value": "translate(NaN 0)"})
    assert "非数值" in findings(invalid)[0]


def test_motion_guidance_requires_a_real_interactive_animation(tmp_path):
    from box_agent.schema import Message

    loader = SkillLoader(sources=[(SKILLS, "builtin")])
    loader.discover_skills()
    tools = {"bash": object(), "get_skill": GetSkillTool(loader)}
    review = DeliveryReview()
    page = tmp_path / "report.html"
    request = [Message(role="user", content="HTML 动画。时间轴可拖动。")]
    page.write_text("<input type=range>")
    review.pending.add(page)
    assert not review.flush(str(tmp_path), request, tools)

    page.write_text("<input type=range><script>requestAnimationFrame(draw)</script>")
    review.pending.add(page)
    hint, = review.flush(str(tmp_path), request, tools)
    assert "时间源" in hint and "getPointAtLength" in hint
    review.pending.add(page)
    assert not review.flush(str(tmp_path), request, tools)


def test_subtraction_in_markdown_list_still_gets_recomputed(tmp_path):
    outline = tmp_path / "outline.md"
    outline.write_text("计算依据如下。\n- 82 − 19 = 62件")
    assert "63" in PresentationReview().check(outline)


def test_bar_length_check_rejects_reversed_and_distorted_scales():
    check = runpy.run_path(str(SKILLS / "browser-use/scripts/check_motion.py"))["bar_findings"]
    assert not check([224, 56, 0], [80, 20, 0])
    assert not check([110.4, 220], [10, 20])
    assert "比例" in check([54, 90, 200], [60, 30, 10])[0]
    assert "比例" in check([300, 249, 100], [60, 30, 10])[0]
    assert check([300, 0], [10, 0, 0])
    assert check([0, 0], [35, 65])
    assert check([1, 2], [2, float("nan")])


def test_animated_bar_guidance_uses_only_supplied_values_and_enabled_tools(tmp_path):
    from box_agent.schema import Message

    loader = SkillLoader(sources=[(SKILLS, "builtin")])
    loader.discover_skills()
    request = [Message(role="user", content="制作动效短片，条形图依次显示 24%、60%、16%。")]
    review = DeliveryReview()
    html = tmp_path / "clip.html"
    html.write_text("<script>gsap.timeline({paused:true})</script>")
    enabled = {"bash": object(), "get_skill": GetSkillTool(loader)}
    disabled = {"bash": object(), "get_skill": GetSkillTool(loader, allowed_skill_names=frozenset())}
    review.pending.add(html)
    text_only = [Message(role="user", content="制作视频，文字占比 20% 和 30%。")]
    assert not review.flush(str(tmp_path), text_only, enabled)
    for tools in [disabled, {"get_skill": enabled["get_skill"]}]:
        review.pending.add(html)
        assert not review.flush(str(tmp_path), request, tools)
    review.pending.add(html)
    hint, = review.flush(str(tmp_path), request, enabled)
    assert "同一比例" in hint
    assert "check_motion.py" in hint and "--values 24 60 16" in hint
    assert "--bars" in hint and "--axis" in hint and "--tracks" in hint and html not in review.notified
    assert "随附说明" in hint and "最终导出画面" in hint
    assert "seekHyperframes" in hint and "不能证明自动播放" in hint
    wrapper = tmp_path / "wrapper.html"
    wrapper.write_text(html.read_text())
    review.pending.add(wrapper)
    assert not review.flush(str(tmp_path), request, enabled)


def test_percentage_axis_must_share_origin_and_scale_with_bars():
    check = runpy.run_path(str(SKILLS / "browser-use/scripts/check_motion.py"))["axis_findings"]
    axis = {"zero": 80, "size": 500}
    assert not check(axis, [80, 80], [125, 375], [25, 75])
    assert "零刻度" in check(axis, [110, 110], [125, 375], [25, 75])[0]
    assert "刻度不符" in check(axis, [80, 80], [100, 300], [25, 75])[0]
    assert "无法核对" in check(axis, [80], [125], [25, 75])[0]


def test_playback_distinguishes_scrolling_from_motion_and_sweeps_inputs():
    import json
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("The motion observer requires a JavaScript runtime")
    observe = runpy.run_path(str(SKILLS / "browser-use/scripts/check_motion.py"))["_OBSERVE"]
    harness = """
    const bar = {type:'range', min:'0', max:'2', step:'1', valueAsNumber:0,
                 dispatchEvent(e){if (e.type !== 'input') throw Error('expected input')}};
    let y = 300, now = 0, shift = 0, seeking = false;
    const scene = {getBoundingClientRect:()=>({x:0,y,left:0,top:y,right:800,bottom:y+300,width:800})};
    const item = {getAttribute:()=>'', closest:()=>scene, getBoundingClientRect:()=>{
      const x = 20 + bar.valueAsNumber * shift;
      return {x, y:y+10, width:20,height:20, left:x,top:y+10,right:x+20,bottom:y+30};
    }};
    globalThis.window = {addEventListener(){}, removeEventListener(){}};
    globalThis.document = {querySelector:s=>s==='bar'?bar:item};
    globalThis.requestAnimationFrame = cb=>queueMicrotask(()=>{
      now += 16;
      y = now===16 ? 300 : 180;
      if (!seeking) bar.valueAsNumber = Math.min(2, now/16-1);
      cb(now);
    });
    async function sample(step, sweep) {
      shift=step; now=0; seeking=sweep; bar.valueAsNumber=0;
      return await observe({target:'item',slider:'bar',timeout:1000,sweep});
    }
    (async()=>console.log(JSON.stringify([await sample(2,false),await sample(90,true)])))();
    """
    output = subprocess.check_output([node, "-e", "const observe=" + observe + ";\n" + harness], text=True)
    play, sweep = json.loads(output)
    assert play["maxMove"] == 2 and play["outside"] == 0
    assert sweep["sweep"] and sweep["frames"] == 3 and sweep["last"] == 2
    assert sweep["maxMove"] == 90 and len(sweep["spikes"]) == 2


@pytest.mark.parametrize("expr", [
    "(sales['when'] - offset).dt.tz_convert('America/New_York')",
    "(offset + reading).astimezone(dest)",
    "(values + pd.to_timedelta(3, unit='h')).dt.tz_convert(dest)",
    "(value + datetime.timedelta(hours=5, minutes=30)).astimezone(tz=zone)",
    "(logs.dt.tz_convert(local) + pd.Timedelta(minutes=45)).dt.date",
])
def test_time_review_locates_manual_offset_combined_with_timezone_conversion(expr):
    from box_agent.tools.engine.calculation_review import time_shift_line

    assert time_shift_line("offset = pd.Timedelta(hours=5)\nlocal = " + expr) == 2


@pytest.mark.parametrize("code", [
    "span = pd.Timedelta(hours=4)\nlocal = t.dt.tz_convert(zone)\nend = t + span",
    "local = (stamp + timedelta(days=30)).astimezone(zone)",
    "end = (t + pd.Timedelta(hours=48)).dt.tz_convert(zone)",
    "end = (t + pd.Timedelta(hours=0)).dt.tz_convert(zone)",
    "end = (t + pd.to_timedelta(48, unit='h')).dt.tz_convert(zone)",
    "offset = timedelta(hours=4)\noffset = 0\nx = (a + offset).astimezone(tz)",
    "print('t.tz_convert(zone) + timedelta(hours=5)')",
    "x = t.dt.tz_localize('UTC').dt.tz_convert(zone)",
    "(a + pd.Timedelta(hours=4)).dt.tz_convert(",
])
def test_time_review_skips_unrelated_durations_and_incomplete_cells(code):
    from box_agent.tools.engine.calculation_review import time_shift_line

    assert time_shift_line(code) is None


def test_time_review_follows_a_local_shift_variable_until_reassignment():
    from box_agent.tools.engine.calculation_review import time_shift_line

    code = "shift = timedelta(hours=-4)\nwall = source + shift\n"
    assert time_shift_line(code + "local = wall.astimezone(zone)") == 3
    assert time_shift_line(code + "wall = source\nlocal = wall.astimezone(zone)") is None


def test_dates_retain_source_spelling_without_mistaking_ratios_or_page_numbers(tmp_path):
    review = PresentationReview()
    review.source("计划 3月7日启动，11 月 18 日验收，成品 7/25 入库。")
    outline = tmp_path / "outline.md"
    outline.write_text("第 3/7 页。完成 7/25。验收 11月18日。比例 3/7。")
    assert not review.check(outline)
    outline.write_text("03/07 启动，11/18 验收。")
    hint = review.check(outline)
    assert "3月7日" in hint and "11月18日" in hint
    outline.write_text("3月7日启动，11月18日验收。")
    assert not review.check(outline)


def test_date_preference_is_advisory_and_respects_explicit_user_format(tmp_path):
    from box_agent.schema import Message

    review = DeliveryReview()
    review.presentation.source("4月19日开始。")
    deck = tmp_path / "rollout.pptx"
    with ZipFile(deck, "w") as z:
        z.writestr("ppt/slides/slide2.xml", "<s><p><t>4/</t><t>19 启动</t></p></s>")
        _write_slide_order(z, (1, 2))
    review.pending.add(deck)
    assert not review.flush(str(tmp_path), [Message(role="user", content="日期统一使用 MM/DD")], {})
    review.pending.add(deck)
    hint, = review.flush(str(tmp_path), [], {})
    assert "第2页" in hint and "4月19日" in hint


def test_chart_tracks_check_origins_extent_and_scale_independently_of_colored_bars():
    check = runpy.run_path(str(SKILLS / "browser-use/scripts/check_motion.py"))["track_findings"]
    axis = {"zero": 70, "size": 400}
    tracks = [{"zero": 70, "size": 400}, {"zero": 70, "size": 400}]
    assert check(tracks, [70, 70], [80, 320], [20, 80], axis) == []
    assert check(tracks, [70, 70], [80, 320], [20, 80], None) == []
    assert "起点" in check([{"zero": 115, "size": 400}] * 2, [70, 70], [80, 320], [20, 80], axis)[0]
    assert "长度" in check([tracks[0], {"zero": 70, "size": 320}], [70, 70], [80, 320], [20, 80], axis)[0]
    assert "选择器" in check(tracks[:1], [70, 70], [80, 320], [20, 80], None)[0]


def test_local_spike_uses_adjacent_speeds_only_for_real_playback():
    import json
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("The motion observer requires a JavaScript runtime")
    script = runpy.run_path(str(SKILLS / "browser-use/scripts/check_motion.py"))
    harness = """
    const bar = {type:'range',min:'0',max:'4',valueAsNumber:0};
    let now, x, index, frames;
    const scene = {getBoundingClientRect:()=>({x:0,y:0,left:0,top:0,right:1000,bottom:200,width:1000})};
    const item = {getAttribute:()=>'',closest:()=>scene,getBoundingClientRect:()=>({
      x,y:10,left:x,top:10,right:x+10,bottom:20,width:10,height:10
    })};
    globalThis.window = {addEventListener(){}, removeEventListener(){}};
    globalThis.document = {querySelector:s=>s==='bar'?bar:item};
    globalThis.requestAnimationFrame = cb=>queueMicrotask(()=>{
      const [dt,dx]=frames[index] || [16,0];
      x+=dx; now+=dt; bar.valueAsNumber=Math.min(4,index++);
      cb(now);
    });
    async function play(ms,step,previous=8) {
      x=30; index=0; now=0; bar.valueAsNumber=0;
      frames=[[8,0],[previous,1],[ms,step],[8,1],[8,1]];
      return await observe({target:'object',slider:'bar',timeout:1000,sweep:false});
    }
    (async()=>console.log(JSON.stringify([await play(8,18),await play(120,15),await play(8,1),
        await play(8,42,450),await play(8,42)])))();
    """
    raw = subprocess.check_output([node, "-e", "const observe=" + script["_OBSERVE"] + ";\n" + harness],
                                  text=True)
    jump, delayed, smooth, lagged, large = json.loads(raw)
    assert lagged["maxMove"] == large["maxMove"] == 42
    assert "采样间隔" in script["findings"](lagged)[0]
    assert "疑似跳变" in script["findings"](large)[0]
    assert "局部" in script["findings"](jump)[0]
    assert not script["findings"](delayed) and not script["findings"](smooth)


@pytest.mark.parametrize("action", ["abort", "commit"])
def test_finished_transaction_no_longer_scans_its_temp_file(tmp_path, action):
    from box_agent.artifact_publication import STAGING_DIRECTORY

    review = DeliveryReview()
    draft = tmp_path / STAGING_DIRECTORY / "unit" / "demo.html"
    draft.parent.mkdir(parents=True)
    draft.write_text("<input type=range><script>requestAnimationFrame(draw)</script>")

    def observe(name, arguments, raw):
        review.observe(SimpleNamespace(name=name, arguments=arguments), SimpleNamespace(raw_output=raw),
                       "", str(tmp_path), set())

    observe("publish_artifact", {"action": "begin"}, {"write_id": "draft", "staging_path": str(draft)})
    observe("publish_artifact", {"action": action, "write_id": "draft"}, {})
    observe("bash", {}, {})
    assert not review.needs_flush and not review.drafts


def test_motion_command_help_includes_track_and_axis_options():
    import subprocess
    import sys

    script = SKILLS / "browser-use/scripts/check_motion.py"
    help_text = subprocess.check_output([sys.executable, str(script), "--help"], text=True)
    assert "--tracks" in help_text and "--axis" in help_text
    assert "--stage" in help_text and "--phase START LABEL" in help_text
    assert "0% to 100%" in help_text and "0%%" not in help_text


def test_smooth_motion_still_reports_late_or_unobserved_status_changes():
    import json
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("The motion observer requires a JavaScript runtime")
    script = runpy.run_path(str(SKILLS / "browser-use/scripts/check_motion.py"))
    harness = """
    const bar = {type:'range',min:'5', max:'10', step:'0.1',valueAsNumber:5};
    const item = {getAttribute:()=>'',closest:()=>null,getBoundingClientRect:()=>({
      x:bar.valueAsNumber*10,y:0,width:10,height:10
    })};
    globalThis.window = {scrollX:0, scrollY:0, addEventListener(){}, removeEventListener(){}};
    globalThis.innerWidth = 500;
    const status = {innerText:'', getClientRects:()=>[{}]};
    globalThis.document = {querySelector:s=>s==='bar'?bar:s==='status'?status:item};
    let step, switchAt, now;
    globalThis.requestAnimationFrame=cb=>queueMicrotask(()=>{
      bar.valueAsNumber=Math.min(10,bar.valueAsNumber+step);
      status.innerText=bar.valueAsNumber < switchAt ? 'Loading' : 'Running now';
      cb(now+=10);
    });
    async function sample(change,inc) {
      now=performance.now(); step=inc; switchAt=change; bar.valueAsNumber=5;
      return await observe({target:'item',slider:'bar',stage:'status',timeout:2000,
        phases:[[5,'Loading'],[7,'Running']]});
    }
    (async()=>console.log(JSON.stringify([
      await sample(7,.1), await sample(8,.1), await sample(7,2.5)
    ])))();
    """
    output = subprocess.check_output([node, "-e", "const observe=" + script["_OBSERVE"] + ";\n" + harness],
                                     text=True)
    good, late, missing = json.loads(output)
    assert not script["findings"](good)
    assert "阶段" in script["findings"](late)[0]
    assert late["phases"][1]["mismatch"]["actual"] == "Loading"
    assert "未采到" in script["findings"](missing)[0]


@pytest.mark.parametrize(("claim", "detail", "ratio"), [
    ("七成来自渠道推广", "渠道推广\n26 人 · 52%", "70%"),
    ("四成半用于物流", "物流：30万元（30%）", "45%"),
    ("32.5%集中在制造业", "制造业 24.5％", "32.5%"),
    ("两成归因于设备老化", "设备老化占比 15%", "20%"),
])
def test_share_claims_use_the_corresponding_rate_across_text_runs(tmp_path, claim, detail, ratio):
    path = tmp_path / "summary.pptx"
    paragraphs = "".join(f"<p><t>{p}</t></p>" for p in detail.splitlines())
    with ZipFile(path, "w") as z:
        z.writestr("ppt/slides/slide4.xml", f"<s><p><t>{claim[:1]}</t><t>{claim[1:]}</t></p>{paragraphs}</s>")
        _write_slide_order(z, (1, 2, 3, 4))
    hint = PresentationReview().check(path)
    assert "第4页" in hint and ratio in hint and "分母" in hint


@pytest.mark.parametrize("content", [
    "三成来自运营组\n运营组 30%\n其他 70%",
    "六成来自直营\n非直营 40%",
    "七成用于研发\n研发 69.8%",
    "两成用于物流\n物流 25%\n物流 35%",
    "约 6成用于人力\n人力 61%",
    "超过两成来自售后\n售后 29%",
    "## 月报\n四成用于物料\n## 季报\n物料 50%",
])
def test_share_review_ignores_other_labels_pages_rounding_and_ambiguous_rates(tmp_path, content):
    outline = tmp_path / "outline.md"
    outline.write_text(content)
    assert not PresentationReview().check(outline)


@pytest.mark.parametrize(("text", "expected"), [
    ("订单完成率已连续两个月低于90%。", "末尾连续3个月"),
    ("目前连续1个月未达到90%。", "末尾连续3个月"),
    ("最长连续两个月低于90%。", "最长连续3个月"),
    ("已连续三个月低于90%。", ""),
    ("前两个月连续两个月低于90%。", ""),
    ("至少连续两个月低于90%。", ""),
    ("曾连续两个月低于90%。", ""),
])
def test_streak_review_distinguishes_current_longest_and_subset(tmp_path, text, expected):
    review = PresentationReview()
    review.source("M3 91%、M4 88%、M5 82%、M6 84%。")
    outline = tmp_path / "outline.md"
    outline.write_text(text)
    result = review.check(outline)
    if expected:
        assert expected in result
    else:
        assert result == ""


def test_current_streak_can_be_shorter_than_an_earlier_run(tmp_path):
    review = PresentationReview()
    review.source("Q1 71%、Q2 74%、Q3 69%、Q4 72%。")
    deck = tmp_path / "quarterly.pptx"
    with ZipFile(deck, "w") as z:
        z.writestr("ppt/slides/slide1.xml", "<s><p><t>最长连续两季度超过70%</t></p></s>")
        z.writestr("ppt/notesSlides/notesSlide1.xml", "<s><p><t>已连续两季度超过70%</t></p></s>")
        _write_slide_order(z, (1,), notes_on=1)
    hint = review.check(deck)
    assert "第1页备注" in hint and "末尾连续1季度" in hint and "最长连续" not in hint


@pytest.mark.parametrize(("custom", "method", "sizes"), [
    (False, "timeline.seek", [30, 70]), (True, "seekHyperframes", [60, 140]),
])
@pytest.mark.asyncio
async def test_chart_probe_reports_manual_sampling_and_uses_the_render_entry(custom, method, sizes):
    import json
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("The chart observer requires a JavaScript runtime")
    script = runpy.run_path(str(SKILLS / "browser-use/scripts/check_motion.py"))

    async def evaluate(expression, options):
        harness = """
        let paused = custom, ready = false, scale = 0;
        const timeline = {
          paused:()=>paused, pause(){paused=true;return this}, seek(){scale=1}
        };
        globalThis.window = {__timelines:{main:timeline}};
        globalThis.document = {
          fonts:{ready:Promise.resolve()},querySelectorAll:()=>[30,70].map(n=>({
            getBoundingClientRect:()=>({left:0,width:n*scale})
          }))
        };
        globalThis.requestAnimationFrame=cb=>queueMicrotask(cb);
        if (custom) {
          window.hyperframesReady=Promise.resolve().then(()=>{ready=true});
          window.seekHyperframes=async t=>{
            if(!ready || t!==args.seconds) throw Error("wrong seek");
            await Promise.resolve(); scale=2;
          };
        }
        observe(args).then(x=>console.log(JSON.stringify(x)));
        """
        setup = f"const observe={expression};const args={json.dumps(options)},custom={json.dumps(custom)};\n"
        return json.loads(subprocess.check_output([node, "-e", setup + harness], text=True))

    args = SimpleNamespace(bars="rect", at=4, axis=None, tracks=None, vertical=False, values=[30, 70])
    result = await script["observe_bars"](SimpleNamespace(evaluate=evaluate), args, [])
    assert result["lengths"] == sizes and not result["issues"]
    assert result["method"] == method and result["pausedBeforeSeek"] is custom
    assert "自动播放" in result["note"]


@pytest.mark.asyncio
async def test_unrendered_chart_fails_without_suggesting_a_change_to_the_axis():
    script = runpy.run_path(str(SKILLS / "browser-use/scripts/check_motion.py"))

    async def blank_sample(expression, options):
        return {"count": 2, "method": "timeline.seek", "lengths": [0, 0], "origins": [10, 10],
                "axis": {"zero": 40, "size": 300}}

    args = SimpleNamespace(bars="rect", at=6, axis=".scale", tracks=None, vertical=False, values=[40, 60])
    result = await script["observe_bars"](SimpleNamespace(evaluate=blank_sample), args, ["load error"])
    assert result["issues"][0] == "load error"
    assert "全为零" in " ".join(result["issues"])
    assert "偏离" not in " ".join(result["issues"])


def test_missing_element_review_requires_a_unique_page_and_an_observed_failure(tmp_path):
    page = tmp_path / "report.html"
    second = tmp_path / "animation.html"
    report = DeliveryReview()
    report.page_ids[page] = {"total", "active"}
    page.write_text("""<span id="total"></span>
<script>document.querySelector('#total'); find('unknown');</script>find('active')""")
    error = "Cannot read properties of null (reading 'style')"
    report.observe_page_error("No errors")
    assert not report.needs_flush
    report.observe_page_error(error)
    assert not report.flush(str(tmp_path), [], {})
    page.write_text("<script>document.querySelector('#active')</script>")
    report.page_ids[second] = {"other"}
    report.observe_page_error(error)
    assert not report.needs_flush
    del report.page_ids[second]
    report.observe_page_error(error)
    assert "#active" in report.flush(str(tmp_path), [], {})[0]


@pytest.mark.parametrize("expr, expected", [
    ("events.time < limit", True),
    ("events['start'] <= limit", True),
    ("events['start'] + pd.Timedelta(hours=36) <= limit", False),
    ("events.time <= limit - pd.Timedelta(hours=36)", False),
    ("events.time <= before", False),
    ("events.time < ", False),
])
def test_complete_observation_window_checks_raw_cutoff_selection_only(tmp_path, expr, expected):
    from box_agent.schema import Message

    review = DeliveryReview()
    request = Message(role="user", content="截至 2025-04-04 10:30 UTC，只有满36小时的记录进分母。")
    code = f"limit = pd.Timestamp('2025-04-04 10:30',tz='UTC')\nkept = events[{expr}]"
    call = SimpleNamespace(name="execute_code", arguments={"code": code})
    review.observe(call, SimpleNamespace(raw_output={}), "", str(tmp_path), set())
    assert not review.flush(str(tmp_path), [Message(role="user", content="求截止日前的订单数")], {})
    review.observe(call, SimpleNamespace(raw_output={}), "", str(tmp_path), set())
    hints = review.flush(str(tmp_path), [request], {})
    assert bool(hints) is expected
    if expected:
        assert "第2行" in hints[0] and "36小时" in hints[0] and "起点" in hints[0]
    review.observe(call, SimpleNamespace(raw_output={}), "", str(tmp_path), set())
    assert not review.flush(str(tmp_path), [request], {})


@pytest.mark.parametrize("body, expected", [
    ("    fee = sum(items)\n    if fee == 0:\n        return 0", True),
    ("    total = 0\n    for x in items:\n        total += x\n    if not total:\n        return 0", True),
    ("    if not items:\n        return 0\n    return sum(items)", False),
    ("    if len(items) == 0:\n        return 0", False),
    ("    count = 0\n    for x in items:\n        count += 1\n    if count == 0:\n        return 0", False),
    ("    x = sum(items)\n    x = 2\n    if x == 0:\n        return 0", False),
])
def test_empty_input_is_not_inferred_from_an_aggregate(tmp_path, body, expected):
    from box_agent.schema import Message

    review = DeliveryReview()
    path = tmp_path / "compute.py"
    path.write_text("def compute(items):\n" + body)
    result = SimpleNamespace(raw_output={"path": str(path), "transaction_state": "committed"})
    call = SimpleNamespace(name="write_file", arguments={"path": path.name})
    review.observe(call, result, "", str(tmp_path), set())
    assert not review.flush(str(tmp_path), [Message(role="user", content="合计为零时返回0")], {})
    review.observe(call, result, "", str(tmp_path), set())
    hints = review.flush(str(tmp_path), [Message(role="user", content="空列表免收服务费，其他情况按规则收取")], {})
    assert bool(hints) is expected
    if expected:
        assert "非空" in hints[0] and "合计" in hints[0]
