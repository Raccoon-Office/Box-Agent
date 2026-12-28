"""Loop guards & continuation nudges for the agent execution loop.

These are the *pure, stateless* building blocks behind the family of
opt-in circuit breakers that keep :func:`box_agent.core.run_agent_loop`
from flailing or stopping prematurely:

- tool-call budget messages (cap repeated web_search etc.),
- the near-limit and no-progress wrap-up nudges.

Everything here is side-effect-free so it can be unit-tested in isolation. The
actual loop wiring — counters, one-shot flags, message injection — stays
in ``core`` where the loop state lives.

Where to put things when adding a new circuit breaker:

- Pure logic (decide *whether* to fire, build *what text* to inject,
  constants/thresholds) → here, as a function or dataclass that takes
  loop facts as plain arguments and returns a value. No ``yield``, no
  ``messages`` mutation, no reference to loop-local variables.
- Wiring (the counters/flags it reads, the ``messages.append`` +
  ``yield InjectedMessageEvent``, the ``continue``/``return``) → in
  ``core.run_agent_loop``, calling into the pure helper here.

This split keeps ``core`` focused on control flow and keeps every
breaker's decision logic independently testable.
"""

from __future__ import annotations

import re
from typing import Any, Final

from .config import ToolLimitsConfig

# ── Constants ────────────────────────────────────────────────────

WEB_SEARCH_TOOL_NAME: Final = "web_search"
SEARCH_FILES_TOOL_NAME: Final = "search_files"
_DEFAULT_TOOL_LIMITS: Final = ToolLimitsConfig()

# Backward-compatible aliases for callers/tests that inspect the shipped
# defaults. Runtime execution reads the active ToolLimitsConfig instead.
WEB_SEARCH_TOTAL_LIMIT: Final = _DEFAULT_TOOL_LIMITS.web_search.total_calls
DEEP_RESEARCH_WEB_SEARCH_TOTAL_LIMIT: Final = (
    _DEFAULT_TOOL_LIMITS.web_search.deep_research_total_calls
)
SEARCH_FILES_EMPTY_RESULT_LIMIT: Final = (
    _DEFAULT_TOOL_LIMITS.search_files.consecutive_empty_limit
)

# Per-turn call caps for tools the model tends to over-request.
TOOL_CALL_LIMITS: Final[dict[str, int]] = {
    WEB_SEARCH_TOOL_NAME: WEB_SEARCH_TOTAL_LIMIT,
}

# Setup/bookkeeping tools that must NOT count toward the final-summary
# wrap-up threshold. That threshold targets process-log answers after many
# *substantive* tool calls; loading skills, updating todos, or
# touching memory are runtime scaffolding, not the activity it targets.
# Counting them can trip the wrap-up nudge before real work begins.
FINAL_SUMMARY_EXCLUDED_TOOLS: Final[frozenset[str]] = frozenset(
    {
        "get_skill",
        "todo_write",
        "todo_read",
        "memory_read",
        "memory_write",
        "memory_search",
        "memory_list_corrections",
        "memory_write_correction",
        "memory_supersede_correction",
        "memory_delete_correction",
        "request_user_input",
        "request_user_decision",
    }
)

# Reserve this many trailing steps for synthesis (near-limit wrap-up).
WRAPUP_REMAINING: Final[int] = (
    _DEFAULT_TOOL_LIMITS.general.wrapup_remaining_steps
)

# Stop a provider stream before a short exact pattern can flood the UI and
# conversation history. Whitespace is ignored so relays that alternate a tag
# with blank lines are still caught, while the minimum pattern length and
# repeat count keep ordinary prose out of the guard.
STREAM_REPEAT_MIN_PATTERN_CHARS: Final[int] = 4
STREAM_REPEAT_MAX_PATTERN_CHARS: Final[int] = 80
STREAM_REPEAT_LIMIT: Final[int] = 8
STREAM_REPEAT_WINDOW_CHARS: Final[int] = 4096
STREAM_REPEAT_MIN_CHUNKS: Final[int] = 4


