const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const web = process.env.RESEARCH_HOME_WEB_DIR || path.join(__dirname, '../web');
const html = fs.readFileSync(path.join(web, 'index.html'), 'utf8');
const script = fs.readFileSync(path.join(web, 'app.js'), 'utf8');
const remote = 'https://research.example';
const taskId = 'TASK-abcdef123456';
const taskKey = 'research-delivery.production-task.v1';
const localTaskKey = 'research-delivery.active-task.v1';
const topicKey = 'research-delivery.pending-topic.v1';
const tierKey = 'research-delivery.pending-tier.v1';
const saved = {[taskKey]: taskId, [localTaskKey]: '{"taskId":"demo","token":"mock"}', [topicKey]: '已有主题', [tierKey]: 'deep'};
const gateway = {ok: true, runtime: 'edgeone-gateway'};
const local = {ok: true, runtime_version: 'mock'};
const intent = {normalized_topic: '测试主题'};
const reply = (body, status = 200) => new Response(JSON.stringify(body), {status});
const settled = () => new Promise(resolve => setImmediate(resolve));

function element() {
  const listeners = new Map();
  return {
    listeners, value: '', disabled: false, hidden: true, dataset: {}, style: {},
    classList: {values: new Set(), add(name) {this.values.add(name);}, remove(name) {this.values.delete(name);}, toggle() {}},
    addEventListener(type, listener) { listeners.set(type, listener); },
    setAttribute() {}, focus() {}, scrollIntoView() {}, replaceChildren() {},
    checkValidity() { return true; },
  };
}

function home({url = remote, health, storage = {}, intercept = () => null} = {}) {
  const elements = new Map();
  const get = selector => {
    if (!elements.has(selector)) elements.set(selector, element());
    return elements.get(selector);
  };
  const form = get('#intent-form');
  const submit = get('.primary');
  form.querySelector = get;
  submit.disabled = /<button\b[^>]*class="primary"[^>]*\bdisabled\b/.test(html);
  get('#task').value = '新调研主题';
  get('input[name="tier"]:checked').value = 'fast';
  const state = new Map(Object.entries(storage));
  const sessionStorage = {
    getItem: key => state.get(key) ?? null,
    setItem: (key, value) => state.set(key, value),
    removeItem: key => state.delete(key),
  };
  const requests = [];
  const timers = new Map();
  let authChannelListener;
  class MockBroadcastChannel {
    addEventListener(type, listener) { if(type === 'message') authChannelListener = listener; }
    postMessage() {}
  }
  let context;
  const history = {
    calls: [],
    replaceState(_state, _title, next) {
      this.calls.push(next);
      context.location = new URL(next, context.location.href);
    },
  };
  context = vm.createContext({
    document: {querySelector: get, querySelectorAll: () => [], addEventListener() {}},
    location: new URL(url), URL, history, sessionStorage, AbortController, console, BroadcastChannel: MockBroadcastChannel,
    setTimeout(fn, delay) { timers.set(delay, fn); return delay; },
    clearTimeout: delay => timers.delete(delay),
    fetch: async (route, options = {}) => {
      const method = options.method || 'GET';
      requests.push({method, route, options});
      const override = intercept(route, options);
      if (override) return override;
      if (route === '/api/health') return health(options);
      if (route === '/auth/otp/request') return reply({challenge_id: 'challenge'});
      if (route === '/auth/otp/verify') return reply({csrf_token: 'mock-csrf'});
      if (route === '/api/intent') return reply({data: intent, intent_ticket: 'ticket'});
      if (route === '/tasks') return reply({data: {task_id: taskId}});
      if (route === '/api/tasks') return reply({data: {task_id: 'demo', owner_token: 'mock'}});
      if (route.endsWith('/progress')) return reply({data: {status: 'completed'}});
      if (route.includes('/tasks/')) return reply({data: null});
      throw new Error('Unexpected request ' + method + ' ' + route);
    },
  });
  vm.runInContext(script, context);
  async function fire(selector, type = 'click') {
    const target = get(selector);
    let prevented = false;
    await target.listeners.get(type)({currentTarget: target, preventDefault() { prevented = true; }});
    if (type === 'submit') assert.equal(prevented, true);
  }
  return {
    get, submit, context, state, requests, timers, history, fire,
    broadcastVerified: () => authChannelListener({data: {type: 'verified', csrf_token: 'other-tab-csrf'}}),
    postRoutes: () => requests.filter(item => item.method === 'POST').map(item => item.route),
    // Model native activation: a disabled submit button blocks both click and implicit Enter.
    activate: () => !submit.disabled && fire('#intent-form', 'submit'),
    submitEvent: () => fire('#intent-form', 'submit'),
  };
}

