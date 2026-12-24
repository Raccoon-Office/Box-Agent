// A classic script shared by the page and the Python worker. No network or host storage.
(() => {
  'use strict';

  const database = 'raccoon-chrome-history';
  const conflict = () => { throw new Error('HISTORY_CONFLICT'); };
  const unavailable = () => new Error('HISTORY_UNAVAILABLE');

  function workspaceKey(path) {
    if (typeof path !== 'string' || !path) conflict();
    // The host supplies a resolved path. Preserve case on case-sensitive platforms.
    return /^(?:[a-z]:[\\/]|\\\\)/i.test(path)
      ? path.replaceAll('\\', '/').replace(/\/+$/, '').toLowerCase()
      : path;
  }

  function read(request) {
    return new Promise((resolve, reject) => {
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(unavailable());
    });
  }

  async function transaction(mode, run) {
    let db;
    try {
      const request = indexedDB.open(database, 2);
      request.onupgradeneeded = ({oldVersion}) => {
        request.result.createObjectStore('files');
        if (oldVersion >= 1) return;
        const sessions = request.result.createObjectStore('sessions', {keyPath: ['workspace', 'id']});
        sessions.createIndex('workspace', 'workspace');
        request.result.createObjectStore('turns', {keyPath: ['workspace', 'sessionId', 'position']});
      };
      db = await read(request);
      const tx = db.transaction(['sessions', 'turns', 'files'], mode, {durability: 'strict'});
      const committed = new Promise(resolve => {
        tx.oncomplete = () => resolve(true);
        tx.onabort = () => resolve(false);
      });
      let value;
      try {
        // Only await requests from this transaction here; no I/O gaps before commit.
        value = await run(tx.objectStore('sessions'), tx.objectStore('turns'), tx.objectStore('files'));
      } catch (error) {
        try { tx.abort(); } catch { /* Already aborted. */ }
        throw error;
      }
      if (!await committed) throw unavailable();
      return value;
    } catch (error) {
      if (error?.message === 'HISTORY_CONFLICT') throw error;
      throw unavailable();
    } finally {
      db?.close();
    }
  }

  const summary = ({id, title, updatedAt}) => ({id, title, updatedAt});
  const summaries = (store, workspace) => read(store.index('workspace').getAll(workspace));
  const nextTime = (items, key) => items.reduce((n, item) => Math.max(n, item[key] + 1), Date.now());

  function list({workspace}) {
    return transaction('readonly', async sessions => {
      const items = await summaries(sessions, workspaceKey(workspace));
      const activeId = items.sort((a, b) => b.selectedAt - a.selectedAt)[0]?.id ?? null;
      return {
        activeId,
        sessions: items.filter(s => s.count).sort((a, b) => b.updatedAt - a.updatedAt).map(summary),
      };
    });
  }

  function create({workspace}) {
    return transaction('readwrite', async sessions => {
      workspace = workspaceKey(workspace);
      const items = await summaries(sessions, workspace);
      const session = items.find(s => !s.count) ?? {
        workspace, id: crypto.randomUUID(), title: '', updatedAt: Date.now(), revision: 0, count: 0,
      };
      session.selectedAt = nextTime(items, 'selectedAt');
      sessions.put(session);
      return {...summary(session), revision: session.revision, messages: [], turns: []};
    });
  }

  function rows(store, workspace, sessionId) {
    return read(store.getAll(IDBKeyRange.bound(
      [workspace, sessionId, 0], [workspace, sessionId, Number.MAX_SAFE_INTEGER],
    )));
  }

  // Close incomplete model call batches without replaying a tool, prompt or approval.
  function closeBatch(messages) {
    const pending = new Map();
    for (const message of messages) {
      for (const call of message.tool_calls ?? []) pending.set(call.id, call.function.name);
      if (message.role === 'tool') pending.delete(message.tool_call_id);
    }
    for (const [id, name] of pending) {
      messages.push({
        role: 'tool', tool_call_id: id, name, request_only_input_tokens: 0,
        content: 'Interrupted. The tool outcome is unknown. Verify state before retrying.',
      });
    }
  }

  async function open({workspace, sessionId}) {
    workspace = workspaceKey(workspace);
    if (!navigator.locks) throw unavailable();
    return navigator.locks.request('box-history:' + sessionId, {ifAvailable: true}, lock => {
      if (!lock) throw new Error('HISTORY_BUSY');
      return transaction('readwrite', async (sessions, turns) => {
        const items = await summaries(sessions, workspace);
        const session = items.find(s => s.id === sessionId);
        if (!session) conflict();
        const records = await rows(turns, workspace, sessionId);
        if (records.length !== session.count) conflict();
        const last = records.at(-1);
        if (last?.turn.status === 'running') {
          closeBatch(last.messages);
          last.turn.status = 'interrupted';
          turns.put(last);
          session.revision++;
        }
        session.selectedAt = nextTime(items, 'selectedAt');
        sessions.put(session);
        return {
          ...summary(session), revision: session.revision,
          messages: records.flatMap(r => r.messages), turns: records.map(r => r.turn),
        };
      });
    });
  }

  // Compare JSON values independent of key order after a Python model round trip.
  function equal(left, right) {
    if (left === right) return true;
    if (!left || !right || typeof left !== 'object' || typeof right !== 'object'
        || Array.isArray(left) !== Array.isArray(right)) return false;
    const keys = Object.keys(left);
    return keys.length === Object.keys(right).length
      && keys.every(k => Object.hasOwn(right, k) && equal(left[k], right[k]));
  }

  function snapshot(previous, payload) {
    const {turnId, status, content, error, tools, permissions} = payload;
    const turn = previous ?? {id: turnId, assistant: '', tools: [], permissions: []};
    turn.status = ({done: 'complete', cancelled: 'stopped', error: 'failed'})[status] ?? 'running';
    if (typeof content === 'string') turn.assistant = content;
    if (typeof error === 'string') turn.error = error;
    if (tools) turn.tools = tools.map(({id, name, status, output}) => ({
      id, name, status: ['ok', 'error'].includes(status) ? status : 'unknown',
      ...(typeof output === 'string' && {output}),
    }));
    if (permissions) turn.permissions = permissions.map(({requestId, command, path, grant_directory, reason, allow, grantScope, expired}) => ({
      requestId, ...(typeof command === 'string' && {command}),
      ...(typeof path === 'string' && {path}), ...(typeof allow === 'boolean' && {allow}),
      ...(typeof grant_directory === 'string' && {grant_directory}),
      ...(typeof reason === 'string' && {reason}), ...(expired === true && {expired}),
      ...(['prompt', 'session'].includes(grantScope) && {grantScope}),
    }));
    return turn;
  }

  // A random Worker identity tracks process reuse, never grants or mode.
  // Claim only under the Web Lock, before prepare, including after a crash.
  function claimResources({workspace, sessionId, revision}, owner, released = false) {
    return transaction('readwrite', async sessions => {
      const session = await read(sessions.get([workspaceKey(workspace), sessionId]));
      if (!session || session.revision !== revision) conflict();
      if (session.resourceOwner === owner) return true;
      if (!released && (session.resourceOwner || revision)) return false;
      session.resourceOwner = owner;
      sessions.put(session);
      return true;
    });
  }

  // Only the Worker loads binary assets. Keep them out of UI projections and
  // check the revision under the turn's Web Lock before any host operation.
  function restore({workspace, sessionId, revision, mounted}) {
    return transaction('readonly', async (sessions, turns, files) => {
      const key = [workspaceKey(workspace), sessionId];
      const session = await read(sessions.get(key));
      if (!session || session.revision !== revision) conflict();
      if (mounted) return;
      const entries = await read(files.get(key));
      if (session.hasFiles && !entries) throw unavailable();
      return entries ?? [];
    });
  }

  function save(payload) {
    return transaction('readwrite', async (sessions, turns, files) => {
      const {sessionId, turnId, status, messages, revision} = payload;
      const workspace = workspaceKey(payload.workspace);
      const session = await read(sessions.get([workspace, sessionId]));
      if (!session || session.revision !== revision || !turnId
          || !['start', 'progress', 'done', 'error', 'cancelled'].includes(status)
          || !Array.isArray(messages)
          || messages.some(m => !['user', 'assistant', 'tool'].includes(m.role))) conflict();

      const records = await rows(turns, workspace, sessionId);
      const last = records.at(-1);
      const persisted = records.flatMap(row => row.messages);
      if (records.length !== session.count || messages.length < persisted.length
          || !persisted.every((old, i) => equal(old, messages[i]))) conflict();
      const delta = messages.slice(persisted.length);
      let row = last;
      if (status === 'start') {
        const user = delta[0];
        if (last?.turn.status === 'running' || records.some(r => r.turn.id === turnId)
            || delta.length !== 1 || user.role !== 'user' || typeof user.content !== 'string'
            || !user.content.trim()) conflict();
        const turn = snapshot(null, payload);
        turn.user = user.content;
        row = {workspace, sessionId, position: session.count++, turn, messages: []};
        if (!session.title) session.title = user.content.trim().replace(/\s+/g, ' ').slice(0, 60);
      } else {
        if (last?.turn.status !== 'running' || last.turn.id !== turnId) conflict();
        snapshot(row.turn, payload);
      }
      row.messages.push(...delta);
      const endedEarly = status === 'cancelled' || status === 'error';
      if (endedEarly) closeBatch(row.messages);
      if (payload.files) {
        files.put(payload.files, [workspace, sessionId]);
        session.hasFiles = true;
      } else if (session.hasFiles) {
        conflict();
      }
      turns.put(row);
      session.revision++;
      session.updatedAt = Math.max(Date.now(), session.updatedAt + 1);
      sessions.put(session);
      return {
        revision: session.revision,
        ...(endedEarly && {messages: records.flatMap(r => r.messages)}),
      };
    });
  }

  globalThis.BoxHistory = Object.freeze({list, create, open, claimResources, restore, save});
})();
