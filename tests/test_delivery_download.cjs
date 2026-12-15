const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const { test } = require('node:test');

const source = fs.readFileSync(path.join(__dirname, '../web/delivery.js'), 'utf8');
const start = source.indexOf('function artifactInfo(');
const end = source.indexOf('function setDownloadMenu(', start);
assert.ok(start >= 0 && end > start);
let saved;
let requested;
let privateDownload;
const sandbox = {
  state: { report: '# 测试主题', slides: '完整 PPT', reportSections: [1], slidePages: [], topic: '', production: false },
  URL: { createObjectURL(blob) { saved = { body: blob.parts.join(''), type: blob.type }; return 'blob:test'; }, revokeObjectURL() {} },
  Blob: class { constructor(parts, options) { this.parts = parts; this.type = options.type; } },
  document: { body: { append() {} }, createElement() { return { click() { saved.filename = this.download; }, remove() {} }; } },
  byId() { return {}; }, setTimeout() {}, escapeHtml: String, renderMarkdown: String,
  async requestPrivateDownload(kind, filename) { requested = { kind, filename }; privateDownload = { kind, filename }; },
};
vm.createContext(sandbox);
vm.runInContext(source.slice(start, end), sandbox);
sandbox.legacyDelivery = { final_delivery: { completion_status: 'partial', omissions: [{ scope: 'ppt_storyline' }] } };
const legacyNotice = vm.runInContext('partialDeliveryNotice(legacyDelivery)', sandbox);
assert.match(legacyNotice, /PPT 主线仍需核验，暂未交付。/);
assert.equal(vm.runInContext("partialDeliveryNotice({ ...legacyDelivery, completion_status: 'completed' })", sandbox), '');
assert.equal(vm.runInContext("partialDeliveryNotice({ completion_status: 'partial', omissions: [{ scope: 'report' }] })", sandbox), '');
assert.equal(vm.runInContext("partialDeliveryNotice({ ...legacyDelivery, delivery_notice: '服务端提示' })", sandbox), '服务端提示');
assert.match(vm.runInContext("completeArtifactHtml('report')", sandbox), /完整交付文件 · 共 1 个报告章节/);
sandbox.state.deliveryNotice = legacyNotice;
const partialHtml = vm.runInContext("completeArtifactHtml('report')", sandbox);
assert.match(partialHtml, /部分交付 · 共 1 个报告章节/);
assert.match(partialHtml, /PPT 主线仍需核验，暂未交付。/);
assert.doesNotMatch(partialHtml, /完整交付文件/);
vm.runInContext("completeArtifactHtml = kind => '完整内容:' + kind", sandbox);
vm.runInContext("downloadArtifact('report', 'html')", sandbox);
assert.equal(saved.body, '完整内容:report');
assert.equal(saved.filename, '测试主题-调研报告.html');
vm.runInContext("downloadArtifact('slides', 'html')", sandbox);
assert.equal(saved.body, '完整内容:slides');
assert.equal(saved.filename, '测试主题-PPT内容包.html');
sandbox.state.production = true;
sandbox.state.topic = '任务主题';
vm.runInContext("downloadArtifact('report', 'markdown')", sandbox);
assert.deepEqual(requested, { kind: 'report', filename: '任务主题-调研报告.md' });
vm.runInContext("downloadArtifact('slides', 'json')", sandbox);
assert.deepEqual(requested, { kind: 'ppt_content', filename: '任务主题-PPT内容包.json' });
vm.runInContext("downloadArtifact('references', 'json')", sandbox);
assert.deepEqual(requested, { kind: 'references', filename: '任务主题-参考文献.json' });
sandbox.state.topic = '长'.repeat(120);
vm.runInContext("downloadArtifact('slides', 'json')", sandbox);
assert.match(requested.filename, /-PPT内容包\.json$/);
assert.ok(requested.filename.length <= 100);
sandbox.state.topic = '任务主题';
sandbox.state.deliveryNotice = '';
requested = undefined;
vm.runInContext("downloadArtifact('slides', 'markdown')", sandbox);
assert.equal(requested, undefined);
assert.equal(saved.body, '完整 PPT');
assert.equal(saved.filename, '任务主题-PPT内容包.md');

