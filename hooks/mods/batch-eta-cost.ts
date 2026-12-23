/**
 * Mod 10 — batch-eta-cost.ts (Completion estimate)
 *
 * Computes the average execution speed of the completed tasks of the current
 * batch to display a real-time estimate:
 * `⏱️ ETA: ~8 min (~45k tokens left)`
 *
 * Locally persists the metrics of completed tasks in
 * `.claude/crew-batch-metrics.json` (no LLM call, 100% local / 0-token).
 */

import {
  crewRuntimeState,
  extractTurnDurationMs,
  extractTurnUsage,
  filterCrewTaskSlugs,
  formatCompactTokens,
  formatEtaMinutes,
  isSubagentEvent,
  joinPath,
  parseClaudeBatch,
  type ModApi,
  type NormalizedTurnUsage,
  type ModRegistrar,
} from './shared.ts';

export const BATCH_METRICS_REL_PATH = '.claude/crew-batch-metrics.json';

/** Raw token counts, one per usage class (no price weighting). */
export interface TokenClasses {
  input: number;
  output: number;
  cacheRead: number;
  cacheWrite: number;
}

export interface CompletedTaskMetric {
  slug: string;
  batchKey: string;
  /** Wall clock from first sight to closure, idle time included. */
  durationMs: number;
  /** Weighted (cache reads x0.1); raw counts are in `tokens`. */
  tokensUsed: number;
  completedAtMs: number;
  /** Absent on records written before active time existed. */
  startedAtMs?: number;
  /** Sum of the main turns' durations. Absent when the run was not measured from its start. */
  activeMs?: number;
  tokens?: TokenClasses;
}

export interface InFlightTaskMetric {
  slug: string;
  batchKey: string;
  startedAtMs: number;
  tokensUsed: number;
  activeMs?: number;
  tokens?: TokenClasses;
}

export interface BatchMetricsFile {
  completedTasks: CompletedTaskMetric[];
  inFlightTasks: Record<string, InFlightTaskMetric>;
}

export interface BatchEtaSnapshot {
  batchKey: string | null;
  remainingTasksCount: number;
  estimatedRemainingMs: number | null;
  estimatedRemainingTokens: number | null;
  isComplete: boolean;
  line: string | null;
}

export const batchEtaState: {
  metrics: BatchMetricsFile;
  snapshot: BatchEtaSnapshot;
  /** Run this session works on: its closing turn completes after the task has left the crew state. */
  ownRun: { slug: string; startedAtMs: number } | null;
} = {
  metrics: {
    completedTasks: [],
    inFlightTasks: {},
  },
  snapshot: {
    batchKey: null,
    remainingTasksCount: 0,
    estimatedRemainingMs: null,
    estimatedRemainingTokens: null,
    isComplete: false,
    line: null,
  },
  ownRun: null,
};

function startOf(record: CompletedTaskMetric): number {
  return record.startedAtMs ?? record.completedAtMs - record.durationMs;
}

/**
 * Collapses records of the same run, keeping the one with the most tokens. Two completions belong to
 * the same run when the later one started before the earlier one completed (a reopened task starts after).
 */
function collapseDuplicates(records: CompletedTaskMetric[]): CompletedTaskMetric[] {
  const lastRun = new Map<string, { kept: CompletedTaskMetric; endMs: number }>();
  const dropped = new Set<CompletedTaskMetric>();
  for (const record of [...records].sort((a, b) => a.completedAtMs - b.completedAtMs)) {
    const run = lastRun.get(record.slug);
    if (!run || startOf(record) > run.endMs) {
      lastRun.set(record.slug, { kept: record, endMs: record.completedAtMs });
      continue;
    }
    run.endMs = record.completedAtMs;
    if (record.tokensUsed > run.kept.tokensUsed) {
      dropped.add(run.kept);
      run.kept = record;
    } else {
      dropped.add(record);
    }
  }
  return records.filter((record) => !dropped.has(record));
}

/** Record of the run of `slug` that began at `startedAtMs`, once completed (by any session). */
function completedRunOf(
  metrics: BatchMetricsFile,
  slug: string,
  startedAtMs: number,
): CompletedTaskMetric | undefined {
  return metrics.completedTasks.find((t) => t.slug === slug && t.completedAtMs >= startedAtMs);
}

