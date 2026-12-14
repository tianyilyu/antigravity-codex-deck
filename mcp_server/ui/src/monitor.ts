import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from '@modelcontextprotocol/ext-apps';
import { z } from 'zod/v4';
import {
  computeLifetimeStepCount,
  contentDigest,
  createPollArbiter,
  formatJobStatus,
  isInterrupted,
  isLiveRunning,
  mergeDefaultsMetadata,
  resolveSupportedEfforts,
  shouldPoll,
  type FilterMode,
  type FullEvent,
  type JobDetail,
  type JobSummary,
  type MonitorSnapshot,
  type ScopeMode,
  type SubAgentStep,
} from './monitor-state.js';
import {
  buildMilestoneSummary,
  cleanShellCmd,
  clipChars,
  esc,
  fmtTime,
  formatAgeSeconds,
  formatStepProgress,
  humanizeStep,
  pathToFileUri,
  renderColoredDiff,
  renderCommandCard,
  renderMarkdown,
} from './monitor-format.js';

const root = document.getElementById('app')!;
const app = new App({ name: 'Codex Monitor', version: '1.1.0' });
const pollArbiter = createPollArbiter();

let snapshot: MonitorSnapshot = { jobs: [], selected_job_id: null, selected_job: null };
let pollTimer: number | null = null;
let pollInFlight: number | null = null;
let actionInFlight = false;
let lastRefreshAtSec: number | null = null;
let steerDraft = '';
let statusNotice = '';
let filterMode: FilterMode = 'all';
let scopeMode: ScopeMode = 'all';
let scopeInitialized = false;
let pinnedConversationId: string | null = null;
let pinnedRootConversationId: string | null = null;
let pinnedWorkspaceCwd: string | null = null;
let lastHostConversationId: string | null = null;
let lastHostRootConversationId: string | null = null;
let lastHostWorkspaceCwd: string | null = null;
let manualScopeOverride = false;
let manualWorkspaceOverride = false;
let hostConnected = false;
let contextSyncTimer: number | null = null;
let lastContextSyncAt = 0;
let knownWorkspaces: string[] = [];
let autoFollow = true;
let showFleetAll = false;
let showControlDetails = false;
let showSessionManager = false;
let retentionExpanded = false;
let sessionIncludeArchived = false;
let sessionScopeCwd = false;
let sessionSearch = '';
let editingTitleJobId: string | null = null;
let editingTitleDraft = '';
let confirmActionKey: string | null = null;
let lastRenderSignature = '';
const expandedSteps = new Set<string>();
const expandedDiffs = new Set<string>();
const expandedSubagents = new Set<string>();
const MAX_EXPANDED_ITEMS = 150;

function activeCwdFilter(): string | undefined {
  if (!sessionScopeCwd) return undefined;
  return activeWorkspaceCwd() || snapshot.selected_job?.cwd || snapshot.jobs?.find((j) => j.cwd)?.cwd || undefined;
}

function buildRenderSignature(snap: MonitorSnapshot): string {
  const job = snap.selected_job;
  const jobsKey = (snap.jobs || [])
    .map((j) => `${j.job_id}:${j.status}:${Boolean(j.orphaned)}:${j.pinned ? 1 : 0}:${j.archived ? 1 : 0}:${j.title || ''}:${j.event_count}:${j.latest_step || ''}`)
    .join('|');
  const defKey = `${JSON.stringify(snap.defaults || {})}:${contentDigest(JSON.stringify(snap.capabilities || {}))}`;
  const sesKey = `${showSessionManager}:${retentionExpanded}:${sessionIncludeArchived}:${sessionScopeCwd}:${sessionSearch}:${editingTitleJobId || ''}:${confirmActionKey || ''}:${JSON.stringify(snap.session_policy || {})}:${JSON.stringify(snap.session_stats || {})}`;
  const scopeKey = `${scopeMode}:${pinnedConversationId}:${pinnedRootConversationId}:${pinnedWorkspaceCwd}:${knownWorkspaces.join(',')}:${JSON.stringify(snap.conversations || [])}`;
  if (!job) return `empty|${jobsKey}|${defKey}|${sesKey}|${scopeKey}|${showControlDetails}|${showFleetAll}|${statusNotice}`;
  const evs = job.full_events || [];
  const lastStep = evs.length ? evs[evs.length - 1].step : 0;
  const saKey = (job.subagents || [])
    .map((s) => `${s.thread_id}:${s.status || ''}:${s.step_count ?? 0}`)
    .join(',');
  return [
    jobsKey,
    defKey,
    sesKey,
    job.job_id,
    job.status,
    Boolean(job.orphaned),
    lastStep,
    evs.length,
    (job.changed_files || []).length,
    saKey,
    contentDigest(job.summary),
    contentDigest(job.diff_preview),
    expandedSteps.size,
    expandedDiffs.size,
    filterMode,
    scopeKey,
    showControlDetails,
    showFleetAll,
    statusNotice,
  ].join('#');
}

function filterEvents(events: FullEvent[]): FullEvent[] {
  const ordered = [...events].reverse();
  if (filterMode === 'reasoning') return ordered.filter((e) => e.kind === 'reasoning' || e.kind === 'agent_message');
  if (filterMode === 'errors') {
    return ordered.filter(
      (e) =>
        e.kind === 'error' ||
        (typeof e.meta?.exit_code === 'number' && e.meta.exit_code !== 0) ||
        /\(exit=-?[1-9]\d*\)/.test(e.detail),
    );
  }
  if (filterMode === 'key') {
    return ordered.filter(
      (e) =>
        e.kind === 'command.completed' ||
        e.kind === 'file.completed' ||
        e.kind === 'agent_message' ||
        e.kind === 'error' ||
        e.kind === 'turn.completed',
    );
  }
  return ordered.filter((e, idx) => {
    if (e.kind !== 'command.started') return true;
    const newer = ordered[idx - 1];
    return !(newer && newer.kind === 'command.completed');
  });
}

function clearPollTimer(): void {
  if (pollTimer !== null) {
    window.clearInterval(pollTimer);
    pollTimer = null;
  }
}

function pruneExpandedSet(target: Set<string>, activeJobId: string | null | undefined): void {
  if (target.size <= MAX_EXPANDED_ITEMS) return;
  const prefix = activeJobId ? `${activeJobId}:` : '';
  for (const key of Array.from(target)) {
    if (target.size <= MAX_EXPANDED_ITEMS) break;
    if (!prefix || !key.startsWith(prefix)) target.delete(key);
  }
}

