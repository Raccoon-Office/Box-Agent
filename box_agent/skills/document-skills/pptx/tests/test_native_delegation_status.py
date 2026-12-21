"""Read-only delegation evidence must belong to this exact pending invocation."""

import copy
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest


SKILL = Path(__file__).resolve().parents[1]
SCRIPT = SKILL / "scripts" / "native_delegation_status.js"
NODE = os.environ.get("BOX_AGENT_NODE") or shutil.which("node")


def tool(name):
    return {
        "name": name,
        "description": "Public tool metadata",
        "input_schema": {"type": "object", "properties": {}},
    }


@pytest.fixture
def case(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    home = tmp_path / "runtime"
    (home / "sessions").mkdir(parents=True)
    marker = str(uuid.uuid4())
    now = int(time.time() * 1000)
    session_id = "test-" + str(uuid.uuid4())
    records = [
        {"type": "session", "version": 1, "id": session_id,
         "cwd": str(workspace), "createdAt": now},
        {"type": "turn/start", "seq": 1, "time": now, "data": {"turn": 1}},
        {"type": "step/start", "seq": 2, "time": now, "data": {"turn": 1, "step": 1}},
        {"type": "request/header", "seq": 3, "time": now, "data": {
            "turn": 1, "step": 1, "header": {
                "system": "PRIVATE_SYSTEM_MUST_NOT_APPEAR",
                "tools": [tool("bash"), tool("sub_agent")],
            },
        }},
        {"type": "assistant/message", "seq": 4, "time": now, "data": {
            "message": {"content": "PRIVATE_MESSAGE_MUST_NOT_APPEAR"},
        }},
        {"type": "tool/call", "seq": 5, "time": now, "data": {
            "turn": 1, "step": 1, "callId": "call-current", "name": "bash",
            "arguments": {"command": f'"$BOX_AGENT_NODE" "{SCRIPT}" --invocation {marker}'},
        }},
    ]
    return {"workspace": workspace, "home": home, "marker": marker, "records": records}


def save(case, records=None, suffix=""):
    records = copy.deepcopy(records if records is not None else case["records"])
    session_id = records[0]["id"]
    directory = case["home"] / "sessions" / hashlib.sha256(session_id.encode()).hexdigest()
    directory.mkdir(exist_ok=True)
    file = directory / "session.jsonl"
    file.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in records) + suffix)
    return file


