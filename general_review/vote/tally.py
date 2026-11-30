"""Deterministic merge, filter, vote tally and verdict for the G2 vote review.

This module is pure standard-library Python. It never calls an LLM, so the
decision of which findings reach a human is reproducible from the recorded
hunter findings and verifier votes alone.

Rules implemented here (see ``general_review/vote/README.md``):

* Style-only categories and findings in excluded (vendored) paths are dropped
  before voting.
* A finding whose line is past the end of its file is remapped when it is a
  ``diff.patch`` line of the same file, else dropped as unlocatable. Verifier
  evidence citing a location that does not exist is discarded.
* Findings merge only when different lenses report the same file and category
  within ``LINE_WINDOW`` lines with similar titles; anything else is voted on
  separately, and merged reports are kept whole in ``merged_from``.
* A finding is posted when CONFIRMED votes reach ``ceil(2K/3)`` of the K
  requested verifiers. Missing, malformed or evidence-free votes are UNSURE.
* A P0/P1 finding with at least one confirmation but below the threshold is
  kept as "disputed" for human review instead of being dropped. So is a P0-P2
  finding no verifier decided either way (every vote missing or UNSURE).
* Final severity is the median of the confirming verifiers' severities; ties
  resolve toward the more severe level.
* A majority of confirmers calling the trigger "contrived" caps a non-P0
  finding at P3: the defect may be real, but it does not block.
* A finding outside the changed lines of the merge-base diff is Pre-existing
  and only blocks when it is P0. A target-interaction finding is exempt: it is
  caused by this change meeting the target branch, wherever its line falls.
"""

from __future__ import annotations

import fnmatch
import hashlib
import math
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence

SEVERITIES: tuple[str, ...] = ("P0", "P1", "P2", "P3")
BLOCKING_SEVERITIES = frozenset({"P0", "P1", "P2"})
DROPPED_CATEGORIES = frozenset({"style", "naming", "formatting", "cleanup"})
VERDICTS = frozenset({"CONFIRMED", "REJECTED", "UNSURE"})
REACHABILITY = frozenset({"normal", "edge", "contrived"})
TARGET_INTERACTION = "target-interaction"
LINE_WINDOW = 3

POSTED = "posted"
DISPUTED = "disputed"
DROPPED = "dropped"


def _severity_rank(severity: str) -> int:
    return SEVERITIES.index(severity)


def _normalize_severity(value: Any) -> str | None:
    text = str(value or "").strip().upper()
    return text if text in SEVERITIES else None


def _normalize_path(value: Any) -> str:
    text = str(value or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


@dataclass
class Finding:
    id: str
    file: str
    line: int
    category: str
    severity: str
    title: str
    trigger: str
    impact: str
    evidence: str
    suggestion: str
    lenses: list[str] = field(default_factory=list)
    instances: list[dict[str, Any]] = field(default_factory=list)
    # Changed line that makes this defect reachable, when ``file:line`` is unchanged code.
    change_location: dict[str, Any] | None = None
    # Near-duplicates folded into this finding, kept whole for audit.
    merged_from: list[dict[str, Any]] = field(default_factory=list)
    # "merged" when file/line point into the context pack's merged view, else the PR head.
    view: str = "head"
    # Posted or disputed in an earlier round and re-verified against this head.
    carried: bool = False

    def fingerprint(self) -> str:
        """Best-effort identity across review rounds (line numbers drift)."""

        title = re.sub(r"\s+", " ", self.title.strip().lower())
        raw = f"{self.file}|{self.category}|{title}"
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "file": self.file,
            "line": self.line,
            "category": self.category,
            "severity": self.severity,
            "title": self.title,
            "trigger": self.trigger,
            "impact": self.impact,
            "evidence": self.evidence,
            "suggestion": self.suggestion,
            "lenses": list(self.lenses),
            "instances": list(self.instances),
            "change_location": dict(self.change_location) if self.change_location else None,
            "merged_from": [dict(item) for item in self.merged_from],
            "view": self.view,
            "carried": self.carried,
            "fingerprint": self.fingerprint(),
        }


