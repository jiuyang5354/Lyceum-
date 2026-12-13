import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
const app = readFileSync(new URL('../static/js/app.js', import.meta.url), 'utf8');
test('retry keeps its turn id, but sending the same question again starts a new turn', async () => {
  const sent = [], state = { msgs: [], session: { id: 1 } }, input = { value: '同一个问题' };
  const scope = { state, $: () => input, crypto: globalThis.crypto, autosize() {}, clearImage() {},
    chatTurn(body) { sent.push({ ...body }); state.lastFail = { body }; } };
  vm.runInNewContext(app.slice(app.indexOf('async function send(action)'), app.indexOf('async function chatTurn(body)')), scope);
  await scope.send(); scope.retryLast();
  input.value = '同一个问题'; await scope.send();
  assert.ok(sent[0].request_id);
  assert.deepEqual(sent[0], sent[1]);
  assert.notEqual(sent[1].request_id, sent[2].request_id);
});
test('failed image turn keeps the original preview after meta and rollback', async () => {
  const state = { msgs: [], session: null, problemState: {} };
  const body = { image: 'data:image/png;base64,YQ==', request_id: 'retry-photo' };
  const scope = { state, navSeq: 0, mood: {}, live: {}, $: () => ({ insertAdjacentHTML() {} }),
    renderChat() {}, loadSessions() {}, emit() {}, owlMark() {}, owlSay() {},
    StreamFail: class extends Error {}, async streamChat(_, event) {
      event('meta', { session_id: 1, image: '/uploads/rollback.png' });
      event('error', { error: 'save failed' });
    } };
  vm.runInNewContext(app.slice(app.indexOf('async function chatTurn(body)'), app.indexOf('async function practice(')), scope);
  await scope.chatTurn(body);
  assert.equal(state.lastFail.body, body);
  assert.equal(state.msgs[0].image, 'data:image/png;base64,YQ==');
  assert.equal(state.msgs[1].meta.retry, true);
});
test('without a streaming reader, send only the JSON request, never an extra SSE request', async () => {
  let fetches = 0;
  const scope = { AbortController, setTimeout, clearTimeout, ReadableStream: undefined,
    fetch: async () => { fetches++; return { ok: true, headers: { get: () => 'text/event-stream' } }; } };
  vm.runInNewContext(app.slice(app.indexOf('const STREAM_IDLE_MS'), app.indexOf('// 流式气泡：')), scope);
  await assert.rejects(scope.streamChat({}, () => {}), (e) => e.kind === 'unsupported');
  assert.equal(fetches, 0);
});
const escLine = app.split('\n').find((l) => l.startsWith('const esc = ')).slice(12).replace(/;$/, '');
const esc = vm.runInNewContext('(' + escLine + ')');
const reviewSource = app.slice(app.indexOf('function reviewBrief('), app.indexOf('function mistakeCard('));
const reviewBrief = vm.runInNewContext('(' + reviewSource.trim() + ')', { fmtDay: String, esc });
test('the review brief shows what to practise next and why', () => {
  const brief = reviewBrief({ topics_due: 1, mistakes_due: 0, skills: [{ id: 9 }], mistakes: [],
    next: { subject: '数学', topic: '整式的乘法', reason: '整式的乘法 还没稳（0.60 < 0.85），先补这一步再看 因式分解' } }, '2026-01-02');
  assert.match(brief, /下一步/);
  assert.match(brief, /整式的乘法/);
  assert.match(brief, /先补这一步再看/);
  assert.equal((brief.match(/整式的乘法/g) || []).length, 1, "知识点名不应重复出现");

  const withItem = reviewBrief({ topics_due: 1, skills: [{ id: 1 }],
    next: { subject: '数学', topic: '整式的乘法', reason: '整式的乘法 还没稳', item: { id: 'x', stem: '展开 (3x+8)(5x+9)', difficulty: 0.58 } } }, '2026-01-02');
  assert.match(withItem, /试一题/);
  assert.match(withItem, /难度 0.58/);
  assert.match(withItem, /展开 \(3x\+8\)\(5x\+9\)/);
  assert.match(withItem, /<form class="next-q" data-item="x"/);
  assert.match(withItem, /name="a"/);
  assert.match(withItem, /type="submit"/);
  assert.match(withItem, /role="status"/);
  assert.doesNotMatch(reviewBrief({ topics_due: 0, mistakes_due: 0 }, '2026-01-02'), /下一步/);
  assert.doesNotMatch(reviewBrief({ topics_due: 0, mistakes_due: 0, next: { topic: '<img onerror=x>' } }, '2026-01-02'), /<img/);
});

test('the review action opens an actual due exercise rather than linking to itself', () => {
  assert.match(reviewBrief({ topics_due: 1, mistakes_due: 1, mistakes: [{ id: 8 }], skills: [] }, '2026-01-02'), /data-retry="8"/);
  assert.match(reviewBrief({ topics_due: 1, mistakes_due: 0, mistakes: [], skills: [{ id: 9 }] }, '2026-01-02'), /data-rskill="9"/);
  assert.match(reviewBrief({ topics_due: 0, mistakes_due: 0 }, '2026-01-02'), /href="#\/study"/);
});

const source = app.slice(app.indexOf('function mistakeCard('), app.indexOf('function bindBook('));
const card = vm.runInNewContext('(' + source.trim() + ')', { esc, md: esc, fmtDay: String, ago: () => '刚刚' });

test('a review card keeps reference answer inside a closed disclosure', () => {
  const html = card({ id: 4, question: '计算1+1', user_answer: '3', correct_answer: 'REFERENCE_42', explain: '说明', next_review: '2026-01-01' }, '2026-01-02');
  const disclosure = html.match(/<details([^>]*)>([\s\S]*?)<\/details>/);
  assert.ok(disclosure);
  assert.match(disclosure[2], /REFERENCE_42/);
  assert.doesNotMatch(disclosure[1], /\bopen\b/);
  assert.ok(html.indexOf('3') < html.indexOf('<details'));
  assert.match(html, /data-retry="4"/);
});

test('answer disclosure escapes student and reference text', () => {
  const html = card({ id: 4, question: '题目', user_answer: '<script>x</script>', correct_answer: '<img src=x>', explain: '说明' }, '2026-01-02');
  assert.doesNotMatch(html, /<script>|<img src=x>/);
  assert.match(html, /&lt;img src=x&gt;/);
});
