// Classic Worker. Python owns model scheduling, history and tool dispatch.
let runtime;
let session;
let permissions;
let release = Promise.resolve();
let historyKey;
let initializing = false;
let turn;

async function* stream(endpoint, body) {
  const {signal} = turn.controller;
  if (endpoint === 'prepare') turn.preparing = true;
  try {
    if (endpoint === 'tool') {
      // A user grant must be checkpointed before any side effect.
      await turn.pending;
      if (signal.aborted) return;
    }
    const response = await fetch('/api/' + endpoint, {
      method: 'POST', headers: {'Content-Type': 'application/json', 'X-Box-Web': '1'},
      body, signal, redirect: 'error',
    });
    if (!response.ok) {
      yield JSON.stringify({error: (await response.json()).error || 'HTTP ' + response.status});
      return;
    }
    if (endpoint === 'prepare' || endpoint === 'paths') {
      yield JSON.stringify(await response.json());
      return;
    }
    let buffer = '';
    for await (const chunk of response.body.pipeThrough(new TextDecoderStream())) {
      const lines = (buffer + chunk).split('\n');
      buffer = lines.pop();
      for (const line of lines) if (line.trim()) yield line;
    }
    if (buffer.trim()) yield buffer;
  } catch (error) {
    // An unconfirmed tool stream ends without a result. Python then records
    // an unknown outcome, distinct from a confirmed failure or rejection.
    if (!signal.aborted && endpoint !== 'tool') {
      yield JSON.stringify({error: '本机服务连接中断，请检查服务。'});
    }
  }
}

async function loadRuntime() {
  importScripts('./history.js', './pyodide.js');
  const base = new URL('./', location.href).href;
  const py = await loadPyodide({indexURL: base, packageBaseUrl: base});
  await py.loadPackage(__PACKAGES__);
  py.unpackArchive(await (await fetch('./kernel.zip')).arrayBuffer(), 'zip');
  py.runPython((await (await fetch('./adapter.py')).text()));
  permissions = py.globals.get('BrowserPermissions')();
  return py.globals.get('BrowserSession');
}

const historyErrors = {
  HISTORY_BUSY: '会话正在其他页面运行，请稍后重新打开。',
  HISTORY_CONFLICT: '会话已在其他页面更新，请重新打开。',
  HISTORY_UNAVAILABLE: '浏览器未确认保存，请重新打开会话并核对结果。',
};

// Serialize approval changes with kernel checkpoints. A failed write poisons
// this queue so no later snapshot can overwrite an unconfirmed revision.
function checkpoint(snapshot) {
  const current = turn;
  current.snapshot = snapshot;
  const permissions = [...current.permissions.values()];
  current.pending = current.pending.then(async () => {
    const reply = await BoxHistory.save({...historyKey, ...snapshot, permissions});
    historyKey.revision = reply.revision;
    return reply;
  });
  return current.pending;
}

async function persist(line) {
  try {
    return JSON.stringify(await checkpoint(JSON.parse(line)));
  } catch (error) {
    const code = error.code || error.message;
    return JSON.stringify({error: Object.hasOwn(historyErrors, code) ? code : 'HISTORY_UNAVAILABLE'});
  }
}

function recordApproval(value, notify) {
  const current = turn;
  if (current.snapshot?.status !== 'progress') return;
  current.permissions.set(value.requestId, value);
  checkpoint(current.snapshot).then(() => {
    if (turn === current && !current.controller.signal.aborted) postMessage(notify);
  }).catch(() => {
    if (turn === current) stop();
  });
}

function emit(line) {
  const event = JSON.parse(line);
  if (event.type === 'permission') {
    const {requestId, command, path, grant_directory, reason} = event;
    recordApproval({requestId, command, path, grant_directory, reason}, event);
  } else if (event.type === 'permissionResolved') {
    // Only the active Python approval can consume a choice before expiry.
    const permission = turn.permissions.get(event.requestId);
    const {allow, grantScope, expired} = event;
    if (permission && typeof allow === 'boolean') {
      recordApproval({...permission, allow, grantScope, expired}, event);
    }
  } else if (event.type === 'done' || event.type === 'error') {
    // Release the session lock before allowing the next turn.
    if (event.reload) event.message = historyErrors[event.code] || historyErrors.HISTORY_UNAVAILABLE;
    turn.terminal = event;
  } else {
    postMessage(event);
  }
}