@dataclass(frozen=True)
class Vote:
    finding_id: str
    voter: str
    verdict: str
    severity: str | None
    evidence: tuple[dict[str, Any], ...]
    reason: str
    reachability: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "finding_id": self.finding_id,
            "voter": self.voter,
            "verdict": self.verdict,
            "severity": self.severity,
            "evidence": [dict(item) for item in self.evidence],
            "reason": self.reason,
            "reachability": self.reachability,
        }


@dataclass
class Outcome:
    finding: Finding
    status: str
    confirmations: int
    required: int
    voters: int
    severity: str
    pre_existing: bool
    votes: list[Vote]
    reachability_capped: bool = False

    @property
    def label(self) -> str:
        if self.pre_existing:
            return "Pre-existing"
        return "Important" if self.severity in BLOCKING_SEVERITIES else "Nit"

    @property
    def blocking(self) -> bool:
        if self.status != POSTED:
            return False
        if self.pre_existing:
            return self.severity == "P0"
        return self.severity in BLOCKING_SEVERITIES

    def to_dict(self) -> dict[str, Any]:
        return {
            "finding": self.finding.to_dict(),
            "status": self.status,
            "confirmations": self.confirmations,
            "required": self.required,
            "voters": self.voters,
            "severity": self.severity,
            "label": self.label,
            "pre_existing": self.pre_existing,
            "blocking": self.blocking,
            "reachability_capped": self.reachability_capped,
            "votes": [vote.to_dict() for vote in self.votes],
        }


def parse_findings(raw: Any, *, lens: str, id_prefix: str) -> tuple[list[Finding], list[str]]:
    """Validate one hunter's JSON payload. Malformed items are reported, not guessed."""

    errors: list[str] = []
    items = raw.get("findings") if isinstance(raw, Mapping) else None
    if not isinstance(items, list):
        return [], [f"{lens}: payload has no 'findings' list"]
    findings: list[Finding] = []
    for index, item in enumerate(items):
        where = f"{lens}[{index}]"
        if not isinstance(item, Mapping):
            errors.append(f"{where}: finding is not an object")
            continue
        path = _normalize_path(item.get("file"))
        line = _positive_int(item.get("line"))
        severity = _normalize_severity(item.get("severity"))
        title = str(item.get("title") or "").strip()
        if not path or line is None or severity is None or not title:
            errors.append(f"{where}: requires file, positive line, severity P0-P3 and title")
            continue
        raw_instances = item.get("instances") or []
        if not isinstance(raw_instances, list):
            errors.append(f"{where}: 'instances' must be a list")
            continue
        instances = []
        for instance in raw_instances:
            if isinstance(instance, Mapping):
                instance_path = _normalize_path(instance.get("file"))
                instance_line = _positive_int(instance.get("line"))
                if instance_path and instance_line is not None:
                    instances.append({"file": instance_path, "line": instance_line})
        change = item.get("change_location")
        change_location = None
        if isinstance(change, Mapping):
            change_path = _normalize_path(change.get("file"))
            change_line = _positive_int(change.get("line"))
            if change_path and change_line is not None:
                change_location = {"file": change_path, "line": change_line}
        findings.append(Finding(
            id=f"{id_prefix}{index + 1}",
            file=path,
            line=line,
            category=str(item.get("category") or "correctness").strip().lower(),
            severity=severity,
            title=title,
            trigger=str(item.get("trigger") or "").strip(),
            impact=str(item.get("impact") or "").strip(),
            evidence=str(item.get("evidence") or "").strip(),
            suggestion=str(item.get("suggestion") or "").strip(),
            lenses=[lens],
            instances=instances,
            change_location=change_location,
        ))
    return findings, errors


def filter_findings(findings: Iterable[Finding]) -> tuple[list[Finding], list[dict[str, str]]]:
    """Drop style-only categories."""

    kept: list[Finding] = []
    dropped: list[dict[str, str]] = []
    for finding in findings:
        if finding.category in DROPPED_CATEGORIES:
            dropped.append({"id": finding.id, "reason": f"category '{finding.category}' is not reviewed"})
        else:
            kept.append(finding)
    return kept, dropped