/** An open task may start a run; a closed one only if it was never recorded (first seen as it closes). */
function mayStartRun(
  metrics: BatchMetricsFile,
  slug: string,
  isOpen: (slug: string) => boolean,
): boolean {
  return isOpen(slug) || !metrics.completedTasks.some((t) => t.slug === slug);
}

function newInFlight(slug: string, batchKey: string, startedAtMs: number): InFlightTaskMetric {
  return {
    slug,
    batchKey,
    startedAtMs,
    tokensUsed: 0,
    activeMs: 0,
    tokens: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
  };
}

/** Adds a turn to a run, in flight or already recorded. */
function creditTurn(
  run: InFlightTaskMetric | CompletedTaskMetric,
  usage: NormalizedTurnUsage,
  turnTokens: number,
  turnActiveMs: number,
): void {
  run.tokensUsed += turnTokens;
  // Entries started by an older version have no such fields: a partial sum would mislead.
  if (run.activeMs !== undefined) run.activeMs += turnActiveMs;
  if (run.tokens) {
    run.tokens.input += usage.inputTokens;
    run.tokens.output += usage.outputTokens;
    run.tokens.cacheRead += usage.cacheReadInputTokens;
    run.tokens.cacheWrite += usage.cacheCreationInputTokens;
  }
}

/** The run this session is working on, or null when no task is active. */
function activeRun(metrics: BatchMetricsFile): { slug: string; startedAtMs: number } | null {
  const slug = crewRuntimeState.activeTaskSlug;
  const inflight = slug ? metrics.inFlightTasks[slug] : undefined;
  return slug && inflight ? { slug, startedAtMs: inflight.startedAtMs } : null;
}

/** Tells whether a task is still open: in an open folder and not struck in CLAUDE_BATCH.md. */
async function readOpenTasks(
  $: ModApi,
  projectRoot = crewRuntimeState.projectRoot || '.',
  mainRoot = crewRuntimeState.mainRoot || projectRoot,
): Promise<(slug: string) => boolean> {
  const readBatchMd = async (): Promise<string> =>
    (await $.fs.read(joinPath(projectRoot, 'crew/CLAUDE_BATCH.md')).catch(() => '')) ||
    (await $.fs.read(joinPath(mainRoot, 'crew/CLAUDE_BATCH.md')).catch(() => ''));
  const folders = ['crew/TODO', 'crew/CURRENT_TASKS', 'crew/PAUSED'].map((f) => joinPath(mainRoot, f));
  if (projectRoot !== mainRoot) folders.push(joinPath(projectRoot, 'crew/CURRENT_TASKS'));

  const [batchMd, ...listings] = await Promise.all([
    readBatchMd(),
    ...folders.map((folder) => $.fs.list(folder).catch(() => [])),
  ]);
  const present = new Set(listings.flatMap((entries) => filterCrewTaskSlugs(entries)));
  const struck = new Set(
    parseClaudeBatch(batchMd).sections.flatMap((sec) =>
      sec.tasks.filter((t) => t.closed).map((t) => t.slug),
    ),
  );
  return (slug) => present.has(slug) && !struck.has(slug);
}

export function parseBatchMetrics(jsonText: string): BatchMetricsFile {
  if (!jsonText || !jsonText.trim()) {
    return { completedTasks: [], inFlightTasks: {} };
  }
  try {
    const parsed = JSON.parse(jsonText) as Partial<BatchMetricsFile>;
    const completedTasks = Array.isArray(parsed.completedTasks)
      ? parsed.completedTasks.filter(
          (item): item is CompletedTaskMetric =>
            Boolean(
              item &&
                typeof item.slug === 'string' &&
                typeof item.durationMs === 'number' &&
                typeof item.tokensUsed === 'number' &&
                typeof item.completedAtMs === 'number',
            ),
        )
      : [];
    const inFlightTasks = Object.fromEntries(
      Object.entries(parsed.inFlightTasks ?? {}).filter(
        ([, item]) =>
          item && typeof item.startedAtMs === 'number' && typeof item.tokensUsed === 'number',
      ),
    );
    return { completedTasks: collapseDuplicates(completedTasks), inFlightTasks };
  } catch {
    return { completedTasks: [], inFlightTasks: {} };
  }
}