_DSML_PREFIXES = tuple(
    f"<{bar}DSML{bar}{name}" for bar in ("｜", "|") for name in ("call", "tool_call", "function_call", "invoke")
)
_DSML_INVOKE = (
    r'<[｜|]DSML[｜|]invoke\s+name\s*=\s*"(?P<name>[^"\n]+)"\s*'
    r'(?:/>|>\s*(?:</[｜|]DSML[｜|]invoke\s*>|'
    r'<[｜|]DSML[｜|]parameter\s+name\s*=\s*"[^"\n]+"))'
)
_DSML_CALL = (
    r'(?P<call>(?P<wrapper><[｜|]DSML[｜|](?:(?:tool|function)_)?calls?\s*>\s*)?'
    + _DSML_INVOKE + r')'
)
_LIST_MARKER = r'(?:[-+*]|[0-9]{1,9}[.)])'
_LIST_ITEM = re.compile(_LIST_MARKER + r'[ \t]+')
_PENDING_ITEM = re.compile(r'[0-9]{1,9}|' + _LIST_MARKER + r'[ \t]*')
_DSML_LINES = re.compile(
    r'^(?P<indent>[ \t]*)(?P<item>' + _LIST_ITEM.pattern + r')?'
    r'(?:(?P<fence>~{3,}|`{3,})(?P<info>[^\n]*)|' + _DSML_CALL + r'|\S)',
    re.MULTILINE,
)
_DSML_SIBLING = re.compile(r'\s*' + _DSML_INVOKE)
_DSML_ADJACENT = re.compile(r'[ \t]*' + _DSML_CALL)
_DSML_WRAPPER_END = r"</[｜|]DSML[｜|](?:(?:tool|function)_)?calls?\s*>"
# Some malformed replies repeat the opening invoke instead of closing it.
_DSML_CALL_END = re.compile(
    r'\s*(?:<[｜|]DSML[｜|]invoke\s+name\s*=\s*"[^"\n]+"\s*>\s*)?' + _DSML_WRAPPER_END
)
_DSML_FIELD_END = re.compile(
    r"(?P<parameter></[｜|]DSML[｜|]parameter\s*>)|</[｜|]DSML[｜|]invoke\s*>|" + _DSML_WRAPPER_END
)
_DSML_NEXT_PARAMETER = re.compile(r'\s*<[｜|]DSML[｜|]parameter\s+name\s*=\s*"[^"\n]+"')
_DSML_INVOKE_END = re.compile(r"\s*</[｜|]DSML[｜|]invoke\s*>")
# A request for a literal example can legitimately produce unfenced markup.
# Mentioning a previous DSML failure while asking to continue is not such a request.
_DSML_EXAMPLE_REQUEST = re.compile(
    r"(?:(?:\bdsml\s+(?:tool[ -]call\s+)?(?:examples?|samples?|syntax)|\b(?:examples?|samples?)\s+of\s+dsml)"
    r"(?:,?\s+please)?"
    r"|dsml\s*(?:[的の]\s*)?(?:(?:调用|呼叫|調用)\s*)?(?:示例|样例|範例|語法|语法|例(?:を見せて(?:ください)?)?))"
    r"[\s。.!！?？]*\Z",
    re.IGNORECASE,
)


class _CodeFence:
    """Keep list indentation across lines, including before a fence opens."""

    def __init__(self) -> None:
        self.marker = ""
        self.offset = 0

    def begin_line(self, indent: int) -> None:
        # A nonblank line outside a list implicitly ends its code block.
        if indent < self.offset:
            self.offset = 0
            self.marker = ""

    def observe(self, match: re.Match[str]) -> None:
        indent = len(match["indent"].expandtabs(4))
        self.begin_line(indent)
        if indent > self.offset + 3:
            return
        if match["item"] and not self.marker:
            self.offset = len((match["indent"] + match["item"]).expandtabs(4))
        marker, info = match["fence"], match["info"]
        if not marker:
            return
        if self.marker:
            if not match["item"] and marker.startswith(self.marker) and not info.strip():
                self.marker = ""
        elif not (marker.startswith("`") and "`" in info):
            self.marker = marker