def finding_from_dict(data: Mapping[str, Any]) -> Finding:
    """Rebuild a finding recorded in an earlier round's votes.json."""

    names = {name for name in Finding.__dataclass_fields__}
    values = {key: value for key, value in data.items() if key in names}
    values.setdefault("lenses", [])
    values.setdefault("instances", [])
    for name in ("trigger", "impact", "evidence", "suggestion"):
        values.setdefault(name, "")
    return Finding(**values)


def carry_previous(
    findings: Sequence[Finding], previous: Sequence[Finding],
) -> tuple[list[Finding], list[dict[str, str]]]:
    """Put earlier rounds' posted and disputed findings back to the vote.

    Skipping them as "already posted" would let an unfixed blocker vanish from the
    verdict, so each is re-verified against this head: it stays only if verifiers
    confirm it again. A new report of the same finding (same fingerprint) is folded
    into the carried one instead of being posted twice.
    """

    carried = []
    for index, item in enumerate(previous, start=1):
        clone = Finding(**{**item.__dict__, "id": f"prev-{index}", "carried": True,
                           "lenses": list(item.lenses), "instances": list(item.instances),
                           "merged_from": list(item.merged_from)})
        carried.append(clone)
    by_fingerprint = {item.fingerprint(): item for item in carried}
    fresh: list[Finding] = []
    folded: list[dict[str, str]] = []
    for finding in findings:
        match = by_fingerprint.get(finding.fingerprint())
        if match is None:
            fresh.append(finding)
            continue
        for lens in finding.lenses:
            if lens not in match.lenses:
                match.lenses.append(lens)
        folded.append({"id": finding.id, "reason": "same finding as one carried over from the previous round"})
    return fresh + carried, folded


LineCount = Callable[[str], "int | None"]
"""Number of lines in a repo-relative file as the agents see it, or None when it does not exist."""


def patch_line_map(diff_text: str) -> dict[int, tuple[str, int]]:
    """Map 1-based lines of a unified diff to (new-side file, new-side line).

    Hunters read the diff as ``diff.patch`` and sometimes cite its line numbers
    instead of the source file's. Only added and context lines have a new-side line.
    """

    result: dict[int, tuple[str, int]] = {}
    current: str | None = None
    new_line = 0
    in_hunk = False
    for number, line in enumerate(diff_text.splitlines(), start=1):
        if line.startswith("diff --git "):
            current, in_hunk = None, False
            continue
        if not in_hunk and line.startswith("+++ "):
            current = _new_side_path(line)
            continue
        match = _HUNK_RE.match(line)
        if match:
            new_line, in_hunk = int(match.group(1)), True
            continue
        if not in_hunk or current is None:
            continue
        if line.startswith("+") or line.startswith(" "):
            result[number] = (current, new_line)
            new_line += 1
        elif not line.startswith("-") and not line.startswith("\\"):
            in_hunk = False
    return result


def _locate(path: str, line: int, line_count: LineCount, patch_map: Mapping[int, tuple[str, int]]) -> tuple[int | None, str]:
    """Return a valid line for ``path`` (remapped from a diff.patch line when needed) and why."""

    total = line_count(path)
    if total is None:
        return None, f"{path} does not exist in the reviewed tree"
    if line <= max(total, 1):
        return line, ""
    mapped = patch_map.get(line)
    if mapped is not None and mapped[0] == path and mapped[1] <= max(total, 1):
        return mapped[1], f"remapped diff.patch line {line} to {path}:{mapped[1]}"
    return None, f"{path}:{line} is past the end of the file ({total} lines)"


