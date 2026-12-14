import test from 'node:test';
import assert from 'node:assert/strict';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import * as esbuild from 'esbuild';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const uiDir = path.resolve(__dirname, '..');

async function loadTsModule(relPath) {
  const result = await esbuild.build({
    entryPoints: [path.join(uiDir, relPath)],
    bundle: true,
    format: 'esm',
    platform: 'node',
    write: false,
  });
  const code = result.outputFiles[0].text;
  const dataUrl = `data:text/javascript;base64,${Buffer.from(code, 'utf8').toString('base64')}`;
  return await import(dataUrl);
}

const stateMod = await loadTsModule('src/monitor-state.ts');
const fmtMod = await loadTsModule('src/monitor-format.ts');

test('mergeDefaultsMetadata preserves active jobs, selection, and scope', () => {
  const current = {
    jobs: [{ job_id: 'job1', status: 'running' }],
    selected_job_id: 'job1',
    selected_job: { job_id: 'job1', status: 'running', title: 'Active task' },
    conversations: [{ conversation_key: 'c1', label: 'chat', job_count: 1, live_running_count: 1, latest_started_at: 1, conversation_id: 'c1', root_conversation_id: 'c1', workspace: '/repo' }],
    defaults: { policy_mode: 'auto', model: null, reasoning_effort: null, provider_name: null },
  };
  const incoming = {
    defaults: { policy_mode: 'strict', model: 'gpt-6.3-astra', reasoning_effort: 'max', provider_name: null },
    capabilities: { available_efforts: ['low', 'high', 'max'] },
  };
  const merged = stateMod.mergeDefaultsMetadata(current, incoming);
  assert.equal(merged.selected_job_id, 'job1');
  assert.equal(merged.jobs.length, 1);
  assert.equal(merged.conversations.length, 1);
  assert.equal(merged.defaults.policy_mode, 'strict');
  assert.equal(merged.defaults.model, 'gpt-6.3-astra');
});

test('poll arbiter blocks late responses after teardown and preserves pending selection', () => {
  const arbiter = stateMod.createPollArbiter();
  const g1 = arbiter.beginPoll();
  assert.equal(arbiter.isCurrent(g1), true);
  arbiter.setPendingJobId('job-b');
  assert.equal(arbiter.consumePendingJobId(), 'job-b');
  assert.equal(arbiter.consumePendingJobId(), undefined);

  arbiter.teardown();
  assert.equal(arbiter.isTornDown(), true);
  assert.equal(arbiter.isCurrent(g1), false);
  assert.equal(arbiter.beginPoll(), null);
  assert.equal(
    stateMod.shouldPoll({ selected_job: { job_id: 'j1', status: 'running' }, jobs: [] }, true, false),
    false,
  );
  assert.equal(
    stateMod.shouldPoll({ selected_job: { job_id: 'j1', status: 'running' }, jobs: [] }, false, true),
    false,
  );
});

test('resolveSupportedEfforts filters by selected catalog model', () => {
  const caps = {
    active: { model: 'gpt-6.1-sol' },
    available_efforts: ['low', 'medium', 'high', 'xhigh', 'max'],
    catalog_models: [
      { slug: 'gpt-6.1-sol', supported_reasoning_levels: ['low', 'medium', 'high'] },
      { slug: 'gpt-6.3-astra', supported_reasoning_levels: ['high', 'xhigh', 'max'] },
    ],
  };
  assert.deepEqual(stateMod.resolveSupportedEfforts(caps, 'gpt-6.3-astra'), ['high', 'xhigh', 'max']);
  assert.deepEqual(stateMod.resolveSupportedEfforts(caps, null), ['low', 'medium', 'high']);
});

test('contentDigest distinguishes same-length replacements', () => {
  assert.notEqual(stateMod.contentDigest('abc123'), stateMod.contentDigest('abc124'));
});

test('pathToFileUri and parseLocalFileHref avoid double-encoding %20 and preserve #L anchors', () => {
  const parsed = fmtMod.parseLocalFileHref('docs/part%20one.md#L7', '/project');
  assert.ok(parsed);
  assert.equal(parsed.absPath, '/project/docs/part one.md');
  assert.equal(parsed.lineSuffix, '#L7');
  assert.equal(fmtMod.pathToFileUri(parsed.absPath), 'file:///project/docs/part%20one.md');
  assert.equal(fmtMod.pathToFileUri('/project/docs/part%20one.md#L7'), 'file:///project/docs/part%20one.md');
});

test('renderMarkdown caches unchanged blocks so 1 changed step triggers <= 1 new parse', () => {
  fmtMod.resetMarkdownCache();
  const blocks = Array.from({ length: 120 }, (_, i) => `**Step ${i}**\n\n| A | B |\n|---|---|\n| 1 | ${i} |`);
  for (const b of blocks) fmtMod.renderMarkdown(b, '/repo');
  const afterInitial = fmtMod.getMarkdownParseCount();
  assert.equal(afterInitial, 120);

  blocks[119] = '**Step 119 updated**\n\n- done';
  for (const b of blocks) fmtMod.renderMarkdown(b, '/repo');
  assert.equal(fmtMod.getMarkdownParseCount() - afterInitial, 1);
});

test('lifetime step progress, freshness, and milestone summary render accurately', () => {
  const events = [
    { step: 268, ts: 1000, kind: 'command.completed', detail: '$ pytest (exit=0)', meta: { command: '/bin/zsh -lc "pytest -q"', exit_code: 0 } },
    { step: 387, ts: 1045, kind: 'reasoning', detail: 'Final check' },
  ];
  const lifetime = stateMod.computeLifetimeStepCount(events);
  assert.equal(lifetime, 387);
  assert.equal(fmtMod.formatStepProgress(2, 2, lifetime), '共 387 步 · 显示 2 / 保留最近 2 步');
  assert.equal(fmtMod.formatAgeSeconds(1060_000, 1045), '15s 前');
  const summary = fmtMod.buildMilestoneSummary({
    job_id: 'j1',
    status: 'running',
    full_events: events,
    changed_files: [{ status: 'M', path: 'a.py', abs_path: '/a.py' }],
    errors: ['warn'],
  });
  assert.match(summary, /pytest -q \(exit 0\)/);
  assert.match(summary, /改动文件: 1/);
  assert.match(summary, /告警\/错误: 1/);
});