function setupDeliveryReader(fetch, token = '', query = 'TASK-abc123abc123') {
  const nodes = new Map();
  const values = new Map();
  const handlers = new Map();
  const getNode = key => {
    if (!nodes.has(key)) {
      nodes.set(key, {
        classList: { remove() {} },
        href: key === 'header .brand' ? './prototype.html#sample' : '',
        attributes: {},
        setAttribute(name, value) { this.attributes[name] = value; },
        removeAttribute() {},
        querySelector(selector) { return getNode(key + ' ' + selector); },
        addEventListener(name, callback) { handlers.set(key + ' ' + name, callback); },
      });
    }
    return nodes.get(key);
  };
  const taskId = 'TASK-abc123abc123';
  if (token) values.set('research_csrf_token', token);
  const requests = [];
  const context = vm.createContext({
    URL, AbortController, setTimeout, clearTimeout,
    location: { href: 'https://researchdesk.example/delivery.html' + (query ? '?task=' + encodeURIComponent(query) : '') },
    sessionStorage: {
      getItem: key => values.get(key),
      setItem: (key, value) => values.set(key, value),
      removeItem: key => values.delete(key),
    },
    document: {
      querySelectorAll: () => [],
      querySelector: getNode,
      getElementById: getNode,
      addEventListener() {},
    },
    window: { addEventListener() {} },
    async fetch(url, options) {
      requests.push([url, options.method || 'GET']);
      return fetch(url, options);
    },
  });
  const startup = '\nloadDelivery();';
  assert.ok(source.trimEnd().endsWith(startup));
  vm.runInContext(source.slice(0, source.lastIndexOf(startup)), context);
  vm.runInContext('showView = () => {}', context);
  return {
    getNode, handlers, values, requests, taskId,
    load: () => vm.runInContext('loadDelivery()', context),
    setChallenge: () => vm.runInContext("deliveryChallengeId = 'challenge'", context),
  };
}

const response = (data, status = 200) => ({ status, ok: status < 400, async json() { return data; } });
const deliveredTask = {
  data: {
    topic: '测试任务',
    final_delivery: {
      final_report: { markdown: '# 报告\n正文' },
      final_ppt: { pages: [{ title: '第一页', on_slide_text: ['要点'] }] },
    },
  },
};

test('OTP immediately confirms the session and opens the same saved delivery automatically', async () => {
  let reportStarted;
  let finishReport;
  const started = new Promise(resolve => { reportStarted = resolve; });
  const pendingReport = new Promise(resolve => { finishReport = resolve; });
  const reader = setupDeliveryReader(url => {
    if (url === '/auth/otp/verify') return response({ csrf_token: 'new-session' });
    reportStarted();
    return pendingReport;
  });
  reader.setChallenge();
  reader.getNode('delivery-code').value = '123456';
  const verification = reader.handlers.get('delivery-login submit')({ preventDefault() {} });
  await started;
  assert.match(reader.getNode('loading-state p').textContent, /邮箱已验证/);
  assert.equal(reader.getNode('loading-state').hidden, false);
  assert.equal(reader.values.get('research_csrf_token'), 'new-session');
  finishReport(response(deliveredTask));
  await verification;
  assert.equal(reader.getNode('delivery-body').hidden, false);
  assert.deepEqual(reader.requests, [
    ['/auth/otp/verify', 'POST'],
    ['/tasks/' + reader.taskId + '/delivery', 'GET'],
  ]);
});

test('a rejected delivery GET shows failed P9 progress for the same task without losing login', async () => {
  const reader = setupDeliveryReader(url => {
    if (url.endsWith('/delivery')) throw new TypeError('network error');
    return response({ data: { status: 'failed', current_stage: 'P9' } });
  }, 'valid-session');
  await reader.load();
  assert.match(reader.getNode('load-error h2').textContent, /P9 阶段中断/);
  assert.equal(reader.getNode('task-progress-link').hidden, false);
  assert.equal(reader.getNode('task-progress-link').href, './index.html?task=' + reader.taskId + '#start');
  assert.equal(reader.getNode('task-progress-link').onclick, null);
  assert.equal(reader.values.has('research-delivery.production-task.v1'), false);
  assert.equal(reader.values.get('research_csrf_token'), 'valid-session');
  assert.deepEqual(reader.requests.map(([url]) => url), [
    '/tasks/' + reader.taskId + '/delivery',
    '/tasks/' + reader.taskId + '/progress',
  ]);
});

test('complete task with a transient read failure is opened by one automatic reread', async () => {
  let attempts = 0;
  const reader = setupDeliveryReader(url => {
    if (url.endsWith('/progress')) return response({ data: { status: 'completed', current_stage: 'P9' } });
    if (++attempts === 1) return { status: 200, ok: true, async json() { throw new SyntaxError('truncated'); } };
    return response(deliveredTask);
  }, 'valid-session');
  await reader.load();
  assert.equal(attempts, 2);
  assert.equal(reader.getNode('delivery-body').hidden, false);
  assert.equal(reader.requests.length, 3);
  assert.ok(reader.requests.every(([, method]) => method === 'GET'));
});