def locate_findings(
    findings: Iterable[Finding], *, line_count: LineCount, patch_map: Mapping[int, tuple[str, int]] | None = None,
    merged_line_count: LineCount | None = None,
) -> tuple[list[Finding], list[dict[str, str]], list[dict[str, str]]]:
    """Check every finding points at a real line before verifiers spend tokens on it.

    Returns (kept, dropped, remapped). A line past the end of the file that is a
    diff.patch line of the same file is remapped; any other bad location is dropped,
    because the Pre-existing label and the verifiers both depend on it.
    """

    patch_map = patch_map or {}
    kept: list[Finding] = []
    dropped: list[dict[str, str]] = []
    remapped: list[dict[str, str]] = []
    for finding in findings:
        # A merged-view location is checked against the merged file; the diff only
        # describes the PR head, so its line numbers never remap a merged-view finding.
        merged_view = finding.view == "merged" and merged_line_count is not None
        view_count = merged_line_count if merged_view else line_count
        view_map = {} if merged_view else patch_map
        line, note = _locate(finding.file, finding.line, view_count, view_map)
        if line is None:
            dropped.append({"id": finding.id, "reason": f"unlocatable: {note}"})
            continue
        if line != finding.line:
            remapped.append({"id": finding.id, "note": note})
            finding.line = line
        instances = []
        for instance in finding.instances:
            instance_line, _ = _locate(instance["file"], instance["line"], view_count, view_map)
            if instance_line is not None:
                instances.append({"file": instance["file"], "line": instance_line})
        finding.instances = instances
        if finding.change_location:
            change_line, _ = _locate(
                finding.change_location["file"], finding.change_location["line"], line_count, patch_map,
            )
            finding.change_location = (
                {"file": finding.change_location["file"], "line": change_line} if change_line is not None else None
            )
        kept.append(finding)
    return kept, dropped, remapped


def matches_any(path: str, patterns: Iterable[str]) -> bool:
    path = _normalize_path(path)
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns)


def drop_excluded(
    findings: Iterable[Finding], patterns: Sequence[str],
) -> tuple[list[Finding], list[dict[str, str]]]:
    """Excluded paths (vendored code) are readable context, never review targets."""

    kept: list[Finding] = []
    dropped: list[dict[str, str]] = []
    for finding in findings:
        if patterns and matches_any(finding.file, patterns):
            dropped.append({"id": finding.id, "reason": f"{finding.file} is in an excluded path"})
        else:
            finding.instances = [item for item in finding.instances if not matches_any(item["file"], patterns)]
            kept.append(finding)
    return kept, dropped


TITLE_SIMILARITY = 0.5


def _bigrams(text: str) -> set[str]:
    compact = re.sub(r"\s+", "", text.lower())
    return {compact[index:index + 2] for index in range(len(compact) - 1)} or {compact}


def title_similarity(left: str, right: str) -> float:
    """Dice coefficient of character bigrams; works for English and Chinese titles alike."""

    a, b = _bigrams(left), _bigrams(right)
    return 2 * len(a & b) / (len(a) + len(b)) if a and b else 0.0


def _summary(finding: Finding) -> dict[str, Any]:
    return {name: getattr(finding, name) for name in (
        "id", "line", "severity", "title", "trigger", "impact", "evidence", "suggestion", "lenses",
    )}


def _is_duplicate(existing: Finding, finding: Finding, line_window: int) -> bool:
    # One hunter reporting two items means two issues; only different lenses can duplicate,
    # and even then the titles must describe the same defect, or both go to the vote.
    return (
        existing.file == finding.file
        and existing.category == finding.category
        and abs(existing.line - finding.line) <= line_window
        and not set(existing.lenses) & set(finding.lenses)
        and title_similarity(existing.title, finding.title) >= TITLE_SIMILARITY
    )


def merge_findings(findings: Sequence[Finding], *, line_window: int = LINE_WINDOW) -> list[Finding]:
    """Merge near-duplicate findings that different lenses reported about the same defect.

    The most severe report (then the earliest) stays primary; lenses and instances
    from merged duplicates are kept on it, and every merged report is kept whole in
    ``merged_from``. Anything less certain is voted on separately.
    """

    ordered = sorted(
        findings, key=lambda item: (item.file, item.category, item.line, _severity_rank(item.severity)),
    )
    merged: list[Finding] = []
    for finding in ordered:
        target = next((existing for existing in merged if _is_duplicate(existing, finding, line_window)), None)
        if target is None:
            merged.append(Finding(**{**finding.__dict__, "lenses": list(finding.lenses),
                                     "instances": list(finding.instances),
                                     "merged_from": list(finding.merged_from)}))
            continue
        if _severity_rank(finding.severity) < _severity_rank(target.severity):
            target.merged_from.append(_summary(target))  # the report losing primary is kept whole
            for name in ("id", "line", "severity", "title", "trigger", "impact", "evidence", "suggestion",
                         "change_location"):
                setattr(target, name, getattr(finding, name))
        else:
            target.merged_from.append(_summary(finding))
            if target.change_location is None:
                target.change_location = finding.change_location
        for lens in finding.lenses:
            if lens not in target.lenses:
                target.lenses.append(lens)
        for instance in finding.instances:
            if instance not in target.instances:
                target.instances.append(instance)
    return merged


