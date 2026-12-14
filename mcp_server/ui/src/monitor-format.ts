import { Marked, Renderer, type Tokens } from 'marked';
import type { CommandMeta, FullEvent, JobDetail } from './monitor-state.js';

const MAX_MARKDOWN_CACHE_ENTRIES = 256;
const markdownCache = new Map<string, string>();
let markdownParseCount = 0;

export function resetMarkdownCache(): void {
  markdownCache.clear();
  markdownParseCount = 0;
}

export function getMarkdownParseCount(): number {
  return markdownParseCount;
}

export function esc(value: unknown): string {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

export function fmtTime(ts: number): string {
  try {
    return new Date(ts * 1000).toLocaleTimeString('zh-CN', { hour12: false });
  } catch {
    return '';
  }
}

export function clipChars(text: string, maxChars: number): string {
  const cps = Array.from(text);
  if (cps.length <= maxChars) return text;
  return `${cps.slice(0, Math.max(1, maxChars - 3)).join('')}...`;
}

export function stripFileLineAnchor(rawPath: string): { absPath: string; lineSuffix: string } {
  const clean = rawPath.trim();
  const hashMatch = clean.match(/^(.+?)(#(L?\d+(?:-L?\d+)?))$/i);
  if (hashMatch) {
    return { absPath: hashMatch[1], lineSuffix: hashMatch[2] };
  }
  const colonMatch = clean.match(/^(\/.+?)(:\d+(?::\d+)?)$/);
  if (colonMatch) {
    return { absPath: colonMatch[1], lineSuffix: colonMatch[2] };
  }
  return { absPath: clean, lineSuffix: '' };
}

function safeDecodeSegment(seg: string): string {
  try {
    return decodeURIComponent(seg);
  } catch {
    return seg;
  }
}

export function normalizeLocalPath(rawPath: string): string {
  return rawPath
    .split('/')
    .map((seg) => safeDecodeSegment(seg))
    .join('/');
}

export function pathToFileUri(absPath: string): string {
  const { absPath: cleanPath } = stripFileLineAnchor(absPath);
  const decoded = normalizeLocalPath(cleanPath);
  const encoded = decoded
    .split('/')
    .map((seg) => encodeURIComponent(seg))
    .join('/');
  return `file://${encoded.startsWith('/') ? encoded : `/${encoded}`}`;
}

export function normalizeUnclosedFences(raw: string): string {
  let openFence: '```' | '~~~' | null = null;
  for (const line of raw.split('\n')) {
    const trimmed = line.trimStart();
    if (trimmed.startsWith('```')) {
      openFence = openFence === '```' ? null : openFence === null ? '```' : openFence;
    } else if (trimmed.startsWith('~~~')) {
      openFence = openFence === '~~~' ? null : openFence === null ? '~~~' : openFence;
    }
  }
  return openFence ? `${raw}\n${openFence}` : raw;
}

export function parseLocalFileHref(
  rawHref: string | null | undefined,
  baseCwd?: string,
): { absPath: string; lineSuffix: string; displayHref: string } | null {
  const href = (rawHref || '').trim();
  if (!href) return null;
  if (href.startsWith('file://')) {
    try {
      const url = new URL(href);
      const decodedPath = normalizeLocalPath(url.pathname);
      const anchor = url.hash ? url.hash : '';
      return { absPath: decodedPath, lineSuffix: anchor, displayHref: `${decodedPath}${anchor}` };
    } catch {
      return null;
    }
  }
  if (/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(href) || href.startsWith('#')) {
    return null;
  }
  const { absPath: rawPathPart, lineSuffix } = stripFileLineAnchor(href);
  const absPath = normalizeLocalPath(rawPathPart);
  if (absPath.startsWith('/')) {
    return { absPath, lineSuffix, displayHref: `${absPath}${lineSuffix}` };
  }
  if (baseCwd && (absPath.startsWith('./') || /^[^\s/]+\/[^\s]+$/.test(absPath) || /\.[a-zA-Z0-9]{1,8}$/.test(absPath))) {
    const cleanRel = absPath.replace(/^\.\//, '');
    const resolved = `${baseCwd.replace(/\/+$/, '')}/${cleanRel}`;
    return { absPath: resolved, lineSuffix, displayHref: `${resolved}${lineSuffix}` };
  }
  return null;
}

export function renderMarkdown(raw: string, baseCwd?: string): string {
  const text = (raw || '').trim();
  if (!text) return '';
  const cacheKey = `${baseCwd || ''}\0${text}`;
  const cached = markdownCache.get(cacheKey);
  if (cached !== undefined) {
    markdownCache.delete(cacheKey);
    markdownCache.set(cacheKey, cached);
    return cached;
  }

  const normalized = normalizeUnclosedFences(text);
  const renderer = new Renderer();

  renderer.html = ({ text: htmlText }: Tokens.HTML | Tokens.Tag) => esc(htmlText);
  renderer.table = function (this: Renderer, token: Tokens.Table): string {
    return `<div class="md-table-wrap">${Renderer.prototype.table.call(this, token)}</div>`;
  };
  renderer.image = ({ href, text: alt }: Tokens.Image) =>
    `<span class="md-img-alt">[image: ${esc(alt || href)}]</span>`;
  renderer.link = function (this: Renderer, { href, title, tokens }: Tokens.Link): string {
    const labelHtml = this.parser.parseInline(tokens);
    const local = parseLocalFileHref(href, baseCwd);
    if (local) {
      const lineBadge = local.lineSuffix ? `<span class="md-file-line">${esc(local.lineSuffix)}</span>` : '';
      return `<button type="button" class="md-file-pill btn-open-file" data-abs="${esc(local.absPath)}" title="${esc(local.displayHref)}"><span aria-hidden="true">📄</span><span class="md-file-label">${labelHtml}</span>${lineBadge}</button>`;
    }
    const cleanHref = (href || '').trim();
    if (/^(?:https?:|mailto:)/i.test(cleanHref)) {
      const safeTitle = title ? ` title="${esc(title)}"` : ` title="${esc(cleanHref)}"`;
      return `<a class="md-ext-link" href="${esc(cleanHref)}" data-ext-href="${esc(cleanHref)}"${safeTitle} target="_blank" rel="noopener noreferrer">${labelHtml}</a>`;
    }
    return `<span>${labelHtml}</span>`;
  };

  let html: string;
  try {
    markdownParseCount += 1;
    const md = new Marked({
      gfm: true,
      breaks: false,
      renderer,
    });
    html = String(md.parse(normalized));
  } catch {
    html = `<pre>${esc(normalized)}</pre>`;
  }

  markdownCache.set(cacheKey, html);
  if (markdownCache.size > MAX_MARKDOWN_CACHE_ENTRIES) {
    const oldest = markdownCache.keys().next().value;
    if (oldest !== undefined) markdownCache.delete(oldest);
  }
  return html;
}

export function renderColoredDiff(patch: string): string {
  if (!patch) return '<div class="muted" style="padding:6px 8px;">暂无行级 diff 详情</div>';
  return patch
    .split('\n')
    .map((line) => {
      let cls = 'diff-line';
      if (line.startsWith('+') && !line.startsWith('+++')) cls += ' diff-add';
      else if (line.startsWith('-') && !line.startsWith('---')) cls += ' diff-del';
      else if (line.startsWith('@@')) cls += ' diff-hunk';
      return `<div class="${cls}">${esc(line)}</div>`;
    })
    .join('');
}

export function unwrapShellWrapper(rawCmd: string): string {
  let cmd = rawCmd.trim();
  for (let i = 0; i < 2; i++) {
    const m = cmd.match(/^\/bin\/(?:z|ba)?sh\s+-lc\s+([\s\S]+)$/);
    if (!m) break;
    let inner = m[1].trim();
    if (inner.length >= 2 && ((inner.startsWith('"') && inner.endsWith('"')) || (inner.startsWith("'") && inner.endsWith("'")))) {
      const quote = inner[0];
      inner = inner.slice(1, -1);
      if (quote === '"') {
        inner = inner.replace(/\\"/g, '"').replace(/\\\\/g, '\\');
      } else {
        inner = inner.replace(/'\\''/g, "'");
      }
    }
    cmd = inner.trim();
  }
  return cmd;
}

export interface ParsedShellCommand {
  command: string;
  output: string;
  exitCode: number | null;
}

export function parseShellCommand(raw: string, meta?: CommandMeta): ParsedShellCommand {
  if (meta && typeof meta.command === 'string' && meta.command.trim()) {
    return {
      command: unwrapShellWrapper(meta.command),
      output: (meta.output || '').trim(),
      exitCode: typeof meta.exit_code === 'number' ? meta.exit_code : null,
    };
  }
  const text = (raw || '').trim();
  const lines = text.split('\n');
  let first = (lines[0] || '').replace(/^\$\s*/, '').trim();
  let exitCode: number | null = null;
  const exitMatch = first.match(/^(.*?)\s+\(exit=(-?\d+)\)$/);
  if (exitMatch) {
    first = exitMatch[1].trim();
    const parsed = Number.parseInt(exitMatch[2], 10);
    if (!Number.isNaN(parsed)) exitCode = parsed;
  }
  const output = lines.slice(1).join('\n').trim();
  return {
    command: unwrapShellWrapper(first),
    output,
    exitCode,
  };
}

export function cleanShellCmd(raw: string, meta?: CommandMeta): string {
  const parsed = parseShellCommand(raw, meta);
  const singleLine = parsed.command.replace(/\s+/g, ' ').trim();
  const suffix = parsed.exitCode !== null ? ` (exit=${parsed.exitCode})` : '';
  return `${singleLine}${suffix}`;
}

export function renderCommandCard(raw: string, meta?: CommandMeta): string {
  const parsed = parseShellCommand(raw, meta);
  const exitHtml =
    parsed.exitCode !== null
      ? `<span class="cmd-exit ${parsed.exitCode === 0 ? 'cmd-exit-ok' : 'cmd-exit-err'}">exit ${parsed.exitCode}</span>`
      : '';
  const outputHtml = parsed.output ? `<pre class="cmd-output">${esc(parsed.output)}</pre>` : '';
  return `
    <div class="cmd-card">
      <div class="cmd-head">
        <code class="cmd-line">${esc(parsed.command || '(empty command)')}</code>
        ${exitHtml}
      </div>
      ${outputHtml}
    </div>
  `;
}

export function humanizeStep(ev: FullEvent): { badge: string; title: string; isMarkdown: boolean; isCommand: boolean } {
  if (ev.kind === 'reasoning') {
    const first = ev.detail.replace(/\*\*/g, '').split('\n')[0].trim();
    return { badge: '思考', title: clipChars(first || '推理分析', 72), isMarkdown: true, isCommand: false };
  }
  if (ev.kind === 'agent_message') {
    const first = ev.detail.replace(/[#*`]/g, '').split('\n')[0].trim();
    return { badge: '结论', title: clipChars(first || '阶段输出', 72), isMarkdown: true, isCommand: false };
  }
  if (ev.kind.startsWith('command.')) {
    const cmd = cleanShellCmd(ev.detail, ev.meta);
    return {
      badge: ev.kind === 'command.started' ? '执行中' : '命令',
      title: clipChars(cmd, 72),
      isMarkdown: false,
      isCommand: true,
    };
  }
  if (ev.kind.startsWith('file.')) {
    return { badge: '文件', title: clipChars(ev.detail.split('\n')[0].trim() || '文件变更', 72), isMarkdown: false, isCommand: false };
  }
  if (ev.kind === 'error') {
    return { badge: '错误', title: clipChars(ev.detail.split('\n')[0].trim(), 72), isMarkdown: false, isCommand: false };
  }
  if (ev.kind === 'turn.completed') {
    return { badge: '完成', title: '本轮执行完成', isMarkdown: false, isCommand: false };
  }
  return { badge: ev.kind, title: clipChars(ev.detail, 72), isMarkdown: false, isCommand: false };
}

export function formatAgeSeconds(nowMs: number, tsSec: number | null | undefined): string {
  if (typeof tsSec !== 'number' || !Number.isFinite(tsSec) || tsSec <= 0) return '-';
  const diff = Math.max(0, Math.round(nowMs / 1000 - tsSec));
  if (diff < 60) return `${diff}s 前`;
  const mins = Math.floor(diff / 60);
  const secs = diff % 60;
  return `${mins}m${secs}s 前`;
}

export function formatStepProgress(visibleCount: number, retainedCount: number, lifetimeSteps: number): string {
  if (lifetimeSteps > retainedCount) {
    return `共 ${lifetimeSteps} 步 · 显示 ${visibleCount} / 保留最近 ${retainedCount} 步`;
  }
  return `${visibleCount}/${retainedCount} 步`;
}

export function buildMilestoneSummary(job: JobDetail): string {
  const events = job.full_events || [];
  let lastCmd: ParsedShellCommand | null = null;
  for (let i = events.length - 1; i >= 0; i--) {
    if (events[i].kind === 'command.completed') {
      lastCmd = parseShellCommand(events[i].detail, events[i].meta);
      break;
    }
  }
  const parts: string[] = [];
  if (lastCmd) {
    const code = lastCmd.exitCode !== null ? ` (exit ${lastCmd.exitCode})` : '';
    parts.push(`最近命令: ${clipChars(lastCmd.command.replace(/\s+/g, ' '), 48)}${code}`);
  }
  const fileCount = (job.changed_files || []).length;
  parts.push(`改动文件: ${fileCount}`);
  const errCount = (job.errors || []).length;
  if (errCount > 0) parts.push(`告警/错误: ${errCount}`);
  return parts.join(' · ');
}
