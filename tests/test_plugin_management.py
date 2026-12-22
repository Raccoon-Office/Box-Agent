"""Local native-host commands are bounded and require approval of the same package."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from box_agent.plugins.management import manage


ROOT = Path(__file__).resolve().parents[1]
ECHO = ROOT / "examples/standard-plugins/standard-echo"
SEARCH = str(Path(sys.executable).parent)
COMMANDS = [[sys.executable, "-m", "box_agent.acp.server"]]
if os.environ.get("BOX_AGENT_TEST_FROZEN_ACP"):
    COMMANDS.append([os.environ["BOX_AGENT_TEST_FROZEN_ACP"]])


def source(path):
    return {"source": "extension", "folder": str(path), "searchPath": SEARCH}


def identity(row):
    return {key: row[key] for key in ("id", "digest", "activation")}


def add(home):
    params = source(ECHO)
    preview = manage(home, {"action": "preview", **params})
    return manage(home, {"action": "install", **params, "ticket": preview["ticket"], "choice": "install"})


@pytest.mark.parametrize("command", COMMANDS)
def test_native_command_works_without_a_chat_session_and_isolates_bad_input(tmp_path, command):
    env = {k: v for k, v in os.environ.items() if k in ("SystemRoot", "WINDIR", "TMP", "TEMP", "TMPDIR")}
    env.update(BOX_AGENT_HOME=str(tmp_path / "profile"), HOME=str(tmp_path), USERPROFILE=str(tmp_path))

    def run(data):
        result = subprocess.run([*command, "--manage-plugins"], cwd=ROOT, env=env,
                                input=data, capture_output=True, timeout=30, check=True)
        assert len(result.stdout.splitlines()) == 1
        return json.loads(result.stdout)

    assert run(b"broken input") == {"ok": False, "error": "OPERATION_FAILED"}
    assert run(b"x" * (1024 * 1024 + 1)) == {"ok": False, "error": "LIMIT_EXCEEDED"}
    assert run(b'{"action":"list"}') == {"ok": True, "result": {"items": [], "conflicts": []}}
    params = source(ECHO)
    preview = run(json.dumps({"action": "preview", **params}).encode())["result"]
    installed = run(json.dumps({"action": "install", **params, "choice": "install",
                                "ticket": preview["ticket"]}).encode())["result"]
    assert installed["source"] == "extension" and installed["enabled"] is False
    assert installed == run(b'{"action":"list"}')["result"]["items"][0]
    assert installed["servers"] == ["standard-echo"]
    assert not ({"plan", "command", "env", "data", "args"} & installed.keys())
    assert "echo_server.py" not in json.dumps(installed) and "PLUGIN_DATA" not in json.dumps(installed)


def test_selection_cannot_change_after_approval(tmp_path):
    home = tmp_path / "profile"
    copy = shutil.copytree(ECHO, tmp_path / "example")
    params = source(copy)
    preview = manage(home, {"action": "preview", **params})
    request = {"action": "install", **params, "ticket": preview["ticket"],
               "selection": preview["selection"], "choice": "install"}
    with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
        manage(home, {**request, "reserved": ["standard-echo"]})
    (copy / "echo_server.py").write_text("pass\n", encoding="utf-8")
    with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
        manage(home, request)
    assert manage(home, {"action": "list"})["items"] == []


def test_withdrawal_survives_missing_files_and_cannot_consume_a_stale_approval(tmp_path):
    home = tmp_path / "profile"
    row = add(home)
    request = {"action": "setEnabled", **identity(row), "enabled": True, "searchPath": SEARCH}
    with pytest.raises(ValueError, match="UNAUTHORIZED"):
        manage(home, request)
    active = manage(home, {**request, "confirmed": True})
    with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
        manage(home, {"action": "uninstall", **identity(row), "confirmed": True})
    (home / "plugins/packages/standard-echo/root").rename(tmp_path / "moved")
    missing = manage(home, {"action": "list"})["items"][0]
    assert missing["enabled"] and missing["reason"] == "PACKAGE_MISSING"
    off = manage(home, {"action": "setEnabled", **identity(active), "enabled": False})
    with pytest.raises(ValueError, match="UNAUTHORIZED"):
        manage(home, {"action": "uninstall", **identity(off)})
    manage(home, {"action": "uninstall", **identity(off), "confirmed": True})
    assert manage(home, {"action": "list"})["items"] == []
    assert (tmp_path / "moved/echo_server.py").is_file()


def test_bad_declaration_is_isolated_to_one_row(tmp_path):
    home = tmp_path / "profile"
    row = add(home)
    index = home / "plugins/installed.json"
    doc = json.loads(index.read_bytes())
    doc["packages"]["broken"] = {"plan": {"id": "broken", "skills": [None]}}
    index.write_text(json.dumps(doc), encoding="utf-8")
    valid, broken = manage(home, {"action": "list"})["items"]
    assert valid == row
    assert broken["reason"] == "PACKAGE_CHANGED" and not broken["enabled"]


def test_install_and_activate_binds_consent_and_replaces_only_the_previewed_grant(tmp_path):
    home = tmp_path / "profile"
    params = {**source(ECHO), "activate": True}
    preview = manage(home, {"action": "preview", **params})
    request = {"action": "install", **params, "choice": "install", "ticket": preview["ticket"]}
    with pytest.raises(ValueError, match="UNAUTHORIZED"):
        manage(home, request)
    with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
        manage(home, {**request, "activate": False})
    active = manage(home, {**request, "confirmed": True})
    assert active["enabled"] and active["activation"]
    data = home / "plugins/packages/standard-echo/data/keep.txt"
    data.write_text("keep", encoding="utf-8")
    with pytest.raises(ValueError, match="DISABLE_FIRST"):
        manage(home, {"action": "preview", **source(ECHO)})
    preview = manage(home, {"action": "preview", **params})
    assert preview["replacing"] == active
    replace = {**request, "confirmed": True, "ticket": preview["ticket"]}
    replaced = manage(home, replace)
    assert replaced["activation"] and replaced["activation"] != active["activation"]
    with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
        manage(home, replace)
    assert manage(home, {"action": "list"})["items"] == [replaced]
    assert data.read_text(encoding="utf-8") == "keep"


def test_failed_activation_restores_active_package_and_registry(tmp_path, monkeypatch):
    from box_agent.plugins import installed

    home = tmp_path / "profile"
    row = add(home)
    active = manage(home, {"action": "setEnabled", **identity(row), "enabled": True,
                           "searchPath": SEARCH, "confirmed": True})
    copy = shutil.copytree(ECHO, tmp_path / "replacement")
    (copy / "echo_server.py").write_text("pass\n", encoding="utf-8")
    params = {**source(copy), "activate": True}
    preview = manage(home, {"action": "preview", **params})

    def reject(*args):
        raise ValueError("PACKAGE_CHANGED")

    monkeypatch.setattr(installed, "_prepare_enable", reject)
    with pytest.raises(ValueError, match="PACKAGE_CHANGED"):
        manage(home, {"action": "install", **params, "choice": "install",
                      "ticket": preview["ticket"], "confirmed": True})
    assert manage(home, {"action": "list"})["items"] == [active]
    assert (home / "plugins/packages/standard-echo/root/echo_server.py").read_bytes() == (
        ECHO / "echo_server.py"
    ).read_bytes()


def test_activate_requires_available_subset_for_missing_dependencies(tmp_path):
    home = tmp_path / "profile"
    params = {**source(ECHO), "activate": True, "searchPath": ""}
    preview = manage(home, {"action": "preview", **params})
    assert preview["report"]["missing"]
    request = {"action": "install", **params, "confirmed": True, "ticket": preview["ticket"]}
    with pytest.raises(ValueError, match="MISSING_DEPENDENCY"):
        manage(home, {**request, "choice": "install"})
    assert manage(home, {"action": "list"})["items"] == []
    active = manage(home, {**request, "choice": "available"})
    assert active["enabled"] and not active["servers"] and active["skills"]
