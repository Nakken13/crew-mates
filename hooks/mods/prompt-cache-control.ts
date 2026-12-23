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
  /** true as soon as a 1h write has been observed: no more downgrade to 5 min afterwards. */
  saw1h: boolean;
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
  // Default 1h: turn.complete does carry the 1h/5m write split, but a 5m write does not prove a 5 min prefix.
  ttlSeconds: 3600,
  saw1h: false,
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

  if (expiryMs === null) {
    const label = engine ? `${ttlLabel}, nothing cached` : 'unknown';
    const readFmt = formatCompactTokens(promptCacheState.lastCacheReadTokens);
    const writeFmt = formatCompactTokens(promptCacheState.lastCacheCreationTokens);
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
  const readFmt = formatCompactTokens(promptCacheState.lastCacheReadTokens);
  const writeFmt = formatCompactTokens(promptCacheState.lastCacheCreationTokens);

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

async function refreshEngineCache($: ModApi): Promise<void> {
  try {
    const cache = (await $.session?.usage())?.promptCache;
    if (cache?.ttl !== '5m' && cache?.ttl !== '1h') {
      promptCacheState.engine = null;
      return;
    }
    const cause = Array.isArray(cache.lastMissCauses) ? cache.lastMissCauses[0] : undefined;
    promptCacheState.engine = {
      ttl: cache.ttl,
      expiresAtMs: Number.isFinite(cache.expiresAt) ? cache.expiresAt : null,
      lastMissCause: typeof cause === 'string' ? cause : null,
    };
  } catch {
    // reading unavailable: keep the previous one, its expiry is an absolute time
  }
}

let countdownInterval: ReturnType<typeof setInterval> | null = null;

function stopCountdownTimer(): void {
  if (countdownInterval !== null) {
    clearInterval(countdownInterval);
    countdownInterval = null;
  }
}

export function registerPromptCacheControl(on: ModRegistrar): void {
  on('session.start', async ($, e, next) => {
    const envTtl = $.env.get('CLAUDE_CACHE_TTL');
    promptCacheState.ttlSeconds = 3600;
    promptCacheState.saw1h = false;
    if (envTtl && ['5m', '5min', '300'].includes(envTtl.toLowerCase())) {
      promptCacheState.ttlSeconds = 300;
    }

    promptCacheState.engine = null;
    promptCacheState.lastRefreshAtMs = null;
    promptCacheState.alertedExpiryMs = null;
    await refreshEngineCache($);

    stopCountdownTimer();
    let ticks = 0;
    const timer = setInterval(async () => {
      ticks += 1;
      const needsAlert = () =>
        computePromptCacheStatus().isExpiringSoon && promptCacheState.alertedExpiryMs !== cacheExpiryMs();
      // Each request moves the expiry, inside a turn too: re-read now and then, and always before alerting.
      if (needsAlert() || ticks % ENGINE_REFRESH_TICKS === 0) {
        await refreshEngineCache($);
        if (countdownInterval !== timer) return; // session ended or restarted meanwhile
      }
      const expiryMs = cacheExpiryMs();
      if (expiryMs === null) return;
      if (needsAlert()) {
        promptCacheState.alertedExpiryMs = expiryMs;
        $.ui.toast(
          `⚠️ Prompt cache expires in ${computePromptCacheStatus().remainingSeconds}s (< 60s) — run your turn or /compact!`,
        );
      }
      if (Date.now() < expiryMs + 2_000) $.ui.invalidate('ui.render');
    }, 1000);
    countdownInterval = timer;
    (countdownInterval as unknown as { unref?: () => void })?.unref?.();

    return next(e);
  });

  on('turn.complete', async ($, e, next) => {
    const envTtl = $.env.get('CLAUDE_CACHE_TTL');
    const usage = extractTurnUsage(e as Record<string, unknown>, envTtl);
    await refreshEngineCache($);

    promptCacheState.sessionCacheReadTokens += usage.cacheReadInputTokens;
    promptCacheState.sessionCacheCreationTokens += usage.cacheCreationInputTokens;

    crewRuntimeState.totalCacheReadTokens = promptCacheState.sessionCacheReadTokens;
    crewRuntimeState.totalCacheCreationTokens = promptCacheState.sessionCacheCreationTokens;

    // A subagent has its own prefix: it counts in the session totals, never in the main cache countdown.
    if (isSubagentEvent(e)) {
      $.ui.invalidate('ui.render');
      return next(e);
    }

    // A lone 5m write proves nothing: Claude Code writes small 5m blocks even when the prefix is on 1h.
    // So the estimate never downgrades on observation; 5 min only via CLAUDE_CACHE_TTL=5m (session.start).
    if (usage.ttlDetected && usage.ttlSeconds >= 3600) {
      promptCacheState.saw1h = true;
      if (!envTtl || !['5m', '5min', '300'].includes(envTtl.toLowerCase())) {
        promptCacheState.ttlSeconds = 3600;
      }
    }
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
    stopCountdownTimer();
    return next(e);
  });

  on('ui.render', { component: 'Pane' }, async ($, e, next) => {
    if (resolvePaneRequestId(e as Record<string, unknown>) !== PANE_META['crew-cache'].id) {
      return next(e);
    }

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
