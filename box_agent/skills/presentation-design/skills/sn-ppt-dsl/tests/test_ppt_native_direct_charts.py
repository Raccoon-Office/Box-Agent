"""Native analysis layouts bind fractional/signed data without rasterizing charts."""
import importlib.util
import json
from pathlib import Path
import xml.etree.ElementTree as ET
from copy import deepcopy
from zipfile import ZipFile

import pytest

ROOT = Path(__file__).resolve().parents[6] / "box_agent/skills/presentation-design/skills/sn-ppt-dsl"


@pytest.fixture
def recipes(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location("direct_chart_recipes", ROOT / "scripts/recipes.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def config(count=3):
    return {"mode": "direct", "input_series": count, "categories": 3,
            "max_category_chars": 10, "max_series_chars": 20, "value_range": [-100, 999]}


def test_three_series_decimal_labels_match_the_editable_chart_data(recipes):
    source = (["常态", "高温", "受限"], {"A": [1, 1.4, .7], "B": [1.2, 1.8, 2.5], "C": [.6, .9, 1]})
    result = recipes.native_template_adapter._chart_tokens(config(), source, recipes._axis, "data")
    assert result["series_2_csv"] == "1.2,1.8,2.5"
    assert result["value_2_3"] == "2.5"
    assert result["series_3"] == "C"
    assert result["category_csv"] == "常态,高温,受限"
    assert (float(result["axis_min"]), float(result["axis_max"])) == (0, 3)
    changed = (source[0], {**source[1], "B": [1.3, 1.9, 2.2]})
    refill = recipes.native_template_adapter._chart_tokens(config(), changed, recipes._axis, "data")
    assert refill["value_2_3"] == "2.2" and refill["series_2_csv"] == "1.3,1.9,2.2"


def test_single_series_keeps_negative_values_and_explicit_zero_enclosing_axis(recipes):
    data = (["一", "二", "三"], {"变化": [106, 155, -18]})
    result = recipes.native_template_adapter._chart_tokens({**config(1), "axis": [-50, 200]}, data, recipes._axis, "data")
    assert result["series_1_csv"] == "106,155,-18"
    assert result["value_1_3"] == "-18"
    assert result["axis_min"] == "-50" and result["axis_max"] == "200"


@pytest.mark.parametrize("values,axis", [([106,155,-18],[0,200]), ([106,155,-18],[-50,155])])
def test_direct_chart_rejects_axes_that_hide_values_or_cut_value_labels(recipes, values, axis):
    with pytest.raises(recipes.native_template_adapter.TemplateError, match="axis"):
        recipes.native_template_adapter._chart_tokens({**config(1), "axis": axis},
            (["一","二","三"], {"变化": values}), recipes._axis, "data")


@pytest.mark.parametrize("value", [float("inf"), float("nan"), 1000])
def test_direct_chart_rejects_nonfinite_or_out_of_range_values(recipes, value):
    with pytest.raises(recipes.native_template_adapter.TemplateError, match="finite values"):
        recipes.native_template_adapter._chart_tokens(config(1), (["一","二","三"], {"变化": [1,2,value]}), recipes._axis, "data")


def test_focus_layout_rejects_reordered_series_and_categories(recipes):
    declared={**config(),'series_order':['A','B','C'],'category_order':['常态','高温','受限']}
    adapter=recipes.native_template_adapter
    with pytest.raises(adapter.TemplateError,match='series_order'):
        adapter._chart_tokens(declared, (['常态','高温','受限'], {'A':[1,1.4,.7],'C':[.6,.9,1],'B':[1.2,1.8,2.5]}),recipes._axis,'data')
    with pytest.raises(adapter.TemplateError,match='category_order'):
        adapter._chart_tokens(declared, (['受限','高温','常态'], {'A':[.7,1.4,1],'B':[2.5,1.8,1.2],'C':[1,.9,.6]}),recipes._axis,'data')


def test_nonfinite_integer_axis_in_registered_layout_is_a_controlled_template_error(tmp_path,monkeypatch,recipes):
    adapter=recipes.native_template_adapter
    template=adapter.load('lilac-orbit.peak-analysis',{})
    schema=deepcopy(template.schema)
    schema['chart']['axis']=[0,10**400]
    (tmp_path/'layout.xml').write_bytes(template.raw)
    (tmp_path/'slots.json').write_text(json.dumps(schema),encoding='utf-8')
    (tmp_path/'manifest.json').write_text(json.dumps({'entries':[{'id':template.id,'kind':'layout',
        'status':'native_template','source_path':'layout.xml','slot_schema_path':'slots.json'}]}),encoding='utf-8')
    monkeypatch.setattr(adapter,'ROOT',tmp_path)
    with pytest.raises(adapter.TemplateError,match='finite integers'):
        adapter.load(template.id,{})


@pytest.mark.parametrize('template_id,values',[('temperature-analysis',[1.2,1.8,2.8]),('peak-analysis',[106,155,-35])])
def test_analysis_layout_expands_axis_to_keep_valid_data_labels_visible(recipes,template_id,values):
    schema=json.loads((ROOT/'assets/native-templates/lilac-orbit'/f'{template_id}.slots.json').read_text(encoding='utf-8'))['chart']
    series={'策略 B':values} if template_id=='peak-analysis' else {'A':[1,1.4,.7],'B':values,'C':[.6,.9,1]}
    result=recipes.native_template_adapter._chart_tokens(schema,(['常态','高温','受限'],series),recipes._axis,'data')
    assert float(result['axis_min'])<=min(0,*values)
    assert float(result['axis_max'])>max(values)


def test_analysis_templates_produce_editable_charts_tables_and_notes_then_refill(tmp_path, recipes):
    pages=[]
    ids={'wine-editorial.aggregate-structure','wine-editorial.threshold-example',
         'lilac-orbit.temperature-analysis','lilac-orbit.peak-analysis'}
    for family in ('wine-editorial','lilac-orbit'):
        sample=json.loads((ROOT/'assets/native-templates'/family/'sample-pages.json').read_text(encoding='utf-8'))
        for row in sample['pages']:
            if row['template_id'] in ids:
                page=deepcopy(row)
                page['page']=len(pages)+1
                page['id']=f"analysis-{page['page']}"
                pages.append(page)
    assert len(pages)==4
    path=tmp_path/'content.json'
    path.write_text(json.dumps({'version':1,'pages':pages},ensure_ascii=False),encoding='utf-8')
    assert recipes.produce(tmp_path,path)['ok']
    original={p.name:p.read_bytes() for p in (tmp_path/'slides').glob('*.xml')}
    ns={'s':'https://www.larkoffice.com/sml/2.0'}
    with ZipFile(tmp_path/'presentation.pptx') as package:
        names=package.namelist()
        assert len([n for n in names if n.startswith('ppt/charts/chart') and n.endswith('.xml')])==2
        assert len([n for n in names if n.startswith('ppt/embeddings/') and n.endswith('.xlsx')])==2
        assert len([n for n in names if n.startswith('ppt/notesSlides/notesSlide') and n.endswith('.xml')])==4
        assert b'<a:tbl>' in package.read('ppt/slides/slide4.xml')
    for i,page in enumerate(pages,1):
        source=ET.fromstring(original[f'slide_{i:02}.xml'])
        assert [p.text for p in source.findall('s:note/s:content/s:p',ns)]==page['notes']
    pages[2]['data']['series'][1]['values'][2]=2.2
    pages[2]['slots']['focus_comparison']='超出上限 0.2 °C'
    pages[2]['notes']=['替换输入后的受限B温偏2.2摄氏度。']
    path.write_text(json.dumps({'version':1,'pages':pages},ensure_ascii=False),encoding='utf-8')
    result=recipes.expand(tmp_path,path)
    assert result['semantic_review_pages']==[3]
    source=ET.parse(tmp_path/'slides/slide_03.xml')
    assert '2.2' in [p.text for p in source.findall('.//s:content/s:p',ns)]
    assert source.findall('.//s:dim2/s:chartField',ns)[1].text=='1.2,1.8,2.2'
    for number in (1,2,4):
        name=f'slide_{number:02}.xml'
        assert (tmp_path/'slides'/name).read_bytes()==original[name]
