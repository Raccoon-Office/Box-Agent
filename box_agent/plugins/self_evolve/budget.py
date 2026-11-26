"""Render fixed QA memory and request-only operation guidance."""

from box_agent.kernel.context_engine import request_input_tokens
from box_agent.schema import Message

from .models import MEMORY_FIELDS, QUERY_FIELDS, WorkingMemory, canonical

MARKER = '<self_evolve_context>'


def context_text(memory: WorkingMemory) -> str:
    """Render exactly the experience block sent to the provider."""
    return (MARKER + '\nSession working memory. Current user instructions and permissions '
            'take priority; apply guidance only within its stated scope.\n'
            + canonical({MEMORY_FIELDS[kind]: memory[MEMORY_FIELDS[kind]] for kind in QUERY_FIELDS})
            + '\n</self_evolve_context>')


def operation_reminder(guidance: list[str], notice: str | None = None) -> Message:
    """Render the tool round's guidance and notice as one runtime message."""
    parts = []
    if notice:
        parts.append(notice)
    if guidance:
        parts.append(
            '这是运行时提供的历史操作经验，仅供参考。当前用户要求和权限优先，'
            '请结合实际工具结果判断经验是否适用。'
        )
        parts.extend(guidance)
    text = '\n\n'.join(parts)
    text = text.replace('<reminder>', '&lt;reminder&gt;').replace('</reminder>', '&lt;/reminder&gt;')
    return Message(role='user', source='runtime', content=f'<reminder>\n{text}\n</reminder>')


def remove_operation_reference(message: Message, reference_text: str) -> Message:
    """Remove only the exact appendix recorded by this plugin in the Session Log."""
    content = message.content
    if isinstance(content, str) and content.endswith(reference_text):
        return message.model_copy(update={'content': content[:-len(reference_text)]})
    if isinstance(content, list) and content and content[-1] == {'type': 'text', 'text': reference_text}:
        return message.model_copy(update={'content': content[:-1]})
    return message


def context_tokens(memory: WorkingMemory) -> int:
    """Use the host's request-token estimate without downloading a tokenizer."""
    return request_input_tokens([Message(role='user', source='runtime', content=context_text(memory))], {})