function formatWorkspaceLabel(ws: string, allWorkspaces: string[]): string {
  const parts = ws.split('/').filter(Boolean);
  const base = parts[parts.length - 1] || ws;
  const dupCount = allWorkspaces.filter((other) => (other.split('/').filter(Boolean).pop() || other) === base).length;
  if (dupCount <= 1) return base;
  const wtMatch = ws.match(/\/\.codex\/worktrees\/([^/]+)\//);
  if (wtMatch) return `${base} (worktree ${wtMatch[1]})`;
  const parent = parts[parts.length - 2];
  return parent ? `${base} (${parent})` : ws;
}

function appendSharedParentWorkspaces(list: string[]): string[] {
  const result = [...list];
  const seen = new Set(result);
  const childCounts = new Map<string, number>();
  for (const ws of result) {
    const parts = ws.split('/').filter(Boolean);
    if (parts.length < 4) continue;
    const parent = `/${parts.slice(0, -1).join('/')}`;
    const parentName = parts[parts.length - 2];
    if (['Desktop', 'Documents', 'Downloads', 'Library', 'tmp', 'var', 'private'].includes(parentName)) continue;
    if (parent.startsWith('/private/var') || parent.startsWith('/var/folders')) continue;
    childCounts.set(parent, (childCounts.get(parent) || 0) + 1);
  }
  for (const [parent, count] of childCounts.entries()) {
    if (count >= 2 && !seen.has(parent)) {
      seen.add(parent);
      result.push(parent);
    }
  }
  return result;
}

function syncKnownWorkspaces(snap: MonitorSnapshot): void {
  if (snap.workspaces && snap.workspaces.length) {
    const ordered = new Set<string>();
    if (snap.scope_workspace_cwd) ordered.add(snap.scope_workspace_cwd);
    for (const ws of snap.workspaces) {
      if (ws) ordered.add(ws);
    }
    knownWorkspaces = appendSharedParentWorkspaces(Array.from(ordered));
    return;
  }
  const seen = new Set<string>(knownWorkspaces);
  if (snap.scope_workspace_cwd) seen.add(snap.scope_workspace_cwd);
  for (const j of snap.jobs || []) {
    if (j.workspace_root) seen.add(j.workspace_root);
    else if (j.cwd && !/\/\.codex\/worktrees\/[^/]+\//.test(j.cwd)) seen.add(j.cwd);
  }
  if (snap.selected_job?.workspace_root) seen.add(snap.selected_job.workspace_root);
  else if (snap.selected_job?.cwd && !/\/\.codex\/worktrees\/[^/]+\//.test(snap.selected_job.cwd)) {
    seen.add(snap.selected_job.cwd);
  }
  knownWorkspaces = appendSharedParentWorkspaces(Array.from(seen));
}

function activeWorkspaceCwd(): string | undefined {
  if (pinnedWorkspaceCwd) return pinnedWorkspaceCwd;
  if (lastHostWorkspaceCwd) return lastHostWorkspaceCwd;
  if (snapshot.scope_workspace_cwd) return snapshot.scope_workspace_cwd;
  return undefined;
}

function jobConversationKey(job: JobSummary): string {
  return job.root_conversation_id || job.conversation_id || '__unscoped__';
}

function selectConversation(key: string): void {
  const conversation = snapshot.conversations?.find((item) => item.conversation_key === key);
  const job = snapshot.jobs?.find((item) => jobConversationKey(item) === key);
  pinnedConversationId = key;
  pinnedRootConversationId = key === '__unscoped__'
    ? null
    : conversation?.root_conversation_id || job?.root_conversation_id || null;
  scopeMode = 'conversation';
  manualScopeOverride = true;
  manualWorkspaceOverride = false;
  autoFollow = true;
  void refreshSnapshot(undefined, true);
}

function appendScopeArgs(args: Record<string, unknown>, forSnapshot = true): void {
  if (!scopeInitialized && forSnapshot) {
    delete args.scope;
    delete args.conversation_id;
    delete args.root_conversation_id;
    delete args.cwd_filter;
    args.follow_host = true;
    return;
  }
  if (forSnapshot) args.follow_host = !manualWorkspaceOverride && !manualScopeOverride;
  args.scope = scopeMode;
  if (scopeMode === 'conversation') {
    if (pinnedConversationId) args.conversation_id = pinnedConversationId;
    if (pinnedRootConversationId) args.root_conversation_id = pinnedRootConversationId;
  } else if (scopeMode === 'workspace') {
    const ws = manualWorkspaceOverride || !forSnapshot || !snapshot.host_workspace_cwd
      ? pinnedWorkspaceCwd || lastHostWorkspaceCwd || knownWorkspaces[0]
      : null;
    if (ws && !('cwd_filter' in args)) args.cwd_filter = ws;
  }
}

function sessionFilters(forSnapshot: boolean): Record<string, unknown> {
  const args: Record<string, unknown> = {
    include_archived: sessionIncludeArchived,
    limit: showSessionManager ? 60 : 30,
  };
  const cwd = activeCwdFilter();
  if (cwd) args.cwd_filter = cwd;
  if (sessionSearch.trim()) args.search = sessionSearch.trim();
  appendScopeArgs(args, forSnapshot);
  return args;
}

function bulkScopeLabel(args: Record<string, unknown>): string {
  const filters = [];
  if (args.scope === 'conversation') filters.push(`对话 ${args.conversation_id || args.root_conversation_id || '未选择'}`);
  if (args.cwd_filter) filters.push(`项目 ${args.cwd_filter}`);
  if (args.search) filters.push(`搜索「${args.search}」`);
  return filters.join(' · ') || (args.scope === 'workspace' ? '未选择项目' : '全部项目');
}

function isBulkAction(action: unknown): boolean {
  return typeof action === 'string' && (action.startsWith('clear_') || action === 'archive_completed');
}

async function callMonitorTool(name: string, args: Record<string, unknown>): Promise<MonitorSnapshot> {
  const allowLegacy = ('scope' in args || 'follow_host' in args) &&
    !(name === 'codex_app_manage_sessions' && isBulkAction(args.action));
  const legacyError = /unexpected keyword|extra_forbidden|validation error|scope|conversation_id|follow_host|-32602/i;
  let res;
  try {
    res = await app.callServerTool({ name, arguments: args });
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    if (!allowLegacy || !legacyError.test(msg)) throw err;
  }
  if (allowLegacy && (!res || (res.isError && !res.structuredContent && legacyError.test(JSON.stringify(res.content))))) {
    const { scope, conversation_id, root_conversation_id, follow_host, ...legacyArgs } = args;
    res = await app.callServerTool({ name, arguments: legacyArgs });
  }
  const data = res?.structuredContent as MonitorSnapshot | undefined;
  const outcome = data?.cancel_result || data?.steer_result || data?.session_action;
  const error = data?.error || outcome?.error;
  if (res?.isError || !data || error || data.ok === false || outcome?.ok === false) {
    const text = res?.content?.find((item) => item.type === 'text');
    throw new Error(error || text?.text || '服务器未返回有效结果');
  }
  return data;
}

function capturePinnedScope(snap: MonitorSnapshot, allowUpdateOnHostChange = true): boolean {
  syncKnownWorkspaces(snap);
  const hasHostContext = 'host_conversation_id' in snap || 'host_root_conversation_id' in snap || 'host_workspace_cwd' in snap;
  const nextHostConversationId = snap.host_conversation_id ?? null;
  const nextHostRootConversationId = snap.host_root_conversation_id ?? null;
  const nextHostWorkspaceCwd = snap.host_workspace_cwd ?? null;
  const hostChanged = allowUpdateOnHostChange && hasHostContext && scopeInitialized && (
    nextHostConversationId !== lastHostConversationId ||
    nextHostRootConversationId !== lastHostRootConversationId ||
    nextHostWorkspaceCwd !== lastHostWorkspaceCwd
  );
  if (allowUpdateOnHostChange && hasHostContext) {
    lastHostConversationId = nextHostConversationId;
    lastHostRootConversationId = nextHostRootConversationId;
    lastHostWorkspaceCwd = nextHostWorkspaceCwd;
  }
  if (hostChanged) {
    pinnedConversationId = nextHostConversationId;
    pinnedRootConversationId = nextHostRootConversationId;
    pinnedWorkspaceCwd = nextHostWorkspaceCwd;
    manualScopeOverride = false;
    manualWorkspaceOverride = false;
    scopeMode = nextHostConversationId || nextHostRootConversationId
      ? 'conversation'
      : nextHostWorkspaceCwd ? 'workspace' : 'all';
    autoFollow = true;
  } else {
    if (!manualScopeOverride) {
      if (snap.scope_conversation_id || snap.scope_root_conversation_id) {
        pinnedConversationId = snap.scope_conversation_id ?? null;
        pinnedRootConversationId = snap.scope_root_conversation_id ?? null;
      } else {
        pinnedConversationId = nextHostConversationId ?? pinnedConversationId;
        pinnedRootConversationId = nextHostRootConversationId ?? pinnedRootConversationId;
      }
    }
    if (!manualWorkspaceOverride) pinnedWorkspaceCwd = snap.scope_workspace_cwd ?? pinnedWorkspaceCwd;
  }
  if (!scopeInitialized) {
    if (snap.scope === 'conversation' || snap.scope === 'workspace' || snap.scope === 'all') {
      scopeMode = snap.scope;
    } else if (pinnedConversationId || pinnedRootConversationId) {
      scopeMode = 'conversation';
    }
    scopeInitialized = true;
  }
  return hostChanged;
}

function syncPolling(): void {
  const active = shouldPoll(snapshot, pollArbiter.isTornDown(), document.visibilityState === 'hidden');
  if (active && pollTimer === null) {
    pollTimer = window.setInterval(() => {
      void refreshSnapshot(snapshot.selected_job_id ?? undefined);
    }, 1500);
  } else if (!active && pollTimer !== null) {
    clearPollTimer();
  }
}

async function refreshSnapshot(jobId?: string, forceRender = false): Promise<void> {
  if (pollArbiter.isTornDown()) return;
  if (pollInFlight !== null || actionInFlight) {
    if (jobId) pollArbiter.setPendingJobId(jobId);
    if (forceRender) syncContextOnResume();
    return;
  }
  const gen = pollArbiter.beginPoll();
  if (gen === null) return;
  pollInFlight = gen;
  let hostChanged = false;
  try {
    const args = sessionFilters(true);
    if (jobId) args.job_id = jobId;
    const next = await callMonitorTool('codex_monitor_snapshot', args);
    if (!pollArbiter.isCurrent(gen)) return;
    snapshot = next;
    lastRefreshAtSec = Date.now() / 1000;
    hostChanged = capturePinnedScope(snapshot);
    pruneExpandedSet(expandedSteps, snapshot.selected_job_id);
    pruneExpandedSet(expandedDiffs, snapshot.selected_job_id);
    pruneExpandedSet(expandedSubagents, snapshot.selected_job_id);
    if (!hostChanged) {
      render(forceRender);
      syncPolling();
    }
  } catch (err) {
    if (!pollArbiter.isCurrent(gen)) return;
    statusNotice = `刷新失败: ${err instanceof Error ? err.message : String(err)}`;
    render(true);
  } finally {
    if (pollInFlight === gen) pollInFlight = null;
  }
  if (pollArbiter.isTornDown()) return;
  const pendingId = pollArbiter.consumePendingJobId();
  if (pendingId && pendingId !== snapshot.selected_job_id) {
    await refreshSnapshot(pendingId, true);
  } else if (hostChanged) {
    await refreshSnapshot(undefined, true);
  }
}

async function runAction(pending: string, failure: string, action: () => Promise<string>): Promise<void> {
  if (actionInFlight || pollArbiter.isTornDown()) {
    if (actionInFlight) {
      statusNotice = '上一项操作正在执行，请稍后重试';
      render(true);
    }
    return;
  }
  actionInFlight = true;
  pollArbiter.invalidate();
  pollInFlight = null;
  statusNotice = pending;
  render(true);
  try {
    statusNotice = await action();
    lastRefreshAtSec = Date.now() / 1000;
  } catch (err) {
    statusNotice = `${failure}: ${err instanceof Error ? err.message : String(err)}`;
  } finally {
    actionInFlight = false;
    if (!pollArbiter.isTornDown()) {
      render(true);
      syncPolling();
    }
  }
}

function manageSessionsAction(
  action: string,
  extra: Record<string, unknown> = {},
  noticeText?: string,
): Promise<void> {
  return runAction('正在处理会话...', '操作失败', async () => {
    const args: Record<string, unknown> = { ...sessionFilters(false), ...extra, action };
    if (isBulkAction(action) && (!scopeInitialized || (sessionScopeCwd && !args.cwd_filter))) {
      throw new Error('请先确认会话范围');
    }
    snapshot = await callMonitorTool('codex_app_manage_sessions', args);
    confirmActionKey = null;
    if (action === 'rename') {
      editingTitleJobId = null;
      editingTitleDraft = '';
    }
    if (isBulkAction(action)) {
      const archive = action === 'archive_completed';
      const count = archive ? snapshot.session_action?.archived : snapshot.session_action?.deleted;
      const target = action === 'clear_archived' ? '归档记录' : '未归档记录';
      return `${bulkScopeLabel(args)} · 已${archive ? '归档' : '删除'}${count == null ? '' : ` ${count} 条`}${target}`;
    }
    return noticeText || `会话操作完成 (${action})`;
  });
}

function savePolicyDefaults(
  policyMode: 'auto' | 'fallback' | 'strict',
  providerName: string,
  model: string,
  effort: string,
): Promise<void> {
  return runAction('正在保存控制策略...', '保存失败', async () => {
    const defaults = await callMonitorTool('codex_set_defaults', {
      policy_mode: policyMode,
      provider_name: providerName || null,
      model: model || null,
      reasoning_effort: effort || null,
    });
    snapshot = mergeDefaultsMetadata(snapshot, defaults);
    if (app.getHostCapabilities()?.updateModelContext) {
      const ctxText =
        policyMode === 'auto'
          ? 'Codex Worker policy reset to adaptive auto mode.'
          : `Codex Worker policy=${policyMode}: provider=${providerName || 'active'}, model=${model || 'active'}, reasoning_effort=${effort || 'active'}.`;
      await app.updateModelContext({ content: [{ type: 'text', text: ctxText }] });
    }
    return `已生效：${policyMode}（模型=${model || '默认'}，强度=${effort || '默认'}）`;
  });
}

function cancelCurrentJob(jobId: string): Promise<void> {
  return runAction('正在中止 Codex 进程...', '中止失败', async () => {
    const args = { job_id: jobId, include_archived: sessionIncludeArchived };
    appendScopeArgs(args, false);
    snapshot = await callMonitorTool('codex_app_cancel', args);
    const status = snapshot.cancel_result?.status || snapshot.selected_job?.status;
    return status === 'cancelled' ? `已中止任务 ${jobId}` : `任务 ${jobId} 状态：${status || '未知'}`;
  });
}

function steerCurrentJob(jobId: string, prompt: string): Promise<void> {
  return runAction('正在向 Codex 线程注入纠偏指令...', '纠偏失败', async () => {
    const args = { job_id: jobId, prompt, include_archived: sessionIncludeArchived };
    appendScopeArgs(args, false);
    snapshot = await callMonitorTool('codex_app_steer', args);
    steerDraft = '';
    autoFollow = true;
    const newId = snapshot.selected_job_id;
    return newId ? `已切换并续跑线程 -> job ${newId}` : '已发送 Codex 线程纠偏';
  });
}

async function openWorkspaceFile(absPath: string): Promise<void> {
  const uri = pathToFileUri(absPath);
  try {
    const reqPayload = {
      method: 'com.google.antigravity/toggle-aux-pane',
      params: { tabType: 'fileView', uri },
    } as unknown as Parameters<typeof app.request>[0];
    const res = await app.request(
      reqPayload,
      z.object({ isError: z.boolean().optional() }).passthrough(),
    );
    if (res?.isError) {
      statusNotice = `无法在当前视图打开文件: ${absPath}`;
      render(true);
    }
  } catch {
    statusNotice = '当前表面不支持侧边栏打开文件（请在对话侧边栏打开）';
    render(true);
  }
}

async function notifyGemini(text: string): Promise<void> {
  try {
    const res = await app.sendMessage({
      role: 'user',
      content: [{ type: 'text', text }],
    });
    if (res.isError) {
      statusNotice = '发送消息被宿主拒绝';
    } else {
      steerDraft = '';
      statusNotice = '已通知主对话 Gemini';
    }
  } catch (err) {
    statusNotice = `发送失败: ${err instanceof Error ? err.message : String(err)}`;
  }
  render(true);
}

function renderSessionManager(jobs: JobSummary[]): string {
  if (!showSessionManager) return '';
  const stats = snapshot.session_stats || {
    total_count: jobs.length,
    active_count: jobs.filter((j) => !j.archived).length,
    archived_count: jobs.filter((j) => j.archived).length,
    pinned_count: jobs.filter((j) => j.pinned).length,
    running_count: jobs.filter(isLiveRunning).length,
    total_bytes: 0,
  };
  const policy = snapshot.session_policy || {
    retention_mode: 'keep_all',
    retention_keep: 50,
    retention_days: 14,
  };

  const groups = new Map<string, JobSummary[]>();
  for (const job of jobs) {
    const key = jobConversationKey(job);
    const group = groups.get(key) || [];
    group.push(job);
    groups.set(key, group);
  }
  const renderRows = (group: JobSummary[]) => group
    .map((j) => {
      const isSelected = j.job_id === snapshot.selected_job_id;
      const status = formatJobStatus(j);
      const statusMark = isLiveRunning(j) ? '● ' : j.status === 'completed' ? '✓ ' : '';
      const workspace = j.workspace_root || j.cwd || '';
      const cwdBase = workspace.split('/').filter(Boolean).pop() || workspace;
      const diffBadge =
        typeof j.total_added === 'number' || typeof j.total_removed === 'number'
          ? `<span class="stat-add">+${j.total_added ?? 0}</span><span class="stat-del">-${j.total_removed ?? 0}</span>`
          : '';
      const delConfirm = confirmActionKey === `del:${j.job_id}`;
      const titlePart =
        editingTitleJobId === j.job_id
          ? `<input id="session-rename-input" class="session-search" value="${esc(editingTitleDraft)}" style="max-width:240px;" />
             <button type="button" class="btn btn-primary btn-ses-rename-save" data-job-id="${esc(j.job_id)}">保存</button>
             <button type="button" class="btn btn-ses-rename-cancel">取消</button>`
          : `<button type="button" class="btn btn-pin ${j.pinned ? 'pinned' : ''}" data-job-id="${esc(j.job_id)}" data-pinned="${j.pinned ? '1' : '0'}" title="${j.pinned ? '取消置顶' : '置顶保护'}">${j.pinned ? '★' : '☆'}</button>
             <span class="badge ${esc(status.cssClass)}" title="${esc(status.tooltip)}">${statusMark}${esc(status.label)}</span>
             <span class="session-title-text" title="${esc(j.title || j.job_id)}">${esc(j.title || j.job_id)}</span>
             ${j.parent_job_id ? `<span class="session-resume-pill" title="续跑自 ${esc(j.parent_job_id)}">↩ 续跑</span>` : ''}
             ${j.archived ? '<span class="step-kind">已归档</span>' : ''}`;

      return `
        <div class="session-row ${isSelected ? 'active' : ''} ${j.archived ? 'archived' : ''}">
          <div class="session-main">
            <div class="session-title-line">${titlePart}</div>
            <div class="fleet-meta">
              <span>${esc(j.job_id)}</span>
              ${cwdBase ? `<span class="session-directory-pill" title="${esc(workspace)}">📁 ${esc(cwdBase)}</span>` : ''}
              <span>${esc(j.elapsed_sec ?? 0)}s</span>
              ${diffBadge}
            </div>
          </div>
          <div class="controls">
            ${
              editingTitleJobId === j.job_id
                ? ''
                : `<button type="button" class="btn btn-ses-open ${isSelected ? 'btn-active' : ''}" data-job-id="${esc(j.job_id)}">打开</button>
                   <button type="button" class="btn btn-ses-rename" data-job-id="${esc(j.job_id)}" data-title="${esc(j.title || '')}">改名</button>
                   <button type="button" class="btn btn-ses-archive" data-job-id="${esc(j.job_id)}" data-archived="${j.archived ? '1' : '0'}">${j.archived ? '恢复' : '归档'}</button>
                   ${
                     isLiveRunning(j)
                       ? ''
                       : `<button type="button" class="btn ${delConfirm ? 'btn-danger' : ''} btn-ses-delete" data-job-id="${esc(j.job_id)}">${delConfirm ? '确认删除?' : '删除'}</button>`
                   }`
            }
          </div>
        </div>
      `;
    })
    .join('');
  const activeConversationKey = pinnedRootConversationId || pinnedConversationId;
  const rowsHtml = Array.from(groups, ([key, group]) => {
    const conversation = snapshot.conversations?.find((item) => item.conversation_key === key);
    const label = key === '__unscoped__'
      ? '📁 早期未绑定对话'
      : key === activeConversationKey
        ? '💬 当前对话'
        : `💬 ${conversation?.label || group[0].title || clipChars(key, 8)}`;
    return `
      <div class="session-group">
        ${groups.size > 1 ? `<div class="session-group-header">
          <button type="button" class="session-group-title btn-ses-conversation" data-conv-key="${esc(key)}" title="${esc(label)}">${esc(label)}</button>
          <span class="muted">(${group.length})</span>
          <button type="button" class="btn btn-pill btn-ses-conversation" data-conv-key="${esc(key)}">仅看此对话</button>
        </div>` : ''}
        ${renderRows(group)}
      </div>
    `;
  }).join('') || '<div class="muted">当前过滤条件下无历史会话记录（可取消搜索或打开“含归档”）</div>';

  const modeOpts = [
    ['keep_all', '永久保留 (手动整理)'],
    ['auto_archive', '超限自动归档 (保护置顶)'],
    ['auto_prune', '超限自动清理 (保护置顶)'],
  ]
    .map(([v, lbl]) => `<option value="${v}" ${policy.retention_mode === v ? 'selected' : ''}>${lbl}</option>`)
    .join('');

  const filters = sessionFilters(false);
  const clearDoneConfirm = confirmActionKey === `clear_completed:${JSON.stringify(filters)}`;
  const clearArchConfirm = confirmActionKey === `clear_archived:${JSON.stringify(filters)}`;
  const sizeKb = Math.round((stats.total_bytes || 0) / 1024);

  return `
    <div class="card">
      <div class="card-title">
        <span class="card-title-main">线程/历史（活跃 ${stats.active_count} · 置顶 ${stats.pinned_count} · 归档 ${stats.archived_count} · ${sizeKb} KB）</span>
        <button type="button" id="btn-ses-close" class="btn">收起</button>
      </div>
      <div class="session-toolbar">
        <input id="session-search" class="session-search" placeholder="搜索标题 / ID / 目录..." value="${esc(sessionSearch)}" />
        <button type="button" id="btn-ses-cwd" class="btn ${sessionScopeCwd ? 'btn-active' : ''}">仅看当前项目</button>
        <button type="button" id="btn-ses-archived" class="btn ${sessionIncludeArchived ? 'btn-active' : ''}">含归档 (${stats.archived_count})</button>
      </div>
      <div class="session-list">${rowsHtml}</div>
      <details class="retention-details" ${retentionExpanded ? 'open' : ''}>
        <summary>⚙️ 自动清理与保留策略</summary>
        <div class="session-retention-bar">
          <div class="controls">
            <span class="effort-pills-label">保留策略:</span>
            <select id="ret-mode" class="select" style="max-width:170px;">${modeOpts}</select>
            <span class="effort-pills-label">保留</span>
            <input id="ret-keep" type="number" min="5" max="1000" class="input-num" value="${esc(policy.retention_keep)}" />
            <span class="effort-pills-label">条 /</span>
            <input id="ret-days" type="number" min="1" max="365" class="input-num" value="${esc(policy.retention_days)}" />
            <span class="effort-pills-label">天</span>
            <button type="button" id="btn-ret-save" class="btn btn-primary">应用策略</button>
          </div>
          <div class="muted">范围：${esc(bulkScopeLabel(filters))} · 所有匹配记录（置顶与运行中除外）</div>
          <div class="controls">
            <button type="button" id="btn-bulk-archive" class="btn">归档已完成</button>
            <button type="button" id="btn-bulk-clear-arch" class="btn ${clearArchConfirm ? 'btn-danger' : ''}">${clearArchConfirm ? '确认清空归档?' : '清空归档'}</button>
            <button type="button" id="btn-bulk-clear-done" class="btn ${clearDoneConfirm ? 'btn-danger' : ''}">${clearDoneConfirm ? '确认清理未归档记录?' : '清理已完成'}</button>
          </div>
        </div>
      </details>
    </div>
  `;
}

function renderFleetStrip(jobs: JobSummary[], selectedJobId: string | null | undefined, selectedBatchId?: string | null): string {
  const runningJobs = jobs.filter(isLiveRunning);
  const batchJobs = selectedBatchId ? jobs.filter((j) => j.batch_id === selectedBatchId) : [];
  const fleetJobs = showFleetAll
    ? jobs.slice(0, 8)
    : runningJobs.length >= 2 || batchJobs.length >= 2
      ? Array.from(new Map([...runningJobs, ...batchJobs].map((j) => [j.job_id, j])).values()).slice(0, 8)
      : [];

  if (!fleetJobs.length) return '';

  const cards = fleetJobs
    .map((j) => {
      const isSelected = j.job_id === selectedJobId;
      const status = formatJobStatus(j);
      const roleLabel = j.role ? `[${j.role}] ` : '';
      const diffBadge =
        typeof j.total_added === 'number' || typeof j.total_removed === 'number'
          ? `<span class="stat-add">+${j.total_added ?? 0}</span><span class="stat-del">-${j.total_removed ?? 0}</span>`
          : '';
      const stepText = j.latest_step
        ? esc(cleanShellCmd(j.latest_step))
        : isInterrupted(j) ? '连接已断开（原服务已退出）' : isLiveRunning(j) ? '执行中...' : '已完成';
      return `
        <div class="fleet-card ${isSelected ? 'active' : ''}">
          <div class="fleet-head">
            <span class="fleet-title" title="${esc(j.title || j.job_id)}">${esc(roleLabel + (j.title || j.job_id.slice(0, 8)))}</span>
            <span class="badge ${esc(status.cssClass)}" title="${esc(status.tooltip)}">${esc(status.label)}</span>
          </div>
          <div class="fleet-meta">
            <span>${esc(j.model || 'active')} · ${esc(j.reasoning_effort || 'default')}</span>
            <span>${esc(j.elapsed_sec ?? 0)}s</span>
            ${j.worktree ? '<span class="step-kind">worktree</span>' : ''}
            ${diffBadge}
          </div>
          <div class="fleet-step" title="${stepText}">${stepText}</div>
          <div class="controls">
            <button type="button" class="btn btn-fleet-focus ${isSelected ? 'btn-active' : ''}" data-job-id="${esc(j.job_id)}">${isSelected ? '当前查看' : '聚焦'}</button>
            ${isLiveRunning(j) ? `<button type="button" class="btn btn-danger btn-fleet-stop" data-job-id="${esc(j.job_id)}">Stop</button>` : ''}
          </div>
        </div>
      `;
    })
    .join('');

  return `
    <div class="card">
      <div class="card-title">
        <span class="card-title-main">Fleet 并发协作总览（${runningJobs.length} 运行中 / ${jobs.length} 最近任务）</span>
        ${selectedBatchId ? `<span class="cwd-pill">batch: ${esc(selectedBatchId)}</span>` : ''}
      </div>
      <div class="fleet-grid">${cards}</div>
    </div>
  `;
}

function renderSubagentStepRow(st: SubAgentStep, baseCwd?: string): string {
  const kind = st.kind || 'step';
  const detail = st.detail || '';
  if (kind.startsWith('command.')) {
    return `
      <div class="subagent-step-row">
        <span class="subagent-step-kind">[${esc(kind)}]</span>
        <code>${esc(clipChars(cleanShellCmd(detail, st.meta), 160))}</code>
      </div>
    `;
  }
  if (kind === 'reasoning' || kind === 'agent_message') {
    return `
      <div class="subagent-step-row subagent-step-md">
        <span class="subagent-step-kind">[${esc(kind === 'reasoning' ? '思考' : '阶段输出')}]</span>
        <div class="md-box subagent-md-inline">${renderMarkdown(detail, baseCwd)}</div>
      </div>
    `;
  }
  return `<div class="subagent-step-row"><span class="subagent-step-kind">[${esc(kind)}]</span> ${esc(clipChars(detail, 180))}</div>`;
}

function renderSubagentsCard(job: JobDetail): string {
  const subs = job.subagents || [];
  if (!subs.length) return '';
  const itemsHtml = subs
    .map((sa) => {
      const key = `${job.job_id}:${sa.thread_id}`;
      const isOpen = expandedSubagents.has(key) ? 'open' : '';
      const label = sa.task_name || sa.thread_id.slice(0, 8);
      const stepsHtml = (sa.recent_steps || []).map((st) => renderSubagentStepRow(st, job.cwd)).join('');
      return `
        <details class="step subagent-step" data-subagent-key="${esc(key)}" ${isOpen}>
          <summary>
            <span class="step-head">
              <span class="step-kind">${esc(label)}</span>
              <span class="badge badge-${esc(sa.status || 'completed')}">${esc(sa.status || 'completed')}</span>
              <span class="step-title">${esc(sa.model || 'active')} · ${esc(sa.reasoning_effort || 'default')}</span>
            </span>
            <span class="step-time">${esc(sa.step_count ?? 0)} 步</span>
          </summary>
          ${sa.summary ? `<div class="md-box" style="margin-top:6px;">${renderMarkdown(sa.summary, job.cwd)}</div>` : ''}
          ${stepsHtml ? `<div class="subagent-steps">${stepsHtml}</div>` : ''}
        </details>
      `;
    })
    .join('');
  return `
    <div class="card">
      <div class="card-title">
        <span class="card-title-main">Codex 动态分裂子代理（${subs.length}）</span>
        <span class="cwd-pill">来自 Codex 原生 spawn_agent</span>
      </div>
      <div class="subagent-list">${itemsHtml}</div>
    </div>
  `;
}

function renderControlDeck(): string {
  const def = snapshot.defaults || { policy_mode: 'auto', model: null, reasoning_effort: null, provider_name: null };
  const caps = snapshot.capabilities || {};
  const providers = caps.cc_switch_providers || [];
  const models = new Set<string>();
  if (caps.active?.model) models.add(caps.active.model);
  for (const m of caps.catalog_models || []) {
    if (m.slug) models.add(m.slug);
  }
  for (const p of providers) {
    if (p.model) models.add(p.model);
  }
  const efforts = resolveSupportedEfforts(caps, def.model);

  const modeOptions = [
    ['auto', 'Auto (按任务自适应)'],
    ['fallback', 'Fallback (个人缺省兜底)'],
    ['strict', 'Strict (强制硬锁定)'],
  ]
    .map(([v, label]) => `<option value="${v}" ${def.policy_mode === v ? 'selected' : ''}>${label}</option>`)
    .join('');

  const providerOptions = [
    `<option value="" ${!def.provider_name ? 'selected' : ''}>当前激活线路 (${esc(caps.active?.provider_name || 'default')})</option>`,
    ...providers.map(
      (p) => `<option value="${esc(p.name)}" ${def.provider_name === p.name ? 'selected' : ''}>${esc(p.name)}</option>`,
    ),
  ].join('');

  const modelOptions = [
    `<option value="" ${!def.model ? 'selected' : ''}>跟随配置 (${esc(caps.active?.model || 'default')})</option>`,
    ...Array.from(models).map(
      (m) => `<option value="${esc(m)}" ${def.model === m ? 'selected' : ''}>${esc(m)}</option>`,
    ),
  ].join('');

  const effortOptions = [
    `<option value="" ${!def.reasoning_effort ? 'selected' : ''}>跟随默认 (${esc(caps.active?.model_reasoning_effort || 'default')})</option>`,
    ...efforts.map(
      (e) => `<option value="${esc(e)}" ${def.reasoning_effort === e ? 'selected' : ''}>${esc(e)}</option>`,
    ),
  ].join('');

  const quickPills = [
    `<button type="button" class="btn btn-pill deck-quick-effort ${def.policy_mode === 'auto' ? 'btn-active' : ''}" data-effort="">auto</button>`,
    ...efforts.map((e) => {
      const active = def.policy_mode !== 'auto' && def.reasoning_effort === e;
      return `<button type="button" class="btn btn-pill deck-quick-effort ${active ? 'btn-active' : ''}" data-effort="${esc(e)}">${esc(e)}</button>`;
    }),
  ].join('');

  const effectiveNote =
    def.policy_mode === 'auto'
      ? '当前：自适应模式（由每次对话指令或 Codex 配置决定）'
      : `下次任务${def.policy_mode === 'strict' ? '将强制锁定' : '将优先使用'}：模型=${def.model || caps.active?.model || 'default'} · 强度=${def.reasoning_effort || caps.active?.model_reasoning_effort || 'default'}`;
  const policySummary = `策略: ${def.policy_mode} · ${def.reasoning_effort || caps.active?.model_reasoning_effort || 'auto'} · ${def.model || caps.active?.model || 'default'}`;

  return `
    <div class="card control-deck">
      <div class="deck-strip">
        <div class="deck-quick-controls">
          <span class="deck-policy" title="${esc(policySummary)}">${esc(policySummary)}</span>
          <div class="effort-pills">${quickPills}</div>
        </div>
        <button type="button" id="btn-deck-toggle" class="btn btn-pill" aria-expanded="${showControlDetails}" aria-controls="deck-details">${showControlDetails ? '收起设置 ▴' : '模型/线路设置 ▾'}</button>
      </div>
      ${showControlDetails ? `<div id="deck-details" class="deck-details">
      <div class="deck-grid">
        <div class="deck-field">
          <label for="deck-mode">策略模式</label>
          <select id="deck-mode" class="select">${modeOptions}</select>
        </div>
        <div class="deck-field">
          <label for="deck-effort">思考强度</label>
          <select id="deck-effort" class="select">${effortOptions}</select>
        </div>
        <div class="deck-field">
          <label for="deck-model">模型</label>
          <select id="deck-model" class="select">${modelOptions}</select>
        </div>
        <div class="deck-field">
          <label for="deck-provider">线路 (cc-switch)</label>
          <select id="deck-provider" class="select">${providerOptions}</select>
        </div>
        <div>
          <button id="btn-apply-deck" class="btn btn-primary" style="width:100%;">应用设置</button>
        </div>
      </div>
      <div class="deck-summary">${esc(effectiveNote)}</div>
      </div>` : ''}
    </div>
  `;
}

function render(force = false): void {
  const sig = buildRenderSignature(snapshot);
  const job = snapshot.selected_job;

  if (!force && sig === lastRenderSignature) {
    const elapsedEl = document.getElementById('meta-elapsed');
    if (elapsedEl && job) elapsedEl.textContent = `${job.elapsed_sec ?? 0}s`;
    return;
  }

  const prevWinY = window.scrollY;
  const prevTimeline = document.getElementById('timeline-box');
  const prevTimelineTop = prevTimeline ? prevTimeline.scrollTop : 0;
  const prevTimelineHeight = prevTimeline ? prevTimeline.scrollHeight : 0;
  const activeEl = document.activeElement as HTMLElement | null;
  const focusedId = activeEl?.id || '';
  const focusedSelStart =
    activeEl && ('selectionStart' in activeEl) ? (activeEl as HTMLInputElement).selectionStart : null;
  const focusedSelEnd =
    activeEl && ('selectionEnd' in activeEl) ? (activeEl as HTMLInputElement).selectionEnd : null;

  lastRenderSignature = sig;
  const jobs = snapshot.jobs || [];
  const stats = snapshot.session_stats;
  const sessionBtnLabel = stats
    ? `线程/历史 (${stats.active_count}${stats.archived_count ? `/${stats.total_count}` : ''})`
    : `线程/历史 (${jobs.length})`;
  const caps = app.getHostCapabilities();
  const canMessage = Boolean(caps?.message);

  const jobOptions = jobs
    .map((j) => {
      const selected = j.job_id === snapshot.selected_job_id ? 'selected' : '';
      const shortTitle = j.title || j.job_id.slice(0, 8);
      const pinMark = j.pinned ? '★ ' : '';
      return `<option value="${esc(j.job_id)}" ${selected}>${pinMark}[${esc(formatJobStatus(j).label)}] ${esc(shortTitle)} · ${j.elapsed_sec ?? 0}s</option>`;
    })
    .join('');

  const scopeLabel = pinnedConversationId || pinnedRootConversationId;
  const conversations = snapshot.conversations || [];
  const activeConversationKey = pinnedRootConversationId || pinnedConversationId;
  const conversationOptions = conversations.map((conversation) => {
    const live = conversation.live_running_count ? `🔴${conversation.live_running_count}/` : '';
    return `<option value="${esc(conversation.conversation_key)}" ${conversation.conversation_key === activeConversationKey ? 'selected' : ''}>💬 ${esc(conversation.label)} (${live}${conversation.job_count})</option>`;
  }).join('');
  const pinnedConversationOption = activeConversationKey && !conversations.some((item) => item.conversation_key === activeConversationKey)
    ? `<option value="${esc(activeConversationKey)}" selected>💬 本对话 (${esc(clipChars(activeConversationKey, 8))})</option>`
    : '';
  const activeWs = activeWorkspaceCwd() || '';
  const wsOptions = knownWorkspaces.length
    ? knownWorkspaces
        .map((ws) => {
          const label = formatWorkspaceLabel(ws, knownWorkspaces);
          return `<option value="${esc(ws)}" ${ws === activeWs ? 'selected' : ''} title="${esc(ws)}">📁 ${esc(label)}</option>`;
        })
        .join('')
    : '<option value="">未检测到项目目录</option>';
  const renderScopeBar = () => `
    <div class="scope-bar">
      <div class="controls">
        <span class="effort-pills-label">视图:</span>
        <button type="button" class="btn btn-pill scope-btn ${scopeMode === 'conversation' ? 'btn-active' : ''}" data-scope="conversation" ${scopeLabel || conversations.length ? '' : 'disabled'}>本对话${scopeLabel ? ` (${esc(scopeLabel === '__unscoped__' ? '早期' : clipChars(scopeLabel, 8))})` : ''}</button>
        <button type="button" class="btn btn-pill scope-btn ${scopeMode === 'workspace' ? 'btn-active' : ''}" data-scope="workspace">按项目</button>
        <button type="button" class="btn btn-pill scope-btn ${scopeMode === 'all' ? 'btn-active' : ''}" data-scope="all">全部 (${stats?.active_count ?? jobs.length})</button>
        ${scopeMode === 'conversation' && conversations.length ? `<select id="scope-conversation-select" class="select scope-ws-select" aria-label="Antigravity 对话">${pinnedConversationOption}${conversationOptions}</select>` : ''}
        ${scopeMode === 'workspace' ? `<select id="scope-workspace-select" class="select scope-ws-select" aria-label="项目目录" title="${esc(activeWs)}">${wsOptions}</select>` : ''}
      </div>
    </div>
  `;

  if (!job) {
    root.innerHTML = `
      <div class="shell">
        <div class="topbar">
          <div class="title-row">Codex Monitor</div>
          <div class="controls">
            <button id="btn-session-toggle" class="btn ${showSessionManager ? 'btn-active' : ''}">${esc(sessionBtnLabel)}</button>
            <button id="btn-refresh" class="btn">刷新</button>
          </div>
        </div>
        ${renderScopeBar()}
        ${renderControlDeck()}
        ${renderSessionManager(jobs)}
        ${statusNotice ? `<div class="muted">${esc(statusNotice)}</div>` : ''}
        <div class="card">
          <div class="muted">当前作用域下暂无记录（可切换上方“本对话 / 按项目 / 全部”，或在“线程/历史”中开启“含归档”找回）。</div>
        </div>
      </div>
    `;
    bindDeckHandlers();
    bindScopeHandlers();
    bindSessionHandlers(focusedId, focusedSelStart, focusedSelEnd);
    document.getElementById('btn-refresh')?.addEventListener('click', () => void refreshSnapshot(undefined, true));
    return;
  }

  const allEvents = job.full_events || [];
  const status = formatJobStatus(job);
  const lifetimeSteps = computeLifetimeStepCount(allEvents);
  const latestRaw = allEvents.length ? allEvents[allEvents.length - 1] : null;
  const latestHuman = latestRaw ? humanizeStep(latestRaw) : null;
  const stepSummary = lifetimeSteps > allEvents.length ? `共 ${lifetimeSteps} 步` : `共 ${allEvents.length} 步`;
  const bannerText = isInterrupted(job)
    ? `任务状态：连接已断开（原 MCP 服务已重启，进程已停止，${stepSummary}，耗时 ${job.elapsed_sec ?? 0}s）`
    : isLiveRunning(job)
      ? latestHuman
        ? `当前动作 [${latestHuman.badge}]：${latestHuman.title}`
        : '等待 Codex 输出首批事件...'
      : `任务状态：${job.status}（${stepSummary}，耗时 ${job.elapsed_sec ?? 0}s）`;

  const visibleEvents = filterEvents(allEvents);
  const timelineHtml = visibleEvents.length
    ? visibleEvents
        .map((ev) => {
          const key = `${job.job_id}:${ev.step}`;
          const info = humanizeStep(ev);
          const defaultOpen = ev.kind === 'agent_message' || ev.kind === 'error';
          const isOpenBool = expandedSteps.has(key) || (defaultOpen && ev.step === visibleEvents[0].step);
          const isOpen = isOpenBool ? 'open' : '';
          const bodyHtml = !isOpenBool
            ? ''
            : info.isMarkdown
              ? `<div class="md-box" style="margin-top:6px;">${renderMarkdown(ev.detail, job.cwd)}</div>`
              : info.isCommand
                ? renderCommandCard(ev.detail, ev.meta)
                : `<pre class="step-body">${esc(ev.detail)}</pre>`;
          return `
            <details class="step" data-step-key="${esc(key)}" ${isOpen}>
              <summary>
                <span class="step-head">
                  <span class="step-kind">#${esc(ev.step)} ${esc(info.badge)}</span>
                  <span class="step-title">${esc(info.title)}</span>
                </span>
                <span class="step-time">${esc(fmtTime(ev.ts))}</span>
              </summary>
              ${bodyHtml}
            </details>
          `;
        })
        .join('')
    : '<div class="muted">当前过滤条件下暂无匹配步骤</div>';

  const files = job.changed_files || [];
  const filesHtml = files.length
    ? files
        .map((f) => {
          const diffKey = `${job.job_id}:${f.path}`;
          const isDiffOpen = expandedDiffs.has(diffKey);
          const hasStats = typeof f.added === 'number' || typeof f.removed === 'number';
          const statsHtml = hasStats
            ? `<span class="stat-add">+${f.added ?? 0}</span><span class="stat-del">-${f.removed ?? 0}</span>`
            : !f.patch
              ? '<span class="hunk-pill">旧记录无 diff 存档</span>'
              : '';
          const hunksText = (f.hunks || [])
            .slice(0, 4)
            .map((h) => `L${h.start_line}${h.count > 1 ? `-${h.start_line + h.count - 1}` : ''}`)
            .join(', ');
          return `
            <div class="file-item">
              <div class="file-row">
                <div class="file-meta">
                  <span class="file-path"><code>${esc(f.status)}</code> ${esc(f.path)}</span>
                  ${statsHtml}
                  ${hunksText ? `<span class="hunk-pill">${esc(hunksText)}</span>` : ''}
                </div>
                <div class="controls">
                  ${f.patch ? `<button class="btn btn-toggle-diff" data-diff-key="${esc(diffKey)}">${isDiffOpen ? '收起 Diff' : 'Diff'}</button>` : ''}
                  <button class="btn btn-open-file" data-abs="${esc(f.abs_path)}">Open</button>
                </div>
              </div>
              ${isDiffOpen && f.patch ? `<div class="diff-box">${renderColoredDiff(f.patch)}</div>` : ''}
            </div>
          `;
        })
        .join('')
    : '<div class="muted">暂无文件改动记录</div>';

  const usage = job.usage;
  const tokenText = usage
    ? `in=${usage.input_tokens ?? 0} (cached=${usage.cached_input_tokens ?? 0}), out=${usage.output_tokens ?? 0}`
    : '-';

  root.innerHTML = `
    <div class="shell">
      <div class="topbar">
        <div class="title-row">
          <span>Codex Monitor</span>
          <span class="badge ${esc(status.cssClass)}" title="${esc(status.tooltip)}">${esc(status.label)}</span>
        </div>
        <div class="controls">
          <select id="job-select" class="select">${jobOptions}</select>
          <button id="btn-session-toggle" class="btn ${showSessionManager ? 'btn-active' : ''}">${esc(sessionBtnLabel)}</button>
          <button id="btn-fleet-toggle" class="btn ${showFleetAll ? 'btn-active' : ''}">Fleet (${jobs.length})</button>
          <button id="btn-refresh" class="btn">刷新</button>
          ${isLiveRunning(job) ? '<button id="btn-stop" class="btn btn-danger">Stop</button>' : ''}
        </div>
      </div>

      ${renderScopeBar()}

      ${renderControlDeck()}

      ${renderSessionManager(jobs)}

      ${renderFleetStrip(jobs, snapshot.selected_job_id, job.batch_id)}

      <div class="live-banner">
        <span class="live-banner-text">${esc(bannerText)}</span>
        <div class="controls">
          ${
            canMessage && !isLiveRunning(job)
              ? '<button id="btn-notify-done" class="btn btn-primary">通知 Gemini 验收</button>'
              : ''
          }
          <button id="btn-follow" class="btn ${autoFollow ? 'btn-active' : ''}">
            ${autoFollow ? '跟随最新: 开' : '回到最新 ↑'}
          </button>
        </div>
      </div>

      ${statusNotice ? `<div class="muted">${esc(statusNotice)}</div>` : ''}

      <div class="card">
        <div class="card-title">
          <span class="card-title-main">${esc((job.role ? `[${job.role}] ` : '') + (job.title || job.job_id))}</span>
          <span class="cwd-pill">job: ${esc(job.job_id)} · thread: ${esc(job.thread_id || '-')}${job.worktree ? ' · worktree' : ''}${job.parent_job_id ? ` · from: ${esc(job.parent_job_id)}` : ''}</span>
        </div>
        <div class="meta-grid">
          <div class="meta-item"><div class="meta-label">Model / Effort</div><div class="meta-value">${esc(job.model || 'active')} · ${esc(job.reasoning_effort || 'default')}</div></div>
          <div class="meta-item"><div class="meta-label">Provider</div><div class="meta-value">${esc(job.provider_name || 'cc-switch active')}</div></div>
          <div class="meta-item"><div class="meta-label">Elapsed / 活跃度</div><div id="meta-elapsed" class="meta-value">${esc(job.elapsed_sec ?? 0)}s · 事件 ${esc(formatAgeSeconds(Date.now(), latestRaw?.ts ?? job.updated_at))} · 刷新 ${esc(formatAgeSeconds(Date.now(), lastRefreshAtSec))}</div></div>
          <div class="meta-item"><div class="meta-label">Tokens</div><div class="meta-value">${esc(tokenText)}</div></div>
        </div>
        <div class="deck-summary" style="margin-top:6px;">${esc(buildMilestoneSummary(job))}</div>
      </div>

      ${
        job.task_preview
          ? `<div class="card">
              <div class="card-title">
                <span class="card-title-main">发给 Codex 的任务指令（Prompt）</span>
                <span class="cwd-pill">${esc(job.directive_note ? '附加执行指令 (stdin)' : '')}</span>
              </div>
              <div class="md-box">${renderMarkdown(job.task_preview, job.cwd)}</div>
              ${
                job.images && job.images.length
                  ? `<div class="controls" style="margin-top:6px;">
                      <span class="effort-pills-label">附带图片:</span>
                      ${job.images
                        .map((imgPath) => {
                          const name = imgPath.split('/').filter(Boolean).pop() || imgPath;
                          return `<button type="button" class="md-file-pill btn-open-file" data-abs="${esc(imgPath)}" title="${esc(imgPath)}">🖼️ <span class="md-file-label">${esc(name)}</span></button>`;
                        })
                        .join('')}
                    </div>`
                  : ''
              }
              ${
                job.directive_note
                  ? `<details class="step" style="margin-top:6px;"><summary><span class="step-head"><span class="step-kind">附加执行指令 (stdin)</span><span class="step-title">查看随提示词发送的指令</span></span></summary><pre class="step-body">${esc(job.directive_note)}</pre></details>`
                  : ''
              }
            </div>`
          : ''
      }

      ${
        job.summary
          ? `<div class="card"><div class="card-title"><span class="card-title-main">最终回报</span></div><div class="md-box">${renderMarkdown(job.summary, job.cwd)}</div></div>`
          : ''
      }

      ${renderSubagentsCard(job)}

      <div class="card">
        <div class="card-title">
          <span class="card-title-main">实时执行时间线（${esc(formatStepProgress(visibleEvents.length, allEvents.length, lifetimeSteps))}）</span>
          <span class="cwd-pill" title="${esc(job.cwd || '')}">${esc(job.cwd || '')}</span>
        </div>
        <div class="filter-row">
          <button class="btn filter-btn ${filterMode === 'all' ? 'btn-active' : ''}" data-filter="all">全部</button>
          <button class="btn filter-btn ${filterMode === 'key' ? 'btn-active' : ''}" data-filter="key">关键动作</button>
          <button class="btn filter-btn ${filterMode === 'reasoning' ? 'btn-active' : ''}" data-filter="reasoning">思考与结论</button>
          <button class="btn filter-btn ${filterMode === 'errors' ? 'btn-active' : ''}" data-filter="errors">仅报错</button>
        </div>
        <div id="timeline-box" class="timeline">${timelineHtml}</div>
      </div>

      <div class="card">
        <div class="card-title"><span class="card-title-main">改动文件与行级变化（${files.length}）</span></div>
        <div class="file-list">${filesHtml}</div>
      </div>

      ${
        job.errors && job.errors.length
          ? `<div class="card"><div class="card-title"><span class="card-title-main">错误日志</span></div><pre class="step-body">${esc(job.errors.join('\n'))}</pre></div>`
          : ''
      }

      ${
        canMessage || job.thread_id
          ? `<div class="card">
              <div class="card-title"><span class="card-title-main">人工纠偏与线程续跑</span></div>
              <div class="steer-box">
                <textarea id="steer-input" class="steer-input" placeholder="发现 Codex 改偏或需补充要求？可发给 Gemini 协调，或直接打断/续跑当前 Codex 线程...">${esc(steerDraft)}</textarea>
                <div class="steer-actions">
                  ${
                    job.thread_id
                      ? `<button id="btn-steer-codex" class="btn ${isLiveRunning(job) ? 'btn-danger' : 'btn-primary'}">${isLiveRunning(job) ? '中断并纠偏 Codex' : '基于此线程继续'}</button>`
                      : ''
                  }
                  ${
                    canMessage
                      ? '<button id="btn-steer" class="btn btn-primary">通知 Gemini</button>'
                      : ''
                  }
                </div>
              </div>
            </div>`
          : ''
      }
    </div>
  `;

  bindDeckHandlers();
  bindScopeHandlers();
  bindSessionHandlers(focusedId, focusedSelStart, focusedSelEnd);

  const timelineEl = document.getElementById('timeline-box');
  if (timelineEl) {
    if (autoFollow) {
      timelineEl.scrollTop = 0;
    } else if (prevTimelineHeight > 0) {
      timelineEl.scrollTop = Math.max(0, prevTimelineTop + (timelineEl.scrollHeight - prevTimelineHeight));
    }
    timelineEl.addEventListener('scroll', () => {
      const shouldFollow = timelineEl.scrollTop <= 12;
      if (shouldFollow !== autoFollow) {
        autoFollow = shouldFollow;
        const btn = document.getElementById('btn-follow');
        if (btn) {
          btn.className = `btn ${autoFollow ? 'btn-active' : ''}`;
          btn.textContent = autoFollow ? '跟随最新: 开' : '回到最新 ↑';
        }
      }
    });
  }

  window.scrollTo(0, prevWinY);

  document.getElementById('btn-follow')?.addEventListener('click', () => {
    autoFollow = true;
    const tl = document.getElementById('timeline-box');
    if (tl) tl.scrollTop = 0;
    render(true);
  });

  document.getElementById('btn-notify-done')?.addEventListener('click', () => {
    void notifyGemini(`Codex 任务 \`${job.job_id}\`（${job.title || ''}）状态为 \`${status.label}\`，请查看结果并继续验收。`);
  });

  document.getElementById('btn-fleet-toggle')?.addEventListener('click', () => {
    showFleetAll = !showFleetAll;
    render(true);
  });
  document.querySelectorAll<HTMLButtonElement>('.btn-fleet-focus').forEach((btn) => {
    btn.addEventListener('click', () => {
      const targetId = btn.dataset.jobId;
      if (targetId) {
        autoFollow = true;
        void refreshSnapshot(targetId, true);
      }
    });
  });
  document.querySelectorAll<HTMLButtonElement>('.btn-fleet-stop').forEach((btn) => {
    btn.addEventListener('click', () => {
      const targetId = btn.dataset.jobId;
      if (targetId) void cancelCurrentJob(targetId);
    });
  });
  document.querySelectorAll<HTMLDetailsElement>('details.subagent-step').forEach((el) => {
    el.addEventListener('toggle', () => {
      const key = el.dataset.subagentKey;
      if (!key) return;
      if (el.open) expandedSubagents.add(key);
      else expandedSubagents.delete(key);
    });
  });
  document.getElementById('job-select')?.addEventListener('change', (e) => {
    autoFollow = true;
    void refreshSnapshot((e.target as HTMLSelectElement).value, true);
  });
  document.getElementById('btn-refresh')?.addEventListener('click', () => {
    void refreshSnapshot(job.job_id, true);
  });
  document.getElementById('btn-stop')?.addEventListener('click', () => {
    void cancelCurrentJob(job.job_id);
  });
  document.querySelectorAll<HTMLButtonElement>('.filter-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      const mode = btn.dataset.filter as FilterMode | undefined;
      if (mode) {
        filterMode = mode;
        render(true);
      }
    });
  });
  document.querySelectorAll<HTMLButtonElement>('.btn-toggle-diff').forEach((btn) => {
    btn.addEventListener('click', () => {
      const key = btn.dataset.diffKey;
      if (!key) return;
      if (expandedDiffs.has(key)) expandedDiffs.delete(key);
      else expandedDiffs.add(key);
      render(true);
    });
  });
  document.querySelectorAll<HTMLButtonElement>('.btn-open-file').forEach((btn) => {
    btn.addEventListener('click', () => {
      const abs = btn.dataset.abs;
      if (abs) void openWorkspaceFile(abs);
    });
  });
  document.querySelectorAll<HTMLAnchorElement>('.md-ext-link').forEach((link) => {
    link.addEventListener('click', (e) => {
      const href = link.dataset.extHref || link.getAttribute('href');
      if (!href) return;
      if (app.getHostCapabilities()?.openLinks) {
        e.preventDefault();
        void app.openLink({ url: href });
      }
    });
  });
  document.querySelectorAll<HTMLDetailsElement>('details.step').forEach((el) => {
    el.addEventListener('toggle', () => {
      const key = el.dataset.stepKey;
      if (!key) return;
      if (el.open) {
        const wasOpen = expandedSteps.has(key);
        expandedSteps.add(key);
        if (!wasOpen) render(true);
      } else {
        expandedSteps.delete(key);
      }
    });
  });
  const steerEl = document.getElementById('steer-input') as HTMLTextAreaElement | null;
  if (steerEl) {
    steerEl.addEventListener('input', () => {
      steerDraft = steerEl.value;
    });
    if (focusedId === 'steer-input') {
      steerEl.focus();
      if (focusedSelStart !== null && focusedSelEnd !== null) steerEl.setSelectionRange(focusedSelStart, focusedSelEnd);
    }
  }
  document.getElementById('btn-steer-codex')?.addEventListener('click', () => {
    const note = steerDraft.trim();
    if (!note) return;
    void steerCurrentJob(job.job_id, note);
  });
  document.getElementById('btn-steer')?.addEventListener('click', () => {
    const note = steerDraft.trim();
    if (!note) return;
    void notifyGemini(
      `[Codex Monitor 纠偏反馈] 任务 \`${job.job_id}\`（状态：${status.label}，模型：${job.model || 'default'}）：\n${note}\n\n请据此核查并修正后续执行方案。`,
    );
  });
}

