from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import box_agent.cli as cli
from box_agent.config import ToolLimitsConfig
from box_agent.workspace_registry import WorkspaceRegistry
from box_agent.session_log import SessionLog


def _write_config(path: Path, api_key: str = "sk-test-key") -> None:
    path.write_text(
        "\n".join(
            [
                f'api_key: "{api_key}"',
                'api_base: "https://api.openai.com/v1"',
                'model: "gpt-4o"',
                'provider: "openai"',
            ]
        )
        + "\n",
        encoding="utf-8",
    )


def test_parse_args_rejects_removed_no_completion_gate(monkeypatch) -> None:
    monkeypatch.setattr(
        "sys.argv",
        ["box-agent", "--no-completion-gate"],
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.parse_args()

    assert exc_info.value.code == 2


def test_cmd_config_get_reads_expanded_config_defaults(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    monkeypatch.setattr(cli.Config, "find_config_file", lambda _name: config_path)

    exit_code = cli.cmd_config(get_key="llm.max_output_tokens")

    assert exit_code == 0
    assert capsys.readouterr().out.strip() == "63999"


def test_cmd_config_set_bootstraps_and_updates_raw_yaml(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, api_key="YOUR_API_KEY_HERE")
    monkeypatch.setattr(cli.Config, "find_config_file", lambda _name: None)
    monkeypatch.setattr(cli.Config, "_ensure_user_config", lambda: config_path)

    exit_code = cli.cmd_config(set_pair=("api_key", "sk-new-key"))

    assert exit_code == 0
    data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert data["api_key"] == "sk-new-key"


@pytest.mark.parametrize("explicit", [False, True])
def test_codex_adapter_config_requires_an_absolute_path(tmp_path, monkeypatch, capsys, explicit):
    monkeypatch.chdir(tmp_path)
    if explicit:
        monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path / "profile"))
    path = cli.state_path("config/config.yaml")
    path.parent.mkdir(parents=True)
    _write_config(path)
    key = "tools.codex_acp_path"
    adapter = str(tmp_path / "Codex Tools" / "codex-acp")
    assert cli.cmd_config(set_pair=(key, adapter)) == 0
    assert cli.Config.load().tools.codex_acp_path == adapter
    assert cli.cmd_config(set_pair=(key, "npx codex-acp")) != 0
    capsys.readouterr()
    assert cli.cmd_config(get_key=key) == 0
    assert capsys.readouterr().out.strip() == adapter
    assert cli.cmd_config(set_pair=(key, "null")) == 0
    assert cli.Config.from_yaml(path).tools.codex_acp_path is None


