const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

const source = fs.readFileSync(path.join(__dirname, '../web/delivery.js'), 'utf8');
const start = source.indexOf('function artifactInfo(');
const end = source.indexOf('function setDownloadMenu(', start);
assert.ok(start >= 0 && end > start);
let saved;
let privateDownload;
const sandbox = {
  state: { report: '# 测试主题', slides: '完整 PPT', reportSections: [1], slidePages: [], topic: '', production: false },
  URL: { createObjectURL(blob) { saved = { body: blob.parts.join(''), type: blob.type }; return 'blob:test'; }, revokeObjectURL() {} },
  Blob: class { constructor(parts, options) { this.parts = parts; this.type = options.type; } },
  document: { body: { append() {} }, createElement() { return { click() { saved.filename = this.download; }, remove() {} }; } },
  byId() { return {}; }, setTimeout() {}, escapeHtml: String,
  async requestPrivateDownload(kind, filename) { privateDownload = { kind, filename }; },
};
vm.createContext(sandbox);
vm.runInContext(source.slice(start, end), sandbox);
vm.runInContext("completeArtifactHtml = kind => '完整内容:' + kind", sandbox);
vm.runInContext("downloadArtifact('report', 'html')", sandbox);
assert.equal(saved.body, '完整内容:report');
assert.equal(saved.filename, '测试主题-调研报告.html');
vm.runInContext("downloadArtifact('slides', 'html')", sandbox);
assert.equal(saved.body, '完整内容:slides');
assert.equal(saved.filename, '测试主题-PPT内容包.html');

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
