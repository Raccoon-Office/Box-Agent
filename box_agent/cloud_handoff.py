"""Instructions and result validation for a local conversation handoff."""

import json
import logging
import re
from pathlib import Path

from box_agent.config import Config
from box_agent.kernel.ports import FilteredResponse, NORMAL_FINISH_REASONS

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
    """Keep only the tail of one model output that may contain a misplaced empty dependency list."""

    _TAIL_LIMIT = 64

    def __init__(self) -> None:
        self._tail = ""

    def begin(self) -> None:
        self._tail = ""

    def release(self) -> str:
        pending, self._tail = self._tail, ""
        return pending

    def push(self, chunk: str) -> str:
        text = self._tail + chunk
        self._tail = text[-self._TAIL_LIMIT:]
        return text[:-self._TAIL_LIMIT]

    def finish(self, text: str, *, allow_repair: bool) -> FilteredResponse:
        """Flush the buffered tail, repairing only on a confirmed single-stream completion."""
        tail = self.release()
        if not allow_repair:
            return FilteredResponse(tail, text)
        ready = self._correct(tail)
        history_text = text[:len(text) - len(tail)] + ready if tail else text
        return FilteredResponse(ready, history_text)

    @staticmethod
    def _correct(tail: str) -> str:
        # A model can continue a long instruction with two escaped newlines
        # instead of closing it and opening the next key. Never infer files,
        # complete a truncated array, or relax the final object validator.
        corrected, count = re.subn(
            r'\\n\\ndependency_paths"\s*:\s*\[\s*\]\s*\}\s*\Z',
            '","dependency_paths":[]}', tail,
        )
        if count:
            logging.getLogger(__name__).info("Cloud handoff normalized empty dependency list separator")
        return corrected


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
