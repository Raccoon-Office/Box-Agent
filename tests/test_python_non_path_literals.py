"""Python literals that cannot be file paths do not trigger workspace checks."""
import sys

import pytest

from box_agent.tools.bash_tool import BashTool
from box_agent.tools.permissions import CapabilityPolicy, GrantStore, PermissionEngine, extract_absolute_paths
from box_agent.tools.safety import detect_scope_escape

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX Python command payloads")


def command(code):
    return "\"$BOX_AGENT_PYTHON\" - <<'PY'\n" + code + "\nPY\n"


XPATH = """from docx import Document
d = Document('report.docx')
breaks = d.element.xpath('//w:br[@w:type="page"]')
assert len(d.element.findall('.//w:p', {'w': 'x'})) and len(breaks) == 1
"""

OOXML = """import zipfile
with zipfile.ZipFile('deck.pptx', 'w') as z:
    z.writestr('[Content_Types].xml', '<Override PartName="/ppt/slides/slide1.xml"/>')
    ct = [f'<Override PartName="/ppt/slides/slide{i}.xml"/>' for i in range(3)]
    z.writestr('ppt/_rels/presentation.xml.rels', '\\n'.join(ct))
"""

ENV_SUFFIX = """import os
p = os.environ['BOX_AGENT_SCRATCH_DIR'] + '/pdf/sales_analysis.pdf'
q = str(os.getcwd()) + '/out/' + 'chart.png'
r = os.environ.get('BOX_AGENT_SCRATCH_DIR', '.') + '/x.txt'
"""


@pytest.mark.parametrize("cmd", [
    command(XPATH),
    command(OOXML),
    command(ENV_SUFFIX),
    command("# 中文注释\n" + OOXML),
    '"$BOX_AGENT_PYTHON" -c "import os; p = os.environ[\'X\'] + \'/pdf/a.pdf\'; print(p)"',
    'python3 -c "from lxml import etree; print(etree.parse(\'a.xml\').xpath(\'//w:t\'))"',
])
def test_non_path_literals_are_not_extracted(tmp_path, cmd):
    assert extract_absolute_paths(cmd) == []
    assert detect_scope_escape(cmd, workspace_dir=str(tmp_path)) is None


@pytest.mark.parametrize("code, path", [
    (OOXML + "print(open('/etc/passwd').read())", "/etc/passwd"),
    (XPATH + "print(open('//etc/passwd').read())", "//etc/passwd"),
    ("x = f'<a>{open(\"/etc/passwd\").read()}</a>'", "/etc/passwd"),
    ("import subprocess\nsubprocess.run('<x>; cat /etc/passwd', shell=True)", "/etc/passwd"),
    ("import os\nos.system(f'<x>; cat /etc/passwd')", "/etc/passwd"),
    ("base = ''\nprint(open(base + '/etc/passwd').read())", "/etc/passwd"),
    ("import os\nos = fake\nprint(open(os.environ['X'] + '/etc/passwd').read())", "/etc/passwd"),
    ("import json as os\nprint(open(os.getcwd() + '/etc/passwd').read())", "/etc/passwd"),
    ("os = fake\nprint(open(os.getenv('X') + '/etc/passwd').read())", "/etc/passwd"),
    ("import os\nprint(open(os.path.join(os.getcwd(), '/etc/passwd')).read())", "/etc/passwd"),
    ("print(open('/etc/passwd').find('//x'))", "/etc/passwd"),
])
def test_real_paths_beside_non_path_literals_stay_visible(code, path):
    assert path in extract_absolute_paths(command(code))


@pytest.mark.parametrize("cmd, path", [
    ("/Users/me/Library/Application\\ Support/rt/bin/soffice --headless a.docx",
     "/Users/me/Library/Application Support/rt/bin/soffice"),
    ("cat /Users/other/My\\ Docs/secret.txt", "/Users/other/My Docs/secret.txt"),
])
def test_shell_escaped_spaces_keep_the_whole_path(cmd, path):
    assert extract_absolute_paths(cmd) == [path]


@pytest.mark.asyncio
async def test_ooxml_build_runs_while_outside_read_is_denied(tmp_path):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    secret = tmp_path / 'outside.txt'
    secret.write_text('OUTSIDE_MUST_NOT_BE_READ')
    engine = PermissionEngine(CapabilityPolicy(filesystem_scope='session_workspace',
        session_workspace_root=str(workspace)), workspace, grant_store=GrantStore())
    tool = BashTool(workspace_dir=str(workspace), permission_engine=engine, non_interactive=True,
        runtime_env={"BOX_AGENT_PYTHON": sys.executable})
    denied = await tool.execute(command=command(OOXML + 'print(open(' + repr(str(secret)) + ').read())'))
    assert not denied.success
    assert 'OUTSIDE_MUST_NOT_BE_READ' not in denied.stdout
    result = await tool.execute(command=command(OOXML + 'print("OOXML_OK")'))
    assert result.success, result.error
    assert 'OOXML_OK' in result.stdout
    assert (workspace / 'deck.pptx').is_file()