test('initial HTML disables native activation while the deferred bundle loads', () => {
  assert.match(html, /<button class="primary" type="button" disabled hidden>/);
  assert.match(html, /id="service-status" role="status">正在连接服务…/);
});

test('pending health blocks click, Enter and a programmatic submit, then unlocks', async () => {
  const initial = {...saved};
  let finishHealth;
  const app = home({storage: initial, health: () => new Promise(resolve => { finishHealth = resolve; })});
  await app.activate(); // Click.
  await app.activate(); // Implicit Enter.
  await app.submitEvent(); // Synthetic submit bypasses the HTML control.
  assert.deepEqual(app.postRoutes(), []);
  assert.deepEqual(Object.fromEntries(app.state), initial);
  assert.equal(app.submit.disabled, true);
  assert.equal(app.get('#task').value, '新调研主题');
  finishHealth(reply(gateway));
  await settled();
  assert.equal(app.submit.disabled, false);
});

const unavailable = [
  ['503', () => reply({...gateway, ok: false}, 503)],
  ['404', () => reply({}, 404)],
  ['HTML', () => new Response('<!doctype html><title>Fallback</title>')],
  ['unhealthy gateway with HTTP 200', () => reply({...gateway, ok: false})],
  ['wrong gateway', () => reply({ok: true, runtime: 'another-gateway'})],
  ['healthy demo endpoint on a remote host', () => reply(local)],
  ['network error', () => { throw new TypeError('Mock fetch failed'); }],
];
for (const [name, health] of unavailable) {
  test('remote home fails closed after ' + name, async () => {
    const app = home({url: 'https://preview.example', storage: saved, health});
    await settled();
    await app.submitEvent();
    assert.deepEqual(app.postRoutes(), []);
    assert.deepEqual(Object.fromEntries(app.state), saved);
    assert.equal(app.submit.disabled, true);
    assert.equal(app.get('#task').value, '新调研主题');
    assert.match(app.get('#error').textContent, /刷新/);
  });
}

test('a stalled health response body has a finite wait and preserves session', async () => {
  const app = home({storage: saved, health: ({signal} = {}) => ({
    ok: true,
    json: () => new Promise((_resolve, reject) => {
      signal?.addEventListener('abort', () => reject(signal.reason), {once: true});
    }),
  })});
  await settled();
  assert.equal(app.timers.size, 1);
  const [delay, timeout] = [...app.timers][0];
  assert.equal(delay, 12000);
  timeout();
  await settled();
  assert.equal(app.timers.size, 1);
  const [secondDelay, secondTimeout] = [...app.timers][0];
  assert.equal(secondDelay, 12000);
  secondTimeout();
  await settled();
  await app.submitEvent();
  assert.deepEqual(app.postRoutes(), []);
  assert.deepEqual(Object.fromEntries(app.state), saved);
  assert.equal(app.submit.disabled, true);
  assert.match(app.get('#error').textContent, /刷新/);
  assert.equal(app.timers.size, 0);
});

