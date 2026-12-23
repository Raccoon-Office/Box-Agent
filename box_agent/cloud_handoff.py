"""Instructions and result validation for a local conversation handoff."""

import json
import logging
import re
from pathlib import Path

from box_agent.config import Config

MAX_HANDOFF_FILES = 20


def cloud_handoff_template(ui_language: str) -> str:
    """Read the selected language while ACP still reserves the session."""
    path = Config.get_bundled_config_dir() / "cloud_handoff.md"
    template = path.read_text(encoding="utf-8-sig").strip()
    chinese, _, english = template.partition("\n## en\n")
    if not chinese.startswith("## zh\n") or not english.strip():
        raise ValueError("Cloud handoff template requires Chinese and English sections")
    text = chinese.removeprefix("## zh\n") if ui_language in {"zh", "zh-tw"} else english
    return text.strip().replace("{{max_files}}", str(MAX_HANDOFF_FILES))


def cloud_handoff_instruction(template: str, workspace: Path) -> str:
    return template.replace("{{workspace}}", repr(str(workspace)))


class CloudHandoffStreamNormalizer:
    """Keep only the tail that may contain a misplaced empty dependency list."""

    _TAIL_LIMIT = 64

    def __init__(self) -> None:
        self._tail = ""

    def push(self, chunk: str) -> str:
        text = self._tail + chunk
        self._tail = text[-self._TAIL_LIMIT:]
        return text[:-self._TAIL_LIMIT]

    @property
    def buffered_text(self) -> str:
        return self._tail

    def take_tail(self) -> str:
        """Consume buffered text without repairing an interrupted response."""
        tail, self._tail = self._tail, ""
        return tail

    def split_for_continuation(self) -> tuple[str, str]:
        """Defer only a possible prefix of the malformed separator across length cuts."""
        tail = self._tail
        marker = r'\n\ndependency_paths"'
        for index, char in enumerate(tail):
            if char != "\\":
                continue
            suffix = tail[index:]
            if marker.startswith(suffix) or (
                suffix.startswith(marker)
                and re.fullmatch(r'\s*(?::\s*(?:\[\s*(?:\]\s*)?)?)?', suffix[len(marker):])
            ):
                self._tail = ""
                return tail[:index], suffix
        return "".join(self.finish()), ""

    def finish(self) -> list[str]:
        # A model can continue a long instruction with two escaped newlines
        # instead of closing it and opening the next key. Never infer files,
        # complete a truncated array, or relax the final object validator.
        tail = self.take_tail()
        corrected, count = re.subn(
            r'\\n\\ndependency_paths"\s*:\s*\[\s*\]\s*\}\s*\Z',
            '","dependency_paths":[]}', tail,
        )
        if count:
            logging.getLogger(__name__).info("Cloud handoff normalized empty dependency list separator")
        return [corrected] if corrected else []


def validate_cloud_handoff(content: str) -> None:
    """Reject incomplete JSON and unusable local dependency references."""
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON field")
            result[key] = value
        return result

    try:
        value = json.loads(content, object_pairs_hook=unique_object)
    except (ValueError, TypeError) as exc:
        raise ValueError("Cloud handoff must be a JSON object") from exc
    if not isinstance(value, dict) or set(value) != {"instruction", "dependency_paths"}:
        raise ValueError("Cloud handoff requires instruction and dependency_paths only")
    if not isinstance(value["instruction"], str) or not value["instruction"].strip():
        raise ValueError("Cloud handoff instruction must be nonempty")
    paths = value["dependency_paths"]
    if not isinstance(paths, list):
        raise ValueError("Cloud handoff dependency_paths must be a list")
    if len(paths) > 1_000:
        raise ValueError("Too many cloud handoff path entries")
    canonical_files: set[Path] = set()
    for path in paths:
        if not isinstance(path, str) or not path.strip() or "\x00" in path:
            raise ValueError("Cloud handoff dependency paths must be nonempty strings")
        try:
            candidate = Path(path)
            valid = candidate.is_absolute() and candidate.is_file()
            if valid:
                canonical_files.add(candidate.resolve(strict=True))
        except (OSError, RuntimeError, ValueError):
            valid = False
        if not valid:
            raise ValueError("Cloud handoff dependencies must be existing absolute file paths")
        if len(canonical_files) > MAX_HANDOFF_FILES:
            raise ValueError(f"Cloud handoff supports at most {MAX_HANDOFF_FILES} distinct files")
