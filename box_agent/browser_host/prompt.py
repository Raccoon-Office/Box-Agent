"""Assemble the browser's base prompt from native session templates."""

from __future__ import annotations

import os
import platform
import sys
from pathlib import Path

from ..config import Config
from ..env_context import EnvContext
from ..session_assembly import build_session_prompt
from ..tools.base import Tool
from ..tools.runtime import SkillRuntimeContext, build_skill_runtime_context
from ..tools.skill_loader import SKILL_SLOT_SENTINEL


def desktop_path() -> Path:
    """Ask the shell for the redirected Desktop without enumerating it."""
    if os.name == "nt":
        import ctypes

        path = ctypes.create_unicode_buffer(260)
        # CSIDL_DESKTOPDIRECTORY | CSIDL_FLAG_DONT_VERIFY, current user.
        if ctypes.windll.shell32.SHGetFolderPathW(None, 0x4010, None, 0, path) == 0 and path.value:
            return Path(path.value)
    return Path.home() / "Desktop"


def build_browser_prompt(
    tools: dict[str, Tool], config: Config, *, runtime: SkillRuntimeContext | None = None,
) -> str:
    """Render only the capabilities available for this turn, never profile credentials."""
    path = Config.find_prompt_file(config.agent.system_prompt_path, "system_prompt.md")
    if path is None:
        path = Config.get_bundled_config_dir() / "system_prompt.md"
    template = path.read_text(encoding="utf-8")
    loader = getattr(tools.get("get_skill"), "skill_loader", None)
    sandbox_mode = "execute_code" in tools
    prompt = build_session_prompt(
        config, template, workspace=None, session_mode="general",
        available_tools=frozenset(tools), shell_name=getattr(tools.get("bash"), "shell_name", None),
        env_context=EnvContext(platform=platform.system()),
        sandbox_mode=sandbox_mode, skills_slot=loader is not None,
        skill_runtime_context=runtime or build_skill_runtime_context(
            sandbox_mode=sandbox_mode, shell_python_path=Path(sys.executable),
        ),
    )
    if loader is not None:
        prompt = prompt.replace(SKILL_SLOT_SENTINEL, loader.get_skills_metadata_prompt())
    return prompt