async function initialize(config) {
  session?.destroy();
  session = undefined;
  runtime ??= loadRuntime();
  const Session = await runtime;
  const {workspace, sessionId, revision} = config;
  historyKey = {workspace, sessionId, revision};
  session = Session(JSON.stringify(config), stream, emit, persist, permissions);
  postMessage({type: 'ready', sessionId});
}

function stop() {
  if (turn.started) session.stop();
  turn.controller.abort();
}

async function prompt({turnId, text, settings}) {
  turn = {
    id: turnId, controller: new AbortController(), permissions: new Map(), pending: Promise.resolve(),
  };
  try {
    await navigator.locks.request('box-history:' + historyKey.sessionId, {ifAvailable: true}, async lock => {
      if (!lock) {
        turn.terminal = {type: 'error', turnId, code: 'HISTORY_BUSY', message: historyErrors.HISTORY_BUSY, reload: true};
      } else if (turn.controller.signal.aborted) {
        turn.terminal = {type: 'done', turnId, cancelled: true, content: ''};
      } else {
        turn.started = true;
        try {
          await release;
          if (turn.controller.signal.aborted) {
            turn.terminal = {type: 'done', turnId, cancelled: true, content: ''};
            return;
          }
          await session.prompt(turnId, text, JSON.stringify(settings ?? {}));
        } finally {
          // Cancellation aborts the active stream, never the independent release request.
          if (turn.preparing) {
            const {workspace, sessionId} = historyKey;
            await fetch('/api/finish', {
              method: 'POST', headers: {'Content-Type': 'application/json', 'X-Box-Web': '1'},
              body: JSON.stringify({workspace, sessionId, turnId}), redirect: 'error',
              signal: AbortSignal.timeout(5000),
            }).catch(() => {}); // The host reclaims an abandoned turn on the next prepare.
          }
        }
      }
    });
  } catch {
    turn.terminal = {type: 'error', turnId, message: '本地运行时执行失败，请重新打开会话。', reload: true};
  } finally {
    turn.controller.abort();
    postMessage(turn.terminal);
    turn = undefined;
  }
}

self.onmessage = async ({data}) => {
  const {type, turnId} = data;
  if (type === 'decision') {
    if (turn?.id === turnId && turn?.started && !turn.controller.signal.aborted) {
      permissions.decide(JSON.stringify(data));
    }
  } else if (type === 'permissionMode') {
    if (turn || !permissions || !historyKey) return;
    permissions.change_mode(data.permissionMode);
    const {workspace, sessionId} = historyKey;
    release = release.then(() => fetch('/api/release', {
      method: 'POST', headers: {'Content-Type': 'application/json', 'X-Box-Web': '1'},
      body: JSON.stringify({workspace, sessionId}), redirect: 'error', signal: AbortSignal.timeout(5000),
    })).catch(() => {});
  } else if (type === 'stop') {
    if (turn && turn.id === turnId) stop();
  } else if (type === 'init') {
    if (initializing || turn) {
      postMessage({type: 'error', sessionId: data.sessionId, message: '请等待当前任务完成。'});
      return;
    }
    initializing = true;
    try {
      await initialize(data);
    } catch {
      postMessage({type: 'error', sessionId: data.sessionId, message: '无法加载本机运行时或会话，请重新打开。'});
    } finally {
      initializing = false;
    }
  } else if (type === 'prompt') {
    if (!session || turn) {
      postMessage({type: 'error', turnId, message: '运行时尚未就绪或仍有任务执行中。'});
      return;
    }
    await prompt(data);
  }
};
