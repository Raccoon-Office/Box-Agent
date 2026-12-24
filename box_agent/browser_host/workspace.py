"""Workspace operations exposed to the local browser."""

import os
import sys
from pathlib import Path

from ..auth import AUTH_TOKEN_ENV_VARS
from ..tools.bash_tool import BashTool

MAX_PREVIEW = 128 * 1024
PRIVATE_ENV = (*AUTH_TOKEN_ENV_VARS, "BOX_AGENT_HOME", "OPENAI_API_KEY", "ANTHROPIC_API_KEY")


def configure_shell(shell: BashTool, bash: Path | None) -> None:
    env: dict[str, str | None] = {
        "BOX_AGENT_PYTHON": sys.executable,
        "VIRTUAL_ENV": sys.prefix if sys.prefix != sys.base_prefix else None,
        "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", ""),
    }
    if os.name == "nt":
        if bash is None or not bash.is_file():
            raise ValueError("请指定 Git Bash 的 usr/bin/bash.exe 路径。")
        env["BOX_AGENT_BUNDLED_BASH"] = str(bash)
    shell.update_runtime_env(env)
    shell.update_runtime_env(dict.fromkeys(PRIVATE_ENV))
    if os.name == "nt" and shell.shell_name != "bash":
        raise ValueError("未找到 Git Bash。")


def paths(root: Path, values: list[str], *, canonical: bool = False) -> list[Path]:
    if not isinstance(values, list) or len(values) > 256:
        raise ValueError("无效路径列表。")
    result = []
    for value in values:
        if not isinstance(value, str) or not value or len(value) > 4096 or "\0" in value:
            raise ValueError("无效路径。")
        path = (root / Path(value).expanduser()).resolve(strict=False)
        if canonical and (not Path(value).is_absolute() or path != Path(value)):
            raise ValueError("路径已发生变化。")
        result.append(path)
    return result


def path_info(root: Path, values: list[str]) -> list[dict]:
    return [{"path": str(p), "isDirectory": p.is_dir()} for p in paths(root, values)]


def list_files(root: Path) -> list[dict]:
    files = []
    for entry in root.iterdir():
        try:
            if entry.is_symlink() or not entry.resolve().is_relative_to(root):
                continue
            directory = entry.is_dir()
            if directory or entry.is_file():
                files.append({
                    "name": entry.name, "directory": directory,
                    "size": 0 if directory else entry.stat().st_size,
                })
        except OSError:
            continue
    return sorted(files, key=lambda item: (not item["directory"], item["name"].casefold()))


def preview(root: Path, path: str) -> str:
    target = (root / path).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        raise ValueError("只能预览工作区内的文件。")
    with target.open("rb") as stream:
        data = stream.read(MAX_PREVIEW + 1)
    if len(data) > MAX_PREVIEW or b"\0" in data:
        raise ValueError("仅支持预览 128 KiB 以内的 UTF-8 文本。")
    return data.decode("utf-8-sig")


def desktop_path() -> Path:
    """Ask the shell for the redirected Desktop without enumerating it."""
    if os.name == "nt":
        import ctypes

        path = ctypes.create_unicode_buffer(260)
        # CSIDL_DESKTOPDIRECTORY | CSIDL_FLAG_DONT_VERIFY, current user.
        if ctypes.windll.shell32.SHGetFolderPathW(None, 0x4010, None, 0, path) == 0 and path.value:
            return Path(path.value)
    return Path.home() / "Desktop"
