// Run with node --test scripts/browser_worker/history.test.cjs and a local Playwright install.
const { chromium } = require('playwright');
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const workspace = 'C:\\Demo\\Work';
const user = text => ({role: 'user', content: text, source: 'user', request_only_input_tokens: 0});

async function launch(t) {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'box-history-'));
  let context;
  const unexpected = [];
  t.after(async () => {
    await context?.close();
    if (path.dirname(directory) === path.resolve(os.tmpdir())) {
      fs.rmSync(directory, {recursive: true, force: true});
    }
    assert.deepEqual(unexpected, []);
  });
  async function start() {
    context = await chromium.launchPersistentContext(directory, {
      headless: true, executablePath: process.env.CHROME_PATH,
    });
    // No service or external network is involved, including during recovery.
    await context.route('**/*', route => {
      const url = new URL(route.request().url());
      if (url.origin === 'https://history.invalid' && url.pathname === '/') {
        return route.fulfill({contentType: 'text/html', body: '<script src="/history.js"></script>'});
      }
      if (url.origin === 'https://history.invalid' && url.pathname === '/history.js') {
        return route.fulfill({contentType: 'text/javascript', path: path.join(__dirname, 'history.js')});
      }
      unexpected.push(url.href);
      return route.abort();
    });
  }
  async function page() {
    const tab = await context.newPage();
    await tab.goto('https://history.invalid/');
    return Object.assign(tab, {
      invoke(method, data = {}) {
        return tab.evaluate(([method, data]) => BoxHistory[method](data), [method, {workspace, ...data}]);
      },
    });
  }
  await start();
  return {page, async restart() { await context.close(); await start(); return page(); }};
}

test('real Chrome restores workspace selection, messages and passive results after restart', async t => {
  const app = await launch(t);
  const tab = await app.page();
  assert.deepEqual(await tab.invoke('list'), {sessions: [], activeId: null});
  const {id} = await tab.invoke('create');
  assert.equal((await tab.invoke('create')).id, id);
  assert.deepEqual((await tab.invoke('list')).sessions, []);
  const session = {sessionId: id, turnId: 'first'};
  const messages = [user('first\n  task')];
  const {revision} = await tab.invoke('save', {...session, revision: 0, status: 'start', messages});
  messages.push({role: 'assistant', content: '', tool_calls: [
    {id: 'call', type: 'function', function: {name: 'bash', arguments: {command: 'echo demo'}}},
  ]});
  messages.push({role: 'tool', content: 'not approved', tool_call_id: 'call', name: 'bash'});
  messages.push({role: 'assistant', content: 'done'});
  const tools = [{name: 'bash', id: 'call', status: 'error', output: 'not approved'}];
  const permissions = [{
    requestId: 'request', command: 'echo demo', allow: false, expired: true,
    grant_directory: 'C:/Demo', reason: 'Check file permissions',
  }];
  const done = await tab.invoke('save', {
    ...session, revision, status: 'done', content: 'done', messages, tools, permissions,
    token: 'ignored',
  });
  const other = await tab.invoke('create');
  await tab.invoke('save', {sessionId: other.id, turnId: 'other', revision: 0,
    status: 'start', messages: [user('other')]});
  await tab.invoke('open', session);
  const reopened = await app.restart();
  const listing = await reopened.invoke('list', {workspace: 'c:/demo/work/'});
  assert.equal(listing.activeId, id);
  assert.deepEqual(listing.sessions.map(s => s.title), ['other', 'first task']);
  const restored = await reopened.invoke('open', session);
  assert.deepEqual(restored.messages, messages);
  assert.equal(restored.turns[0].assistant, 'done');
  assert.equal(restored.turns[0].status, 'complete');
  assert.deepEqual(restored.turns[0].tools, tools);
  assert.deepEqual(restored.turns[0].permissions, permissions);
  assert(!JSON.stringify(restored).includes('ignored'));
  assert.equal(restored.revision, done.revision);
  const elsewhere = {workspace: 'C:/Elsewhere'};
  assert.deepEqual(await reopened.invoke('list', elsewhere), {sessions: [], activeId: null});
  await assert.rejects(reopened.invoke('open', {...session, ...elsewhere}), /HISTORY_CONFLICT/);
  await assert.rejects(reopened.invoke('save', {
    ...session, ...elsewhere, messages, revision: done.revision, status: 'progress',
  }), /HISTORY_CONFLICT/);
  await reopened.invoke('save', {...session, turnId: 'continue', revision: done.revision,
    status: 'start', messages: [...messages, user('continue')]});
  assert.equal((await reopened.invoke('open', session)).turns.length, 2);
});