class DsmlStreamGuard:
    """Hold only possible unquoted calls. The loop owns the full response."""

    def __init__(self) -> None:
        self._fence = _CodeFence()
        self._fence_line: list[str] = []
        self._indent: int | None = 0
        self._pending = ""
        self._holding = False

    def feed(self, delta: str) -> str:
        if self._holding:
            return ""
        if self._indent is None and not self._fence_line and "\n" not in delta:
            return delta
        text = self._pending + delta
        self._pending = ""
        start = 0
        for part in text.split("\n"):
            end = start + len(part)
            if self._fence_line:
                self._fence_line.append(part)
            elif self._indent is not None:
                suffix = part.lstrip(" ")
                self._indent += len(part) - len(suffix)
                if suffix and not suffix[0].isspace():
                    self._fence.begin_line(self._indent)
                max_indent = 3 + self._fence.offset
                if self._indent <= 3 and not self._fence.marker and suffix:
                    # A list marker can arrive one character at a time. Hold it
                    # only until we know whether the item begins with a call.
                    item = _LIST_ITEM.match(suffix)
                    body = suffix[item.end():] if item else suffix
                    if body.startswith(_DSML_PREFIXES):
                        self._holding = True
                        return text[:end - len(suffix)]
                    if end == len(text) and (
                        _PENDING_ITEM.fullmatch(suffix)
                        or (body.startswith("<") and any(prefix.startswith(body) for prefix in _DSML_PREFIXES))
                    ):
                        self._pending = suffix
                        return text[:end - len(suffix)]
                if self._indent <= max_indent and suffix and suffix[0] in "~`-+*0123456789\t":
                    self._fence_line.append(" " * self._indent + suffix)
                if suffix or self._indent > max_indent:
                    self._indent = None
            if end < len(text):
                if self._fence_line:
                    match = _DSML_LINES.match("".join(self._fence_line))
                    if match:
                        self._fence.observe(match)
                    self._fence_line.clear()
                self._indent = 0
            start = end + 1
        return text


def _parameter_span_end(text: str, start: int) -> int:
    """Skip values without reading their contents as instructions."""
    while True:
        close = _DSML_FIELD_END.search(text, start)
        if close is None:
            # No confirmed boundary within this value.
            return len(text)
        if not close["parameter"]:
            return close.end()
        following = _DSML_NEXT_PARAMETER.match(text, close.end())
        if following is None:
            # Do not search past prose for a missing end tag.
            end = _DSML_INVOKE_END.match(text, close.end())
            return end.end() if end else close.end()
        start = following.end()


def _textual_call_span(text: str, first: re.Match[str], offered: dict[str, Any]) -> tuple[int, bool]:
    """Inspect sibling names, skipping parameter contents and adjacent wrappers as a unit."""
    known = False
    call = first
    while call is not None:
        wrapper = call["wrapper"]
        invoke = call
        while invoke is not None:
            known |= invoke["name"] in offered
            end = invoke.end()
            if text[end - 1] != ">":
                end = _parameter_span_end(text, end)
            if not wrapper:
                break
            # A missing outer end tag must not consume prose or the next block.
            closing = _DSML_CALL_END.match(text, end)
            if closing:
                end = closing.end()
                break
            invoke = _DSML_SIBLING.match(text, end)
        call = _DSML_ADJACENT.match(text, end)
    return end, known


def without_textual_tool_call(text: str, offered: dict[str, Any], *, user_text: str) -> str | None:
    """Keep prose around a rejected invocation. Never interpret its arguments."""
    fence = _CodeFence()
    kept = []
    cursor = 0
    scanned = 0
    for match in _DSML_LINES.finditer(text):
        if match.start() < scanned:
            continue
        fence.observe(match)
        if match["call"] and not fence.marker and len(match["indent"].expandtabs(4)) <= 3:
            scanned, known = _textual_call_span(text, match, offered)
            if not known:
                continue
            if not kept and _DSML_EXAMPLE_REQUEST.search(user_text):
                return None
            kept.append(text[cursor:match.start("item" if match["item"] else "call")])
            cursor = scanned
    return "".join(kept) + text[cursor:] if kept else None