export function computeBatchEta(params: {
  batchKey: string | null;
  batchTotalTasks: number;
  batchDoneTasks: number;
  activeTaskSlug: string | null;
  activeTaskDone: number;
  activeTaskTotal: number;
  metrics: BatchMetricsFile;
  nowMs?: number;
}): BatchEtaSnapshot {
  const {
    batchKey,
    batchTotalTasks,
    batchDoneTasks,
    activeTaskSlug,
    activeTaskDone,
    activeTaskTotal,
    metrics,
    nowMs = Date.now(),
  } = params;

  if (!batchKey || batchTotalTasks <= 0) {
    return {
      batchKey: null,
      remainingTasksCount: 0,
      estimatedRemainingMs: null,
      estimatedRemainingTokens: null,
      isComplete: false,
      line: null,
    };
  }

  const remainingWholeTasks = Math.max(0, batchTotalTasks - batchDoneTasks);
  if (remainingWholeTasks === 0) {
    const doneLine = '⏱️ ETA: done ✅ (0 tokens left)';
    return {
      batchKey,
      remainingTasksCount: 0,
      estimatedRemainingMs: 0,
      estimatedRemainingTokens: 0,
      isComplete: true,
      line: doneLine,
    };
  }

  // Prefer completed tasks from the active batch; fall back to historical completed tasks across batches
  const batchCompleted = metrics.completedTasks.filter((t) => t.batchKey === batchKey);
  const samplePool = batchCompleted.length > 0 ? batchCompleted : metrics.completedTasks;

  // Active time beats wall clock (idle nights included) wherever some is available.
  const hasActive = (t: { activeMs?: number }): boolean => (t.activeMs ?? 0) > 0;
  const activePool = [samplePool, metrics.completedTasks]
    .map((pool) => pool.filter(hasActive))
    .find((pool) => pool.length > 0);
  const inflight = activeTaskSlug ? metrics.inFlightTasks[activeTaskSlug] : undefined;
  const ratio = activeTaskTotal > 0 ? activeTaskDone / activeTaskTotal : 0;

  let avgDurationMs: number | null = null;
  let avgTokens: number | null = null;

  if (samplePool.length > 0) {
    const sampleMs = (t: CompletedTaskMetric): number =>
      Math.max(1_000, activePool ? (t.activeMs ?? 0) : t.durationMs);
    const durationPool = activePool ?? samplePool;
    const sumDur = durationPool.reduce((acc, t) => acc + sampleMs(t), 0);
    const sumTok = samplePool.reduce((acc, t) => acc + Math.max(0, t.tokensUsed), 0);
    avgDurationMs =
      !activePool && inflight && hasActive(inflight) && ratio > 0
        ? Math.max(5_000, inflight.activeMs ?? 0) / ratio
        : sumDur / durationPool.length;
    avgTokens = sumTok / samplePool.length;
  } else if (inflight && ratio > 0) {
    // Bootstrap estimate from current task's checkbox progress when 0 tasks in batch are finished yet
    const elapsed = hasActive(inflight) ? (inflight.activeMs ?? 0) : nowMs - inflight.startedAtMs;
    avgDurationMs = Math.max(5_000, elapsed) / ratio;
    avgTokens = inflight.tokensUsed / ratio;
  }

  if (avgDurationMs === null || avgTokens === null) {
    return {
      batchKey,
      remainingTasksCount: remainingWholeTasks,
      estimatedRemainingMs: null,
      estimatedRemainingTokens: null,
      isComplete: false,
      line: `⏱️ ETA: calibrating (${remainingWholeTasks} task(s) remaining)`,
    };
  }

  // Account for partial completion of the currently running task
  const activeTaskFractionDone =
    activeTaskSlug && activeTaskTotal > 0
      ? Math.min(0.95, Math.max(0, activeTaskDone / activeTaskTotal))
      : 0;
  const effectiveRemainingTasks = Math.max(0.05, remainingWholeTasks - activeTaskFractionDone);

  const estimatedRemainingMs = Math.round(avgDurationMs * effectiveRemainingTasks);
  const estimatedRemainingTokens = Math.round(avgTokens * effectiveRemainingTasks);

  const etaFmt = formatEtaMinutes(estimatedRemainingMs);
  const tokFmt = formatCompactTokens(estimatedRemainingTokens);
  const line = `⏱️ ETA: ${etaFmt} (~${tokFmt} tokens left)`;

  return {
    batchKey,
    remainingTasksCount: remainingWholeTasks,
    estimatedRemainingMs,
    estimatedRemainingTokens,
    isComplete: false,
    line,
  };
}

