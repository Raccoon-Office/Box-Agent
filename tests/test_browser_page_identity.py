"""Fixed managed tabs require an attested Page identity at dispatch."""
import time

import pytest
from mcp.types import CallToolResult, TextContent

from box_agent.plugins.repl.browser import BrowserBackend
from box_agent.tools.base import ToolResult
from box_agent.tools.browser_runtime_scope import set_browser_page_identity, reset_browser_page_identity
from box_agent.tools.mcp_loader import MCPTool
from tests.test_repl_runtime import runtime, js

SCOPE = '11111111-1111-4111-8111-111111111111'
A = '22222222-2222-4222-8222-222222222222'
C = '33333333-3333-4333-8333-333333333333'


class ManagedHost:
    def __init__(self, *, supported=True):
        self.pages = [A]
        self.active = 0
        self.url = 'https://example.test/form'
        self.supported = supported
        self.calls, self.inputs = [], []
        self.replace_on_input = False

    def invoke(self, name, args, deadline, expected, *, expected_page=None):
        self.calls.append((name, args, expected_page))
        if self.replace_on_input and name == 'managed_browser_press_key':
            self.pages = [C]
        index = args.get('index', self.active)
        if expected_page and expected_page != {'contextId': SCOPE, 'pageId': self.pages[index]}:
            return ToolResult(success=False, error='StaleTab: Page identity changed'), ('playwright', 1)
        if name == 'managed_browser_tabs' and args['action'] == 'select':
            self.active = index
        if name == 'managed_browser_navigate':
            self.url = args['url']
        if name == 'managed_browser_press_key':
            self.inputs.append(self.pages[self.active])
        rows = [{'index': i, 'pageId': page, 'url': self.url, 'title': 'Form', 'active': i == self.active}
                for i, page in enumerate(self.pages)]
        text = '### Result\n' + '\n'.join(
            f'- {i}:{" (current)" if i == self.active else ""} [Form]({self.url})'
            for i, _ in enumerate(self.pages)) if name == 'managed_browser_tabs' else 'textbox [ref=e1]'
        raw = {'mcp_structured_content': {'raccoonManagedTabs': {
            'version': 1, 'contextId': SCOPE, 'tabs': rows}}} if self.supported else None
        return ToolResult(success=True, content=text, raw_output=raw), ('playwright', 1)


def bound(host):
    backend = BrowserBackend('managed', host.invoke)
    deadline = time.monotonic() + 5
    rows = backend.control('browser.listTabs', None, {}, deadline=deadline)
    page = backend.control('browser.getTab', None, {'targetId': rows[0]['id']}, deadline=deadline)
    return backend, page['handle'], deadline


def test_same_url_replacement_invalidates_the_old_fixed_tab_before_input():
    host = ManagedHost()
    backend, handle, deadline = bound(host)
    host.pages = [C]
    with pytest.raises(ValueError, match='StaleTab'):
        backend.control('browser.pressKey', handle, {'key': 'Enter'}, deadline=deadline)
    assert host.inputs == []
    assert not any(name == 'managed_browser_press_key' for name, _, _ in host.calls)


def test_host_checks_identity_again_if_the_page_changes_after_inventory_precheck():
    host = ManagedHost()
    backend, handle, deadline = bound(host)
    host.replace_on_input = True
    with pytest.raises(ValueError, match='StaleTab'):
        backend.control('browser.pressKey', handle, {'key': 'Enter'}, deadline=deadline)
    assert host.inputs == []
    assert host.calls[-1][2] == {'contextId': SCOPE, 'pageId': A}


def test_a_fixed_tab_survives_navigation_when_the_page_object_is_unchanged():
    host = ManagedHost()
    backend, handle, deadline = bound(host)
    backend.control('browser.goto', handle, {'url': 'https://example.test/next'}, deadline=deadline)
    backend.control('browser.pressKey', handle, {'key': 'Enter'}, deadline=deadline)
    assert host.inputs == [A]


