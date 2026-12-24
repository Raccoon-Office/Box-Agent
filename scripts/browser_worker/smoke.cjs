const { chromium } = require('playwright');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const toolCalls = [];
const prepared = [];
const finished = [];
const releases = [];

const server = require('node:http').createServer(async (req, res) => {
  res.setHeader('Content-Security-Policy', "default-src 'self'; script-src 'self' 'unsafe-eval' blob:; worker-src 'self' blob:");
  if (req.url === '/favicon.ico') return res.writeHead(204).end();
  if (req.url === '/') return res.end('<script src="/runtime/history.js"></script>');
  if (req.url.startsWith('/api/')) {
    let raw = '';
    for await (const chunk of req) raw += chunk;
    const data = JSON.parse(raw);
    assert.equal(req.headers['x-box-web'], '1');
    assert(['/api/prepare', '/api/release', '/api/finish', '/api/tool', '/api/model/stream', '/api/paths'].includes(req.url));
    for (const key of ['revision', 'files', 'sessionLog']) assert(!Object.hasOwn(data, key));
    assert(!Object.hasOwn(data, 'permissionMode'));
    assert.equal(data.workspace, 'C:/demo');
    if (req.url === '/api/paths') {
      assert.deepEqual(Object.keys(data).sort(), ['paths', 'workspace']);
      return res.end(JSON.stringify({paths: data.paths.map(value => ({
        path: path.win32.resolve(data.workspace, value), isDirectory: false,
      }))}));
    }
    assert(data.sessionId);
    if (req.url === '/api/release') {
      assert.deepEqual(Object.keys(data).sort(), ['sessionId', 'workspace']);
      releases.push(data.sessionId);
      // Both the idle cleanup and the next prompt's retry fail. Neither
      // should allow prepare or leave a false ownership receipt.
      if (releases.length <= 2) return res.writeHead(409).end('{}');
      return res.end('{}');
    }
    if (req.url === '/api/finish') {
      finished.push(data.turnId);
      return res.end('{}');
    }
    assert.equal(data.model, 'test-model');

    assert.equal(data.reasoningEffort, 'medium');
    assert(data.thinkingEnabled);
    if (req.url === '/api/prepare') {
      prepared.push(data.turnId);
      const tools = ['bash', 'read_file'].map((name, i) => {
        const key = i ? 'path' : 'command';
        return {name, description: name, parameters: {
          type: 'object', properties: {[key]: {type: 'string'}}, required: [key],
        }};
      });
      return res.end(JSON.stringify({
        tools, enableMemory: true, enableMemoryExtraction: false,
        onDemandToolExposure: true, enableSubAgent: true, platform: 'Windows',
        home: 'C:/DemoProfile', desktop: 'C:/DemoProfile/Desktop',
      }));
    }
    if (req.url === '/api/model/stream' && data.tools.length) {
      assert(data.messages[0].content.includes('## Working Guidelines'));
      assert(data.messages[0].content.includes('标准模式'));
      assert(data.tools.some(tool => tool.name === 'tool_search'));
    }
    res.setHeader('Content-Type', 'application/x-ndjson');
    const line = obj => res.write(JSON.stringify(obj) + '\n');
    function invokeCapability(id, name, args) {
      const search = data.messages.find(m => m.tool_call_id === 'find-' + id);
      const call = search ? {name: 'call_tool', arguments: {
        tool_ref: JSON.parse(search.content).activated[0].tool_ref, arguments_json: JSON.stringify(args),
      }} : {name: 'tool_search', arguments: {tool_names: [name]}};
      assert(data.tools.some(tool => tool.name === call.name));
      line({type: 'finish', finish_reason: 'tool_calls', tool_calls: [
        {id: search ? id : 'find-' + id, type: 'function', function: call},
      ]});
    }
    if (req.url === '/api/tool') {
      toolCalls.push(data.id);
      assert.equal(data.name, 'read_file');
      assert.equal(data.arguments.path, 'D:/Other/demo.txt');
      assert.deepEqual(data.targets, [String.raw`D:\Other\demo.txt`]);
      line({type: 'result', result: {success: true, content: 'mock read receipt'}});
    } else if (data.turnId === 'next' && !data.tools.length) {
      assert(!raw.includes('mock read receipt'));
      line({type: 'text', delta: 'child report'});
      line({type: 'finish', finish_reason: 'stop'});
    } else if (data.turnId === 'next' && !data.messages.some(m => m.tool_call_id === 'child')) {
      invokeCapability('child', 'sub_agent', {task: 'report', required_tools: []});
    } else if (data.turnId === 'next' && !data.messages.some(m => m.tool_call_id === 'remember')) {
      invokeCapability('remember', 'memory_write', {category: 'core', content: '- I prefer cobalt blue.'});
    } else if (data.turnId === 'resume' && !data.messages.some(m => m.tool_call_id === 'recall')) {
      invokeCapability('recall', 'memory_read', {});
    } else if (data.turnId === 'slow') {
      line({type: 'text', delta: 'working'});
      return;
    } else if (['first', 'pending', 'crash'].includes(data.turnId) && !data.messages.some(m => m.tool_call_id === data.turnId)) {
      line({type: 'text', delta: 'checking'});
      line({type: 'finish', finish_reason: 'tool_calls', tool_calls: [
        {id: data.turnId, type: 'function', function: {name: 'bash', arguments: {command: 'rm -rf ./mock-fixture'}}},
      ]});
    } else {
      if (data.turnId === 'first' && !data.messages.some(m => m.tool_call_id === 'read1')) {
        assert(data.messages.some(m => m.tool_call_id === 'first' && m.content.includes('Permission was declined')));
        line({type: 'finish', finish_reason: 'tool_calls', tool_calls: [
          {id: 'read1', type: 'function', function: {name: 'read_file', arguments: {path: 'D:/Other/demo.txt'}}},
        ]});
        return res.end();
      }
      assert(data.messages.some(m => m.role === 'tool' && m.tool_call_id === 'read1' && m.content.includes('mock read receipt')));
      if (data.turnId === 'next') {
        assert(data.messages.some(m => m.tool_call_id === 'remember' && m.content.includes('Memory updated')));
        assert(data.messages.some(m => m.role === 'assistant' && m.content === '没有执行'));
        assert(data.messages.some(m => m.tool_call_id === 'child' && m.content.includes('child report')));
      }
      if (data.turnId === 'resume') {
        assert(data.messages.some(m => m.tool_call_id === 'recall' && m.content.includes('cobalt blue')));
        assert(data.messages.some(m => m.role === 'tool' && m.tool_call_id === 'crash' && m.content.includes('unknown')));
      }
      line({type: 'text', delta: '没有'});
      line({type: 'text', delta: '执行'});
      line({type: 'finish', finish_reason: 'stop'});
    }
    return res.end();
  }
  if (!/^\/runtime\/[\w.+-]+$/.test(req.url)) return res.writeHead(404).end();
  res.setHeader('Content-Type', req.url.endsWith('.js') ? 'application/javascript' :
    req.url.endsWith('.wasm') ? 'application/wasm' : 'application/octet-stream');
  fs.createReadStream(path.join(process.argv[2], req.url.slice(9))).pipe(res);
});

