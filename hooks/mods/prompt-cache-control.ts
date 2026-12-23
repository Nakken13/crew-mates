/**
 * Mod 1 — prompt-cache-control.ts
 *
 * Shows in the cache pane a countdown to the prompt cache's expiry, the likely cause of the last miss and the
 * `cache_read_input_tokens` / `cache_creation_input_tokens` counters.
 * TTL and expiry come from `$.session.usage().promptCache`. On a Claude Code without that field they are
 * estimated (1h, or 5 min if CLAUDE_CACHE_TTL=5m) and marked `~`.
 * Immediate visual alert if the cache is about to expire (< 60s).
 *
 * 100% local / 0-token.
 */

import {
  crewRuntimeState,
  PANE_META,
  resolvePaneRequestId,
  extractTurnUsage,
  formatCompactTokens,
  formatCountdownClock,
  ensurePoller,
  isSubagentEvent,
  type ModApi,
  type ModRegistrar,
} from './shared.ts';

/** The engine's own reading of the main conversation's cache. */
export interface EnginePromptCache {
  ttl: '5m' | '1h';
  /** Epoch ms; null when nothing is cached. */
  expiresAtMs: number | null;
  lastMissCause: string | null;
}

export interface PromptCacheControlState {
  /** null: `promptCache` absent (no response yet, or an older Claude Code) -> estimate. */
  engine: EnginePromptCache | null;
  /** Estimated TTL, used only without an engine reading. */
  ttlSeconds: number;
  lastRefreshAtMs: number | null;
  lastCacheReadTokens: number;
  lastCacheCreationTokens: number;
  sessionCacheReadTokens: number;
  sessionCacheCreationTokens: number;
  /** Expiry already announced by a toast. */
  alertedExpiryMs: number | null;
}

export const promptCacheState: PromptCacheControlState = {
  engine: null,
  // Estimate: 1h unless CLAUDE_CACHE_TTL=5m. The 1h/5m write split of turn.complete is no use here: Claude Code
  // also writes small 5m blocks when the prefix is on 1h.
  ttlSeconds: 3600,
  lastRefreshAtMs: null,
  lastCacheReadTokens: 0,
  lastCacheCreationTokens: 0,
  sessionCacheReadTokens: 0,
  sessionCacheCreationTokens: 0,
  alertedExpiryMs: null,
};

export interface FormattedCacheStatus {
  visible: boolean;
  ttlLabel: '5 min' | '1h';
  remainingSeconds: number;
  isWarm: boolean;
  isExpiringSoon: boolean;
  isExpired: boolean;
  hitRatePercent: number;
  color: string;
  bold: boolean;
  line: string;
}

/** Epoch ms of the expiry (engine reading, else estimate), or null when there is nothing to count down to. */
function cacheExpiryMs(): number | null {
  const { engine, lastRefreshAtMs, ttlSeconds } = promptCacheState;
  if (engine) return engine.expiresAtMs;
  return lastRefreshAtMs === null ? null : lastRefreshAtMs + ttlSeconds * 1000;
}

export function computePromptCacheStatus(nowMs = Date.now()): FormattedCacheStatus {
  const { engine } = promptCacheState;
  const is1h = engine ? engine.ttl === '1h' : promptCacheState.ttlSeconds >= 3600;
  const ttlLabel: '5 min' | '1h' = is1h ? '1h' : '5 min';
  const expiryMs = cacheExpiryMs();
  const readFmt = formatCompactTokens(promptCacheState.lastCacheReadTokens);
  const writeFmt = formatCompactTokens(promptCacheState.lastCacheCreationTokens);

  if (expiryMs === null) {
    const label = engine ? `${ttlLabel}, nothing cached` : 'unknown';
    return {
      visible: true,
      ttlLabel,
      remainingSeconds: 0,
      isWarm: false,
      isExpiringSoon: false,
      isExpired: false,
      hitRatePercent: 0,
      color: 'gray',
      bold: false,
      line: `🧊 Cache (${label}) --:-- | cache_read: ${readFmt} · cache_creation: ${writeFmt}`,
    };
  }

  const remainingSeconds = Math.max(0, Math.ceil((expiryMs - nowMs) / 1000));
  const isExpired = remainingSeconds === 0;
  const isExpiringSoon = remainingSeconds > 0 && remainingSeconds < 60;
  const isWarm = remainingSeconds >= 60;

  const totalCache =
    promptCacheState.sessionCacheReadTokens + promptCacheState.sessionCacheCreationTokens;
  const hitRatePercent =
    totalCache > 0
      ? Math.floor((promptCacheState.sessionCacheReadTokens / totalCache) * 100)
      : 0;

  const approx = engine ? '' : '~';
  const shownTtl = `${approx}${ttlLabel}`;
  const clock = `${approx}${formatCountdownClock(remainingSeconds)}`;

  let prefix = `🔥 Cache (${shownTtl}) ${clock}`;
  let color = 'green';
  let bold = false;

  if (isExpiringSoon) {
    prefix = `⚠️ CACHE EXPIRE <60s (${shownTtl}) ${clock}`;
    color = remainingSeconds <= 20 ? 'red' : 'yellow';
    bold = true;
  } else if (isExpired) {
    prefix = `❄️ Cache expired (${shownTtl}) 00:00`;
    color = 'gray';
    bold = false;
  }

  const line = `${prefix} | cache_read: ${readFmt} · cache_creation: ${writeFmt} (hit ${hitRatePercent}%)`;

  return {
    visible: true,
    ttlLabel,
    remainingSeconds,
    isWarm,
    isExpiringSoon,
    isExpired,
    hitRatePercent,
    color,
    bold,
    line,
  };
}