def repeated_stream_pattern(text: str) -> str | None:
    """Return a short suffix pattern repeated pathologically in ``text``.

    Detection is deliberately limited to eight exact repeats of a 4-80
    character whitespace-insensitive pattern. The pattern must contain a
    letter or number and at least two distinct characters, which avoids
    tripping on normal markdown separators or a long punctuation run.
    """
    if not isinstance(text, str) or not text:
        return None
    compact = re.sub(r"\s+", "", text[-STREAM_REPEAT_WINDOW_CHARS:])
    max_pattern_length = min(
        STREAM_REPEAT_MAX_PATTERN_CHARS,
        len(compact) // STREAM_REPEAT_LIMIT,
    )
    for pattern_length in range(
        STREAM_REPEAT_MIN_PATTERN_CHARS,
        max_pattern_length + 1,
    ):
        repeated_length = pattern_length * STREAM_REPEAT_LIMIT
        suffix = compact[-repeated_length:]
        pattern = suffix[-pattern_length:]
        if (
            pattern * STREAM_REPEAT_LIMIT == suffix
            and any(char.isalnum() for char in pattern)
            and len(set(pattern)) >= 2
        ):
            return pattern
    return None


# ── Tool-call budget messages ────────────────────────────────────


def tool_call_budget_message(tool_name: str, limit: int) -> str:
    """Synthetic tool-error text returned once a tool's per-turn budget is hit."""
    return (
        f"Tool call budget reached for {tool_name} ({limit} calls this turn). "
        f"Do not call {tool_name} again; continue the current deliverable and "
        "final response from the evidence and tool results already collected. "
        "If anything is missing, briefly mark it as a gap instead of searching "
        "again."
    )

def tool_call_budget_wrapup_text(tool_name: str, limit: int) -> str:
    """One-shot wrap-up nudge injected when a tool's per-turn budget is hit."""
    return (
        f"⚠️ 本轮 {tool_name} 调用已达到预算上限（{limit} 次）。"
        f"现在请停止继续调用 {tool_name} 或继续联网搜索，"
        "仅基于已经获得的资料继续完成当前交付物和最终回复；缺口简要标注即可。"
    )


def total_tool_call_budget_message(limit: int) -> str:
    """Synthetic error once the per-loop total tool budget is exhausted."""
    return (
        f"Total tool call budget reached ({limit} calls this task). "
        "Do not call any more tools; synthesize the final answer from the "
        "evidence and tool results already collected."
    )


def delegated_tool_call_budget_wrapup_text(limit: int) -> str:
    """One-shot guidance when the delegated-work budget is exhausted."""
    return (
        f"⚠️ 本任务的子 Agent 内部工具预算已达到上限（{limit} 次）。"
        "不要再启动新的 sub_agent；请使用主 Agent 剩余工具额度完成结果合并、"
        "最终验证与交付。"
    )


def total_tool_call_budget_wrapup_text(limit: int) -> str:
    """One-shot synthesis nudge for the total tool-call hard limit."""
    return (
        f"⚠️ 本任务工具调用总预算已达到上限（{limit} 次）。"
        "现在请停止调用任何工具，仅基于已有结果直接给出最终答案。"
        "按最后一次修改后的证据说明结果。若修改后没有复验，标为未验证，"
        "不要把旧版的通过或失败当作新版结论。"
    )


def search_files_result_is_empty(result: Any) -> bool:
    """Return whether a successful search_files call found no matches.

    Prefer structured metadata so wording changes do not disable the guard.
    The text fallback keeps compatibility with older or third-party tool
    implementations that only return the standard no-match sentence.
    """
    if not bool(getattr(result, "success", False)):
        return False
    raw_output = getattr(result, "raw_output", None)
    if isinstance(raw_output, dict):
        returned_matches = raw_output.get("returned_matches")
        timed_out = raw_output.get("timed_out") is True
        if isinstance(returned_matches, int) and not isinstance(returned_matches, bool):
            return returned_matches == 0 and not timed_out
    content = getattr(result, "content", "")
    return isinstance(content, str) and content.strip().lower() == "no matches found."


def search_files_empty_result_message(limit: int) -> str:
    """Synthetic tool error after repeated empty file searches."""
    return (
        f"search_files circuit breaker is open after {limit} consecutive empty results. "
        "Do not call search_files again this turn. Use known paths with read_file, "
        "inspect already collected evidence, or explain the missing file instead of "
        "trying more search patterns."
    )


