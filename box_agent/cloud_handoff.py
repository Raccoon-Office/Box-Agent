"""Instructions and result validation for a local conversation handoff."""

import json
import logging
import re
from pathlib import Path

from box_agent.config import Config
from box_agent.kernel.ports import FilteredResponse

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
        self._carry = ""
        self.deferred = ""

    def begin(self) -> None:
        self._tail = self._carry = self.deferred

    def release(self) -> str:
        # During a stream the tail already includes any unflushed carry.
        # Between streams only the committed cutoff remains.
        pending = self._tail or self.deferred
        self._tail = self.deferred = ""
        return pending

    def push(self, chunk: str) -> str:
        text = self._tail + chunk
        self._tail = text[-self._TAIL_LIMIT:]
        ready = text[:-self._TAIL_LIMIT]
        self.deferred = self.deferred[len(ready):]
        return ready

    def finish(self, text: str, *, truncated: bool, interrupted: bool) -> FilteredResponse:
        """Keep raw cutoffs durable. Only a confirmed repair revises an earlier suffix."""
        original = self._carry + text
        tail = self.release()
        sent = original[:len(original) - len(tail)]
        if interrupted:
            return FilteredResponse(tail, text)
        if truncated:
            ready, self.deferred = self._split(tail)
            # A continuation can extend the pending suffix without yet
            # revealing any new text. Keep the original answer's identity.
            if not self._carry and not (sent + ready).strip():
                ready += self.release()
        else:
            ready = self._correct(tail)
        display = sent + ready
        history = display + self.deferred
        if history.startswith(self._carry):
            return FilteredResponse(ready, history[len(self._carry):])
        return FilteredResponse(ready, history, replaced_suffix=self._carry)

    def _split(self, tail: str) -> tuple[str, str]:
        """Defer only a possible prefix of the malformed separator across length cuts."""
        marker = r'\n\ndependency_paths"'
        for index, char in enumerate(tail):
            if char != "\\":
                continue
            suffix = tail[index:]
            if marker.startswith(suffix) or (
                suffix.startswith(marker)
                and re.fullmatch(r'\s*(?::\s*(?:\[\s*(?:\]\s*)?)?)?', suffix[len(marker):])
            ):
                return tail[:index], suffix
        return self._correct(tail), ""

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