server.listen(0, '127.0.0.1', async () => {
  let browser;
  try {
    browser = await chromium.launch({headless: true, executablePath: process.env.CHROME_PATH});
    console.log('Chrome', browser.version());
    const page = await (await browser.newContext()).newPage();
    const origin = 'http://127.0.0.1:' + server.address().port;
    page.on('console', msg => console.log(msg.text()));
    page.on('request', req => assert.equal(new URL(req.url()).origin, origin));
    await page.goto(origin);
    const attach = (target = page) => target.evaluate(() => {
      const worker = new Worker('/runtime/worker.js');
      const workspace = 'C:/demo';
      const settings = {
        model: 'test-model', permissionMode: 'default', reasoningEffort: 'medium', thinkingEnabled: true,
      };
      function send(data, expected, interrupt) {
        return new Promise((resolve, reject) => {
          const events = [];
          const timer = setTimeout(() => reject(Error('Worker timed out')), 45000);
          worker.onerror = e => reject(Error(e.message));
          worker.onmessage = async ({data: event}) => {
            console.log(JSON.stringify(event));
            events.push(event);
            if (event.type === expected) {
              clearTimeout(timer);
              resolve(events);
            } else if (event.type === 'error') {
              reject(Error(event.message));
            } else if (event.type === interrupt) {
              worker.postMessage({type: 'stop', turnId: event.turnId});
            } else if (event.type === 'permission') {
              const allow = event.scope === 'filesystem';
              const decision = {type: 'decision', turnId: event.turnId, requestId: event.requestId,
                allow, grantScope: allow ? 'session' : 'prompt'};
              worker.postMessage({...decision, requestId: 'stale', allow: true});
              worker.postMessage(decision);
            }
          };
          worker.postMessage(data);
        });
      }
      window.testSession = {
        workspace,
        changeMode: permissionMode => worker.postMessage({type: 'permissionMode', permissionMode}),
        init: ({id, revision, messages}) => send({
          type: 'init', workspace, sessionId: id, revision, messages,
        }, 'ready'),
        prompt: (turnId, expected = 'done', interrupt) =>
          send({type: 'prompt', turnId, text: turnId, settings}, expected, interrupt),
      };
    });
    const contender = await page.context().newPage();
    await contender.goto(origin);
    await Promise.all([attach(), attach(contender)]);
    const first = await page.evaluate(async () => {
      const {workspace, init, prompt} = testSession;
      const empty = await BoxHistory.create({workspace});
      await init(empty);
      const events = await prompt('first');
      const saved = await BoxHistory.open({workspace, sessionId: empty.id});
      const files = await BoxHistory.restore({workspace, sessionId: empty.id, revision: saved.revision});
      const log = files.find(([path]) => path.endsWith('/session.jsonl'));
      if (!log || files.some(([path]) => path.endsWith('.writer.lock'))) throw Error('Missing native log or stale lock');
      const header = JSON.parse(new TextDecoder().decode(log[1]).split('\n')[0]);
      if (header.id !== empty.id) throw Error('Wrong native session');
      await init(empty);
      testSession.changeMode('full_access');
      const stale = await prompt('stale', 'error');
      await init(saved);
      const busy = await navigator.locks.request('box-history:' + empty.id, () => {
        testSession.changeMode('unrestricted_filesystem');
        return prompt('busy', 'error');
      });
      testSession.changeMode('default');
      const blocked = await prompt('blocked', 'error');
      if (!blocked.at(-1).message.includes('释放')) throw Error('Missing release error');
      const slow = await prompt('slow', 'done', 'text');
      const pending = await prompt('pending', 'done', 'permission');
      await prompt('next');
      await prompt('crash', 'permission');
      return {events, saved, stale, busy, slow, pending};
    });
    assert.deepEqual(first.events.filter(e => e.type === 'tool').map(e => e.status), ['start', 'error', 'start', 'ok']);
    const approvals = first.events.filter(e => e.requestId);
    assert.deepEqual(approvals.map(e => e.type), [
      'permission', 'permissionResolved', 'permission', 'permissionResolved',
    ]);
    const [command, file] = first.saved.turns[0].permissions;
    assert.equal(command.allow, false);
    assert.equal(command.requestId, approvals[0].requestId);
    assert.equal(file.allow, true);
    assert.equal(file.grantScope, 'session');
    assert.equal(file.grant_directory, String.raw`D:\Other`);
    assert(file.reason);
    assert.equal(first.stale.at(-1).code, 'HISTORY_CONFLICT');
    assert.equal(first.busy.at(-1).code, 'HISTORY_BUSY');
    assert(first.slow.at(-1).cancelled && first.pending.at(-1).cancelled);
    // The first Worker is still waiting for the crash-turn decision.
    // Changing modes in a second tab must not reclaim its host resources.
    const other = await contender.evaluate(async saved => {
      await testSession.init(saved);
      testSession.changeMode('full_access');
      return testSession.prompt('contender', 'error');
    }, first.saved);
    assert.equal(other.at(-1).code, 'HISTORY_BUSY');
    await contender.close();
    assert.deepEqual(releases, Array(3).fill(first.saved.id));
    await page.reload();
    await attach();
    const restored = await page.evaluate(async () => {
      const {workspace, init, prompt} = testSession;
      const {activeId} = await BoxHistory.list({workspace});
      const session = await BoxHistory.open({workspace, sessionId: activeId});
      const files = await BoxHistory.restore({workspace, sessionId: activeId, revision: session.revision});
      const headers = files.filter(([name]) => name.endsWith('/session.jsonl'))
        .map(([, bytes]) => JSON.parse(new TextDecoder().decode(bytes).split('\n')[0]));
      if (!headers.some(h => h.parentSession === activeId && h.origin === 'subagent')) {
        throw Error('Missing native child session after reload');
      }
      await init(session);
      const resumed = await prompt('resume');
      return {session, resumed};
    });
    assert.equal(restored.session.id, first.saved.id);
    assert.deepEqual(releases, Array(4).fill(first.saved.id));
    assert.deepEqual(restored.session.turns.map(t => t.status), ['complete', 'stopped', 'stopped', 'complete', 'interrupted']);
    assert.equal(restored.session.turns.at(-1).tools[0].status, 'unknown');
    assert.equal(restored.resumed.at(-1).content, '没有执行');
    assert.deepEqual(prepared, ['first', 'slow', 'pending', 'next', 'crash', 'resume']);
    assert.deepEqual(finished, ['first', 'slow', 'pending', 'next', 'resume']);
    assert.deepEqual(toolCalls, ['read1']); // Denied, stopped and abandoned requests never reach /tool.
  } finally {
    await browser?.close();
    server.close();
  }
});
