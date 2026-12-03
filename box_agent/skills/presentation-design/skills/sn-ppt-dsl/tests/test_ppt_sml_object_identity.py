"""Explicit SML identity survives native export and object reordering."""
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[6]
DSL = ROOT / "box_agent/skills/presentation-design/skills/sn-ppt-dsl/scripts/dsl.py"
PML = "http://schemas.openxmlformats.org/presentationml/2006/main"


def test_native_shapes_and_lines_keep_explicit_identity_after_source_reorder(tmp_path):
    title = ('<shape id="decision-title" type="text" topLeftX="48" topLeftY="48" width="850" height="70">'
             '<content fontSize="30"><p>Stable decision title</p></content></shape>')
    note = ('<shape id="evidence-label" type="text" topLeftX="48" topLeftY="175" width="850" height="70">'
            '<content fontSize="22"><p>Independent evidence label</p></content></shape>')
    line = ('<line id="evidence-rule" startX="48" startY="300" endX="880" endY="300">'
            '<border color="rgb(39,106,115)" width="2"/></line>')
    unnamed = ('<shape type="text" topLeftX="48" topLeftY="400" width="850" height="45">'
               '<content fontSize="18"><p>Legacy unnamed object</p></content></shape>')
    for index, objects in enumerate(((title, note, line, unnamed), (note, title, line, unnamed))):
        source = tmp_path / f"source-{index}.xml"
        source.write_text('<slide xmlns="https://www.larkoffice.com/sml/2.0"><data>'
                          + ''.join(objects) + '</data><note><content><p>Test notes</p></content></note></slide>',
                          encoding="utf-8")
        output = tmp_path / f"output-{index}.pptx"
        result = subprocess.run([sys.executable, str(DSL), "build", str(source), "--output", str(output)],
                                text=True, capture_output=True, timeout=120)
        assert result.returncode == 0, result.stderr or result.stdout
        with ZipFile(output) as package:
            slide = ET.fromstring(package.read('ppt/slides/slide1.xml'))
            names = {item.get('name') for item in slide.iter(f'{{{PML}}}cNvPr')}
            assert {'decision-title', 'evidence-label', 'evidence-rule'} <= names
            assert '/presentation/slide[1]/data[1]/shape[3]' in names