def search_files_empty_result_guidance(limit: int) -> str:
    """One-shot model guidance when the empty-search breaker opens."""
    return (
        f"⚠️ search_files 已连续 {limit} 次返回空结果，文件搜索熔断器已打开。"
        "本轮不要再调用 search_files；请改用已知路径配合 read_file、基于已有证据继续，"
        "或明确说明文件缺失。不要继续更换 pattern/path 盲搜。"
    )


# ── Near-limit / no-progress wrap-up nudges ──────────────────────


def near_limit_wrapup_text(step: int, max_steps: int) -> str:
    """Reserve the remaining steps for final verification and synthesis.

    ``step`` is the 0-based loop index (as in ``run_agent_loop``).
    """
    remaining = max_steps - step
    notice = (
        f"⚠️ 步数预算已用尽（{max_steps} 步）。本次请求仅用于收尾，不代表任务已全部完成。"
        if remaining <= 0 else
        f"⚠️ 步数预算即将用尽（已到第 {step + 1}/{max_steps} 步，约剩 {remaining} 步）。"
    )
    if remaining > 1:
        return (
            notice
            + "停止扩展任务和非必要微调。若产物最后一次修改后还没复验，"
            "优先用剩余可用步骤核对实际交付文件，只修复阻塞交付的问题并复测。"
            "留出最后一步回复。已完成就直接回复，失败或未验证的项目如实说明，不沿用旧版检查结果。"
        )
    return (
        notice
        + "现在请停止调用任何工具、停止继续搜索或探索。"
        "根据已有证据给出结论、数据和已产出的文件路径。说明缺口，"
        "最后一次修改后没有复验的项目标为未验证，不要沿用旧版结论。"
    )


def no_progress_wrapup_text(no_progress_steps: int) -> str:
    """Force a synthesis after N consecutive steps with no useful tool result."""
    return (
        f"⚠️ 已连续 {no_progress_steps} 步没有取得有效进展"
        "（工具调用持续失败或无有用输出）。"
        "现在请立即停止调用任何工具、停止重试当前路径。"
        "仅基于你已经收集到的信息，在本轮直接给出完整、可独立阅读的"
        "最终答案/总结：包含关键结论、已知数据与已产出的文件路径；"
        "对未能获取的信息，简要标注为缺口即可，不要再继续调查。"
    )


# ── Mid-turn injection wrapper ───────────────────────────────────


def format_injected_message(text: str) -> str:
    """Wrap mid-stream user input so it steers the active task."""
    return (
        "The user sent the following message while the current task was already running.\n"
        "Treat it as mid-turn guidance, a constraint, or a clarification for the current task, "
        "not as a new standalone task.\n"
        "If it asks a question, answer it briefly if useful, then continue the original task. "
        "Do not stop or switch tasks unless the user explicitly asks you to stop, cancel, or change the task.\n\n"
        f"Mid-turn user message:\n{text}"
    )


def format_runtime_context_update(text: str) -> str:
    """Wrap an authoritative host/runtime state change without impersonating the user."""
    return (
        "The host runtime supplied the following internal state update while the current "
        "task was running. Treat it as authoritative runtime context, not as a user message. "
        "Use it when continuing the current task, but do not quote this wrapper to the user.\n\n"
        f"Runtime state update:\n{text}"
    )


# ── Suspected-truncation continuation ────────────────────────────
#
# Some upstream models / relay gateways stop a streamed text turn
# mid-sentence yet report a *normal* finish_reason ("stop"/"end_turn")
# or omit it entirely. The existing ``finish_reason in ("length",
# "max_tokens")`` guard in ``core`` never fires for these, so the half
# sentence is presented as a finished answer. The helpers below let the
# loop detect that case (conservatively) and inject a one-shot
# continuation so the model finishes the thought in the same message.

# Only consider a turn truncated when the model actually produced a
# non-trivial amount of text. Short replies legitimately end without
# terminal punctuation (e.g. a bare "好的" / a single path), and we do
# not want to chase those.
MIN_TOKENS_FOR_TRUNCATION_CHECK: Final[int] = 50

# Always require enough visible text: completion usage can include hidden
# reasoning tokens and must not make a short reply look substantial.
MIN_CHARS_FOR_TRUNCATION_CHECK: Final[int] = 40