test('a single tab wins the revision race; abandoned tool calls close once without a replay', async t => {
  const app = await launch(t);
  const a = await app.page();
  const b = await app.page();
  const {id: sessionId} = await a.invoke('create');
  const messages = [user('run')];
  const start = {sessionId, turnId: 'run', revision: 0, status: 'start', messages};
  const attempts = await Promise.allSettled([a.invoke('save', start), b.invoke('save', start)]);
  assert.equal(attempts.filter(x => x.status === 'fulfilled').length, 1);
  assert.match(attempts.find(x => x.status === 'rejected').reason.message, /HISTORY_CONFLICT/);
  await a.evaluate(id => new Promise(resolve => {
    navigator.locks.request('box-history:' + id, () => new Promise(() => resolve(true)));
  }), sessionId);
  await assert.rejects(b.invoke('open', {sessionId}), /HISTORY_BUSY/);
  await assert.rejects(a.invoke('save', {...start, status: 'progress', revision: 1,
    messages: [user('rewrite')]}), /HISTORY_CONFLICT/);
  messages.push({role: 'assistant', content: '', tool_calls: [
    {id: 'a', function: {name: 'bash', arguments: {command: 'echo demo'}}},
    {id: 'b', function: {name: 'read_file', arguments: {path: 'file.txt'}}},
  ]});
  messages.push({role: 'tool', tool_call_id: 'b', name: 'read_file', content: 'known'});
  await a.invoke('save', {...start, status: 'progress', revision: 1, content: 'partial',
    tools: [{id: 'a', name: 'bash', status: 'unknown'}, {id: 'b', name: 'read_file', status: 'ok'}],
    permissions: [{requestId: 'past', command: 'echo demo'}]});
  await a.close();
  await b.reload();
  const result = await b.invoke('open', {sessionId});
  assert.equal(result.turns[0].status, 'interrupted');
  assert.equal(result.turns[0].assistant, 'partial');
  assert.equal(result.turns[0].permissions[0].allow, undefined);
  assert.equal(result.messages.length, 4);
  assert.equal(result.messages.at(-1).tool_call_id, 'a');
  assert.match(result.messages.at(-1).content, /unknown/);
  assert.deepEqual(await b.invoke('open', {sessionId}), result);
  await assert.rejects(b.invoke('save', {...start, status: 'done', revision: 2}), /HISTORY_CONFLICT/);
  await assert.rejects(b.invoke('save', {...start, revision: result.revision, turnId: 'new',
    messages: [...result.messages, {role: 'system', content: 'not allowed'}]}), /HISTORY_CONFLICT/);
  await b.evaluate(() => {
    Object.defineProperty(window, 'indexedDB', {get() { throw new Error('storage unavailable'); }});
  });
  await assert.rejects(b.invoke('list'), /HISTORY_UNAVAILABLE/);
});

test('an aborted write leaves the previous revision usable and never publishes a partial turn', async t => {
  const tab = await (await launch(t)).page();
  const {id: sessionId} = await tab.invoke('create');
  const start = {sessionId, turnId: 'one', revision: 0, status: 'start', messages: [user('one')]};
  // Abort after queuing the turn and its metadata. A request success alone is not a commit.
  await tab.evaluate(() => {
    const put = IDBObjectStore.prototype.put;
    IDBObjectStore.prototype.put = function (...args) {
      const result = put.apply(this, args);
      if (this.name === 'sessions') {
        IDBObjectStore.prototype.put = put;
        this.transaction.abort();
      }
      return result;
    };
  });
  await assert.rejects(tab.invoke('save', {...start, files: [['asset', []]]}), /HISTORY_UNAVAILABLE/);
  assert.deepEqual(await tab.invoke('restore', start), []);
  const empty = await tab.invoke('open', {sessionId});
  assert.deepEqual(empty.messages, []);
  assert.equal(empty.revision, 0);
  await tab.invoke('save', start);
  const stop = await tab.invoke('save', {
    ...start, status: 'cancelled', revision: 1, content: 'partial',
    messages: [...start.messages, {role: 'assistant', content: '', tool_calls: [
      {id: 'unknown', function: {name: 'read_file', arguments: {path: 'sample'}}},
    ]}],
  });
  assert.equal(stop.messages.at(-1).tool_call_id, 'unknown');
  const followup = {
    sessionId, turnId: 'two', revision: stop.revision, status: 'start',
    messages: [...stop.messages, user('two')],
  };
  const next = await tab.invoke('save', followup);
  await tab.invoke('save', {...followup, revision: next.revision, status: 'error', error: 'offline'});
  const result = await tab.invoke('open', {sessionId});
  assert.deepEqual(result.turns.map(turn => turn.status), ['stopped', 'failed']);
  assert.equal(result.turns[1].error, 'offline');
  assert.deepEqual(result.messages, followup.messages);
});