def _as_list(value: Any) -> list[Any]:
    """Model output is untrusted: anything but a list counts as no entries."""

    return value if isinstance(value, list) else []


def _evidence_exists(entry: Mapping[str, Any], line_count: LineCount | None) -> bool:
    if line_count is None:
        return True
    total = line_count(entry["file"])
    return total is not None and entry["line"] <= max(total, 1)


def parse_votes(
    raw: Any, *, voter: str, finding_ids: Iterable[str], line_count: LineCount | None = None,
) -> tuple[list[Vote], list[str]]:
    """Validate one verifier's payload. Votes without real evidence count as UNSURE.

    With ``line_count``, evidence citing a missing file or a line past its end is
    discarded, so a vote cannot rest on a location nobody could have read.
    """

    expected = set(finding_ids)
    errors: list[str] = []
    items = raw.get("votes") if isinstance(raw, Mapping) else None
    if not isinstance(items, list):
        return [], [f"{voter}: payload has no 'votes' list"]
    votes: dict[str, Vote] = {}
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            errors.append(f"{voter}[{index}]: vote is not an object")
            continue
        finding_id = str(item.get("id") or "").strip()
        if finding_id not in expected:
            errors.append(f"{voter}[{index}]: unknown finding id '{finding_id}'")
            continue
        if finding_id in votes:
            errors.append(f"{voter}[{index}]: duplicate vote for '{finding_id}' ignored")
            continue
        verdict = str(item.get("verdict") or "").strip().upper()
        if verdict not in VERDICTS:
            verdict = "UNSURE"
        cited = [
            {"file": _normalize_path(entry.get("file")), "line": _positive_int(entry.get("line")),
             "note": str(entry.get("note") or "").strip()}
            for entry in _as_list(item.get("evidence"))
            if isinstance(entry, Mapping) and _normalize_path(entry.get("file"))
            and _positive_int(entry.get("line")) is not None
        ]
        evidence = tuple(entry for entry in cited if _evidence_exists(entry, line_count))
        if len(evidence) < len(cited):
            errors.append(f"{voter}[{index}]: {len(cited) - len(evidence)} evidence location(s) do not exist, ignored")
        if verdict != "UNSURE" and not evidence:
            verdict = "UNSURE"
        reachability = str(item.get("reachability") or "").strip().lower()
        votes[finding_id] = Vote(
            finding_id=finding_id,
            voter=voter,
            verdict=verdict,
            severity=_normalize_severity(item.get("severity")),
            evidence=evidence,
            reason=str(item.get("reason") or "").strip(),
            reachability=reachability if reachability in REACHABILITY else None,
        )
    return list(votes.values()), errors


def required_confirmations(voters: int) -> int:
    if voters < 1:
        raise ValueError("at least one verifier is required")
    return math.ceil(2 * voters / 3)


