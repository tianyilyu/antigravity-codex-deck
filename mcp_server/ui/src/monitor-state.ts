export interface CommandMeta {
  command?: string;
  output?: string;
  exit_code?: number | null;
}

export interface FileHunk {
  start_line: number;
  count: number;
  header?: string;
}

export interface ChangedFile {
  status: string;
  path: string;
  abs_path: string;
  added?: number;
  removed?: number;
  hunks?: FileHunk[];
  patch?: string;
}

export interface FullEvent {
  step: number;
  ts: number;
  kind: string;
  detail: string;
  meta?: CommandMeta;
}

export interface SubAgentStep {
  ts?: number;
  kind?: string;
  detail?: string;
  meta?: CommandMeta;
}

export interface SubAgentInfo {
  thread_id: string;
  task_name?: string | null;
  kind?: string | null;
  status?: string;
  model?: string | null;
  reasoning_effort?: string | null;
  step_count?: number;
  summary?: string;
  recent_steps?: SubAgentStep[];
}

export interface JobSummary {
  job_id: string;
  title?: string;
  status: string;
  tool?: string;
  model?: string | null;
  reasoning_effort?: string | null;
  provider_name?: string | null;
  elapsed_sec?: number;
  event_count?: number;
  changed_files_count?: number;
  batch_id?: string | null;
  role?: string | null;
  parent_job_id?: string | null;
  conversation_id?: string | null;
  parent_conversation_id?: string | null;
  root_conversation_id?: string | null;
  worktree?: boolean;
  workspace_root?: string | null;
  images_count?: number;
  orphaned?: boolean;
  latest_step?: string;
  total_added?: number | null;
  total_removed?: number | null;
  pinned?: boolean;
  archived?: boolean;
  cwd?: string;
  started_at?: number;
}

export interface JobDetail extends JobSummary {
  cwd?: string;
  thread_id?: string | null;
  task_preview?: string;
  directive_note?: string;
  images?: string[];
  full_events?: FullEvent[];
  changed_files?: ChangedFile[];
  subagents?: SubAgentInfo[];
  diff_preview?: string;
  summary?: string;
  errors?: string[];
  updated_at?: number;
  usage?: {
    input_tokens?: number;
    cached_input_tokens?: number;
    output_tokens?: number;
    reasoning_output_tokens?: number;
  } | null;
}

export interface DefaultsConfig {
  policy_mode: 'auto' | 'fallback' | 'strict';
  model: string | null;
  reasoning_effort: string | null;
  provider_name: string | null;
}

export interface CapabilitiesInfo {
  active?: {
    model?: string | null;
    provider_name?: string | null;
    model_reasoning_effort?: string | null;
  };
  catalog_models?: Array<{ slug?: string | null; supported_reasoning_levels?: string[] }>;
  cc_switch_providers?: Array<{ name: string; model?: string | null; is_current?: boolean }>;
  available_efforts?: string[];
}

export interface SessionPolicy {
  retention_mode: 'keep_all' | 'auto_archive' | 'auto_prune';
  retention_keep: number;
  retention_days: number;
}

export interface SessionStats {
  total_count: number;
  active_count: number;
  archived_count: number;
  pinned_count: number;
  running_count: number;
  total_bytes: number;
}

export interface ConversationSummary {
  conversation_key: string;
  conversation_id: string | null;
  root_conversation_id: string | null;
  label: string;
  workspace: string | null;
  job_count: number;
  live_running_count: number;
  latest_started_at: number;
}

export interface ActionResult {
  ok?: boolean;
  error?: string;
  status?: string;
}

export interface MonitorSnapshot extends ActionResult {
  cancel_result?: ActionResult;
  steer_result?: ActionResult;
  session_action?: ActionResult & { archived?: number; deleted?: number };
  jobs?: JobSummary[];
  conversations?: ConversationSummary[];
  selected_job_id?: string | null;
  selected_job?: JobDetail | null;
  defaults?: DefaultsConfig;
  capabilities?: CapabilitiesInfo;
  session_policy?: SessionPolicy;
  session_stats?: SessionStats;
  scope?: ScopeMode;
  scope_conversation_id?: string | null;
  scope_root_conversation_id?: string | null;
  scope_workspace_cwd?: string | null;
  host_conversation_id?: string | null;
  host_root_conversation_id?: string | null;
  host_workspace_cwd?: string | null;
  workspaces?: string[];
}