function bindSessionHandlers(
  focusedId: string,
  focusedSelStart: number | null,
  focusedSelEnd: number | null,
): void {
  const toggleBtn = document.getElementById('btn-session-toggle');
  toggleBtn?.addEventListener('click', () => {
    showSessionManager = !showSessionManager;
    confirmActionKey = null;
    if (showSessionManager) {
      void refreshSnapshot(snapshot.selected_job_id ?? undefined, true);
    } else {
      render(true);
    }
  });
  document.getElementById('btn-ses-close')?.addEventListener('click', () => {
    showSessionManager = false;
    confirmActionKey = null;
    render(true);
  });
  const retentionDetails = document.querySelector<HTMLDetailsElement>('.retention-details');
  retentionDetails?.addEventListener('toggle', () => {
    retentionExpanded = retentionDetails.open;
  });
  document.querySelectorAll<HTMLButtonElement>('.btn-ses-conversation').forEach((btn) => {
    btn.addEventListener('click', () => {
      const key = btn.dataset.convKey;
      if (key) selectConversation(key);
    });
  });

  const searchEl = document.getElementById('session-search') as HTMLInputElement | null;
  if (searchEl) {
    searchEl.addEventListener('input', () => {
      sessionSearch = searchEl.value;
      void refreshSnapshot(snapshot.selected_job_id ?? undefined, true);
    });
    if (focusedId === 'session-search') {
      searchEl.focus();
      if (focusedSelStart !== null && focusedSelEnd !== null) searchEl.setSelectionRange(focusedSelStart, focusedSelEnd);
    }
  }

  const renameEl = document.getElementById('session-rename-input') as HTMLInputElement | null;
  if (renameEl) {
    renameEl.addEventListener('input', () => {
      editingTitleDraft = renameEl.value;
    });
    if (focusedId === 'session-rename-input') {
      renameEl.focus();
      if (focusedSelStart !== null && focusedSelEnd !== null) renameEl.setSelectionRange(focusedSelStart, focusedSelEnd);
    }
  }

  document.getElementById('btn-ses-cwd')?.addEventListener('click', () => {
    sessionScopeCwd = !sessionScopeCwd;
    void refreshSnapshot(snapshot.selected_job_id ?? undefined, true);
  });
  document.getElementById('btn-ses-archived')?.addEventListener('click', () => {
    sessionIncludeArchived = !sessionIncludeArchived;
    void refreshSnapshot(snapshot.selected_job_id ?? undefined, true);
  });

  document.getElementById('btn-ret-save')?.addEventListener('click', () => {
    const mode = (document.getElementById('ret-mode') as HTMLSelectElement | null)?.value || 'keep_all';
    const keep = Number((document.getElementById('ret-keep') as HTMLInputElement | null)?.value || 50);
    const days = Number((document.getElementById('ret-days') as HTMLInputElement | null)?.value || 14);
    void manageSessionsAction(
      'set_retention',
      { retention_mode: mode, retention_keep: keep, retention_days: days },
      `已保存保留策略 (${mode}, ${keep}条 / ${days}天)`,
    );
  });

  document.getElementById('btn-bulk-archive')?.addEventListener('click', () => {
    void manageSessionsAction('archive_completed');
  });
  for (const [id, action] of [['btn-bulk-clear-arch', 'clear_archived'], ['btn-bulk-clear-done', 'clear_completed']]) {
    document.getElementById(id)?.addEventListener('click', () => {
      const key = `${action}:${JSON.stringify(sessionFilters(false))}`;
      if (confirmActionKey !== key) {
        confirmActionKey = key;
        render(true);
        return;
      }
      void manageSessionsAction(action);
    });
  }

  document.querySelectorAll<HTMLButtonElement>('.btn-pin').forEach((btn) => {
    btn.addEventListener('click', () => {
      const id = btn.dataset.jobId;
      const isPinned = btn.dataset.pinned === '1';
      if (id) void manageSessionsAction(isPinned ? 'unpin' : 'pin', { job_id: id });
    });
  });
  document.querySelectorAll<HTMLButtonElement>('.btn-ses-open').forEach((btn) => {
    btn.addEventListener('click', () => {
      const id = btn.dataset.jobId;
      if (id) {
        autoFollow = true;
        void refreshSnapshot(id, true);
      }
    });
  });
  document.querySelectorAll<HTMLButtonElement>('.btn-ses-rename').forEach((btn) => {
    btn.addEventListener('click', () => {
      editingTitleJobId = btn.dataset.jobId || null;
      editingTitleDraft = btn.dataset.title || '';
      confirmActionKey = null;
      render(true);
    });
  });
  document.querySelectorAll<HTMLButtonElement>('.btn-ses-rename-save').forEach((btn) => {
    btn.addEventListener('click', () => {
      const id = btn.dataset.jobId;
      const next = editingTitleDraft.trim();
      if (id && next) void manageSessionsAction('rename', { job_id: id, title: next }, `已重命名为：${next}`);
    });
  });
  document.querySelectorAll<HTMLButtonElement>('.btn-ses-rename-cancel').forEach((btn) => {
    btn.addEventListener('click', () => {
      editingTitleJobId = null;
      editingTitleDraft = '';
      render(true);
    });
  });
  document.querySelectorAll<HTMLButtonElement>('.btn-ses-archive').forEach((btn) => {
    btn.addEventListener('click', () => {
      const id = btn.dataset.jobId;
      const isArch = btn.dataset.archived === '1';
      if (id) void manageSessionsAction(isArch ? 'unarchive' : 'archive', { job_id: id });
    });
  });
  document.querySelectorAll<HTMLButtonElement>('.btn-ses-delete').forEach((btn) => {
    btn.addEventListener('click', () => {
      const id = btn.dataset.jobId;
      if (!id) return;
      const key = `del:${id}`;
      if (confirmActionKey !== key) {
        confirmActionKey = key;
        render(true);
        return;
      }
      void manageSessionsAction('delete', { job_id: id }, `已删除记录 ${id}`);
    });
  });
}

