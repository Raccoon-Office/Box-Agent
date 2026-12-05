"""Generated decorative lettering preserves pixels; authored text stays editable."""
import xml.etree.ElementTree as ET
import zipfile

import pytest

from tests.test_pptx_html_export import _export_svg_background


@pytest.mark.parametrize('authored', [False, True])
def test_closing_ornament_does_not_reflow_native_text(tmp_path, authored):
    marker = 'data-prop-kind="text"' if authored else ''
    background = _export_svg_background(tmp_path,
        '<span class="closing-end-mark" aria-hidden="true" ' + marker +
        ' style="position:absolute;left:180px;top:180px;color:#334455;font:700 154px Arial">END</span>')
    with zipfile.ZipFile(tmp_path / 'svg.pptx') as package:
        slide = ET.fromstring(package.read('ppt/slides/slide1.xml'))
    texts = [node.text for node in slide.findall('.//{http://schemas.openxmlformats.org/drawingml/2006/main}t')]
    assert 'EDITABLE_SENTINEL' in texts
    assert ('END' in texts) is authored
    white = ((255, 255),) * 3
    captured = background.crop((180, 180, 800, 420)).getextrema()
    assert (captured == white) is authored