export type FilterMode = 'key' | 'all' | 'reasoning' | 'errors';
export type ScopeMode = 'conversation' | 'workspace' | 'all';

export function isLiveRunning(j: JobSummary): boolean {
  return j.status === 'running' && !j.orphaned;
}

export function isInterrupted(j: JobSummary): boolean {
  return j.status === 'running' && Boolean(j.orphaned);
}

export function formatJobStatus(j: JobSummary): { label: string; cssClass: string; tooltip: string } {
  if (isInterrupted(j)) {
    return {
      label: '已断开',
      cssClass: 'badge-interrupted',
      tooltip: '原 MCP 服务已重启或连接断开，后台进程已停止（非实时运行），可删除/归档或基于 thread_id 续跑',
    };
  }
  return { label: j.status, cssClass: `badge-${j.status}`, tooltip: `任务状态：${j.status}` };
}

export function mergeDefaultsMetadata(current: MonitorSnapshot, incoming: MonitorSnapshot): MonitorSnapshot {
  return {
    ...current,
    ...(incoming.defaults !== undefined ? { defaults: incoming.defaults } : {}),
    ...(incoming.session_policy !== undefined ? { session_policy: incoming.session_policy } : {}),
    ...(incoming.capabilities !== undefined ? { capabilities: incoming.capabilities } : {}),
  };
}

export function computeLifetimeStepCount(events: FullEvent[] | undefined): number {
  if (!events || !events.length) return 0;
  let maxStep = events.length;
  for (const ev of events) {
    if (typeof ev.step === 'number' && ev.step > maxStep) maxStep = ev.step;
  }
  return maxStep;
}

export function resolveSupportedEfforts(
  caps: CapabilitiesInfo | undefined,
  selectedModel: string | null | undefined,
): string[] {
  const targetModel = (selectedModel || caps?.active?.model || '').trim();
  if (targetModel && caps?.catalog_models?.length) {
    const matched = caps.catalog_models.find((m) => m.slug === targetModel);
    if (matched?.supported_reasoning_levels?.length) {
      return [...matched.supported_reasoning_levels];
    }
  }
  if (caps?.available_efforts?.length) return [...caps.available_efforts];
  return ['low', 'medium', 'high', 'xhigh', 'max'];
}

export function shouldPoll(snapshot: MonitorSnapshot, tornDown: boolean, isHidden: boolean): boolean {
  if (tornDown || isHidden) return false;
  return Boolean(
    (snapshot.selected_job && isLiveRunning(snapshot.selected_job)) ||
      (snapshot.jobs || []).some(isLiveRunning),
  );
}

export function contentDigest(text: string | undefined): string {
  if (!text) return '0';
  let hash = 2166136261;
  for (let i = 0; i < text.length; i++) {
    hash ^= text.charCodeAt(i);
    hash = Math.imul(hash, 16777619);
  }
  return `${text.length}:${(hash >>> 0).toString(36)}`;
}

export interface PollArbiter {
  beginPoll(): number | null;
  isCurrent(gen: number): boolean;
  invalidate(): void;
  setPendingJobId(jobId: string | undefined): void;
  consumePendingJobId(): string | undefined;
  teardown(): void;
  isTornDown(): boolean;
}

export function createPollArbiter(): PollArbiter {
  let generation = 0;
  let activeGen: number | null = null;
  let tornDown = false;
  let pendingJobId: string | undefined;

  return {
    beginPoll() {
      if (tornDown) return null;
      generation += 1;
      activeGen = generation;
      return generation;
    },
    isCurrent(gen: number) {
      return !tornDown && activeGen === gen;
    },
    invalidate() {
      generation += 1;
      activeGen = null;
    },
    setPendingJobId(jobId: string | undefined) {
      if (!tornDown) pendingJobId = jobId;
    },
    consumePendingJobId() {
      const next = pendingJobId;
      pendingJobId = undefined;
      return next;
    },
    teardown() {
      tornDown = true;
      generation += 1;
      activeGen = null;
      pendingJobId = undefined;
    },
    isTornDown() {
      return tornDown;
    },
  };
}