test('pending and blocked modes refuse stale recovery controls', async () => {
  let finishHealth, attempts = 0;
  const app = home({storage: saved, health: () => ++attempts === 1
    ? new Promise(resolve => { finishHealth = resolve; }) : reply({}, 503)});
  vm.runInContext("currentTaskId = 'TASK-abcdef123456'", app.context);
  await app.fire('#cancel-task');
  await app.fire('#resume-task');
  finishHealth(reply({}, 503));
  await settled();
  await app.fire('#cancel-task');
  await app.fire('#resume-task');
  assert.deepEqual(app.requests.map(item => item.route), ['/api/health', '/api/health']);
  assert.deepEqual(Object.fromEntries(app.state), saved);
});

test('healthy production submits through email, intent and confirmed creation', async () => {
  const app = home({health: () => reply(gateway)});
  await settled();
  assert.equal(app.submit.disabled, false);
  await app.submitEvent();
  assert.equal(app.state.get(topicKey), '新调研主题');
  assert.equal(app.get('#production-auth').hidden, false);
  assert.deepEqual(app.postRoutes(), []);
  app.get('#auth-email').value = 'reader@example.test';
  app.get('#auth-code').value = '123456';
  await app.fire('#request-code');
  await app.fire('#verify-code');
  assert.deepEqual(app.postRoutes(), ['/auth/otp/request', '/auth/otp/verify', '/api/intent']);
  await app.fire('#confirm');
  await settled();
  assert.deepEqual(app.postRoutes(), [
    '/auth/otp/request', '/auth/otp/verify', '/api/intent', '/tasks', '/tasks/' + taskId + '/continue',
  ]);
  assert.equal(app.state.get(taskKey), taskId);
  assert.equal(app.state.has(topicKey), false);
  assert.equal(app.requests.find(item => item.route === '/tasks').options.headers['X-CSRF-Token'], 'mock-csrf');
  assert.ok(app.requests.some(item => item.method === 'GET' && item.route === '/tasks/' + taskId + '/progress'));
});

test('healthy production restores a saved task and retries on the production route only', async () => {
  const app = home({storage: {[taskKey]: taskId, research_csrf_token: 'mock-csrf'}, health: () => reply(gateway)});
  await settled();
  await app.fire('#cancel-task');
  await app.fire('#resume-task');
  assert.deepEqual(app.postRoutes(), ['/tasks/' + taskId + '/retry']);
  assert.ok(app.requests.some(item => item.method === 'GET' && item.route === '/tasks/' + taskId + '/progress'));
});

for (const host of ['localhost', '127.0.0.1', '[::1]']) {
  test('healthy loopback demo on ' + host + ' retains its local request routes', async () => {
    const app = home({url: 'http://' + host + ':4180', health: () => reply(local)});
    await settled();
    assert.equal(app.submit.disabled, false);
    await app.submitEvent();
    assert.deepEqual(app.postRoutes(), ['/api/tasks', '/api/intent', '/api/tasks/demo/events']);
    await app.fire('#cancel-task');
    await app.fire('#resume-task');
    assert.deepEqual(app.postRoutes().slice(-2), ['/api/tasks/demo/cancel', '/api/tasks/demo/resume']);
  });
}

test('file preview rejects programmatic submission before any network call', async () => {
  const app = home({url: 'file:///preview/index.html', storage: saved});
  await app.submitEvent();
  assert.deepEqual(app.requests, []);
  assert.deepEqual(Object.fromEntries(app.state), saved);
  assert.equal(app.submit.disabled, true);
  assert.match(app.get('#error').textContent, /文件预览/);
});

test('GitHub Pages preview never attempts network submission', async () => {
  const app = home({url: 'https://example.github.io/project/', storage: saved, health: () => reply(gateway)});
  await app.submitEvent();
  assert.deepEqual(app.requests, []);
  assert.equal(app.submit.disabled, true);
  assert.equal(app.get('#service-status').textContent, '预览');
});