def test_codex_adapter_setting_never_writes_development_config(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "box_agent" / "config" / "config.yaml"
    path.parent.mkdir(parents=True)
    _write_config(path)
    before = path.read_bytes()
    assert cli.cmd_config(set_pair=("tools.codex_acp_path", str(tmp_path / "adapter"))) != 0
    assert path.read_bytes() == before
    assert "BOX_AGENT_HOME" in capsys.readouterr().out


def test_config_exposes_self_evolve_switches_and_rejects_invalid_updates(tmp_path, monkeypatch, capsys):
    path = tmp_path / "config.yaml"
    _write_config(path)
    monkeypatch.setattr(cli.Config, "find_config_file", lambda _name: path)
    key = "plugins.self_evolve.learn"
    assert cli.cmd_config(set_pair=(key, "true")) == 0
    capsys.readouterr()
    assert cli.cmd_config(get_key="plugins.self_evolve", json_output=True) == 0
    assert json.loads(capsys.readouterr().out)["value"] == {"learn": True, "use_experience": False}
    before = path.read_bytes()
    assert cli.cmd_config(set_pair=(key, "invalid")) == 1
    assert path.read_bytes() == before


def test_cmd_config_set_updates_nested_tool_limit(tmp_path: Path, monkeypatch) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    monkeypatch.setattr(cli.Config, "find_config_file", lambda _name: config_path)

    exit_code = cli.cmd_config(
        set_pair=("tool_limits.general.max_delegated_tool_calls", "96")
    )

    assert exit_code == 0
    data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert data["tool_limits"]["general"]["max_delegated_tool_calls"] == 96
    assert cli.Config.from_yaml(config_path).tool_limits.general.max_delegated_tool_calls == 96


@pytest.mark.parametrize("prefix", ["agent.image_context", "image_context"])
def test_image_context_config_set_updates_nested_yaml_and_get_round_trips(tmp_path, monkeypatch, capsys, prefix):
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    with config_path.open("a") as handle:
        handle.write("agent:\n  image_context:\n    keep_rounds: 3\n    max_encoded_bytes: 10485760\n")
    monkeypatch.setattr(cli.Config, "find_config_file", lambda _name: config_path)
    for name, value in (("keep_rounds", 5), ("max_encoded_bytes", 12345)):
        assert cli.cmd_config(set_pair=(f"{prefix}.{name}", str(value))) == 0
        capsys.readouterr()
        assert cli.cmd_config(get_key=f"agent.image_context.{name}") == 0
        assert capsys.readouterr().out.strip() == str(value)
    data = yaml.safe_load(config_path.read_text())
    assert data["agent"]["image_context"] == {"keep_rounds": 5, "max_encoded_bytes": 12345}
    assert "image_context" not in data
    before_invalid = config_path.read_text()
    for invalid in ("0", "-1", "true", "3.5"):
        assert cli.cmd_config(set_pair=(f"{prefix}.keep_rounds", invalid)) == 1
        assert config_path.read_text() == before_invalid


def test_cmd_config_set_updates_relaxed_timeout_controls(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    monkeypatch.setattr(cli.Config, "find_config_file", lambda _name: config_path)

    assert (
        cli.cmd_config(set_pair=("agent.provider_stale_seconds", "450")) == 0
    )
    assert (
        cli.cmd_config(set_pair=("tools.bash_default_timeout_seconds", "600"))
        == 0
    )

    config = cli.Config.from_yaml(config_path)
    assert config.agent.provider_stale_seconds == 450.0
    assert config.tools.bash_default_timeout_seconds == 600


def test_cmd_config_set_rolls_back_invalid_values(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    original = config_path.read_text(encoding="utf-8")
    monkeypatch.setattr(cli.Config, "find_config_file", lambda _name: config_path)

    exit_code = cli.cmd_config(set_pair=("context_window", "not-an-int"))

    assert exit_code == 1
    assert config_path.read_text(encoding="utf-8") == original


def test_cmd_config_json_masks_secret_values(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, api_key="sk-secret-token")
    monkeypatch.setattr(cli.Config, "find_config_file", lambda _name: config_path)

    exit_code = cli.cmd_config(json_output=True)

    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["llm"]["api_key"] == "sk-s****oken"


def test_cmd_config_human_summary_uses_generic_tool_limits(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    monkeypatch.setattr(cli.Config, "find_config_file", lambda _name: config_path)

    assert cli.cmd_config() == 0
    output = capsys.readouterr().out
    assert "tools unlimited, 512 delegated" in output
    assert "web 80/150 (concurrency 5)" in output
    assert "inspect_images 5, read_video 5" in output
    assert "max_steps         : unlimited" in output
    assert "summary>" not in output
    assert "completion gate" not in output
    assert "presentation" not in output


@pytest.mark.parametrize("json_output", [False, True])
@pytest.mark.parametrize("key,raw_value", [
    ("agent.memory_external.headers.Authorization", "Bearer private-header-value"),
    ("memory_external.headers.Cookie", "session=private-header-value"),
    ("agent.memory_external.headers.X-Custom-Credential", "private-header-value"),
    ("agent.memory_external.headers", '{"Authorization": "Bearer private-header-value", "Cookie": "private-header-value"}'),
    ("agent.memory_external", '{"base_url": "http://memory.test", "headers": {"Authorization": "Bearer private-header-value"}}'),
])
def test_cmd_config_set_masks_external_headers_at_every_parent_path(
    tmp_path, monkeypatch, capsys, json_output, key, raw_value,
) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    monkeypatch.setattr(cli.Config, "find_config_file", lambda _name: config_path)

    assert cli.cmd_config(set_pair=(key, raw_value), json_output=json_output) == 0

    output = capsys.readouterr().out
    assert "private-header-value" not in output
    assert "****" in output
    assert "private-header-value" in config_path.read_text(encoding="utf-8")
    if key == "agent.memory_external":
        assert "http://memory.test" in output


def test_cmd_config_show_secrets_explicitly_reveals_external_headers(tmp_path, monkeypatch, capsys) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    monkeypatch.setattr(cli.Config, "find_config_file", lambda _name: config_path)

    assert cli.cmd_config(
        set_pair=("agent.memory_external.headers.Authorization", "Bearer private-header-value"),
        json_output=True, show_secrets=True,
    ) == 0

    assert json.loads(capsys.readouterr().out)["value"] == "Bearer private-header-value"


@pytest.mark.parametrize("json_output", [False, True])
@pytest.mark.parametrize("raw_value", [
    '{"Authorization": ["private-header-value"]}',
    '{"Authorization": "private-header-value"',
])
def test_cmd_config_invalid_external_headers_roll_back_without_echoing_input(
    tmp_path, monkeypatch, capsys, json_output, raw_value,
) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    original = config_path.read_text(encoding="utf-8")
    monkeypatch.setattr(cli.Config, "find_config_file", lambda _name: config_path)

    assert cli.cmd_config(
        set_pair=("agent.memory_external.headers", raw_value), json_output=json_output,
    ) == 1

    assert "private-header-value" not in capsys.readouterr().out
    assert config_path.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("json_output", [False, True])
@pytest.mark.parametrize("get_key", [None, "llm.model"])
def test_cmd_config_invalid_file_does_not_echo_header_values(
    tmp_path, monkeypatch, capsys, json_output, get_key,
) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    with config_path.open("a", encoding="utf-8") as config_file:
        config_file.write('memory_external:\n  headers:\n    Authorization: [private-header-value]\n')
    monkeypatch.setattr(cli.Config, "find_config_file", lambda _name: config_path)

    assert cli.cmd_config(get_key=get_key, json_output=json_output) == 1

    assert "private-header-value" not in capsys.readouterr().out


@pytest.mark.parametrize("json_output", [False, True])
def test_cmd_config_plain_conversion_error_rolls_back_without_echoing_value(
    tmp_path, monkeypatch, capsys, json_output,
) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    original = config_path.read_text(encoding="utf-8")
    monkeypatch.setattr(cli.Config, "find_config_file", lambda _name: config_path)

    assert cli.cmd_config(set_pair=("timeout", "private-header-value"), json_output=json_output) == 1

    assert "private-header-value" not in capsys.readouterr().out
    assert config_path.read_text(encoding="utf-8") == original


def test_config_parses_goal_autopilot_settings(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    with config_path.open("a", encoding="utf-8") as f:
        f.write("goal_autopilot_enabled: false\n")
        f.write("goal_autopilot_max_turns: 5\n")
        f.write("goal_autopilot_max_seconds: 120\n")
        f.write("goal_autopilot_no_progress_turns: 4\n")

    config = cli.Config.from_yaml(config_path)

    assert config.agent.goal_autopilot_enabled is False
    assert config.agent.goal_autopilot_max_turns == 5
    assert "goal_autopilot_max_seconds" not in config.agent.model_dump()
    assert config.agent.goal_autopilot_no_progress_turns == 4


@pytest.mark.parametrize("override", [None, 12345])
def test_config_sub_agent_token_limit_defaults_and_overrides(tmp_path: Path, override) -> None:
    # Default when absent from yaml.
    default_path = tmp_path / "default.yaml"
    _write_config(default_path)
    defaults = cli.Config.from_yaml(default_path).agent
    assert defaults.max_steps is None
    assert defaults.provider_stale_seconds == 300.0
    assert defaults.sub_agent_token_limit is None

    # Explicit null keeps automatic sizing; a positive override is an input cap.
    override_path = tmp_path / "override.yaml"
    _write_config(override_path)
    with override_path.open("a", encoding="utf-8") as f:
        f.write(f"sub_agent_token_limit: {'null' if override is None else override}\n")

    assert cli.Config.from_yaml(override_path).agent.sub_agent_token_limit == override


def test_config_tool_limits_defaults_and_nested_overrides(tmp_path: Path) -> None:
    default_path = tmp_path / "default.yaml"
    _write_config(default_path)
    defaults = cli.Config.from_yaml(default_path).tool_limits
    assert defaults.general.max_tool_calls is None
    assert "final_summary_after_calls" not in defaults.general.model_dump()
    assert defaults.general.max_delegated_tool_calls == 512
    assert defaults.web_search.concurrency == 5
    assert defaults.inspect_images.concurrency == defaults.read_video.concurrency == 5
    assert defaults.web_search.total_calls == 80

    override_path = tmp_path / "override.yaml"
    _write_config(override_path)
    with override_path.open("a", encoding="utf-8") as f:
        f.write(
            "tool_limits:\n"
            "  general:\n"
            "    max_tool_calls: 96\n"
            "    final_summary_after_calls: 50\n"
            "    max_delegated_tool_calls: 333\n"
            "  web_search:\n"
            "    batch_size: 2\n"
            "    concurrency: 3\n"
            "    total_calls: 40\n"
            "  inspect_images:\n"
            "    concurrency: 2\n"
            "  read_video:\n"
            "    concurrency: 1\n"
            "  sub_agent:\n"
            "    general_max_steps: 20\n"
            "    legacy_max_steps: 60\n"
        )

    limits = cli.Config.from_yaml(override_path).tool_limits
    assert "batch_size" not in limits.web_search.model_dump()
    assert limits.web_search.concurrency == 3
    assert limits.web_search.total_calls == 40
    assert limits.inspect_images.concurrency == 2
    assert limits.read_video.concurrency == 1
    assert limits.web_search.deep_research_total_calls == 150
    assert limits.general.max_tool_calls is None
    assert limits.general.max_delegated_tool_calls == 333
    assert "sub_agent" not in limits.model_dump()


def test_config_example_does_not_pin_tool_limit_defaults(
    tmp_path: Path,
    monkeypatch,
) -> None:
    example_path = cli.Config.get_package_dir() / "config" / "config-example.yaml"
    data = yaml.safe_load(example_path.read_text(encoding="utf-8"))

    assert "tool_limits" not in data
    assert "max_steps" not in data
    assert "sub_agent_token_limit" not in data
    assert "sub_agent_batch_synthesis_timeout_seconds" not in data

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    generated_path = cli.Config._ensure_user_config()
    generated = yaml.safe_load(generated_path.read_text(encoding="utf-8"))
    assert "tool_limits" not in generated
    assert "max_steps" not in generated
    assert "sub_agent_token_limit" not in generated
    assert "sub_agent_batch_synthesis_timeout_seconds" not in generated


@pytest.mark.parametrize("key", [
    "max_steps", "agent.max_steps", "goal_autopilot_max_seconds", "agent.goal_autopilot_max_seconds",
    "tool_limits.general.max_tool_calls", "tool_limits.general.final_summary_after_calls",
])
def test_legacy_main_limits_are_ignored_and_cannot_be_set(tmp_path: Path, monkeypatch, key) -> None:
    path = tmp_path / "config.yaml"
    _write_config(path)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    cli._set_nested(data, key.split("."), 1)
    original = yaml.safe_dump(data)
    path.write_text(original, encoding="utf-8")
    monkeypatch.setattr(cli.Config, "find_config_file", lambda _name: path)

    config = cli.Config.from_yaml(path)
    assert config.agent.max_steps is None
    assert config.tool_limits.general.max_tool_calls is None
    assert "goal_autopilot_max_seconds" not in config.agent.model_dump()
    assert "final_summary_after_calls" not in config.tool_limits.general.model_dump()
    assert cli.cmd_config(set_pair=(key, "2")) == 1
    assert path.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("name", ["web_search", "inspect_images", "read_video"])
def test_config_rejects_invalid_tool_limits(tmp_path: Path, name) -> None:
    config_path = tmp_path / "invalid.yaml"
    _write_config(config_path)
    with config_path.open("a", encoding="utf-8") as f:
        f.write(f"tool_limits:\n  {name}:\n    concurrency: 0\n")

    with pytest.raises(ValueError):
        cli.Config.from_yaml(config_path)


@pytest.mark.parametrize("removed_section", ["completion", "external_skill", "presentation"])
def test_config_rejects_removed_domain_tool_limit_sections(
    tmp_path: Path,
    removed_section: str,
) -> None:
    config_path = tmp_path / f"{removed_section}.yaml"
    _write_config(config_path)
    with config_path.open("a", encoding="utf-8") as f:
        f.write(f"tool_limits:\n  {removed_section}: {{}}\n")

    with pytest.raises(ValueError):
        cli.Config.from_yaml(config_path)


def test_retired_web_search_batch_size_is_ignored_and_cannot_be_set(tmp_path, monkeypatch) -> None:
    path = tmp_path / "config.yaml"
    _write_config(path)
    original = path.read_text(encoding="utf-8") + "tool_limits:\n  web_search:\n    batch_size: 2\n"
    path.write_text(original, encoding="utf-8")
    monkeypatch.setattr(cli.Config, "find_config_file", lambda _name: path)

    assert cli.Config.from_yaml(path).tool_limits.web_search.concurrency == 5
    assert cli.cmd_config(set_pair=("tool_limits.web_search.batch_size", "10")) == 1
    assert path.read_text(encoding="utf-8") == original


@pytest.mark.parametrize(
    ("path", "maximum"),
    [
        (("general", "wrapup_remaining_steps"), 50),
        (("general", "max_tool_calls"), 512),
        (("general", "max_delegated_tool_calls"), 4096),
        (("web_search", "concurrency"), 32),
        (("inspect_images", "concurrency"), 32),
        (("read_video", "concurrency"), 32),
        (("web_search", "total_calls"), 512),
        (("web_search", "deep_research_total_calls"), 512),
        (("search_files", "consecutive_empty_limit"), 50),
    ],
)
def test_tool_limit_upper_bounds(path: tuple[str, str], maximum: int) -> None:
    section, field = path
    section_values = {field: maximum}
    accepted = ToolLimitsConfig(**{section: section_values})
    assert getattr(getattr(accepted, section), field) == maximum

    section_values[field] = maximum + 1
    with pytest.raises(ValueError):
        ToolLimitsConfig(**{section: section_values})


def test_cmd_config_set_rolls_back_tool_limit_above_maximum(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    original = config_path.read_text(encoding="utf-8")
    monkeypatch.setattr(cli.Config, "find_config_file", lambda _name: config_path)

    exit_code = cli.cmd_config(
        set_pair=("tool_limits.general.max_delegated_tool_calls", "4097")
    )

    assert exit_code == 1
    assert config_path.read_text(encoding="utf-8") == original


def test_config_mcp_connect_timeout_defaults_and_overrides(tmp_path: Path) -> None:
    default_path = tmp_path / "default.yaml"
    _write_config(default_path)
    defaults = cli.Config.from_yaml(default_path).tools.mcp
    assert defaults.connect_timeout == 60.0
    assert defaults.execute_timeout == 300.0
    assert defaults.sse_read_timeout == 180.0

    override_path = tmp_path / "override.yaml"
    _write_config(override_path)
    with override_path.open("a", encoding="utf-8") as f:
        f.write("tools:\n")
        f.write("  mcp:\n")
        f.write("    connect_timeout: 15\n")
    assert cli.Config.from_yaml(override_path).tools.mcp.connect_timeout == 15.0


def test_config_bash_timeout_ignores_legacy_maximum(tmp_path: Path) -> None:
    default_path = tmp_path / "default.yaml"
    _write_config(default_path)
    defaults = cli.Config.from_yaml(default_path).tools
    assert defaults.bash_default_timeout_seconds == 300

    override_path = tmp_path / "override.yaml"
    _write_config(override_path)
    with override_path.open("a", encoding="utf-8") as stream:
        stream.write(
            "tools:\n"
            "  bash_default_timeout_seconds: 450\n"
            "  bash_max_timeout_seconds: 300\n"
        )
    overridden = cli.Config.from_yaml(override_path)
    summary = cli._config_summary(overridden, override_path)["tools"]
    assert summary["bash_default_timeout_seconds"] == 450
    assert "bash_max_timeout_seconds" not in summary
    assert "bash_max_timeout_seconds" not in overridden.tools.model_dump()

    invalid_path = tmp_path / "invalid.yaml"
    _write_config(invalid_path)
    with invalid_path.open("a", encoding="utf-8") as stream:
        stream.write("tools:\n  bash_default_timeout_seconds: 0\n")
    with pytest.raises(ValueError, match="bash_default_timeout_seconds"):
        cli.Config.from_yaml(invalid_path)


def test_config_mcp_deferred_loading_defaults_on_and_can_be_disabled(
    tmp_path: Path,
) -> None:
    default_path = tmp_path / "default.yaml"
    _write_config(default_path)
    assert (
        cli.Config.from_yaml(default_path).tools.mcp.deferred_loading_enabled
        is True
    )

    override_path = tmp_path / "override.yaml"
    _write_config(override_path)
    with override_path.open("a", encoding="utf-8") as f:
        f.write("tools:\n")
        f.write("  mcp:\n")
        f.write("    deferred_loading_enabled: false\n")
    assert (
        cli.Config.from_yaml(override_path).tools.mcp.deferred_loading_enabled
        is False
    )


def test_enable_playwright_migrates_managed_timeout_defaults(tmp_path: Path) -> None:
    mcp_path = tmp_path / "mcp.json"
    mcp_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "playwright": {
                        "command": "npx",
                        "args": [
                            "-y",
                            "@playwright/mcp@latest",
                            "--timeout-navigation",
                            "60000",
                        ],
                        "disabled": True,
                        "execute_timeout": 60,
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    cli._enable_playwright_in_mcp(mcp_path)

    playwright = json.loads(mcp_path.read_text(encoding="utf-8"))["mcpServers"][
        "playwright"
    ]
    assert playwright["disabled"] is False
    assert playwright["execute_timeout"] == 45.0
    assert playwright["args"][-2:] == ["--timeout-navigation", "30000"]
    assert playwright["args"].count("--timeout-navigation") == 1


def test_enable_playwright_preserves_custom_execute_timeout(tmp_path: Path) -> None:
    mcp_path = tmp_path / "mcp.json"
    mcp_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "playwright": {
                        "command": "npx",
                        "args": ["-y", "@playwright/mcp@latest"],
                        "execute_timeout": 90,
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    cli._enable_playwright_in_mcp(mcp_path)

    playwright = json.loads(mcp_path.read_text(encoding="utf-8"))["mcpServers"][
        "playwright"
    ]
    assert playwright["execute_timeout"] == 90
    assert playwright["args"][-2:] == ["--timeout-navigation", "30000"]


def test_config_parallel_tool_timeout_defaults_and_overrides(tmp_path: Path) -> None:
    default_path = tmp_path / "default.yaml"
    _write_config(default_path)
    assert cli.Config.from_yaml(default_path).agent.parallel_tool_timeout_seconds == 1800.0

    override_path = tmp_path / "override.yaml"
    _write_config(override_path)
    with override_path.open("a", encoding="utf-8") as f:
        f.write("parallel_tool_timeout_seconds: 12.5\n")

    assert cli.Config.from_yaml(override_path).agent.parallel_tool_timeout_seconds == 12.5

    disabled_path = tmp_path / "disabled.yaml"
    _write_config(disabled_path)
    with disabled_path.open("a", encoding="utf-8") as f:
        f.write("parallel_tool_timeout_seconds: 0\n")

    assert cli.Config.from_yaml(disabled_path).agent.parallel_tool_timeout_seconds == 0


def test_context_resource_dedup_defaults_on_and_can_be_disabled(tmp_path: Path) -> None:
    default_path = tmp_path / "default.yaml"
    _write_config(default_path)
    assert cli.Config.from_yaml(default_path).agent.context_resource_dedup_enabled is True

    disabled_path = tmp_path / "disabled.yaml"
    _write_config(disabled_path)
    with disabled_path.open("a", encoding="utf-8") as stream:
        stream.write("context_resource_dedup_enabled: false\n")

    assert cli.Config.from_yaml(disabled_path).agent.context_resource_dedup_enabled is False


def test_cmd_doctor_json_returns_structured_status(monkeypatch, capsys) -> None:
    async def fake_api_status(_config):
        return cli._doctor_check("ok", "api ok")

    monkeypatch.setattr(cli, "_doctor_config_status", lambda: (cli._doctor_check("ok", "config ok"), object()))
    monkeypatch.setattr(cli, "_doctor_prompt_status", lambda _config: cli._doctor_check("ok", "prompts ok"))
    monkeypatch.setattr(cli, "_doctor_api_status", fake_api_status)
    monkeypatch.setattr(cli, "_doctor_sandbox_status", lambda: cli._doctor_check("ok", "sandbox ok"))
    monkeypatch.setattr(cli, "_doctor_mcp_status", lambda: cli._doctor_check("warning", "mcp missing"))
    monkeypatch.setattr(cli, "_doctor_browser_status", lambda: cli._doctor_check("warning", "browser missing"))
    monkeypatch.setattr(cli, "_doctor_obsidian_status", lambda: cli._doctor_check("warning", "obsidian missing"))

    exit_code = asyncio.run(cli.cmd_doctor(json_output=True))

    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["checks"]["api"]["message"] == "api ok"


def test_cli_api_probe_is_capped_and_disables_thinking(monkeypatch) -> None:
    class CapturingClient:
        def __init__(self) -> None:
            self.kwargs = None

        async def generate(self, **kwargs):
            self.kwargs = kwargs
            return SimpleNamespace(content="ok")

    client = CapturingClient()
    captured = {}

    def fake_resolve_model_client(resolved_client, **kwargs):
        captured.update(kwargs)
        return resolved_client, {"mode": "test"}

    monkeypatch.setattr(cli, "resolve_model_client", fake_resolve_model_client)
    response = asyncio.run(cli._probe_llm_api(client))

    assert response.content == "ok"
    assert captured["max_output_tokens_cap"] == 8_192
    assert client.kwargs["call_kind"] == "utility"
    assert client.kwargs["thinking_enabled"] is False
    assert client.kwargs["messages"][0].role == "user"
    assert client.kwargs["messages"][0].content == "hi"


def test_cmd_doctor_json_returns_nonzero_on_error(monkeypatch, capsys) -> None:
    async def fake_api_status(_config):
        return cli._doctor_check("skipped", "no config")

    monkeypatch.setattr(cli, "_doctor_config_status", lambda: (cli._doctor_check("error", "missing"), None))
    monkeypatch.setattr(cli, "_doctor_api_status", fake_api_status)
    monkeypatch.setattr(cli, "_doctor_sandbox_status", lambda: cli._doctor_check("ok", "sandbox ok"))
    monkeypatch.setattr(cli, "_doctor_mcp_status", lambda: cli._doctor_check("warning", "mcp missing"))
    monkeypatch.setattr(cli, "_doctor_browser_status", lambda: cli._doctor_check("warning", "browser missing"))
    monkeypatch.setattr(cli, "_doctor_obsidian_status", lambda: cli._doctor_check("warning", "obsidian missing"))

    exit_code = asyncio.run(cli.cmd_doctor(json_output=True))

    assert exit_code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["checks"]["config"]["status"] == "error"


def test_main_returns_run_agent_exit_code(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    monkeypatch.setattr(cli, "WorkspaceRegistry", lambda: WorkspaceRegistry(tmp_path / "workspaces.json"))

    async def fake_run_agent(*args, **kwargs):
        assert args[0] == tmp_path
        assert kwargs["task"] == "do work"
        assert kwargs["verify_api"] is False
        assert kwargs["json_summary"] is True
        assert kwargs["deep_think"] is True
        assert kwargs["force_plan_start"] is True
        assert "completion_gate_enabled" not in kwargs
        assert kwargs["goal_autopilot_enabled"] is False
        assert kwargs["initial_goal"] == "ship goal"
        return 7

    monkeypatch.setattr(cli, "parse_args", lambda: argparse.Namespace(
        command=None,
        workspace=str(tmp_path),
        task="do work",
        goal="ship goal",
        json=True,
        no_verify_api=True,
        deep_think=True,
        force_plan_start=True,
        no_goal_autopilot=True,
        no_sandbox=False,
    ))
    monkeypatch.setattr(cli.Config, "_ensure_user_config", lambda: config_path)
    monkeypatch.setattr(
        cli.Config,
        "from_yaml",
        lambda _path: SimpleNamespace(llm=SimpleNamespace(api_key="sk-test-key")),
    )
    monkeypatch.setattr(cli, "run_agent", fake_run_agent)

    assert cli.main() == 7


def test_main_persists_code_workspace_type_without_creating_output(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    workspace = tmp_path / "project"
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)

    async def fake_run_agent(*args, **kwargs):
        return 0

    monkeypatch.setattr(
        cli,
        "parse_args",
        lambda: argparse.Namespace(
            command=None,
            workspace=str(workspace),
            workspace_type="code",
            task="inspect code",
            goal=None,
            json=False,
            no_verify_api=True,
            deep_think=False,
            force_plan_start=False,
            no_goal_autopilot=True,
            no_sandbox=False,
        ),
    )
    monkeypatch.setattr(cli.Config, "_ensure_user_config", lambda: config_path)
    monkeypatch.setattr(
        cli.Config,
        "from_yaml",
        lambda _path: SimpleNamespace(llm=SimpleNamespace(api_key="sk-test-key")),
    )
    monkeypatch.setattr(cli, "run_agent", fake_run_agent)

    assert cli.main() == 0
    assert WorkspaceRegistry().get(workspace).task_type == "code"
    assert not (workspace / "output").exists()


def test_cmd_goal_persists_workspace_goal(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    assert cli.cmd_goal(workspace, action="set", text=["Ship", "goal"], json_output=True) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["goal"]["objective"] == "Ship goal"
    assert first["goal"]["status"] == "active"

    assert cli.cmd_goal(
        workspace,
        action="complete",
        evidence=["uv run pytest tests/ -q passed"],
        json_output=True,
    ) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["goal"]["status"] == "complete"
    assert second["goal"]["evidence"] == ["uv run pytest tests/ -q passed"]
    assert second["goal"]["completedBy"] == "cli"

    stored = cli._load_goal_state(workspace)
    assert stored is not None
    assert stored.status == "complete"
    assert stored.evidence == ["uv run pytest tests/ -q passed"]


def test_cmd_goal_can_persist_goal_in_session_log(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    assert cli.cmd_goal(
        workspace,
        action="set",
        text=["Ship", "session", "goal"],
        session_id="cli-goal-session",
        json_output=True,
    ) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["goal"]["objective"] == "Ship session goal"
    assert result["resumed"] is False

    restored = SessionLog.open(
        tmp_path / "home" / ".box-agent" / "sessions",
        session_id="cli-goal-session",
        cwd=workspace,
    )
    assert restored.replay().goal["objective"] == "Ship session goal"
    restored.close()