# Trailing characters that count as a *clean* ending — if the text ends
# with any of these we never treat it as truncated. Covers CJK + ASCII
# sentence punctuation, closing quotes/brackets, colons/semicolons
# (section leads), markdown emphasis/inline-code closers, table pipes,
# and dashes.
_CLEAN_ENDING_CHARS: Final[frozenset[str]] = frozenset(
    "。．.！!？?…⋯"  # sentence terminators
    "」』）)】］]｝}＞>"  # closing brackets
    "\"'”’《》"  # quotes
    "：:；;"  # colon / semicolon (list or section lead-ins)
    "*`"  # markdown emphasis / inline code closers
    "|"  # table row
    "—～~"  # dashes / tilde
)

# Markdown structural last-lines that are complete as-is.
_TABLE_ROW_RE: Final = re.compile(r"^\s*\|.*\|\s*$")
_LIST_ITEM_RE: Final = re.compile(r"^\s*([-*+]|\d+[.)])\s+\S")
_NUMERIC_FIELD_RE: Final = re.compile(
    r"[A-Za-z_][A-Za-z0-9_-]*\s*[:=]\s*[+-]?[0-9]+(?:\.[0-9]+)?%?"
)
_ATOMIC_ASCII_REPLY_RE: Final = re.compile(
    r"^[A-Za-z0-9./\\:@+#%?&=~_-]{1,256}$"
)
_ATOMIC_REPLY_WORDS: Final[frozenset[str]] = frozenset(
    {"ok", "done", "success", "failed", "true", "false", "none", "null"}
)


def _looks_like_atomic_ascii_reply(text: str) -> bool:
    """Return true for complete machine-like status, ID, URL, or path replies."""
    if not _ATOMIC_ASCII_REPLY_RE.fullmatch(text):
        return False
    return (
        text.casefold() in _ATOMIC_REPLY_WORDS
        or (text.upper() == text and any(char.isalpha() for char in text))
        or any(char.isdigit() for char in text)
        or any(char in "._/\\:@+#%?&=~-" for char in text)
    )


def looks_like_truncated_output(text: str) -> bool:
    """Conservatively decide whether assistant text was cut mid-thought.

    Bias: prefer a false negative (miss a genuinely truncated reply that
    happens to end without punctuation) over a false positive (re-prompt
    a perfectly complete answer). Any "clean ending" signal — terminal
    punctuation, a closed bracket/quote/emphasis, or a complete markdown
    structural line (code fence, table row, list item) — returns False.
    """
    stripped = text.rstrip()
    if not stripped:
        return False
    if _looks_like_atomic_ascii_reply(stripped):
        return False
    if stripped[-1] in _CLEAN_ENDING_CHARS:
        return False
    last_line = stripped.rsplit("\n", 1)[-1].strip()
    if _NUMERIC_FIELD_RE.fullmatch(last_line):
        return False
    if _looks_like_atomic_ascii_reply(last_line):
        return False
    if last_line.startswith("```"):
        return False
    if _TABLE_ROW_RE.match(last_line):
        return False
    if _LIST_ITEM_RE.match(last_line):
        return False
    return True


def reply_is_substantial(content_len: int, completion_tokens: int | None) -> bool:
    """Gate truncation handling to non-trivial replies only.

    Require enough visible text even when completion usage includes hidden
    reasoning. Apply the token floor when usage is available; otherwise
    the character floor alone protects short replies.
    """
    if content_len < MIN_CHARS_FOR_TRUNCATION_CHECK:
        return False
    if completion_tokens:
        return completion_tokens >= MIN_TOKENS_FOR_TRUNCATION_CHECK
    return True


def truncation_continuation_text(tail: str) -> str:
    """One-shot continuation prompt for a suspected mid-sentence cutoff.

    Keep this an ordinary continuation request, without claiming a higher
    message role. ``tail`` anchors the request in the text actually received;
    the same wording also works for a suspected cutoff with a normal finish.
    """
    return (
        "请继续完成原任务。"
        f"实际收到的上一条回复结尾是：“…{tail}”。\n"
        "请从这段文字的最后一个字符之后继续写完剩余内容，保持原有的格式、结构与语气；"
        "不要重复任何已经输出过的内容，也不要重新开头或重述前面已说过的部分，"
        "从断点处自然衔接即可。如果上一条其实已经表达完整，只需补一句简短收尾。"
    )