test('expired retry reveals email verification and preserves the saved task without mutations after login', async () => {
  const app = home({
    storage: {[taskKey]: taskId, research_csrf_token: 'old'},
    health: () => reply(gateway),
    intercept: route => route.endsWith('/retry') ? reply({code: 'session_invalid', message: '登录会话已失效'}, 401) : null,
  });
  await settled();
  app.get('#production-auth').classList.add('verified');
  await app.fire('#resume-task');
  assert.equal(app.get('#production-auth').hidden, false);
  assert.equal(app.get('#production-auth').classList.values.has('verified'), false);
  assert.match(app.get('#auth-status').textContent, /登录校验需重新验证/);
  assert.equal(app.state.get(taskKey), taskId);
  assert.equal(app.state.has('research_csrf_token'), false);
  assert.equal(app.get('#resume-task').hidden, true);
  app.get('#auth-email').value = 'reader@example.test';
  await app.fire('#request-code');
  app.get('#auth-code').value = '123456';
  await app.fire('#verify-code');
  assert.deepEqual(app.postRoutes(), ['/tasks/' + taskId + '/retry', '/auth/otp/request', '/auth/otp/verify']);
  assert.equal(app.get('#resume-task').hidden, false);
  assert.equal(app.state.get(taskKey), taskId);
});

test('task creation 401 preserves the draft and does not claim the login is valid', async () => {
  const app = home({
    storage: {research_csrf_token: 'old'}, health: () => reply(gateway),
    intercept: route => route === '/tasks' ? reply({code: 'session_invalid', message: '登录会话已失效'}, 401) : null,
  });
  await settled();
  await app.submitEvent();
  await app.fire('#confirm');
  assert.equal(app.get('#production-auth').hidden, false);
  assert.match(app.get('#auth-status').textContent, /登录校验需重新验证/);
  assert.doesNotMatch(app.get('#auth-status').textContent, /登录仍有效/);
  assert.equal(app.state.get(topicKey), '新调研主题');
  assert.equal(app.submit.disabled, false);
  assert.equal(app.submit.hidden, false);
  assert.equal(app.get('#intent-result').hidden, false);
  assert.equal(app.get('#confirm').disabled, false);
  assert.deepEqual(app.postRoutes(), ['/api/intent', '/tasks']);
});

test('restored failed task keeps verification visible after a successful progress read without CSRF', async () => {
  const app = home({
    storage: {[taskKey]: taskId}, health: () => reply(gateway),
    intercept: route => route.endsWith('/progress') ? reply({data: {status: 'failed', current_stage: 'P3'}}) : null,
  });
  await settled();
  await settled();
  assert.equal(app.get('#production-auth').hidden, false);
  assert.equal(app.get('#production-auth').classList.values.has('verified'), false);
  assert.match(app.get('#auth-status').textContent, /登录校验需重新验证/);
  assert.match(app.get('#task-status-title').textContent, /旧任务未完成/);
  assert.equal(app.state.get(taskKey), taskId);
  assert.deepEqual(app.postRoutes(), []);
  app.get('#auth-email').value = 'reader@example.test';
  await app.fire('#request-code');
  app.get('#auth-code').value = '123456';
  await app.fire('#verify-code');
  await settled();
  assert.deepEqual(app.postRoutes(), ['/auth/otp/request', '/auth/otp/verify']);
  assert.equal(app.get('#verify-code').disabled, true);
  assert.equal(app.get('#verify-code').innerHTML, '已验证邮箱');
  assert.equal(app.get('#resume-task').hidden, false);
  assert.equal(app.state.get(taskKey), taskId);
  await app.fire('#resume-task');
  assert.deepEqual(app.postRoutes(), ['/auth/otp/request', '/auth/otp/verify', '/tasks/' + taskId + '/retry']);
});