export function registerBatchEtaCost(on: ModRegistrar): void {
  // Task switch refused during this turn: spares the disk checks on each following tool call.
  let declinedSwitch: string | null = null;

  on('session.start', async ($, e, next) => {
    const projectRoot = $.env.get('CLAUDE_PROJECT_DIR') || crewRuntimeState.projectRoot || '.';
    const mainRoot = crewRuntimeState.mainRoot || projectRoot;

    const rawMetrics = await $.fs
      .read(joinPath(mainRoot, BATCH_METRICS_REL_PATH))
      .catch(() => '');
    batchEtaState.metrics = parseBatchMetrics(rawMetrics);

    const nowMs = Date.now();
    const activeSlug = crewRuntimeState.activeTaskSlug;
    if (activeSlug && !batchEtaState.metrics.inFlightTasks[activeSlug]) {
      // A resumed session may still name a task that is already closed: not a new run.
      const isOpen = await readOpenTasks($, projectRoot, mainRoot);
      if (mayStartRun(batchEtaState.metrics, activeSlug, isOpen)) {
        batchEtaState.metrics.inFlightTasks[activeSlug] = newInFlight(
          activeSlug,
          crewRuntimeState.activeBatchKey || 'default',
          nowMs,
        );
      }
    }
    batchEtaState.ownRun = activeRun(batchEtaState.metrics);

    const snap = computeBatchEta({
      batchKey: crewRuntimeState.activeBatchKey,
      batchTotalTasks: crewRuntimeState.activeBatchTotalTasks,
      batchDoneTasks: crewRuntimeState.activeBatchDoneTasks,
      activeTaskSlug: crewRuntimeState.activeTaskSlug,
      activeTaskDone: crewRuntimeState.activeTaskDone,
      activeTaskTotal: crewRuntimeState.activeTaskTotal,
      metrics: batchEtaState.metrics,
      nowMs,
    });
    batchEtaState.snapshot = snap;
    crewRuntimeState.etaSummaryLine = snap.line;

    return next(e);
  });

  // A task closed while this session was idle has no claim on the turn that starts now.
  on('turn.start', async ($, e, next) => {
    const { ownRun } = batchEtaState;
    if (!isSubagentEvent(e)) {
      declinedSwitch = null;
      if (ownRun && !(await readOpenTasks($))(ownRun.slug)) batchEtaState.ownRun = null;
    }
    return next(e);
  });

  // A task can start and close within one turn: note it as soon as it becomes active.
  // Limit: a turn is never split, so one that runs several tasks counts whole for the first closed.
  on('tool.call', async ($, e, next) => {
    try {
      const activeSlug = crewRuntimeState.activeTaskSlug;
      const { ownRun, metrics } = batchEtaState;
      const taskSwitch = `${ownRun?.slug ?? ''} > ${activeSlug}`;
      if (activeSlug && activeSlug !== ownRun?.slug && taskSwitch !== declinedSwitch) {
        const isOpen = await readOpenTasks($);
        // A run closed during this turn keeps the turn, whatever task is shown next.
        if (isOpen(activeSlug) && (!ownRun || isOpen(ownRun.slug))) {
          metrics.inFlightTasks[activeSlug] ??= newInFlight(
            activeSlug,
            crewRuntimeState.activeBatchKey || 'default',
            Date.now(),
          );
          batchEtaState.ownRun = activeRun(metrics);
        } else {
          declinedSwitch = taskSwitch;
        }
      }
    } catch {
      // Never block tool execution
    }
    return next(e);
  });

  on('turn.complete', async ($, e, next) => {
    const projectRoot = crewRuntimeState.projectRoot || '.';
    const mainRoot = crewRuntimeState.mainRoot || projectRoot;
    const nowMs = Date.now();

    const isOpen = await readOpenTasks($, projectRoot, mainRoot);

    // Read last, right before the merge: another session may have written meanwhile.
    const rawMetrics = await $.fs
      .read(joinPath(mainRoot, BATCH_METRICS_REL_PATH))
      .catch(() => '');
    const metrics = parseBatchMetrics(rawMetrics);
    // Merge in-memory metrics so nothing is lost if disk write was skipped...
    for (const [slug, inf] of Object.entries(batchEtaState.metrics.inFlightTasks)) {
      if (!metrics.inFlightTasks[slug]) metrics.inFlightTasks[slug] = inf;
    }
    // ...except runs another session has already closed.
    for (const [slug, inf] of Object.entries(metrics.inFlightTasks)) {
      if (completedRunOf(metrics, slug, inf.startedAtMs)) delete metrics.inFlightTasks[slug];
    }

    const usage = extractTurnUsage(e as Record<string, unknown>);
    const turnTokens =
      usage.inputTokens +
      usage.outputTokens +
      usage.cacheCreationInputTokens +
      Math.round(usage.cacheReadInputTokens * 0.1);
    // Subagents run inside a main turn: their tokens count, their duration would count twice.
    const isSubagent = isSubagentEvent(e);
    const turnActiveMs = isSubagent ? 0 : (extractTurnDurationMs(e) ?? 0);

    const activeSlug = crewRuntimeState.activeTaskSlug;
    const activeBatch = crewRuntimeState.activeBatchKey || 'default';
    // The turn that closes a task belongs to it, even though the crew state has already moved on.
    const { ownRun } = batchEtaState;
    const closingRun = ownRun && !isOpen(ownRun.slug) ? ownRun : null;
    const turnSlug = closingRun?.slug ?? activeSlug;

    if (
      turnSlug &&
      !metrics.inFlightTasks[turnSlug] &&
      mayStartRun(metrics, turnSlug, isOpen)
    ) {
      const sessionStartMs = crewRuntimeState.sessionStartedAtMs || nowMs;
      metrics.inFlightTasks[turnSlug] = newInFlight(
        turnSlug,
        activeBatch,
        // Reopened during this session: the new run starts now, not before its previous closure.
        completedRunOf(metrics, turnSlug, sessionStartMs) ? nowMs : sessionStartMs,
      );
    }
    const inFlight = turnSlug ? metrics.inFlightTasks[turnSlug] : undefined;
    if (inFlight && turnSlug === activeSlug) inFlight.batchKey = activeBatch;
    // Another session may have recorded the closure before this session's closing turn ended.
    const run =
      inFlight ??
      (closingRun ? completedRunOf(metrics, closingRun.slug, closingRun.startedAtMs) : undefined);
    if (run) creditTurn(run, usage, turnTokens, turnActiveMs);

    let dirty = Boolean(run && (turnTokens > 0 || turnActiveMs > 0));
    // Only a main turn closes tasks: after a subagent, the running turn still has tokens to add.
    if (!isSubagent) {
      for (const [slug, inflight] of Object.entries(metrics.inFlightTasks)) {
        if (isOpen(slug)) continue;
        metrics.completedTasks.push({
          slug,
          batchKey: inflight.batchKey,
          durationMs: Math.max(1_000, nowMs - inflight.startedAtMs),
          tokensUsed: inflight.tokensUsed,
          completedAtMs: nowMs,
          startedAtMs: inflight.startedAtMs,
          activeMs: inflight.activeMs,
          tokens: inflight.tokens,
        });
        delete metrics.inFlightTasks[slug];
        dirty = true;
      }
      if (metrics.completedTasks.length > 100) {
        metrics.completedTasks.splice(0, metrics.completedTasks.length - 100);
      }
    }

    batchEtaState.metrics = metrics;
    if (!isSubagent) batchEtaState.ownRun = activeRun(metrics);
    if (dirty) {
      await $.fs
        .write(joinPath(mainRoot, BATCH_METRICS_REL_PATH), JSON.stringify(metrics, null, 2) + '\n')
        .catch(() => undefined);
    }

    const snap = computeBatchEta({
      batchKey: crewRuntimeState.activeBatchKey,
      batchTotalTasks: crewRuntimeState.activeBatchTotalTasks,
      batchDoneTasks: crewRuntimeState.activeBatchDoneTasks,
      activeTaskSlug: crewRuntimeState.activeTaskSlug,
      activeTaskDone: crewRuntimeState.activeTaskDone,
      activeTaskTotal: crewRuntimeState.activeTaskTotal,
      metrics,
      nowMs,
    });
    batchEtaState.snapshot = snap;
    crewRuntimeState.etaSummaryLine = snap.line;

    $.ui.invalidate('ui.render');
    return next(e);
  });
}

export const register = registerBatchEtaCost;
