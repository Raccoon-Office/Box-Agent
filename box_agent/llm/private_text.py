"""Model-facing text profile for private small-window models.

Keep the full prompt and tool registry intact for other models. Only the
packaged general assistant is eligible, never a custom or expert prompt.
"""
from contextlib import contextmanager
from contextvars import ContextVar

from .capabilities import model_context_window

_profile = ContextVar("private_text_profile", default=None)


def text_template(packaged: str) -> str | None:
    role, workflow, _ = packaged.partition("## Working Guidelines")
    _, safety, rest = packaged.partition("### Safety")
    rules, sandbox, _ = rest.partition("{SANDBOX_INFO}")
    _, language, rest = packaged.partition("<language_principles>")
    language_rules, end, _ = rest.partition("</language_principles>")
    if not all((workflow, safety, sandbox, language, end, "</safety_guardrails>" in rules)):
        return None
    return "\n".join((role, safety, rules, language + language_rules + end,
                      "Answer from the supplied text. No tools are available for this model. "
                      "Do not claim to have accessed files, searched or performed actions. "
                      "Explain limitations when external information or tools are needed."))


@contextmanager
def bind_text_profile(agent, prompt: str | None):
    token = _profile.set((agent, prompt, False) if prompt else None)
    try:
        yield
    finally:
        _profile.reset(token)


def model_text_prompt(agent, llm, limit: int) -> str | None:
    entry = _profile.get()
    if not entry or entry[0] is not agent:
        return None
    window = model_context_window(llm)
    enabled = window is not None and window <= 8192 and limit < 8192
    _profile.set((agent, entry[1], enabled))
    return entry[1] if enabled else None


def uses_text_model(tools) -> bool:
    entry = _profile.get()
    return bool(entry and entry[2] and tools is entry[0].tools)