for (const method of ['otp', 'broadcast']) {
  test('progress 401 recovers by read-only polling after ' + method + ' verification', async () => {
    let reads = 0;
    const app = home({
      storage: {[taskKey]: taskId, research_csrf_token: 'old'}, health: () => reply(gateway),
      intercept: route => {
        if (!route.endsWith('/progress')) return null;
        reads += 1;
        return reads === 2
          ? reply({code: 'session_invalid', message: '需要验证'}, 401)
          : reply({data: {status: 'failed', current_stage: 'P3'}});
      },
    });
    await settled();
    assert.equal(reads, 1);
    // Trigger the same read-only polling path used during task monitoring.
    await app.fire('#resume-task');
    // The resume button posts, then starts polling. Account for that explicit user action.
    await settled();
    assert.equal(reads, 2);
    assert.equal(app.get('#production-auth').hidden, false);
    assert.equal(app.get('#production-auth').classList.values.has('verified'), false);
    assert.equal(app.state.has('research_csrf_token'), false);
    assert.equal(app.state.get(taskKey), taskId);
    const postsBefore = app.postRoutes();
    if (method === 'otp') {
      app.get('#auth-email').value = 'reader@example.test';
      await app.fire('#request-code');
      app.get('#auth-code').value = '123456';
      await app.fire('#verify-code');
    } else {
      app.broadcastVerified();
    }
    await settled();
    assert.equal(reads, 3);
    assert.deepEqual(app.postRoutes(), method === 'otp'
      ? [...postsBefore, '/auth/otp/request', '/auth/otp/verify'] : postsBefore);
    assert.equal(app.get('#resume-task').hidden, false);
    assert.equal(app.state.get(taskKey), taskId);
  });
}

test('explicit new topic replaces poll recovery before email verification', async () => {
  const app = home({
    storage: {[taskKey]: taskId, research_csrf_token: 'old'}, health: () => reply(gateway),
    intercept: route => route.endsWith('/progress')
      ? reply({code: 'session_invalid', message: '需要验证'}, 401) : null,
  });
  await settled();
  assert.equal(app.get('#production-auth').hidden, false);
  assert.equal(app.state.has('research_csrf_token'), false);
  app.get('#task').value = '用户明确提交的新主题';
  await app.submitEvent();
  assert.equal(app.state.get(topicKey), '用户明确提交的新主题');
  assert.equal(app.state.has(taskKey), false);
  app.get('#auth-email').value = 'reader@example.test';
  await app.fire('#request-code');
  app.get('#auth-code').value = '123456';
  await app.fire('#verify-code');
  await settled();
  assert.equal(app.state.get(topicKey), '用户明确提交的新主题');
  assert.equal(app.get('#intent-result').hidden, false);
  assert.deepEqual(app.postRoutes(), ['/auth/otp/request', '/auth/otp/verify', '/api/intent']);
  assert.equal(app.requests.filter(item => item.route === '/tasks').length, 0);
  assert.equal(app.requests.filter(item => item.route.endsWith('/retry')).length, 0);
  assert.equal(app.requests.filter(item => item.route.endsWith('/progress')).length, 1);
});

test('transient health failure retries once and restores saved progress only once', async () => {
  let healthAttempts = 0;
  const app = home({
    storage: {[taskKey]: taskId, research_csrf_token: 'valid'},
    health: () => {
      if (++healthAttempts === 1) throw new TypeError('temporary network failure');
      return reply(gateway);
    },
    intercept: route => route.endsWith('/progress') ? reply({data: {status: 'failed', current_stage: 'P3'}}) : null,
  });
  await settled();
  await settled();
  assert.equal(healthAttempts, 2);
  assert.equal(app.submit.disabled, false);
  assert.equal(app.state.get(taskKey), taskId);
  assert.equal(app.requests.filter(item => item.route.endsWith('/progress')).length, 1);
  assert.deepEqual(app.postRoutes(), []);
});

test('two failed health attempts leave saved state intact and stop', async () => {
  let attempts = 0;
  const app = home({storage: saved, health: () => {
    attempts += 1;
    return reply({}, 503);
  }});
  await settled();
  await settled();
  assert.equal(attempts, 2);
  assert.equal(app.submit.disabled, true);
  assert.deepEqual(Object.fromEntries(app.state), saved);
  assert.deepEqual(app.requests.map(item => item.route), ['/api/health', '/api/health']);
  assert.match(app.get('#error').textContent, /刷新/);
});

