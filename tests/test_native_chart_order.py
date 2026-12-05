"""PowerPoint must preserve the HTML category reading order without sorting data."""
import json
import xml.etree.ElementTree as ET
import zipfile

import pytest

from tests.test_pptx_html_export import EXPORT_SCRIPT_PATH, _run_node


@pytest.mark.parametrize('kind', ['bar', 'column', 'line'])
def test_native_chart_preserves_category_reading_order(tmp_path, kind):
    html = tmp_path / 'chart.html'
    pptx = tmp_path / 'chart.pptx'
    spec = json.dumps({'type': kind, 'categories': ['Top', 'Middle', 'Bottom'],
                       'series': [{'name': 'Value', 'values': [30, 20, 10]}]})
    html.write_text('''<html><head><style>html,body{margin:0}
        .slide{position:relative;width:1920px;height:1080px}
        .graphic{position:absolute;left:100px;top:100px;width:1400px;height:800px}
        </style></head><body><section class="slide">
        <div class="graphic" data-pptx-chart data-native-chart="true" data-chart-spec='''
        + "'" + spec + "'" + '></div></section></body></html>')
    result = _run_node(EXPORT_SCRIPT_PATH, str(html), str(pptx), '--out', str(tmp_path / 'previews'))
    assert result.returncode == 0, result.stdout + result.stderr
    with zipfile.ZipFile(pptx) as package:
        names = [n for n in package.namelist() if n.startswith('ppt/charts/chart') and n.endswith('.xml')]
        assert len(names) == 1
        chart = ET.fromstring(package.read(names[0]))
        assert any(n.startswith('ppt/embeddings/') and n.endswith('.xlsx') for n in package.namelist())
    ns = {'c': 'http://schemas.openxmlformats.org/drawingml/2006/chart'}
    categories = [n.text for n in chart.findall('.//c:cat//c:pt/c:v', ns)]
    values = [float(n.text) for n in chart.findall('.//c:val/c:numRef/c:numCache/c:pt/c:v', ns)]
    assert categories == ['Top', 'Middle', 'Bottom'] and values == [30, 20, 10]
    orientation = chart.find('.//c:catAx/c:scaling/c:orientation', ns)
    assert orientation is not None
    assert orientation.get('val') == ('maxMin' if kind == 'bar' else 'minMax')
    if kind == 'bar':
        # The horizontal bars must start at zero, not at the maximum value.
        assert chart.find('.//c:catAx/c:crosses', ns).get('val') == 'autoZero'
