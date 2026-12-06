"""PDF dictionary keys do not authorize real filesystem access."""
import shlex
import sys

import pytest

from box_agent.tools.bash_tool import BashTool
from box_agent.tools.permissions import CapabilityPolicy, GrantStore, PermissionEngine, extract_absolute_paths
from box_agent.tools.safety import detect_scope_escape

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX Python command payloads")

CODE = """import pypdf
r=pypdf.PdfReader("input.pdf")
fonts=set()
for page in r.pages:
    resources=page.get("/Resources", {})
    for key, value in (resources.get("/Font", {}) or {}).items():
        try: fonts.add(str(value.get_object().get("/BaseFont")))
        except Exception: pass
print(fonts)
"""


def command(code, inline=False):
    return "python3 -c " + shlex.quote(code) if inline else "python3 - <<'CODE'\n" + code + "\nCODE\n"


@pytest.mark.parametrize("inline", [False, True])
def test_pdf_dictionary_names_are_not_absolute_file_paths(tmp_path, inline):
    cmd = command(CODE, inline)
    assert extract_absolute_paths(cmd) == []
    assert detect_scope_escape(cmd, workspace_dir=str(tmp_path)) is None


@pytest.mark.parametrize("suffix", [
    'print(open("/Resources").read())',
    'open("/outside/written.txt", "w").write("x")',
    'from pathlib import Path; print(Path("/outside/private.txt").read_text())',
])
def test_real_file_access_is_preserved_beside_pdf_keys(tmp_path, suffix):
    cmd = command(CODE + "\n" + suffix)
    assert extract_absolute_paths(cmd)
    assert detect_scope_escape("cat /dev/null\n" + cmd, workspace_dir=str(tmp_path)) is not None


@pytest.mark.parametrize("cmd", [
    'cat /Resources',
    command('import fsspec; fs=fsspec.FSMap("/", None); print(fs.get("/Resources"))', True),
    command('import pypdf; p=unknown_mapping; print(p.get("/Resources"))'),
    command('import pypdf; p=pypdf.PdfReader("input.pdf").pages[0]; p=unknown_mapping; print(p.get("/Resources"))'),
    command('import pypdf; pypdf.PdfReader=other; print(pypdf.PdfReader("x").pages[0].get("/Resources"))'),
    command('import pypdf; exec("pass"); print(pypdf.PdfReader("x").pages[0].get("/Resources"))'),
    'python3 - <<CODE\n' + CODE + '\nCODE\n',
    'python3 script.py <<\'CODE\'\n' + CODE + '\nCODE\n',
    command('import pypdf\nsyntax ???\nprint("/Resources")'),
])
def test_unknown_or_dynamic_programs_keep_conservative_checks(cmd):
    assert "/Resources" in extract_absolute_paths(cmd)


def test_known_host_python_variable_and_chinese_offsets(tmp_path):
    cmd = command('# 中文注释\n' + CODE).replace('python3 -', '"$BOX_AGENT_PYTHON" -', 1)
    assert extract_absolute_paths(cmd) == []
    assert detect_scope_escape(cmd, workspace_dir=str(tmp_path)) is None


@pytest.mark.asyncio
async def test_real_pdf_readback_recovers_after_outside_read_is_denied(tmp_path):
    from pypdf import PdfWriter
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    with (workspace / 'input.pdf').open('wb') as stream:
        writer.write(stream)
    secret = tmp_path / 'outside.txt'
    secret.write_text('OUTSIDE_MUST_NOT_BE_READ')
    engine = PermissionEngine(CapabilityPolicy(filesystem_scope='session_workspace',
        session_workspace_root=str(workspace)), workspace, grant_store=GrantStore())
    tool = BashTool(workspace_dir=str(workspace), permission_engine=engine, non_interactive=True,
        runtime_env={"BOX_AGENT_PYTHON": sys.executable})
    denied = await tool.execute(command=command(CODE + '\nprint(open(' + repr(str(secret)) + ').read())').replace('python3 -', '"$BOX_AGENT_PYTHON" -', 1))
    assert not denied.success
    assert 'OUTSIDE_MUST_NOT_BE_READ' not in denied.stdout
    result = await tool.execute(command=command(CODE + '\nprint("PDF_KEYS_OK")').replace('python3 -', '"$BOX_AGENT_PYTHON" -', 1))
    assert result.success, result.error
    assert 'PDF_KEYS_OK' in result.stdout
    assert secret.read_text() == 'OUTSIDE_MUST_NOT_BE_READ'


def test_pdf_import_alias_and_direct_page_key_are_supported():
    code = 'from pypdf import PdfReader as Reader; r=Reader("input.pdf"); print(r.pages[0]["/Resources"])'
    assert extract_absolute_paths(command(code, True)) == []


def test_reader_filename_named_resources_is_still_a_real_path():
    code = 'from pypdf import PdfReader; r=PdfReader("/Resources"); print(r.pages[0].get("/Font"))'
    assert '/Resources' in extract_absolute_paths(command(code, True))


@pytest.mark.parametrize('middle', [
    'mutate(reader=r)',
    'mutate([r])',
    'r.flattened_pages.append(other_mapping)',
    'if condition:\n    r=other_reader',
])
def test_unknown_mutations_and_branch_bindings_are_not_trusted(middle):
    code = 'import pypdf\nr=pypdf.PdfReader("input.pdf")\n' + middle + '\nprint(r.pages[0].get("/Resources"))'
    assert '/Resources' in extract_absolute_paths(command(code))


def test_data_heredoc_does_not_hide_later_python_file_access(tmp_path):
    cmd = (
        "cat > notes.txt <<'DATA'\n/Resources\nDATA\n"
        + command('print(open("/outside/secret.txt").read())')
    )
    paths = extract_absolute_paths(cmd)
    assert "/Resources" not in paths
    assert "/outside/secret.txt" in paths
    assert detect_scope_escape("cat /dev/null\n" + cmd, workspace_dir=str(tmp_path)) is not None


def test_expanding_file_heredoc_keeps_substitution_file_access_visible(tmp_path):
    cmd = "cat > notes.txt <<EOF\n$(cat /outside/secret.txt)\nEOF\n"
    assert "/outside/secret.txt" in extract_absolute_paths(cmd)
    assert detect_scope_escape("cat /dev/null\n" + cmd, workspace_dir=str(tmp_path)) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["python-after-data", "substitution", "process-substitution"])
async def test_heredoc_file_access_is_rejected_before_any_command_runs(tmp_path, form):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    secret = tmp_path / "outside.txt"
    secret.write_text("OUTSIDE_MUST_NOT_BE_READ")
    quoted = shlex.quote(str(secret))
    commands = {
        "python-after-data": "cat > notes.txt <<'DATA'\n/Resources\nDATA\n"
            + command(f"print(open({str(secret)!r}).read())"),
        "substitution": f"cat > notes.txt <<EOF\n$(cat {quoted})\nEOF\n",
        "process-substitution": f"cat > >(bash) <<'EOF'\ncat {quoted}\nEOF\n",
    }
    engine = PermissionEngine(CapabilityPolicy(session_workspace_root=str(workspace)), workspace)
    tool = BashTool(workspace_dir=str(workspace), permission_engine=engine, non_interactive=True)

    result = await tool.execute(command="printf ran > executed.txt; " + commands[form])

    assert not result.success
    assert "Access denied:" in result.error
    assert "OUTSIDE_MUST_NOT_BE_READ" not in result.stdout
    assert not (workspace / "executed.txt").exists()
    assert not (workspace / "notes.txt").exists()
    assert secret.read_text() == "OUTSIDE_MUST_NOT_BE_READ"