test('an unavailable progress reply keeps the session, while authorization failure returns to login', async () => {
  const offline = setupDeliveryReader(() => response({}, 503), 'valid-session');
  await offline.load();
  assert.match(offline.getNode('load-error p').textContent, /暂时无法确认任务进度/);
  assert.equal(offline.values.get('research_csrf_token'), 'valid-session');
  assert.equal(offline.getNode('task-progress-link').hidden, true);
  assert.equal(offline.getNode('task-progress-link').onclick, null);
  assert.equal(offline.values.has('research-delivery.production-task.v1'), false);
  const expired = setupDeliveryReader(() => response({}, 401), 'expired-session');
  await expired.load();
  assert.equal(expired.getNode('delivery-login').hidden, false);
  assert.equal(expired.values.has('research_csrf_token'), false);
  assert.equal(expired.requests.length, 1);
});

test('task delivery brand returns to the workspace without claiming task ownership', async () => {
  const reader = setupDeliveryReader(() => response({}, 401));
  await reader.load();
  const brand = reader.getNode('header .brand');
  assert.equal(brand.href, './index.html');
  assert.equal(brand.attributes['aria-label'], '返回调研工作台');
  assert.equal(reader.values.has('research-delivery.production-task.v1'), false);
  assert.equal(reader.requests.length, 0);
});

test('sample and invalid task links keep the prototype brand destination', async () => {
  for (const query of ['', '../bad?task=other', 'TASK-<script>']) {
    const reader = setupDeliveryReader(() => { throw new Error('unexpected request'); }, '', query);
    await reader.load();
    assert.equal(reader.getNode('header .brand').href, './prototype.html#sample');
    assert.equal(reader.values.has('research-delivery.production-task.v1'), false);
  }
});

test('only an authenticated progress response exposes a task return link', async () => {
  let authorized = true;
  const reader = setupDeliveryReader(url => {
    if (authorized && url.endsWith('/progress')) return response({ data: { status: 'failed', current_stage: 'P9' } });
    return response({}, 503);
  }, 'valid-session');
  await reader.load();
  assert.equal(reader.getNode('task-progress-link').hidden, false);
  assert.equal(reader.values.has('research-delivery.production-task.v1'), false);
  authorized = false;
  await reader.load();
  const link = reader.getNode('task-progress-link');
  assert.equal(link.hidden, true);
  assert.equal(link.onclick, null);
  assert.equal(reader.values.has('research-delivery.production-task.v1'), false);
});

// Live reports can begin with a section heading, not the task topic.
sandbox.state.production = true;
sandbox.state.topic = '实际调研主题';
sandbox.state.taskId = 'TASK_12345678';
sandbox.state.report = '# 摘要\n正文';
vm.runInContext("downloadArtifact('report', 'html')", sandbox);
assert.equal(saved.filename, '实际调研主题-调研报告.html');
vm.runInContext("downloadArtifact('report', 'markdown')", sandbox);
assert.deepEqual(privateDownload, { kind: 'report', filename: '实际调研主题-调研报告.md' });

// PPT Markdown is converted from the authenticated delivery's final PPT and
// downloaded as text, never as the private JSON ppt_content object.
const pptStart = source.indexOf('function pptToMarkdown(');
const pptEnd = source.indexOf('function artifact(', pptStart);
assert.ok(pptStart >= 0 && pptEnd > pptStart);
vm.runInContext(source.slice(pptStart, pptEnd), sandbox);
sandbox.state.slides = vm.runInContext(`pptToMarkdown({ pages: [{ title: '核验后的页面',
  navigation_title: '目录', on_slide_text: ['要点'], speaker_notes: '专业讲稿',
  source_citations: [{ short_vancouver: '来源', url: 'https://example.com/paper' }] }] })`, sandbox);
privateDownload = undefined;
vm.runInContext("downloadArtifact('slides', 'markdown')", sandbox);
assert.equal(privateDownload, undefined);
assert.equal(saved.type, 'text/markdown;charset=utf-8');
assert.equal(saved.filename, '实际调研主题-PPT内容包.md');
assert.equal(saved.body, sandbox.state.slides);
assert.match(saved.body, /^## 第 1 页｜核验后的页面/);
assert.match(saved.body, /专业讲稿/);
assert.match(saved.body, /\[来源\]\(https:\/\/example.com\/paper\)/);

// Missing topic must not silently derive a name from an abstract heading.
sandbox.state.topic = '';
vm.runInContext("downloadArtifact('slides', 'markdown')", sandbox);
assert.equal(saved.filename, 'TASK_12345678-PPT内容包.md');
