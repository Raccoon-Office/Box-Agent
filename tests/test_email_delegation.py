"""Exercise email capabilities through actual child resolution and execution."""

import json
from email.message import EmailMessage
from unittest.mock import AsyncMock

import pytest

from box_agent.schema import FunctionCall, StreamEvent, ToolCall
from box_agent.tools.file.email_tool import ExtractEmailAttachmentTool, ReadEmailTool
from box_agent.tools.sub_agent_tool import SubAgentTool


@pytest.fixture
def email_tools(tmp_path):
    message = EmailMessage()
    message['Subject'] = '委派邮件'
    message.set_content('需要分析的正文')
    message.add_attachment(b'amount\n100\n200\n', maintype='text', subtype='csv', filename='sales.csv')
    (tmp_path / 'source.eml').write_bytes(message.as_bytes())
    return {
        tool.name: tool for tool in (
            ReadEmailTool(workspace_dir=str(tmp_path)),
            ExtractEmailAttachmentTool(workspace_dir=str(tmp_path)),
        )
    }


async def _run_child_call(tmp_path, email_tools, name, arguments):
    observed = []

    async def stream(*, messages, **kwargs):
        if not observed:
            observed.append(None)
            yield StreamEvent(type='finish', finish_reason='tool_use', tool_calls=[
                ToolCall(id='email-call', type='function', function=FunctionCall(name=name, arguments=arguments)),
            ])
        else:
            observed.extend(message for message in messages if message.role == 'tool')
            yield StreamEvent(type='text', delta='Email task completed')
            yield StreamEvent(type='finish', finish_reason='stop', tool_calls=None)

    llm = AsyncMock()
    llm.generate_stream = stream
    child = SubAgentTool(llm=llm, parent_tools=email_tools, workspace_dir=str(tmp_path))
    result = await child.execute(task='Inspect the provided email')
    assert result.success, result.error
    assert len(observed) == 2
    return observed[-1]


async def test_child_can_decode_email_through_live_tool_loop(tmp_path, email_tools):
    message = await _run_child_call(tmp_path, email_tools, 'read_email', {'path': 'source.eml'})
    assert json.loads(message.content)['body'] == '需要分析的正文'
    assert not (tmp_path / 'sales.csv').exists()


@pytest.mark.parametrize("output_path", ["attachments/sales.csv", "elsewhere/sales.csv"])
async def test_child_can_write_attachment_to_parent_workspace(tmp_path, email_tools, output_path):
    message = await _run_child_call(
        tmp_path, email_tools, 'extract_email_attachment',
        {'path': 'source.eml', 'attachment_index': 1, 'output_path': output_path},
    )
    target = tmp_path / output_path
    assert target.read_bytes() == b'amount\n100\n200\n'
    assert json.loads(message.content)['extracted_path'] == str(target)