function bindScopeHandlers(): void {
  document.querySelectorAll<HTMLButtonElement>('.scope-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      const next = btn.dataset.scope as ScopeMode | undefined;
      if (!next) return;
      if (next === 'conversation' && !pinnedConversationId && !pinnedRootConversationId) {
        const conversations = snapshot.conversations || [];
        const conversation = conversations.find((item) => item.conversation_key !== '__unscoped__') || conversations[0];
        if (conversation) selectConversation(conversation.conversation_key);
        return;
      }
      scopeMode = next;
      manualScopeOverride = true;
      manualWorkspaceOverride = false;
      pinnedWorkspaceCwd = lastHostWorkspaceCwd || snapshot.scope_workspace_cwd || knownWorkspaces[0] || null;
      autoFollow = true;
      void refreshSnapshot(undefined, true);
    });
  });
  document.getElementById('scope-conversation-select')?.addEventListener('change', (e) => {
    selectConversation((e.target as HTMLSelectElement).value);
  });
  document.getElementById('scope-workspace-select')?.addEventListener('change', (e) => {
    const val = (e.target as HTMLSelectElement).value;
    pinnedWorkspaceCwd = val || null;
    manualScopeOverride = true;
    manualWorkspaceOverride = Boolean(val);
    scopeMode = 'workspace';
    autoFollow = true;
    void refreshSnapshot(undefined, true);
  });
}