def test_distinct_stable_pages_can_share_the_same_url():
    host = ManagedHost()
    host.pages = [A, C]
    backend, handle, deadline = bound(host)
    backend.control('browser.pressKey', handle, {'key': 'Enter'}, deadline=deadline)
    assert host.inputs == [A]


def test_old_backends_reject_fixed_tabs_and_new_tab_before_any_action():
    host = ManagedHost(supported=False)
    backend = BrowserBackend('managed', host.invoke)
    deadline = time.monotonic() + 5
    rows = backend.control('browser.listTabs', None, {}, deadline=deadline)
    with pytest.raises(ValueError, match='StableTabIdentityUnavailable'):
        backend.control('browser.getTab', None, {'targetId': rows[0]['id']}, deadline=deadline)
    with pytest.raises(ValueError, match='StableTabIdentityUnavailable'):
        backend.control('browser.newTab', None, {'url': host.url}, deadline=deadline)
    assert all(name == 'managed_browser_tabs' and args['action'] == 'list' for name, args, _ in host.calls)
    current = backend.control('browser.getTab', None, {'targetId': 'current'}, deadline=deadline)
    backend.control('browser.pressKey', current['handle'], {'key': 'Enter'}, deadline=deadline)
    assert host.inputs == [A]


@pytest.mark.asyncio
async def test_page_identity_is_private_transport_metadata_and_cannot_be_supplied_by_the_model():
    class Session:
        calls = []

        async def call_tool(self, name, arguments, **kwargs):
            self.calls.append(arguments)
            return CallToolResult(content=[TextContent(type='text', text='ok')])

    session = Session()
    tool = MCPTool('managed_browser_press_key', 'key', {'type': 'object'}, session,
                   server_name='playwright', remote_name='browser_press_key')
    args = {'key': 'Enter', '_meta': {'box_agent_expected_page': {'pageId': C}}}
    token = set_browser_page_identity({'contextId': SCOPE, 'pageId': A})
    try:
        assert (await tool.invoke(args)).success
    finally:
        reset_browser_page_identity(token)
    assert session.calls[-1]['_meta']['box_agent_expected_page'] == {'contextId': SCOPE, 'pageId': A}
    assert (await tool.invoke(args)).success
    assert 'box_agent_expected_page' not in session.calls[-1].get('_meta', {})
    assert args['_meta']['box_agent_expected_page'] == {'pageId': C}


@pytest.mark.asyncio
async def test_real_js_worker_carries_the_fixed_page_guard_through_mcp_dispatch(runtime):
    class Session:
        page = A
        calls = []

        async def call_tool(self, name, arguments, **kwargs):
            self.calls.append((name, arguments))
            return CallToolResult(content=[TextContent(type='text', text='button [ref=e1]')],
                                  structuredContent={
                                      'raccoonManagedTabs': {'version': 1, 'contextId': SCOPE, 'tabs': [{
                                          'index': 0, 'pageId': self.page, 'url': 'https://example.test/form',
                                          'title': 'Form', 'active': True}]}})

    session = Session()
    runtime.agent.tools = {f'managed_{name}': MCPTool(
        f'managed_{name}', name, {'type': 'object'}, session, server_name='playwright', remote_name=name,
    ) for name in ('browser_tabs', 'browser_snapshot', 'browser_press_key')}
    assert (await js(runtime, "var b = await cua.getBrowser('managed'); var t = await b.getTab((await b.listTabs())[0].id)")).success
    assert (await js(runtime, "await t.pressKey('Enter')")).success
    guarded = [args['_meta']['box_agent_expected_page'] for name, args in session.calls
               if name in {'browser_snapshot', 'browser_press_key'}]
    assert guarded and all(value == {'contextId': SCOPE, 'pageId': A} for value in guarded)
    session.page = C
    refused = await js(runtime, "await t.pressKey('Enter')")
    assert not refused.success and 'StaleTab' in refused.error
    assert sum(name == 'browser_press_key' for name, _ in session.calls) == 1