def _median_severity(severities: Sequence[str]) -> str:
    ranks = sorted(_severity_rank(item) for item in severities)
    return SEVERITIES[ranks[(len(ranks) - 1) // 2]]


def tally_finding(
    finding: Finding, votes: Sequence[Vote], *, voters: int, pre_existing: bool,
) -> Outcome:
    """Decide one finding. ``voters`` is the number requested, not received."""

    required = required_confirmations(voters)
    confirmed = [vote for vote in votes if vote.verdict == "CONFIRMED"]
    confirm_severities = [vote.severity for vote in confirmed if vote.severity]
    severity = _median_severity(confirm_severities) if confirm_severities else finding.severity
    contrived = sum(1 for vote in confirmed if vote.reachability == "contrived")
    capped = severity in BLOCKING_SEVERITIES - {"P0"} and contrived * 2 > len(confirmed)
    if capped:
        severity = "P3"
    decisive = [vote for vote in votes if vote.verdict in {"CONFIRMED", "REJECTED"}]
    if len(confirmed) >= required:
        status = POSTED
    elif confirmed and severity in {"P0", "P1"}:
        status = DISPUTED
    elif not decisive and finding.severity in BLOCKING_SEVERITIES:
        # Nobody verified it either way (all votes missing, UNSURE or evidence-free):
        # a human must look, instead of the finding silently disappearing.
        status = DISPUTED
    else:
        status = DROPPED
    return Outcome(
        finding=finding,
        status=status,
        confirmations=len(confirmed),
        required=required,
        voters=voters,
        severity=severity,
        pre_existing=pre_existing,
        votes=list(votes),
        reachability_capped=capped,
    )


_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_C_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}


def _unquote_git_path(text: str) -> str:
    """Decode a path git C-quoted (core.quotePath: non-ASCII as octal, quotes, backslashes)."""

    if len(text) < 2 or not (text.startswith('"') and text.endswith('"')):
        return text
    body, out, index = text[1:-1], bytearray(), 0
    while index < len(body):
        char = body[index]
        if char != "\\" or index + 1 >= len(body):
            out += char.encode("utf-8")
            index += 1
            continue
        nxt = body[index + 1]
        if nxt in "01234567":
            digits = re.match(r"[0-7]{1,3}", body[index + 1:]).group(0)
            out.append(int(digits, 8) & 0xFF)
            index += 1 + len(digits)
        else:
            out.append(_C_ESCAPES.get(nxt, ord(nxt)))
            index += 2
    return out.decode("utf-8", errors="replace")


def _new_side_path(header: str) -> str | None:
    """The new-side path of a ``+++`` header, or None for a deletion."""

    target = _unquote_git_path(header[4:].strip())
    if target == "/dev/null":
        return None
    return _normalize_path(target[2:] if target.startswith("b/") else target)


def changed_lines(unified_diff_u0: str) -> dict[str, set[int]]:
    """New-side changed line numbers from ``git diff -U0`` output.

    A pure deletion records the new-side line at the deletion point so a
    finding anchored there is not mislabelled Pre-existing.
    """

    result: dict[str, set[int]] = {}
    current: str | None = None
    for line in unified_diff_u0.splitlines():
        if line.startswith("+++ "):
            current = _new_side_path(line)
            if current is not None:
                result.setdefault(current, set())
            continue
        match = _HUNK_RE.match(line)
        if match and current is not None:
            start = int(match.group(1))
            count = int(match.group(2)) if match.group(2) is not None else 1
            if count == 0:
                result[current].add(max(start, 1))
            else:
                result[current].update(range(start, start + count))
    return result


def is_pre_existing(
    finding: Finding, changes: Mapping[str, set[int]], *, target_ahead: bool = False,
) -> bool:
    """Pre-existing means the change neither touches the defect nor the line that reaches it.

    A defect in unchanged code that a changed line makes reachable (``change_location``
    on a changed line) is this change's regression, not a pre-existing one.
    """

    if target_ahead and finding.category == TARGET_INTERACTION:
        return False
    if finding.line in changes.get(finding.file, set()):
        return False
    change = finding.change_location
    return not (change and change["line"] in changes.get(change["file"], set()))


def classify_tier(paths: Iterable[str], rules: Mapping[str, Any]) -> str:
    """Highest tier across changed paths. Unmatched paths are ``default``."""

    order = ("low", "medium", "high")
    default = rules.get("default", "medium")
    best = "low"
    seen_any = False
    for raw_path in paths:
        path = _normalize_path(raw_path)
        if not path:
            continue
        seen_any = True
        tier = default
        for candidate in ("high", "medium", "low"):
            if any(fnmatch.fnmatchcase(path, pattern) for pattern in rules.get(candidate, ())):
                tier = candidate
                break
        if order.index(tier) > order.index(best):
            best = tier
    return best if seen_any else default


_TEMPLATE_LABEL_ONLY = re.compile(r"^\s*-\s*[^:]+:\s*$")


def tpr_status(tpr_text: str | None) -> tuple[str, dict[str, str]]:
    """Check that Task/Proof/Risk sections exist and contain more than template labels.

    A filled Proof section is only "provided"; ``assess_proof`` decides whether
    it is sufficient, because a non-empty section says nothing about coverage.
    """

    if not tpr_text or not tpr_text.strip():
        return "not provided by runtime", {name: "unavailable" for name in ("Task", "Proof", "Risk")}
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in tpr_text.splitlines():
        heading = re.match(r"^\s*#{2,4}\s*(Task|Proof|Risk)\b", line, re.I)
        if heading:
            current = heading.group(1).capitalize()
            sections.setdefault(current, [])
        elif re.match(r"^\s*#{1,4}\s", line):
            current = None
        elif current is not None:
            sections[current].append(line)
    details: dict[str, str] = {}
    for name, filled in (("Task", "complete"), ("Proof", "provided"), ("Risk", "complete")):
        body = [line for line in sections.get(name, []) if line.strip() and not _TEMPLATE_LABEL_ONLY.match(line)]
        details[name] = filled if body else ("insufficient" if name == "Proof" else "incomplete")
    complete = all(value in {"complete", "provided"} for value in details.values())
    return ("complete" if complete else "incomplete"), details


def assess_proof(proof: str, *, lens_completed: bool, blocked: bool) -> str:
    """Map a provided Proof section to the standard's values using the proof lens result."""

    if proof != "provided":
        return proof
    if not lens_completed:
        return "unavailable"
    return "insufficient" if blocked else "sufficient"


def decide_verdict(
    *, preflight: str, tpr: str, outcomes: Sequence[Outcome], agent_failures: int,
    merge_conflicts: int = 0, proof: str = "sufficient", unverified: int = 0, target_unverified: bool = False,
) -> str:
    """PR_REVIEW_STANDARD section 9, plus conditions that can never yield APPROVE.

    Failed agents, merge conflicts, an unverified Proof (``proof`` other than
    "sufficient", e.g. no proof lens at quick/standard depth), and a confirmed P0-P2
    labelled Pre-existing (a change may still have exposed it) all hold at COMMENT, as
    do ``unverified`` P0-P2 findings that were dropped before any vote (unlocatable), and
    ``target_unverified`` (no merge result could be computed, or the local base is not the
    latest known target), because the merge consistency check did not really run.
    """

    if preflight != "success":
        return "REQUEST_CHANGES"
    if tpr == "incomplete":
        return "REQUEST_CHANGES"
    if any(outcome.blocking for outcome in outcomes):
        return "REQUEST_CHANGES"
    if tpr != "complete" or agent_failures or merge_conflicts:
        return "COMMENT"
    if any(outcome.status == DISPUTED for outcome in outcomes):
        return "COMMENT"
    if any(outcome.status == POSTED and outcome.pre_existing and outcome.severity in BLOCKING_SEVERITIES
           for outcome in outcomes):
        return "COMMENT"
    if proof != "sufficient" or unverified or target_unverified:
        return "COMMENT"
    return "APPROVE"


__all__ = [
    "BLOCKING_SEVERITIES",
    "DISPUTED",
    "DROPPED",
    "DROPPED_CATEGORIES",
    "Finding",
    "Outcome",
    "POSTED",
    "REACHABILITY",
    "SEVERITIES",
    "TARGET_INTERACTION",
    "Vote",
    "assess_proof",
    "changed_lines",
    "classify_tier",
    "decide_verdict",
    "carry_previous",
    "drop_excluded",
    "finding_from_dict",
    "filter_findings",
    "locate_findings",
    "matches_any",
    "patch_line_map",
    "is_pre_existing",
    "merge_findings",
    "parse_findings",
    "parse_votes",
    "required_confirmations",
    "tally_finding",
    "title_similarity",
    "tpr_status",
]