/** Period of the engine re-read, in 1 s timer ticks. */
const ENGINE_REFRESH_TICKS = 5;

/** Resolves false when the reading failed; the previous one is then kept, its expiry being an absolute time. */
async function refreshEngineCache($: ModApi): Promise<boolean> {
  try {
    const cache = (await $.session?.usage())?.promptCache;
    if (cache?.ttl !== '5m' && cache?.ttl !== '1h') {
      promptCacheState.engine = null;
      return true;
    }
    const cause = Array.isArray(cache.lastMissCauses) ? cache.lastMissCauses[0] : undefined;
    promptCacheState.engine = {
      ttl: cache.ttl,
      expiresAtMs: Number.isFinite(cache.expiresAt) ? cache.expiresAt : null,
      lastMissCause: typeof cause === 'string' ? cause : null,
    };
    return true;
  } catch {
    return false;
  }
}

/** Forgets the current conversation's cache (a new one starts); the session totals stay. */
export function resetCacheReading(): void {
  promptCacheState.engine = null;
  promptCacheState.lastRefreshAtMs = null;
  promptCacheState.lastCacheReadTokens = 0;
  promptCacheState.lastCacheCreationTokens = 0;
  promptCacheState.alertedExpiryMs = null;
}

let ticks = 0;

/** One second of the countdown: redraws the pane, alerts once per expiry. */
export async function tickCountdown($: ModApi): Promise<void> {
  ticks += 1;
  const hadExpiry = cacheExpiryMs() !== null;
  const needsAlert = () =>
    computePromptCacheStatus().isExpiringSoon && promptCacheState.alertedExpiryMs !== cacheExpiryMs();
  // Each request moves the expiry, inside a turn too: re-read now and then, and always before alerting.
  if (needsAlert() || ticks % ENGINE_REFRESH_TICKS === 0) await refreshEngineCache($);

  const expiryMs = cacheExpiryMs();
  if (expiryMs === null) {
    if (hadExpiry) $.ui.invalidate('ui.render');
    return;
  }
  if (needsAlert()) {
    promptCacheState.alertedExpiryMs = expiryMs;
    $.ui.toast(
      `⚠️ Prompt cache expires in ${computePromptCacheStatus().remainingSeconds}s (< 60s) — run your turn or /compact!`,
    );
  }
  if (Date.now() < expiryMs + 2_000) $.ui.invalidate('ui.render');
}

function ensureCountdown($: ModApi): void {
  ensurePoller('crew-cache', () => tickCountdown($), 1000);
}

export function registerPromptCacheControl(on: ModRegistrar): void {
  on('session.start', async ($, e, next) => {
    const envTtl = $.env.get('CLAUDE_CACHE_TTL');
    promptCacheState.ttlSeconds = 3600;
    if (envTtl && ['5m', '5min', '300'].includes(envTtl.toLowerCase())) {
      promptCacheState.ttlSeconds = 300;
    }

    resetCacheReading();
    await refreshEngineCache($);
    ensureCountdown($);
    return next(e);
  });

  on('turn.complete', async ($, e, next) => {
    const usage = extractTurnUsage(e as Record<string, unknown>);

    promptCacheState.sessionCacheReadTokens += usage.cacheReadInputTokens;
    promptCacheState.sessionCacheCreationTokens += usage.cacheCreationInputTokens;

    crewRuntimeState.totalCacheReadTokens = promptCacheState.sessionCacheReadTokens;
    crewRuntimeState.totalCacheCreationTokens = promptCacheState.sessionCacheCreationTokens;

    // A subagent has its own prefix: it counts in the session totals, never in the main cache countdown.
    if (isSubagentEvent(e)) {
      $.ui.invalidate('ui.render');
      return next(e);
    }

    // This turn moved the expiry: on a failed read the old one is wrong, the estimate is closer.
    if (!(await refreshEngineCache($))) promptCacheState.engine = null;
    ensureCountdown($);

    promptCacheState.lastCacheReadTokens = usage.cacheReadInputTokens;
    promptCacheState.lastCacheCreationTokens = usage.cacheCreationInputTokens;

    if (
      usage.cacheReadInputTokens > 0 ||
      usage.cacheCreationInputTokens > 0 ||
      usage.inputTokens > 0
    ) {
      promptCacheState.lastRefreshAtMs = Date.now();
    }

    $.ui.invalidate('ui.render');
    return next(e);
  });

  on('session.end', async (_$, e, next) => {
    // The countdown goes on: a /clear ends the session, the process continues, no session.start follows.
    resetCacheReading();
    return next(e);
  });

  on('ui.render', { component: 'Pane' }, async ($, e, next) => {
    if (resolvePaneRequestId(e as Record<string, unknown>) !== PANE_META['crew-cache'].id) {
      return next(e);
    }

    // After /reload-plugins neither session.start nor turn.complete fires: read and count down from the first render.
    if (cacheExpiryMs() === null) await refreshEngineCache($);
    ensureCountdown($);
    const status = computePromptCacheStatus(Date.now());
    const missCause = promptCacheState.engine?.lastMissCause;
    const { Box, Text } = $.ui.resolve(e);
    return Box({
      flexDirection: 'column',
      padding: 1,
      gap: 1,
      children: [
        Text({ bold: true, color: 'cyan', children: [PANE_META['crew-cache'].title] }),
        Text({
          color: status.color,
          bold: status.bold,
          dimColor: cacheExpiryMs() === null,
          children: [status.line],
        }),
        ...(missCause
          ? [Text({ dimColor: true, children: [`Last miss: ${missCause.replace(/_/g, ' ')}`] })]
          : []),
      ],
    });
  });
}

export const register = registerPromptCacheControl;