function bindDeckHandlers(): void {
  document.getElementById('btn-deck-toggle')?.addEventListener('click', () => {
    showControlDetails = !showControlDetails;
    render();
  });
  const getDeckValues = () => {
    const defaults = snapshot.defaults;
    const mode = ((document.getElementById('deck-mode') as HTMLSelectElement | null)?.value ?? defaults?.policy_mode ?? 'auto') as
      | 'auto'
      | 'fallback'
      | 'strict';
    const effort = (document.getElementById('deck-effort') as HTMLSelectElement | null)?.value ?? defaults?.reasoning_effort ?? '';
    const model = (document.getElementById('deck-model') as HTMLSelectElement | null)?.value ?? defaults?.model ?? '';
    const provider = (document.getElementById('deck-provider') as HTMLSelectElement | null)?.value ?? defaults?.provider_name ?? '';
    return { mode, effort, model, provider };
  };

  for (const id of ['deck-effort', 'deck-model', 'deck-provider']) {
    document.getElementById(id)?.addEventListener('change', () => {
      const modeEl = document.getElementById('deck-mode') as HTMLSelectElement | null;
      const { effort, model, provider } = getDeckValues();
      if (modeEl && modeEl.value === 'auto' && (effort || model || provider)) {
        modeEl.value = 'strict';
      }
    });
  }

  document.querySelectorAll<HTMLButtonElement>('.deck-quick-effort').forEach((btn) => {
    btn.addEventListener('click', () => {
      const targetEffort = btn.dataset.effort ?? '';
      const { model, provider } = getDeckValues();
      const targetMode = targetEffort ? 'strict' : 'auto';
      void savePolicyDefaults(targetMode, provider, model, targetEffort);
    });
  });

  document.getElementById('btn-apply-deck')?.addEventListener('click', () => {
    const { mode, effort, model, provider } = getDeckValues();
    void savePolicyDefaults(mode, provider, model, effort);
  });
}