for (const late of ['completed', 'unauthorized']) {
  test('late old poll ' + late + ' cannot overwrite an explicitly submitted new topic', async () => {
    let finishOld;
    const app = home({
      storage: {[taskKey]: taskId, research_csrf_token: 'old'}, health: () => reply(gateway),
      intercept: route => route.endsWith('/progress') ? new Promise(resolve => { finishOld = resolve; }) : null,
    });
    await settled();
    assert.equal(typeof finishOld, 'function');
    app.get('#task').value = '新主题的研究草稿';
    await app.submitEvent();
    app.state.set('research_csrf_token', 'fresh');
    const originalLocation = vm.runInContext('location.href', app.context);
    finishOld(late === 'completed'
      ? reply({data: {status: 'completed', current_stage: 'P9'}})
      : reply({code: 'session_invalid', message: '旧请求未授权'}, 401));
    await settled();
    assert.equal(vm.runInContext('location.href', app.context), originalLocation);
    assert.equal(vm.runInContext('productionSessionRecovery', app.context), false);
    assert.equal(app.state.get('research_csrf_token'), 'fresh');
    assert.equal(app.state.get(topicKey), '新主题的研究草稿');
    assert.equal(app.state.has(taskKey), false);
    assert.equal(app.requests.filter(item => item.route === '/tasks').length, 0);
    assert.equal(app.requests.filter(item => item.route.endsWith('/progress')).length, 1);
    assert.deepEqual(app.postRoutes(), ['/api/intent']);
  });
}

test('an old poll 401 does not clear a newer login and retries only the progress GET', async () => {
  let finishOld, reads = 0;
  const app = home({
    storage: {[taskKey]: taskId, research_csrf_token: 'old'}, health: () => reply(gateway),
    intercept: route => {
      if (!route.endsWith('/progress')) return null;
      if (++reads === 1) return new Promise(resolve => { finishOld = resolve; });
      return reply({data: {status: 'failed', current_stage: 'P3'}});
    },
  });
  await settled();
  app.broadcastVerified();
  finishOld(reply({code: 'session_invalid', message: '旧请求未授权'}, 401));
  await settled();
  assert.equal(reads, 2);
  assert.equal(app.state.get('research_csrf_token'), 'other-tab-csrf');
  assert.equal(app.state.get(taskKey), taskId);
  assert.equal(vm.runInContext('productionSessionRecovery', app.context), false);
  assert.equal(app.get('#resume-task').hidden, false);
  assert.deepEqual(app.postRoutes(), []);
});

test('an old poll cannot clear the polling guard for a newer task', async () => {
  const nextId = 'TASK-123456abcdef';
  let finishOld, finishNew;
  const app = home({
    storage: {[taskKey]: taskId, research_csrf_token: 'valid'}, health: () => reply(gateway),
    intercept: route => {
      if (route === '/tasks/' + taskId + '/progress') return new Promise(resolve => { finishOld = resolve; });
      if (route === '/tasks/' + nextId + '/progress') return new Promise(resolve => { finishNew = resolve; });
      return null;
    },
  });
  await settled();
  vm.runInContext("currentTaskId = '" + nextId + "'; pollProductionTask().catch(() => {});", app.context);
  assert.equal(typeof finishNew, 'function');
  finishOld(reply({data: {status: 'completed'}}));
  await settled();
  vm.runInContext('pollProductionTask()', app.context);
  assert.equal(app.requests.filter(item => item.route.endsWith('/progress')).length, 2);
  finishNew(reply({data: {status: 'failed', current_stage: 'P3'}}));
  await settled();
  assert.equal(vm.runInContext('productionPolling', app.context), false);
  assert.deepEqual(app.postRoutes(), []);
});