def run(case, marker=None, *, script=SCRIPT, node_platform=None):
    if not NODE:
        pytest.skip("Node.js is required")
    env = {**os.environ, "BOX_AGENT_HOME": str(case["home"]),
           "BOX_AGENT_WORKSPACE_DIR": str(case["workspace"])}
    arguments = [str(NODE), str(script), "--invocation", marker or case["marker"]]
    if node_platform is not None:
        arguments = [str(NODE), "-e", (
            "Object.defineProperty(process, 'platform', {value: process.argv[1]});"
            "console.log(JSON.stringify(require(process.argv[2]).inspect(process.argv[3])));"
        ), node_platform, str(script), marker or case["marker"]]
    result = subprocess.run(
        arguments,
        cwd=case["workspace"], env=env, capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert not result.stderr
    assert "PRIVATE_SYSTEM" not in result.stdout
    assert "PRIVATE_MESSAGE" not in result.stdout
    return json.loads(result.stdout)


@pytest.fixture
def quoted_case(case):
    from box_agent.tools.skill_loader import SkillLoader

    root = case["workspace"].parent
    workspace = root / "task O'Brien $HOME `literal`"
    case["workspace"].rename(workspace)
    case["workspace"] = workspace.resolve()
    case["records"][0]["cwd"] = str(case["workspace"])
    skill = root / "skill O'Brien $HOME `literal`"
    script = skill / "scripts" / SCRIPT.name
    script.parent.mkdir(parents=True)
    shutil.copyfile(SCRIPT, script)
    case["script"] = script.resolve()
    case["commands"], case["script_tokens"], case["interpreters"] = {}, {}, {}
    loader = SkillLoader(root)
    for shell, interpreter in (("posix", '"$BOX_AGENT_NODE"'), ("powershell", '"$env:BOX_AGENT_NODE"')):
        command = loader._process_skill_paths(
            f'{interpreter} scripts/{SCRIPT.name} --invocation {case["marker"]}', skill,
        )
        case["interpreters"][shell] = interpreter
        case["script_tokens"][shell] = command.removeprefix(interpreter + " ").removesuffix(
            f' --invocation {case["marker"]}',
        )
        case["commands"][shell] = ("& " if shell == "powershell" else "") + command
    cwd = str(case["workspace"])
    case["cwd_tokens"] = {"posix": shlex.quote(cwd), "powershell": "'" + cwd.replace("'", "''") + "'"}
    return case


@pytest.mark.parametrize("node_platform", ["darwin", "win32"])
@pytest.mark.parametrize("shell", ["posix", "powershell"])
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("directory_prefix", [False, True])
def test_loaded_status_binds_in_each_shell_on_each_node_platform(
    quoted_case, node_platform, shell, native, directory_prefix,
):
    case = quoted_case
    if not native:
        case["records"][3]["data"]["header"]["tools"] = [tool("bash")]
    command = case["commands"][shell]
    if directory_prefix:
        cwd = case["cwd_tokens"][shell]
        command = (f"cd {cwd} && " if shell == "posix"
                   else f"Set-Location -LiteralPath {cwd} -ErrorAction Stop; ") + command
    case["records"][-1]["data"]["arguments"]["command"] = command
    file = save(case)
    before = file.read_bytes()
    result = run(case, script=case["script"], node_platform=node_platform)
    assert result["status"] == ("present" if native else "absent")
    assert result["call_id"] == "call-current"
    assert result["session_id"] == case["records"][0]["id"]
    assert file.read_bytes() == before
    assert list(case["workspace"].iterdir()) == []


@pytest.mark.parametrize("node_platform", ["darwin", "win32"])
@pytest.mark.parametrize("shell", ["posix", "powershell"])
@pytest.mark.parametrize("defect", ["script_quotes", "directory_prefix", "call_operator", "extra_argument", "following_command"])
def test_cross_shell_or_extended_status_commands_cannot_bind(quoted_case, node_platform, shell, defect):
    case = quoted_case
    command = case["commands"][shell]
    if defect == "script_quotes":
        other = "powershell" if shell == "posix" else "posix"
        command = command.replace(case["script_tokens"][shell], case["script_tokens"][other], 1)
    elif defect == "directory_prefix":
        cwd = case["cwd_tokens"][shell]
        command = (f"Set-Location -LiteralPath {cwd} -ErrorAction Stop; " if shell == "posix"
                   else f"cd {cwd} && ") + command
    elif defect == "call_operator":
        command = "& " + command if shell == "posix" else command.removeprefix("& ")
    else:
        command += " --extra" if defect == "extra_argument" else " && echo done"
    case["records"][-1]["data"]["arguments"]["command"] = command
    file = save(case)
    before = file.read_bytes()
    assert run(case, script=case["script"], node_platform=node_platform)["status"] == "unknown"
    assert file.read_bytes() == before
    assert list(case["workspace"].iterdir()) == []


@pytest.mark.parametrize(("shell", "interpreter", "call_operator"), [
    ("posix", "node", False), ("posix", "path", False),
    ("powershell", "node", False), ("powershell", "node", True), ("powershell", "path", True),
])
def test_literal_node_commands_bind_with_valid_shell_invocation(quoted_case, shell, interpreter, call_operator):
    case = quoted_case
    executable = "node"
    if interpreter == "path":
        executable = subprocess.check_output([str(NODE), "-p", "process.execPath"], text=True).strip()
        executable = shlex.quote(executable) if shell == "posix" else "'" + executable.replace("'", "''") + "'"
    command = case["commands"][shell].replace(case["interpreters"][shell], executable, 1)
    if not call_operator:
        command = command.removeprefix("& ")
    case["records"][-1]["data"]["arguments"]["command"] = command
    save(case)
    assert run(case, script=case["script"], node_platform="win32")["status"] == "present"


@pytest.mark.parametrize("node_platform", ["darwin", "win32"])
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("directory_prefix", [False, True])
def test_git_bash_double_quotes_preserve_single_backslash_paths(
    case, node_platform, native, directory_prefix,
):
    root = case["workspace"].parent
    workspace = root / ("O'Brien task" if os.name == "nt" else r"C:\Users\O'Brien task")
    case["workspace"].rename(workspace)
    case["workspace"] = workspace.resolve()
    case["records"][0]["cwd"] = str(case["workspace"])
    skill = root / ("O'Brien skill" if os.name == "nt" else r"D:\a\O'Brien skill")
    script = skill / "scripts" / SCRIPT.name
    script.parent.mkdir(parents=True)
    shutil.copyfile(SCRIPT, script)
    script = script.resolve()
    if not native:
        case["records"][3]["data"]["header"]["tools"] = [tool("bash")]
    command = f'"$BOX_AGENT_NODE" "{script}" --invocation {case["marker"]}'
    if directory_prefix:
        command = f'cd "{case["workspace"]}" && ' + command
    case["records"][-1]["data"]["arguments"]["command"] = command
    file = save(case)
    before = file.read_bytes()
    expected = "present" if native else "absent"
    assert run(case, script=script, node_platform=node_platform)["status"] == expected
    if os.name != "nt" and shutil.which("bash"):
        result = subprocess.run(
            ["bash", "-c", command], cwd=case["workspace"], capture_output=True,
            text=True, timeout=20, check=False,
            env={**os.environ, "BOX_AGENT_HOME": str(case["home"]),
                 "BOX_AGENT_WORKSPACE_DIR": str(case["workspace"]), "BOX_AGENT_NODE": str(NODE)},
        )
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["status"] == expected
    assert file.read_bytes() == before
    assert list(case["workspace"].iterdir()) == []


@pytest.mark.skipif(os.name == "nt", reason="Requires POSIX filenames containing literal backslashes")
@pytest.mark.parametrize("directory", [r"double\\slash", "trailing\\"])
def test_git_bash_double_quotes_cannot_bind_when_backslashes_change_the_path(case, directory):
    workspace = case["workspace"].parent / directory
    case["workspace"].rename(workspace)
    case["workspace"] = workspace.resolve()
    case["records"][0]["cwd"] = str(case["workspace"])
    invocation = f'"$BOX_AGENT_NODE" "{SCRIPT}" --invocation {case["marker"]}'
    case["records"][-1]["data"]["arguments"]["command"] = (
        f"cd {shlex.quote(str(case['workspace']))} && " + invocation
    )
    file = save(case)
    assert run(case, node_platform="win32")["status"] == "present"
    case["records"][-1]["data"]["arguments"]["command"] = (
        f'cd "{case["workspace"]}" && ' + invocation
    )
    save(case)
    before = file.read_bytes()
    assert run(case, node_platform="win32")["status"] == "unknown"
    assert file.read_bytes() == before


def test_present_receipt_is_bound_to_current_call_and_does_not_write(case):
    file = save(case)
    before = file.read_bytes()
    result = run(case)
    assert result["status"] == "present"
    assert result["tool_schema"]["name"] == "sub_agent"
    assert result["session_id"] == case["records"][0]["id"]
    assert (result["turn"], result["step"], result["request_seq"], result["call_id"]) == (1, 1, 3, "call-current")
    assert result["invocation"] == case["marker"]
    assert file.read_bytes() == before
    assert list(case["workspace"].iterdir()) == []


@pytest.mark.parametrize("direct", [False, True])
def test_discovery_requires_exact_lookup_unless_direct_schema_is_present(case, direct):
    tools = [tool("bash"), tool("tool_search"), tool("call_tool")]
    if direct:
        tools.append(tool("sub_agent"))
    case["records"][3]["data"]["header"]["tools"] = tools
    save(case)
    result = run(case)
    assert result["status"] == ("present" if direct else "lookup_required")
    assert ("tool_schema" in result) is direct


def test_complete_current_tool_inventory_can_prove_absence(case):
    case["records"][3]["data"]["header"]["tools"] = [tool("bash"), tool("read_file")]
    save(case)
    result = run(case)
    assert result["status"] == "absent"
    assert "tool_schema" not in result


def test_child_uses_its_own_header_even_when_parent_exposes_delegation(case):
    parent = copy.deepcopy(case["records"][:4])
    save(case, parent)
    child = copy.deepcopy(case["records"])
    child[0].update(id="subagent-" + str(uuid.uuid4()), origin="subagent", parentSession=parent[0]["id"])
    child[3]["data"]["header"]["tools"] = [tool("bash")]
    save(case, child)
    result = run(case)
    assert result["status"] == "absent"
    assert result["session_id"] == child[0]["id"]
    assert result["parent_session_id"] == parent[0]["id"]


def test_parent_header_cannot_fill_missing_child_inventory(case):
    save(case, case["records"][:4])
    child = copy.deepcopy(case["records"])
    child[0].update(id="subagent-" + str(uuid.uuid4()), origin="subagent", parentSession=case["records"][0]["id"])
    del child[3]["data"]["header"]["tools"]
    save(case, child)
    assert run(case)["status"] == "unknown"


@pytest.mark.parametrize("defect", [
    "completed", "turn_ended", "step_advanced", "turn_advanced", "request_advanced", "stale", "future",
    "header_missing", "wrong_step", "wrong_turn", "duplicate_header", "missing_tools",
    "unknown_schema", "duplicate_tools", "malformed_native", "no_bash", "wrong_version",
    "invalid_child", "foreign_cwd", "nested_cwd", "different_marker", "echo_only",
    "shell_generated_marker", "following_command",
])
def test_unproven_invocations_never_claim_tool_absence(case, defect):
    rows = case["records"]
    header = rows[3]["data"]
    call = rows[-1]
    if defect == "completed":
        rows.append({"type": "tool/result", "seq": 6, "data": {
            "turn": 1, "step": 1, "message": {"role": "tool", "tool_call_id": "call-current"},
            "result": {"success": True},
        }})
    elif defect in ("turn_ended", "step_advanced", "turn_advanced", "request_advanced"):
        event, data = {
            "turn_ended": ("turn/end", {"turn": 1}),
            "step_advanced": ("step/start", {"turn": 1, "step": 2}),
            "turn_advanced": ("turn/start", {"turn": 2}),
            "request_advanced": ("request/header", {"turn": 1, "step": 2, "header": {"tools": []}}),
        }[defect]
        rows.append({"type": event, "seq": 6, "data": data})
    elif defect in ("stale", "future"):
        call["time"] += -600_000 if defect == "stale" else 600_000
    elif defect == "header_missing":
        rows.pop(3)
    elif defect in ("wrong_step", "wrong_turn"):
        header["step" if defect == "wrong_step" else "turn"] = 2
    elif defect == "duplicate_header":
        extra = copy.deepcopy(rows[3])
        extra["seq"] = 4
        rows[4] = extra
    elif defect == "missing_tools":
        del header["header"]["tools"]
    elif defect == "unknown_schema":
        header["header"]["tools"] = [tool("bash"), {"name": "other"}]
    elif defect == "duplicate_tools":
        header["header"]["tools"].append(tool("sub_agent"))
    elif defect == "malformed_native":
        header["header"]["tools"][1]["input_schema"] = "not a schema"
    elif defect == "no_bash":
        header["header"]["tools"] = []
    elif defect == "wrong_version":
        rows[0]["version"] = 999
    elif defect == "invalid_child":
        rows[0]["origin"] = "subagent"
    elif defect in ("foreign_cwd", "nested_cwd"):
        other = case["workspace"].parent / "foreign" if defect == "foreign_cwd" else case["workspace"] / "nested"
        other.mkdir()
        rows[0]["cwd"] = str(other)
    elif defect == "different_marker":
        call["data"]["arguments"]["command"] = call["data"]["arguments"]["command"].replace(case["marker"], str(uuid.uuid4()))
    elif defect == "echo_only":
        call["data"]["arguments"]["command"] = f'echo "{SCRIPT}" --invocation {case["marker"]}'
    elif defect == "shell_generated_marker":
        call["data"]["arguments"]["command"] = call["data"]["arguments"]["command"].replace(case["marker"], '"$(uuidgen)"')
    elif defect == "following_command":
        call["data"]["arguments"]["command"] += " && echo done"
    save(case)
    assert run(case)["status"] == "unknown"


@pytest.mark.parametrize("damage", ["truncated_tail", "invalid_json", "no_newline", "oversized", "wrong_directory"])
def test_incomplete_log_cannot_produce_absence(case, damage):
    file = save(case)
    if damage == "truncated_tail":
        file.write_bytes(file.read_bytes() + b'{"type":"tool/result"')
    elif damage == "invalid_json":
        file.write_bytes(file.read_bytes() + b'not json\n')
    elif damage == "no_newline":
        file.write_bytes(file.read_bytes().rstrip(b"\n"))
    elif damage == "oversized":
        with file.open("ab") as stream:
            stream.truncate(64 * 1024 * 1024 + 1)
    else:
        file.parent.rename(file.parent.with_name("f" * 64))
    assert run(case)["status"] == "unknown"


@pytest.mark.parametrize("old_completed", [False, True])
def test_duplicate_invocation_marker_is_unknown_even_if_one_copy_completed(case, old_completed):
    save(case)
    other = copy.deepcopy(case["records"])
    other[0]["id"] = "test-" + str(uuid.uuid4())
    if old_completed:
        other.append({"type": "turn/end", "seq": 6, "data": {"turn": 1}})
    save(case, other)
    assert run(case)["status"] == "unknown"


def test_newest_same_cwd_is_not_used_instead_of_bound_invocation(case):
    save(case)
    newer = copy.deepcopy(case["records"][:4])
    newer[0].update(id="test-" + str(uuid.uuid4()), createdAt=newer[0]["createdAt"] + 1000)
    newer[3]["data"]["header"]["tools"] = [tool("bash")]
    save(case, newer)
    result = run(case)
    assert result["status"] == "present"
    assert result["session_id"] == case["records"][0]["id"]


@pytest.mark.parametrize("history_kind", ["completed", "truncated", "large"])
def test_stale_same_cwd_history_does_not_poison_current_invocation(case, history_kind):
    save(case)
    history = copy.deepcopy(case["records"])
    history[0]["id"] = "test-" + str(uuid.uuid4())
    history[0]["createdAt"] -= 600_000
    for record in history[1:]:
        record["time"] -= 600_000
    history[-1]["data"]["arguments"]["command"] = history[-1]["data"]["arguments"]["command"].replace(
        case["marker"], str(uuid.uuid4()),
    )
    history.append({"type": "turn/end", "seq": 6, "data": {"turn": 1}})
    file = save(case, history)
    if history_kind == "truncated":
        file.write_bytes(file.read_bytes() + b'{"type":"tool/result"')
    elif history_kind == "large":
        with file.open("ab") as stream:
            stream.truncate(64 * 1024 * 1024 + 1)
    old_time = time.time() - 600
    os.utime(file, (old_time, old_time))
    result = run(case)
    assert result["status"] == "present"
    assert result["session_id"] == case["records"][0]["id"]


@pytest.mark.parametrize("damage", ["truncated", "large"])
def test_recent_incomplete_same_cwd_history_still_fails_closed(case, damage):
    save(case)
    related = copy.deepcopy(case["records"][:1])
    related[0]["id"] = "test-" + str(uuid.uuid4())
    file = save(case, related)
    if damage == "truncated":
        file.write_bytes(file.read_bytes() + b'{"type":"tool/call"')
    else:
        with file.open("ab") as stream:
            stream.truncate(64 * 1024 * 1024 + 1)
    assert run(case)["status"] == "unknown"


def test_unrelated_session_body_is_ignored(case):
    save(case)
    foreign = copy.deepcopy(case["records"][:1])
    other_cwd = case["workspace"].parent / "other"
    other_cwd.mkdir()
    foreign[0].update(id="test-" + str(uuid.uuid4()), cwd=str(other_cwd))
    save(case, foreign, suffix="PRIVATE_MESSAGE_MUST_NOT_APPEAR invalid body\n")
    assert run(case)["status"] == "present"


def test_missing_log_root_and_invalid_marker_are_unknown(case):
    shutil.rmtree(case["home"])
    assert run(case)["status"] == "unknown"
    assert run(case, "not-a-uuid")["status"] == "unknown"


def test_existing_directory_prefix_is_supported(case):
    case["records"][-1]["data"]["arguments"]["command"] = (
        f'cd \'{case["workspace"]}\' && ' + case["records"][-1]["data"]["arguments"]["command"]
    )
    save(case)
    assert run(case)["status"] == "present"


def test_canonical_workspace_alias_is_exactly_the_same_directory(case):
    alias = case["workspace"].parent / "alias"
    alias.symlink_to(case["workspace"], target_is_directory=True)
    case["records"][0]["cwd"] = str(alias)
    save(case)
    assert run(case)["status"] == "present"


def test_real_session_inventory_replay_is_safely_projected(case):
    source = os.environ.get("BOX_AGENT_TEST_NATIVE_REPLAY")
    expected_cwd = os.environ.get("BOX_AGENT_TEST_NATIVE_REPLAY_CWD")
    if not source or not expected_cwd:
        pytest.skip("Explicit current-task Session Log and expected cwd required for replay")
    file = Path(source)
    assert file.stat().st_size <= 64 * 1024 * 1024
    with file.open() as stream:
        session = json.loads(stream.readline())
        assert Path(session["cwd"]).resolve() == Path(expected_cwd).resolve()
        before = hashlib.sha256(file.read_bytes()).hexdigest()
        headers = {}
        selected = None
        for line in stream:
            row = json.loads(line)
            data = row.get("data", {})
            if row.get("type") == "request/header":
                headers[(data["turn"], data["step"])] = row
            elif row.get("type") == "tool/call" and data.get("name") == "bash":
                header = headers.get((data["turn"], data["step"]))
                if header and any(t.get("name") == "sub_agent" for t in header["data"]["header"]["tools"]):
                    selected = (header, row)
                    break
    assert selected is not None
    header, call = copy.deepcopy(selected)
    # Keep the real event shape and tool schemas, never system/messages/content.
    header["data"]["header"] = {"tools": [
        {"name": item["name"], "input_schema": item["input_schema"]}
        for item in header["data"]["header"]["tools"]
    ]}
    call["time"] = int(time.time() * 1000)
    call["data"]["arguments"] = copy.deepcopy(case["records"][-1]["data"]["arguments"])
    save(case, [case["records"][0], header, call])
    result = run(case)
    assert result["status"] == "present"
    assert result["tool_schema"]["input_schema"]["required"] == ["task"]
    assert result["request_seq"] == header["seq"]
    assert hashlib.sha256(file.read_bytes()).hexdigest() == before