test('native log and binary sidecars commit together and migrate an existing v1 session', async t => {
  const app = await launch(t);
  const tab = await app.page();
  await tab.evaluate(workspace => new Promise((resolve, reject) => {
    const request = indexedDB.open('raccoon-chrome-history', 1);
    request.onupgradeneeded = () => {
      const sessions = request.result.createObjectStore('sessions', {keyPath: ['workspace', 'id']});
      sessions.createIndex('workspace', 'workspace');
      sessions.put({workspace, id: 'legacy', title: 'old', revision: 1, count: 1, updatedAt: 1, selectedAt: 1});
      const turns = request.result.createObjectStore('turns', {keyPath: ['workspace', 'sessionId', 'position']});
      turns.put({workspace, sessionId: 'legacy', position: 0, turn: {id: 'old', status: 'complete'},
        messages: [{role: 'user', content: 'old'}]});
    };
    request.onerror = () => reject(request.error);
    request.onsuccess = () => { request.result.close(); resolve(); };
  }), 'c:/demo/work');
  const key = {sessionId: 'legacy', revision: 1};
  const old = await tab.invoke('open', key);
  assert.equal(old.messages[0].content, 'old');
  assert.deepEqual(await tab.invoke('restore', key), []);
  const start = {...key, turnId: 'new', status: 'start', messages: [...old.messages, user('new')]};
  await tab.evaluate(data => BoxHistory.save({...data, files: [
    ['sessions/log/session.jsonl', new TextEncoder().encode('session')],
    ['sessions/log/results/blob', new Uint8Array([0, 255, 42])],
  ]}), {...start, workspace});
  await assert.rejects(tab.invoke('restore', key), /HISTORY_CONFLICT/);
  await assert.rejects(tab.invoke('save', {...start, status: 'done', revision: 2}), /HISTORY_CONFLICT/);
  const next = await app.restart();
  const reopened = await next.invoke('open', key);
  assert.equal(reopened.turns.at(-1).status, 'interrupted');
  assert(!Object.hasOwn(reopened, 'files'));
  const entries = await next.evaluate(async data => (await BoxHistory.restore(data))
    .map(([name, bytes]) => [name, Array.from(bytes)]), {...key, workspace, revision: reopened.revision});
  assert.deepEqual(entries, [
    ['sessions/log/session.jsonl', [...Buffer.from('session')]],
    ['sessions/log/results/blob', [0, 255, 42]],
  ]);
});

test('a different Worker needs confirmed cleanup and a fresh revision to claim a process', async t => {
  const app = await launch(t);
  const a = await app.page();
  const b = await app.page();
  const {id: sessionId} = await a.invoke('create');
  function claim(tab, owner, revision, released = false) {
    return tab.evaluate(args => BoxHistory.claimResources(...args),
      [{workspace, sessionId, revision}, owner, released]);
  }
  assert(await claim(a, 'first', 0));
  await a.invoke('save', {sessionId, turnId: 'a', revision: 0, status: 'start', messages: [user('a')]});
  await assert.rejects(claim(b, 'second', 0, true), /HISTORY_CONFLICT/);
  assert.equal(await claim(b, 'second', 1), false);
  assert(await claim(a, 'first', 1));
  assert(await claim(b, 'second', 1, true));
  assert.equal(await claim(a, 'first', 1), false);
  const projection = await b.invoke('open', {sessionId});
  assert(!Object.hasOwn(projection, 'resourceOwner'));
});