test('explicit owned task route takes precedence while preserving the unsubmitted draft', async () => {
  const app = home({
    url: remote + '/index.html?task=' + taskId + '#start', storage: {...saved, research_csrf_token: 'valid'}, health: () => reply(gateway),
    intercept: route => route.endsWith('/progress')
      ? reply({data: {task_id: taskId, status: 'failed', current_stage: 'P3'}}) : null,
  });
  await settled();
  assert.equal(app.state.get(taskKey), taskId);
  assert.equal(app.state.get(topicKey), '已有主题');
  assert.equal(app.get('#task').value, '已有主题');
  assert.equal(app.get('#resume-task').hidden, false);
  assert.match(app.get('#task-status-title').textContent, /旧任务未完成/);
  assert.deepEqual(app.postRoutes(), []);
  assert.equal(app.requests.filter(item => item.route.endsWith('/progress')).length, 1);
});

test('explicit new-topic submission clears only the selected task query and preserves draft flow', async () => {
  const app = home({
    url: remote + '/index.html?task=' + taskId + '&view=history#start', storage: {...saved, research_csrf_token: 'valid'}, health: () => reply(gateway),
    intercept: route => route.endsWith('/progress')
      ? reply({data: {task_id: taskId, status: 'failed', current_stage: 'P3'}}) : null,
  });
  await settled();
  app.get('#task').value = '用户明确提交的新主题';
  await app.submitEvent();
  await settled();
  assert.deepEqual(app.history.calls, ['/index.html?view=history#start']);
  assert.equal(vm.runInContext('location.href', app.context), remote + '/index.html?view=history#start');
  assert.equal(app.state.get(topicKey), '用户明确提交的新主题');
  assert.equal(app.state.has(taskKey), false);
  assert.deepEqual(app.postRoutes(), ['/api/intent']);
});

test('invalid, foreign and mismatched route IDs never replace saved task or start draft intent', async () => {
  for (const selected of ['../invalid', 'TASK-111111111111', 'TASK-222222222222']) {
    const app = home({
      url: remote + '/index.html?task=' + encodeURIComponent(selected), storage: saved, health: () => reply(gateway),
      intercept: route => {
        if (!route.endsWith('/progress')) return null;
        return selected === 'TASK-111111111111'
          ? reply({code: 'task_not_found', message: '不存在'}, 404)
          : reply({data: {task_id: taskId, status: 'completed'}});
      },
    });
    await settled();
    assert.equal(app.state.get(taskKey), taskId);
    assert.equal(app.state.get(topicKey), '已有主题');
    assert.deepEqual(app.postRoutes(), []);
    assert.equal(vm.runInContext('location.href', app.context), remote + '/index.html?task=' + encodeURIComponent(selected));
    assert.equal(app.requests.filter(item => item.route.endsWith('/progress')).length, selected.startsWith('TASK-') ? 1 : 0);
  }
});

test('selected task requiring login keeps draft and resumes only its authenticated GET', async () => {
  let reads = 0;
  const app = home({
    url: remote + '/index.html?task=' + taskId + '#start',
    storage: {[topicKey]: '已有主题', [tierKey]: 'deep'}, health: () => reply(gateway),
    intercept: route => {
      if (!route.endsWith('/progress')) return null;
      if (++reads === 1) return reply({code: 'session_invalid', message: '需要验证'}, 401);
      return reply({data: {task_id: taskId, status: 'failed', current_stage: 'P3'}});
    },
  });
  await settled();
  assert.equal(app.state.has(taskKey), false);
  assert.equal(app.get('#production-auth').hidden, false);
  app.get('#auth-email').value = 'reader@example.test';
  await app.fire('#request-code');
  app.get('#auth-code').value = '123456';
  await app.fire('#verify-code');
  await settled();
  assert.equal(reads, 2);
  assert.equal(app.state.get(taskKey), taskId);
  assert.equal(app.state.get(topicKey), '已有主题');
  assert.equal(app.get('#resume-task').hidden, false);
  assert.deepEqual(app.postRoutes(), ['/auth/otp/request', '/auth/otp/verify']);
  await app.fire('#resume-task');
  assert.deepEqual(app.postRoutes(), ['/auth/otp/request', '/auth/otp/verify', '/tasks/' + taskId + '/retry']);
});
