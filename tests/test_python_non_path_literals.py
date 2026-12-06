"""Python literals that cannot be file paths do not trigger workspace checks."""
import sys

import pytest

from box_agent.tools.bash_tool import BashTool, _path_requires_write_permission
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



@pytest.mark.parametrize("cmd", [
    command(XPATH),
    command(OOXML),
    command("# 中文注释\n" + OOXML),
    '"$BOX_AGENT_PYTHON" -c "import zipfile; zipfile.ZipFile(\'a.zip\', \'w\').writestr(\'x\', \'<O PartName=/ppt/a.xml/>\')"',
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
    ("import os\nprint(open(os.getenv('PREFIX', '') + '/outside/secret.txt').read())", "/outside/secret.txt"),
    ("import os\nprint(open(os.environ['X'] + '/outside/secret.txt').read())", "/outside/secret.txt"),
    ("import subprocess\ncmd = '< /dev/null cat /outside/secret.txt'\nsubprocess.run(cmd, shell=True)",
     "/outside/secret.txt"),
    ("from subprocess import run as r\ncmd = '<x; cat /outside/secret.txt'\nr(cmd, shell=True)", "/outside/secret.txt"),
    ("import os\ncmd = '<x; cat /outside/secret.txt'\nos.system(cmd)", "/outside/secret.txt"),
    ("cmd = '<x; cat /outside/secret.txt'\nexec(compile(cmd, 'x', 'exec'))", "/outside/secret.txt"),
    ("import fsspec\nprint(fsspec.filesystem('file').find('/outside'))", "/outside"),
    ("import os\nprint(open(os.path.join(os.getcwd(), '/etc/passwd')).read())", "/etc/passwd"),
    ("print(open('/etc/passwd').find('//x'))", "/etc/passwd"),
    # Review: markup and XPath literals that do not reach a document write or
    # an XML library unchanged stay visible.
    ("x = f'<{\"/etc/passwd\"}'; print(open(x[1:]).read())", "/etc/passwd"),
    ("import os\nos.__dict__['sys'+'tem']('< /dev/null cat /etc/passwd')", "/etc/passwd"),
    ("from types import SimpleNamespace\nprint(SimpleNamespace(xpath=open).xpath('/etc/passwd').read())",
     "/etc/passwd"),
    ("from lxml import etree\nfrom types import SimpleNamespace\n"
     "SimpleNamespace(xpath=open).xpath('/etc/evil.txt', 'w').write('x')", "/etc/evil.txt"),
    ("from lxml import etree\nclass E:\n    xpath = open\nprint(E().xpath('/etc/passwd').read())", "/etc/passwd"),
    ("from lxml import etree\nx = object()\nsetattr(x, 'xpath', open)\nx.xpath('/etc/passwd')", "/etc/passwd"),
    ("print(open('/outside/a.txt').xpath('/etc/passwd'))", "/etc/passwd"),
    ("import os\nfrom types import SimpleNamespace\n"
     "SimpleNamespace(write=os.__dict__['sys'+'tem']).write('< /dev/null cat /etc/passwd')", "/etc/passwd"),
    ("from types import SimpleNamespace\nw = SimpleNamespace(write=print)\n"
     "cmd = '<a href=\"/etc/passwd\">'\nprint(open(cmd[9:20]).read())\nw.write(cmd)", "/etc/passwd"),
    ("cmd = '<a href=\"/etc/passwd\">'\nprint(open(cmd.split('\"')[1]).read())", "/etc/passwd"),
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


def test_shell_escaped_spaces_inside_the_workspace_are_not_an_escape(tmp_path):
    workspace = tmp_path / "My Workspace"
    escaped = str(workspace).replace(" ", "\\ ")
    assert detect_scope_escape(f"cat {escaped}/file.txt", workspace_dir=str(workspace)) is None
    outside = str(tmp_path / "My Other").replace(" ", "\\ ")
    assert detect_scope_escape(f"cat {outside}/file.txt", workspace_dir=str(workspace)) is not None



@pytest.mark.parametrize("cmd", [
    "echo secret > /Users/other/My\\ Docs/secret.txt",
    "echo secret >> /Users/other/My\\ Docs/secret.txt",
    'echo secret > "/Users/other/My Docs/secret.txt"',
])
def test_redirect_to_an_escaped_space_path_is_a_write(cmd):
    path = "/Users/other/My Docs/secret.txt"
    assert extract_absolute_paths(cmd) == [path]
    assert _path_requires_write_permission(cmd, path)

@pytest.mark.asyncio
async def test_redirect_to_an_escaped_space_path_needs_write_permission(tmp_path):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    readable = tmp_path / 'Application Support' / 'skills'
    readable.mkdir(parents=True)
    target = readable / 'SKILL.md'
    target.write_text('original')
    # Bundled skills are readable but never writable (macOS: Application Support).
    engine = PermissionEngine(CapabilityPolicy(filesystem_scope='session_workspace',
        session_workspace_root=str(workspace), builtin_skills_dir=readable),
        workspace, grant_store=GrantStore())
    tool = BashTool(workspace_dir=str(workspace), permission_engine=engine, non_interactive=True,
        builtin_skills_dir=readable)
    escaped = str(target).replace(' ', '\\ ')
    assert (await tool.execute(command=f'cat {escaped}')).success
    denied = await tool.execute(command=f'echo hacked > {escaped}')
    assert not denied.success
    assert target.read_text() == 'original'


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


@pytest.mark.parametrize("cmd, path", [
    ("cat <<'EOF' | python3\nprint(open('/outside/secret.txt').read())\nEOF", "/outside/secret.txt"),
    ("python3 - <<'PY'\nprint(open('/outside/secret.txt').read())\nPY", "/outside/secret.txt"),
    ("cat > a.txt <<'A' && python3 - <<'B'\n/data/only\nA\nprint(open('/outside/secret.txt').read())\nB",
     "/outside/secret.txt"),
    ("tee <<'EOF'\n/outside/secret.txt\nEOF", "/outside/secret.txt"),
])
def test_heredocs_that_are_run_or_printed_stay_visible(cmd, path):
    assert path in extract_absolute_paths(cmd)


@pytest.mark.parametrize("cmd", [
    "cat > solver.js <<'EOF'\nconst out = '/solver/result.json';\nEOF",
    "tee notes.md > notes-copy.md <<'EOF'\nSee /etc/hosts\nEOF",
])
def test_heredocs_written_to_a_file_are_data(cmd):
    assert extract_absolute_paths(cmd) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [
    "import os\nprint(open(os.getenv('PREFIX', '') + {secret!r}).read())",
    "import subprocess\ncmd = '< /dev/null cat ' + {secret!r}\nsubprocess.run(cmd, shell=True, check=True)",
])
async def test_outside_reads_reported_by_review_are_denied(tmp_path, code):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    secret = tmp_path / 'outside.txt'
    secret.write_text('OUTSIDE_MUST_NOT_BE_READ')
    engine = PermissionEngine(CapabilityPolicy(filesystem_scope='session_workspace',
        session_workspace_root=str(workspace)), workspace, grant_store=GrantStore())
    tool = BashTool(workspace_dir=str(workspace), permission_engine=engine, non_interactive=True,
        runtime_env={"BOX_AGENT_PYTHON": sys.executable})
    result = await tool.execute(command=command(code.format(secret=str(secret))))
    assert not result.success
    assert 'OUTSIDE_MUST_NOT_BE_READ' not in result.stdout