function applyThemeContext(ctx: { theme?: unknown; styles?: { variables?: unknown } } | undefined): void {
  if (!ctx) return;
  if (ctx.theme) applyDocumentTheme(ctx.theme as Parameters<typeof applyDocumentTheme>[0]);
  if (ctx.styles?.variables) {
    applyHostStyleVariables(ctx.styles.variables as Parameters<typeof applyHostStyleVariables>[0]);
  }
}

function syncContextOnResume(): void {
  if (!hostConnected || contextSyncTimer !== null) return;
  const delay = Math.max(pollInFlight || actionInFlight ? 400 : 0, 400 - (Date.now() - lastContextSyncAt));
  contextSyncTimer = window.setTimeout(() => {
    contextSyncTimer = null;
    if (pollInFlight || actionInFlight) {
      syncContextOnResume();
      return;
    }
    lastContextSyncAt = Date.now();
    void refreshSnapshot(undefined, true);
  }, delay);
}

function syncVisibleContext(): void {
  syncPolling();
  if (document.visibilityState === 'visible') syncContextOnResume();
}

app.ontoolinput = () => {
  statusNotice = '正在加载 Codex Monitor...';
  render(true);
};

app.ontoolresult = (result) => {
  statusNotice = '';
  if (result.structuredContent) {
    const nextSnap = result.structuredContent as MonitorSnapshot;
    const hostChanged = capturePinnedScope(nextSnap);
    snapshot = nextSnap;
    render(true);
    syncPolling();
    if (hostChanged) syncContextOnResume();
  }
};

app.ontoolcancelled = () => {
  statusNotice = '工具调用已取消';
  render(true);
};

app.onhostcontextchanged = (ctx) => {
  applyThemeContext(ctx);
  syncContextOnResume();
};

app.onteardown = async () => {
  pollArbiter.teardown();
  clearPollTimer();
  hostConnected = false;
  if (contextSyncTimer !== null) {
    window.clearTimeout(contextSyncTimer);
    contextSyncTimer = null;
  }
  document.removeEventListener('visibilitychange', syncVisibleContext);
  window.removeEventListener('focus', syncContextOnResume);
  pollInFlight = null;
  expandedSteps.clear();
  expandedDiffs.clear();
  expandedSubagents.clear();
  return {};
};

async function init(): Promise<void> {
  render(true);
  await app.connect();
  hostConnected = true;
  document.addEventListener('visibilitychange', syncVisibleContext);
  window.addEventListener('focus', syncContextOnResume);
  applyThemeContext(app.getHostContext());
  if (!snapshot.jobs || snapshot.jobs.length === 0) {
    scopeInitialized = false;
    await refreshSnapshot(undefined, true);
  }
}

void init();
