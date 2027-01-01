import { describe, expect, test } from 'claude-code/testing';
import { register } from './register.ts';
import {
  coalesce,
  crewRuntimeState,
  crewUiState,
  ensurePoller,
  parseClaudeBatch,
  stopPollers,
  touchesCrewState,
  type HookHandler,
  type ModApi,
} from './mods/shared.ts';
import { computePromptCacheStatus, promptCacheState, resetCacheReading, tickCountdown } from './mods/prompt-cache-control.ts';
import { computeTokenWeather } from './mods/token-weather.ts';
import { formatTurnRow, turnInspectorState } from './mods/turn-inspector.ts';
import { stackViewerState } from './mods/stack-viewer.ts';
import { agentFlowState } from './mods/agent-flow.ts';
import { crewRadarState, formatCrewRadarLine, formatCrewRadarCompact, pollCrewRadar } from './mods/crew-radar.ts';
import {
  batchProgressState,
  formatBatchProgressSegment,
  formatTaskProgressSegment,
} from './mods/batch-progress.ts';
import { zonesOverlap } from './mods/shared.ts';
import { crewCountState, pollCrewCount } from './mods/crew-count-band.ts';
import { batchBoardState, buildKanbanBoards } from './mods/batch-dependency-graph.ts';
import { fileLockMonitorState } from './mods/file-lock-monitor.ts';
import { batchEtaState, computeBatchEta, parseBatchMetrics } from './mods/batch-eta-cost.ts';

interface HarnessContext {
  files: Map<string, string>;
  dirs: Map<string, string[]>;
  openedPanes: string[];
  closedPanes: string[];
  toasts: string[];
  registeredCommands: string[];
  invalidations: number;
  api: ModApi;
  emit: (event: string, payload?: Record<string, unknown>, matcherKey?: string) => Promise<any>;
}

function createHarness(initialFiles: Record<string, string> = {}): HarnessContext {
  stopPollers(); // a poller left by a previous test must not tick on this harness
  const files = new Map<string, string>(Object.entries(initialFiles));
  const dirs = new Map<string, string[]>();
  const openedPanes: string[] = [];
  const closedPanes: string[] = [];
  const toasts: string[] = [];
  const registeredCommands: string[] = [];
  let invalidations = 0;

  const rebuildDirs = () => {
    dirs.clear();
    for (const fullPath of files.keys()) {
      const norm = fullPath.replace(/\\/g, '/').replace(/^\.\//, '');
      const parts = norm.split('/');
      for (let i = 1; i < parts.length; i += 1) {
        const parent = parts.slice(0, i).join('/');
        const child = parts[i];
        const list = dirs.get(parent) || [];
        if (!list.includes(child)) list.push(child);
        dirs.set(parent, list);
      }
    }
  };
  rebuildDirs();

  const handlers = new Map<string, HookHandler<any, any>>();

  const registrar = (
    event: string,
    matcherOrFn: Record<string, unknown> | HookHandler<any, any>,
    maybeFn?: HookHandler<any, any>,
  ) => {
    if (typeof matcherOrFn === 'function') {
      handlers.set(event, matcherOrFn);
    } else if (maybeFn) {
      const suffix =
        typeof matcherOrFn.component === 'string'
          ? `component=${matcherOrFn.component}`
          : typeof matcherOrFn.command === 'string'
            ? `command=${matcherOrFn.command}`
            : JSON.stringify(matcherOrFn);
      handlers.set(`${event}:${suffix}`, maybeFn);
    }
  };

  register(registrar);

  const api: ModApi = {
    ui: {
      resolve: () => ({
        Box: (props) => ({ type: 'Box', ...props }),
        Text: (props) => ({ type: 'Text', ...props }),
      }),
      invalidate: () => {
        invalidations += 1;
      },
      open: async (opts) => {
        if (!openedPanes.includes(opts.id)) openedPanes.push(opts.id);
        const idx = closedPanes.indexOf(opts.id);
        if (idx >= 0) closedPanes.splice(idx, 1);
      },
      close: async (opts) => {
        closedPanes.push(opts.id);
        const idx = openedPanes.indexOf(opts.id);
        if (idx >= 0) openedPanes.splice(idx, 1);
      },
      toast: (msg) => {
        toasts.push(msg);
      },
    },
    command: {
      register: async (opts) => {
        if (!registeredCommands.includes(opts.name)) {
          registeredCommands.push(opts.name);
        }
      },
    },
    fs: {
      read: async (p) => {
        const norm = p.replace(/\\/g, '/').replace(/^\.\//, '');
        if (!files.has(norm)) throw new Error(`ENOENT: ${norm}`);
        return files.get(norm) || '';
      },
      write: async (p, content) => {
        const norm = p.replace(/\\/g, '/').replace(/^\.\//, '');
        files.set(norm, content);
        rebuildDirs();
      },
      list: async (p) => {
        const norm = p.replace(/\\/g, '/').replace(/^\.\//, '').replace(/\/+$/, '');
        return dirs.get(norm) || [];
      },
      stat: async (p) => {
        const norm = p.replace(/\\/g, '/').replace(/^\.\//, '').replace(/\/+$/, '');
        if (files.has(norm)) return { isFile: true, size: (files.get(norm) || '').length };
        if (dirs.has(norm)) return { isDirectory: true };
        return null;
      },
    },
    env: {
      get: (k) => (k === 'CLAUDE_PROJECT_DIR' ? '.' : undefined),
    },
  };

  const emit = async (
    event: string,
    payload: Record<string, unknown> = {},
    matcherKey?: string,
  ) => {
    const key = matcherKey ? `${event}:${matcherKey}` : event;
    const fn = handlers.get(key);
    if (!fn) throw new Error(`No handler registered for ${key}`);
    return fn(api, payload, async (ev) => ev);
  };

  return {
    files,
    dirs,
    openedPanes,
    closedPanes,
    toasts,
    registeredCommands,
    get invalidations() {
      return invalidations;
    },
    api,
    emit,
  };
}

function collectTexts(node: unknown): string {
  if (!node) return '';
  if (typeof node === 'string') return node;
  if (Array.isArray(node)) return node.map(collectTexts).join('\n');
  if (typeof node === 'object') {
    const children = (node as { children?: unknown[] }).children;
    if (Array.isArray(children)) return children.map(collectTexts).join('\n');
  }
  return '';
}

describe('crew-mates 10 Zero-Token Mods suite', () => {
  test('Step 2 (Mods 1-5): cache TTL, token weather, turn inspector, stack viewer, agent flow', async () => {
    const h = createHarness({
      'CLAUDE.md': '# Project Rules\n',
      'AGENTS.md': '# Agents\n',
      '.mcp.json': JSON.stringify({ mcpServers: { github: {}, postgres: {} } }),
      'skills/crew-start/SKILL.md': '---\nname: crew-start\n---\n',
      'agents/manager.md': '---\nname: manager\n---\n',
      'hooks/hooks.json': JSON.stringify({
        modules: ['./register.ts'],
        hooks: { PreToolUse: [], SessionStart: [], Stop: [] },
      }),
    });

    await h.emit('session.start', { sessionId: 'sess-alpha-1234' });

    // Slash commands registered locally (0-token)
    expect(h.registeredCommands).toContain('crew-ui');
    expect(h.registeredCommands).toContain('crew-turns');
    expect(h.registeredCommands).toContain('crew-stack');
    expect(h.registeredCommands).toContain('crew-board');
    expect(h.registeredCommands).toContain('crew-agents');

    // Mod 4: Stack Viewer populated context, MCP, skills, agents, mods
    expect(stackViewerState.snapshot.contextAndRules.some((c) => c.name === 'CLAUDE.md')).toBe(true);
    expect(stackViewerState.snapshot.mcpServers.map((m) => m.name)).toEqual(['github', 'postgres']);
    expect(stackViewerState.snapshot.skills.some((s) => s.name === 'crew-start')).toBe(true);
    expect(stackViewerState.snapshot.agents.some((a) => a.name === 'manager')).toBe(true);
    expect(stackViewerState.snapshot.modsAndHooks.length).toBeGreaterThanOrEqual(10);

    // Mod 5: Agent Flow live interception around subagent tool.call
    agentFlowState.nodes = [];
    await h.emit('turn.start', {});
    await h.emit('tool.call', {
      tool: 'Agent',
      input: { subagent_type: 'manager', description: 'Batch breakdown' },
    });
    expect(agentFlowState.nodes.length).toBe(1);
    expect(agentFlowState.nodes[0].agentName).toBe('manager');
    expect(agentFlowState.nodes[0].status).toBe('done');
    expect(agentFlowState.nodes[0].tools).toContain('Write');

    // Mod 1, 2, 3: Turn completion updates Cache TTL, Token Weather & Turn Inspector
    turnInspectorState.turns = [];
    await h.emit('tool.call', { tool: 'Read' });
    await h.emit('tool.call', { tool: 'Read' });
    await h.emit('turn.complete', {
      durationMs: 4200,
      usage: {
        input_tokens: 12_000,
        output_tokens: 1_500,
        cache_read_input_tokens: 140_000,
        cache_creation_input_tokens: 8_000,
        cache_creation: { ephemeral_5m_input_tokens: 8_000 },
      },
    });

    // Mod 1: Prompt cache counters & <60s expiring alert
    const warmStatus = computePromptCacheStatus(Date.now());
    expect(warmStatus.isWarm).toBe(true);
    expect(warmStatus.line).toContain('cache_read: 140k');
    expect(warmStatus.line).toContain('cache_creation: 8k');

    // Default TTL is 1h (5 min only via CLAUDE_CACHE_TTL=5m): 3555s elapsed -> 45s left (< 60s alert!)
    const expiringStatus = computePromptCacheStatus((promptCacheState.lastRefreshAtMs || Date.now()) + 3_555_000);
    expect(expiringStatus.isExpiringSoon).toBe(true);
    expect(expiringStatus.line).toContain('<60s');

    // Mod 2: Token Weather stages
    expect(computeTokenWeather(40_000, 200_000).label).toBe('☀️ Clear');
    expect(computeTokenWeather(110_000, 200_000).label).toBe('⛅ Cloudy');
    expect(computeTokenWeather(120_000, 200_000).label).toBe('⛈️ Storm');
    expect(computeTokenWeather(185_000, 200_000).label).toBe('🚨 Compact soon');

    // Mod 3: Turn Inspector row & pane rendering
    expect(turnInspectorState.turns.length).toBe(1);
    const row = formatTurnRow(turnInspectorState.turns[0]);
    expect(row).toContain('Read×2');
    expect(row).toContain('R:140k');

    // Panes are opened at session start: restart from a closed state to test the toggle
    await h.emit('command.run', { args: 'turns off' }, 'command=crew-ui');
    await h.emit('command.run', { args: '' }, 'command=crew-turns');
    expect(h.openedPanes).toContain('crew-turns');
    const turnsPaneTree = await h.emit('ui.render', { requestId: 'crew-turns' }, 'component=Pane');
    expect(collectTexts(turnsPaneTree)).toContain('Turn history');

    await h.emit('session.end', { sessionId: 'sess-alpha-1234' });
  });

  test('Step 3 (Mods 6-10) & /crew-ui: radar, progress 4/6 & 3/4, kanban board, file collision alert, ETA', async () => {
    const nowIso = new Date().toISOString();
    const h = createHarness({
      '.claude/crew-sessions.lock': JSON.stringify({
        sessions: {
          'other-sess-9999': {
            sessionId: 'other-sess-9999',
            startedAt: nowIso,
            updatedAt: nowIso,
            batch: 'Batch B',
            activeTask: 'payment-api.md',
            activeFiles: { 'src/shared/hotfile.ts': Date.now() },
          },
        },
      }),
      'crew/CLAUDE_CONTEXT/crew_lock.json': JSON.stringify({
        sessions: {
          'my-sess-1111': {
            batch: 'Batch A',
            tasks: ['active-feature.md'],
            worktree: '../repo-batch-a',
            branch: 'crew/batch-a',
            since: nowIso,
          },
          'other-sess-9999': {
            batch: 'Batch B',
            tasks: ['payment-api.md'],
            worktree: '../repo-batch-b',
            branch: 'crew/batch-b',
            since: nowIso,
          },
        },
      }),
      'crew/CURRENT_TASKS/active-feature.md': [
        '# Implement the Mods',
        '- [x] Step 1',
        '- [x] Step 2',
        '- [x] Step 3',
        '- [x] Step 4',
        '- [s] Step 5 in progress',
        '- [ ] Step 6 remaining',
      ].join('\n'),
      'crew/CURRENT_TASKS/payment-api.md': '# Payment API\n- [ ] Step 1\n',
      'crew/TODO/next-in-a.md': '# Next in Batch A\n- [ ] Action 1\n',
      'crew/TODO/blocked-by-b.md': '# Zone B conflict\n- [ ] Action 1\n',
      'crew/PAUSED/waiting-design.md': '# UI validation\n- [x] Mock\n- [ ] Review\n',
      'crew/CLAUDE_BATCH.md': [
        '# Batching',
        '',
        '## Batch A',
        'Zone : `hooks/`',
        '- ~~`done-1.md`~~',
        '- ~~`done-2.md`~~',
        '- ~~`done-3.md`~~',
        '- `active-feature.md`',
        '',
        '## Batch B',
        'Zone : `backend/payments/`',
        '- `payment-api.md`',
        '',
        '## Batch C',
        'Zone : `backend/payments/webhooks/`',
        '- `blocked-by-b.md`',
        '- `waiting-design.md`',
        '',
        '## Batch D',
        'Zone : `docs/`',
        '- `next-in-a.md`',
      ].join('\n'),
    });

    await h.emit('session.start', { sessionId: 'my-sess-1111' });

    // Mod 6: Crew Radar counts 2 online sessions, 2 Current Tasks, 2 Todo, 1 Paused
    expect(crewRadarState.onlineSessions).toBe(2);
    expect(crewRadarState.currentTasks).toBe(2);
    expect(crewRadarState.todoTasks).toBe(2);
    expect(formatCrewRadarLine()).toContain('🟢 2 Sessions online | ⚡ 2 Current Tasks | 📋 2 Todo');

    // Mod 7: Batch Progress exact specification formatting:
    // 4 [x] out of 6 ([x]×4 + [s]×1 + [ ]×1) => Task : [████░░] 4/6 (66%)
    // 3 closed tasks out of 4 in Batch A => Batch : [██████░░] 3/4 tasks (75%)
    expect(formatTaskProgressSegment(batchProgressState)).toBe('Task : [████░░] 4/6 (66%)');
    expect(formatBatchProgressSegment(batchProgressState)).toBe('Batch : [██████░░] 3/4 tasks (75%)');

    // Mod 8: Kanban & Dependency Graph
    expect(batchBoardState.allBoards.length).toBe(4);
    const boardA = batchBoardState.allBoards.find((b) => b.batchKey === 'Batch A');
    expect(boardA?.columns.done.length).toBe(3);
    expect(boardA?.columns.inProgress.length).toBe(1);
    expect(boardA?.columns.inProgress[0].sessionId).toBe('my-sess-1111');

    const boardC = batchBoardState.allBoards.find((b) => b.batchKey === 'Batch C');
    // Batch C overlaps Batch B (`backend/payments/`), which is locked by `other-sess-9999` -> Blocked!
    expect(boardC?.columns.blocked.length).toBe(2);

    // Mod 9: File Lock Monitor anti-collision on Edit/Write
    fileLockMonitorState.alerts = [];
    // Case A: Zone collision with Batch B locked by other-sess-9999
    await h.emit('tool.call', {
      tool: 'Edit',
      input: { file_path: 'backend/payments/stripe.ts' },
    });
    expect(fileLockMonitorState.alerts.length).toBe(1);
    expect(fileLockMonitorState.alerts[0].source).toBe('batch-zone');
    expect(h.toasts.some((t) => t.includes('ZONE COLLISION'))).toBe(true);

    // Case B: Direct active-file collision via `.claude/crew-sessions.lock`
    await h.emit('tool.call', {
      tool: 'Write',
      input: { file_path: 'src/shared/hotfile.ts' },
    });
    expect(fileLockMonitorState.alerts.length).toBe(2);
    expect(fileLockMonitorState.alerts[1].source).toBe('active-file');

    // Render AbovePrompt and confirm radar, progress, and collision banner appear
    const aboveTree = await h.emit('ui.render', {}, 'component=AbovePrompt');
    const aboveText = collectTexts(aboveTree);
    expect(aboveText).toContain('🟢2 ⚡2 📋2 ⏸️1');
    expect(aboveText).toContain('T 4/6  ·  B 3/4');
    expect(aboveText).toContain('B 3/4');
    expect(aboveText).toContain('🚨 2 collisions : stripe.ts, hotfile.ts');

    // Mod 10: Batch ETA & Cost calculation from completed tasks
    const eta = computeBatchEta({
      batchKey: 'Batch A',
      batchTotalTasks: 4,
      batchDoneTasks: 3,
      activeTaskSlug: 'active-feature.md',
      activeTaskDone: 0,
      activeTaskTotal: 6,
      metrics: {
        completedTasks: [
          { slug: 'done-1.md', batchKey: 'Batch A', durationMs: 8 * 60_000, tokensUsed: 45_000, completedAtMs: 1 },
          { slug: 'done-2.md', batchKey: 'Batch A', durationMs: 8 * 60_000, tokensUsed: 45_000, completedAtMs: 2 },
        ],
        inFlightTasks: {},
      },
    });
    expect(eta.line).toBe('⏱️ ETA: ~8 min (~45k tokens left)');

    // Step 4: Unified `/crew-ui` slash command toggles panes and bands locally
    await h.emit('command.run', { args: 'board off' }, 'command=crew-ui');
    const boardRes = await h.emit('command.run', { args: 'board' }, 'command=crew-ui');
    expect(String(boardRes.text)).toContain('opened');
    expect(h.openedPanes).toContain('crew-board');

    const allOpenRes = await h.emit('command.run', { args: 'all on' }, 'command=crew-ui');
    expect(String(allOpenRes.text)).toContain('are open');
    expect(crewUiState.panes['crew-turns']).toBe(true);
    expect(crewUiState.panes['crew-stack']).toBe(true);
    expect(crewUiState.panes['crew-board']).toBe(true);
    expect(crewUiState.panes['crew-agents']).toBe(true);

    const radarOffRes = await h.emit('command.run', { args: 'radar off' }, 'command=crew-ui');
    expect(String(radarOffRes.text)).toContain('hidden');
    expect(crewUiState.bands.radar).toBe(false);
    crewUiState.bands.radar = true;

    // Session end removes my-sess-1111 from `.claude/crew-sessions.lock`
    await h.emit('session.end', { sessionId: 'my-sess-1111' });
    const finalSessionsLock = JSON.parse(h.files.get('.claude/crew-sessions.lock') || '{}');
    expect(finalSessionsLock.sessions['my-sess-1111']).toBeUndefined();
    expect(finalSessionsLock.sessions['other-sess-9999']).toBeDefined();
    expect(crewRuntimeState.sessionId).toBe('my-sess-1111');
  });

  test('Panes rendering (/crew-board, /crew-stack, /crew-agents), 1h TTL & live task completion velocity', async () => {
    const nowIso = new Date().toISOString();
    const h = createHarness({
      'CLAUDE.md': '# Root Rules\n',
      'crew/CLAUDE_CONTEXT/crew_lock.json': JSON.stringify({
        sessions: {
          'sess-vel-1': {
            batch: 'Batch Velocity',
            tasks: ['task-one.md'],
            worktree: null,
            branch: null,
            since: nowIso,
          },
        },
      }),
      'crew/CURRENT_TASKS/task-one.md': '# Task One\n- [x] Sub 1\n- [ ] Sub 2\n',
      'crew/TODO/task-two.md': '# Task Two\n- [ ] Sub A\n',
      'crew/CLAUDE_BATCH.md': [
        '# Batching',
        '## Batch Velocity',
        'Zone : `hooks/mods/`',
        '- `task-one.md`',
        '- `task-two.md`',
      ].join('\n'),
    });

    await h.emit('session.start', { sessionId: 'sess-vel-1' });
    expect(formatTaskProgressSegment(batchProgressState)).toBe('Task : [███░░░] 1/2 (50%)');

    // Simulate checking the second checkbox via Write tool.call -> mid-turn update to 2/2 (100%)
    await h.api.fs.write('crew/CURRENT_TASKS/task-one.md', '# Task One\n- [x] Sub 1\n- [x] Sub 2\n');
    await h.emit('tool.call', {
      tool: 'Write',
      input: { file_path: 'crew/CURRENT_TASKS/task-one.md' },
    });
    expect(formatTaskProgressSegment(batchProgressState)).toBe('Task : [██████] 2/2 (100%)');

    // Complete turn with 1-hour cache TTL (`ephemeral_1h_input_tokens`)
    await h.emit('turn.complete', {
      durationMs: 120_000,
      usage: {
        input_tokens: 15_000,
        output_tokens: 5_000,
        cache_read_input_tokens: 50_000,
        cache_creation_input_tokens: 10_000,
        cache_creation: { ephemeral_1h_input_tokens: 10_000 },
      },
    });
    expect(computePromptCacheStatus(Date.now()).ttlLabel).toBe('1h');

    // Close task-one.md (struck in CLAUDE_BATCH.md & deleted from CURRENT_TASKS) -> batch-eta-cost records velocity!
    h.files.delete('crew/CURRENT_TASKS/task-one.md');
    await h.api.fs.write(
      'crew/CLAUDE_BATCH.md',
      [
        '# Batching',
        '## Batch Velocity',
        'Zone : `hooks/mods/`',
        '- ~~`task-one.md`~~',
        '- `task-two.md`',
      ].join('\n'),
    );
    await h.emit('tool.call', { tool: 'Bash' });
    await h.emit('turn.complete', {
      durationMs: 60_000,
      usage: { input_tokens: 5_000, output_tokens: 2_000 },
    });

    const savedMetrics = JSON.parse(h.files.get('.claude/crew-batch-metrics.json') || '{}');
    expect(Array.isArray(savedMetrics.completedTasks)).toBe(true);
    expect(savedMetrics.completedTasks.some((t: { slug: string }) => t.slug === 'task-one.md')).toBe(
      true,
    );

    // Render all remaining Panes: crew-board, crew-stack, crew-agents
    const boardTree = await h.emit('ui.render', { requestId: 'crew-board' }, 'component=Pane');
    expect(collectTexts(boardTree)).toContain('Batch Velocity');
    expect(collectTexts(boardTree)).toContain('Todo | In Progress | Done | Blocked');

    const stackTree = await h.emit('ui.render', { requestId: 'crew-stack' }, 'component=Pane');
    expect(collectTexts(stackTree)).toContain('Session Stack Tree');

    const agentsTree = await h.emit('ui.render', { requestId: 'crew-agents' }, 'component=Pane');
    expect(collectTexts(agentsTree)).toContain('Subagent Execution Tree');

    // The cache lives in its side pane, no longer in the band above the prompt
    const cacheTree = await h.emit('ui.render', { requestId: 'crew-cache' }, 'component=Pane');
    expect(collectTexts(cacheTree)).toContain('Prompt Cache');
    expect(collectTexts(await h.emit('ui.render', {}, 'component=AbovePrompt'))).not.toContain('cache_read');

    await h.emit('session.end', { sessionId: 'sess-vel-1' });
  });

  test('Crew x/n: active/(active+launchable) in red, same line, after the crew radar and before the weather', async () => {
    const h = createHarness();
    (h.api as unknown as Record<string, unknown>).session = {
      usage: async () => ({ context: { tokens: 120_000, window: 200_000, percent: 80 } }),
    };
    (h.api as unknown as Record<string, unknown>).process = {
      run: async () => ({ exitCode: 0, stdout: JSON.stringify({ launchable_count: 3, running_count: 2, paused_count: 1, active: [{}, {}, {}] }), stderr: '' }),
    };
    (h.api as unknown as Record<string, unknown>).plugin = { root: () => '/plugin' };
    crewRuntimeState.projectRoot = '/repo';
    await h.emit('session.start', { sessionId: 'sess-count-1', cwd: '/repo' });
    await h.emit('turn.complete', { reason: 'answer', answer: 'ok', durationMs: 1_000 });
    const text = collectTexts(await h.emit('ui.render', {}, 'component=AbovePrompt'));
    expect(text).toContain('Crew 2/5');
    expect(text.indexOf('Crew 2/5')).toBeLessThan(text.indexOf('80%'));
    await h.emit('session.end', { sessionId: 'sess-count-1' });
  });

  test('crew radar: /clear switches the session id without leaving a ghost session', async () => {
    const h = createHarness();
    let liveId = 'real-A';
    (h.api as unknown as Record<string, unknown>).session = { id: async () => liveId };
    crewRuntimeState.projectRoot = '/repo';
    await h.emit('session.start', { cwd: '/repo' });
    await h.emit('turn.complete', { reason: 'answer', answer: 'ok', durationMs: 1_000 });
    expect(crewRadarState.sessionIds).toEqual(['real-A']);
    // /clear: session.end carries the old id, the process continues under a new one, no session.start
    await h.emit('session.end', { reason: 'clear', sessionId: 'real-A' });
    liveId = 'real-B';
    await h.emit('turn.complete', { reason: 'answer', answer: 'ok', durationMs: 1_000 });
    expect(crewRadarState.sessionIds).toEqual(['real-B']);
    expect(crewRadarState.onlineSessions).toBe(1);
    await h.emit('session.end', { reason: 'other', sessionId: 'real-B' });
  });

  test('token weather: hidden until a real value, hidden again after /clear, back on the next turn', async () => {
    const h = createHarness();
    let ctx = { tokens: 120_000, window: 200_000, percent: 60 };
    (h.api as unknown as Record<string, unknown>).session = { usage: async () => ({ context: ctx }), id: async () => 'w-1' };
    crewRuntimeState.projectRoot = '/repo';
    await h.emit('session.end', { reason: 'clear', sessionId: 'previous' });
    await h.emit('session.start', { sessionId: 'w-1', cwd: '/repo' });
    expect(collectTexts(await h.emit('ui.render', {}, 'component=AbovePrompt'))).not.toContain('/150k');
    await h.emit('turn.complete', { contextTokens: 120_000, contextWindow: 200_000 });
    expect(collectTexts(await h.emit('ui.render', {}, 'component=AbovePrompt'))).toContain('120k/150k');
    // /clear: session.end only, no session.start → the old value must disappear, never a default 0 %
    await h.emit('session.end', { reason: 'clear', sessionId: 'w-1' });
    const afterClear = collectTexts(await h.emit('ui.render', {}, 'component=AbovePrompt'));
    expect(afterClear).not.toContain('120k');
    expect(afterClear).not.toContain('/150k');
    await h.emit('turn.complete', { contextTokens: 21_000, contextWindow: 200_000 });
    expect(collectTexts(await h.emit('ui.render', {}, 'component=AbovePrompt'))).toContain('21k/150k');
    ctx = { tokens: 0, window: 200_000, percent: 0 };
    await h.emit('session.end', { reason: 'other', sessionId: 'w-1' });
  });

  test('crew count: `Crew x/n`, hidden (never stale) when the count fails', async () => {
    const h = createHarness();
    let ok = true;
    (h.api as unknown as Record<string, unknown>).process = {
      run: async () =>
        ok
          ? { exitCode: 0, stdout: JSON.stringify({ launchable_count: 1, running_count: 1 }), stderr: '' }
          : { exitCode: 1, stdout: '', stderr: 'boom' },
    };
    (h.api as unknown as Record<string, unknown>).plugin = { root: () => '/plugin' };
    crewRuntimeState.projectRoot = '/repo';
    await h.emit('session.start', { sessionId: 'c-1', cwd: '/repo' });
    const shown = collectTexts(await h.emit('ui.render', {}, 'component=AbovePrompt'));
    expect(shown).toContain('Crew 1/2');
    ok = false;
    await h.emit('turn.complete', { reason: 'answer', answer: 'ok', durationMs: 1_000 });
    const failed = collectTexts(await h.emit('ui.render', {}, 'component=AbovePrompt'));
    expect(failed).not.toContain('Crew');
    await h.emit('session.end', { sessionId: 'c-1' });
  });

  test('task counts refresh mid-turn on a crew move, and on poll when another session moves a task', async () => {
    const h = createHarness({
      'crew/TODO/a.md': '# a',
      'crew/TODO/b.md': '# b',
    });
    let runs = 0;
    (h.api as unknown as Record<string, unknown>).process = {
      run: async () => {
        runs += 1;
        return { exitCode: 0, stdout: JSON.stringify({ launchable_count: 2, running_count: 0 }), stderr: '' };
      },
    };
    (h.api as unknown as Record<string, unknown>).plugin = { root: () => '/plugin' };
    crewRuntimeState.projectRoot = '.';
    crewRuntimeState.mainRoot = '.';
    await h.emit('session.start', { sessionId: 't-1' });
    expect(crewRadarState.todoTasks).toBe(2);
    expect(crewRadarState.currentTasks).toBe(0);
    const runsAfterStart = runs;

    // Claude moves a task during its turn: counts follow right after the tool, before turn.complete.
    h.files.delete('crew/TODO/a.md');
    await h.api.fs.write('crew/CURRENT_TASKS/a.md', '# a');
    await h.emit('tool.call', { tool: 'Bash', input: { command: 'git mv crew/TODO/a.md crew/CURRENT_TASKS/a.md' } });
    expect(crewRadarState.todoTasks).toBe(1);
    expect(crewRadarState.currentTasks).toBe(1);
    expect(runs).toBeGreaterThan(runsAfterStart);

    // An unrelated tool does not trigger a recount.
    const runsBeforeRead = runs;
    await h.emit('tool.call', { tool: 'Read', input: { file_path: 'README.md' } });
    expect(runs).toBe(runsBeforeRead);

    // Another session moves b.md between two of our turns: the poll picks it up.
    h.files.delete('crew/TODO/b.md');
    await h.api.fs.write('crew/PAUSED/b.md', '# b');
    await pollCrewRadar(h.api);
    await pollCrewCount(h.api);
    expect(crewRadarState.todoTasks).toBe(0);
    expect(crewRadarState.pausedTasks).toBe(1);
    // Poll with nothing changed: no new python run.
    const runsAfterPoll = runs;
    await pollCrewCount(h.api);
    expect(runs).toBe(runsAfterPoll);
    await h.emit('session.end', { sessionId: 't-1' });
  });

  test('touchesCrewState: crew paths and git moves only, not the claude-crew repo name', () => {
    const bash = (command: string) => touchesCrewState({ tool: 'Bash', input: { command } });
    expect(bash('git mv crew/TODO/a.md crew/CURRENT_TASKS/a.md')).toBe(true);
    expect(bash('git -C /repo mv x y')).toBe(true);
    expect(bash('cat "C:/Users/me/claude-crew/crew/TODO/a.md"')).toBe(true);
    expect(bash('dir crew\\TODO')).toBe(true);
    expect(bash('python scripts/crew_hook.py ignore add a.md')).toBe(true);
    expect(bash('cd /c/Users/me/claude-crew && ls hooks/')).toBe(false);
    expect(bash('ls mycrew/x')).toBe(false);
    expect(bash('git log --oneline')).toBe(false);
    expect(touchesCrewState({ tool: 'Write', input: { file_path: 'C:\\repo\\crew\\TODO\\a.md' } })).toBe(true);
    expect(touchesCrewState({ tool: 'Edit', input: { file_path: '/repo/claude-crew/README.md' } })).toBe(false);
    expect(touchesCrewState({ tool: 'Read', input: { file_path: 'crew/TODO/a.md' } })).toBe(false);
    expect(touchesCrewState({ tool: 'MultiEdit', input: { files: [{ file_path: 'src/x.ts' }, { file_path: 'crew/CLAUDE_BATCH.md' }] } })).toBe(true);
  });

  test('coalesce: a call during a run schedules exactly one more run, which sees the latest state', async () => {
    let disk = 'old';
    const seen: string[] = [];
    let release: () => void = () => undefined;
    const gate = new Promise<void>((r) => (release = r));
    let first = true;
    const run = coalesce(async () => {
      const snapshot = disk;
      if (first) {
        first = false;
        await gate;
      }
      seen.push(snapshot);
    });
    const a = run();
    disk = 'new';
    const b = run();
    const c = run();
    release();
    await Promise.all([a, b, c]);
    expect(seen).toEqual(['old', 'new']);
  });

  test('ensurePoller: one timer per key, the latest callback wins (re-armed on every event)', async () => {
    const calls: string[] = [];
    ensurePoller('test-key', () => {
      calls.push('first');
    }, 10);
    ensurePoller('test-key', () => {
      calls.push('second');
    }, 10);
    await new Promise((r) => setTimeout(r, 35));
    stopPollers();
    expect(calls.length).toBeGreaterThan(0);
    expect(calls.every((c) => c === 'second')).toBe(true);
  });

  test('AbovePrompt band: narrow viewport still renders (stacked rows, never dropped)', async () => {
    const h = createHarness();
    (h.api as unknown as Record<string, unknown>).session = {
      usage: async () => ({ context: { tokens: 120_000, window: 200_000, percent: 80 } }),
    };
    (h.api as unknown as Record<string, unknown>).process = {
      run: async () => ({ exitCode: 0, stdout: JSON.stringify({ launchable_count: 3, active: [{}, {}] }), stderr: '' }),
    };
    (h.api as unknown as Record<string, unknown>).plugin = { root: () => '/plugin' };
    crewRuntimeState.projectRoot = '/repo';
    await h.emit('session.start', { sessionId: 'sess-narrow-1', cwd: '/repo' });
    await h.emit('turn.complete', { reason: 'answer', answer: 'ok', durationMs: 1_000 });
    const narrow = collectTexts(await h.emit('ui.render', { viewport: { columns: 30, rows: 20 } }, 'component=AbovePrompt'));
    const wide = collectTexts(await h.emit('ui.render', { viewport: { columns: 200, rows: 20 } }, 'component=AbovePrompt'));
    expect(narrow).toContain('Crew 2/5');
    expect(wide).toContain('Crew 2/5');
    await h.emit('session.end', { sessionId: 'sess-narrow-1' });
  });

  test('AbovePrompt band: one band mod throwing never removes the whole band', async () => {
    const h = createHarness();
    crewRuntimeState.projectRoot = '/repo';
    await h.emit('session.start', { sessionId: 'sess-fault-1', cwd: '/repo' });
    // Malformed alert (no owner): formatCollisionAlertsCompact throws on `.slice` of undefined.
    fileLockMonitorState.alerts.push({
      filePath: 'a.ts',
      toolName: 'Edit',
      ownerSessionId: undefined as unknown as string,
      ownerBatch: null,
      source: 'active-file',
      detectedAtMs: Date.now(),
      message: 'x',
    });
    try {
      const text = collectTexts(await h.emit('ui.render', {}, 'component=AbovePrompt'));
      expect(text).toContain('🟢');
    } finally {
      fileLockMonitorState.alerts.length = 0;
    }
    await h.emit('session.end', { sessionId: 'sess-fault-1' });
  });

  test('perf: zone overlap on a big CLAUDE_BATCH.md (29 batches x 25 zones) never freezes the event loop', () => {
    const zoneOf = (b: number) =>
      Array.from({ length: 25 }, (_, i) =>
        i % 5 === 0
          ? `frontend/src/app/{admin,my}/feature-${b}-${i}/`
          : `backend/app/services/svc-${b}-${i}/sub/`,
      );
    const sections = Array.from({ length: 29 }, (_, b) => ({
      key: `Batch ${b}`,
      header: `Batch ${b}`,
      zonePaths: zoneOf(b),
      tasks: [],
    })) as any[];
    const t0 = Date.now();
    const built = buildKanbanBoards({
      sections,
      unclassified: [],
      todoSlugs: new Set(),
      currentSlugs: new Set(),
      pausedSlugs: new Set(),
      taskInfos: new Map(),
      crewLocks: {},
      liveSessionTasks: {},
      preferredBatchKey: null,
      currentSessionId: 'x',
    });
    const elapsed = Date.now() - t0;
    expect(built.allBoards.length).toBe(29);
    expect(elapsed).toBeLessThan(500);
    // semantics preserved: disjoint dirs do not overlap, a parent dir overlaps its child
    expect(zonesOverlap(['a/b/'], ['c/d/'])).toBe(false);
    expect(zonesOverlap(['a/'], ['a/b/c.ts'])).toBe(true);
    expect(zonesOverlap(['src/{x,y}/'], ['src/y/z/'])).toBe(true);
  });

  test('Crew N: a hanging process.run never blocks the AbovePrompt render', async () => {
    const h = createHarness();
    (h.api as unknown as Record<string, unknown>).process = { run: () => new Promise(() => {}) };
    (h.api as unknown as Record<string, unknown>).plugin = { root: () => '/plugin' };
    crewRuntimeState.projectRoot = '/repo';
    crewCountState.launchable = null;
    crewCountState.error = null;
    const tree = await Promise.race([
      h.emit('ui.render', {}, 'component=AbovePrompt'),
      new Promise(resolve => setTimeout(() => resolve('BLOCKED'), 500)),
    ]);
    expect(tree).not.toBe('BLOCKED');
    expect(collectTexts(tree as never)).not.toContain('Crew');
  });

  test('weather: context comes from $.session.usage() when turn.complete carries no tokens', async () => {
    const h = createHarness();
    (h.api as unknown as Record<string, unknown>).session = {
      usage: async () => ({ context: { tokens: 120_000, window: 200_000, percent: 80 } }),
    };
    await h.emit('session.start', { sessionId: 'sess-weather-1' });
    await h.emit('turn.complete', { reason: 'answer', answer: 'ok', durationMs: 1_000 });
    expect(computeTokenWeather().percent).toBe(80);
    await h.emit('session.end', { sessionId: 'sess-weather-1' });
  });

  test('realistic turn.complete event (engine usage): weather and cache counters move', async () => {
    const h = createHarness();
    const cacheBefore = promptCacheState.sessionCacheReadTokens;
    await h.emit('session.start', { sessionId: 'sess-real-1' });
    await h.emit('turn.complete', {
      reason: 'answer',
      answer: 'ok',
      durationMs: 4_000,
      isAborted: false,
      turnId: 't1',
      usage: {
        input_tokens: 2_000,
        output_tokens: 500,
        cache_read_input_tokens: 150_000,
        cache_creation_input_tokens: 8_000,
        model: 'claude-sonnet-5-5',
      },
    });
    expect(computeTokenWeather().percent).toBeGreaterThan(0);
    expect(promptCacheState.sessionCacheReadTokens - cacheBefore).toBe(150_000);
    await h.emit('session.end', { sessionId: 'sess-real-1' });
  });

  test('cache: the detected 1h TTL stays 1h on a read-only turn (no cache_creation)', async () => {
    const h = createHarness();
    await h.emit('session.start', { sessionId: 'sess-ttl-1' });
    await h.emit('turn.complete', {
      durationMs: 1_000,
      usage: {
        input_tokens: 10,
        cache_read_input_tokens: 5_000,
        cache_creation_input_tokens: 1_000,
        cache_creation: { ephemeral_1h_input_tokens: 1_000 },
      },
    });
    expect(computePromptCacheStatus(Date.now()).ttlLabel).toBe('1h');
    await h.emit('turn.complete', {
      durationMs: 1_000,
      usage: { input_tokens: 10, cache_read_input_tokens: 6_000, cache_creation_input_tokens: 0 },
    });
    expect(computePromptCacheStatus(Date.now()).ttlLabel).toBe('1h');
    await h.emit('session.end', { sessionId: 'sess-ttl-1' });
  });

  test('ghost sessions: inactive entry > 30 min purged, old id replaced by the real id', async () => {
    const h = createHarness({ 'crew/CLAUDE_CONTEXT/AGENTS.md': '' });
    const nowMs = Date.now();
    const iso = (ms: number) => new Date(ms).toISOString();
    const entry = (sid: string, ms: number) => ({
      sessionId: sid, startedAt: iso(ms), updatedAt: iso(ms), cwd: '.', activeTask: null, batch: null, activeFiles: {},
    });
    h.files.set(
      '.claude/crew-sessions.lock',
      JSON.stringify({
        sessions: {
          'sess-stale-1': entry('sess-stale-1', nowMs - 2 * 60 * 60 * 1000),
          'sess-fresh-1': entry('sess-fresh-1', nowMs - 60 * 1000),
        },
      }),
    );
    crewRuntimeState.sessionId = 'sess-fresh-1';
    await h.emit('session.start', { sessionId: 'real-uuid-1' });
    const lock = JSON.parse(h.files.get('.claude/crew-sessions.lock') ?? '{}');
    expect(Object.keys(lock.sessions).sort()).toEqual(['real-uuid-1']);
    await h.emit('session.end', { sessionId: 'real-uuid-1' });
  });

  for (const [name, files] of [
    ['no crew folder', {}],
    ['a crew folder of its own', { 'crew/CURRENT_TASKS/a.md': '# a\n- [x] one\n- [ ] two\n' }],
  ] as Array<[string, Record<string, string>]>) {
    test(`no file is written in a repository that is not a crew project: ${name}`, async () => {
      const h = createHarness({ 'src/a.ts': '', ...files });
      const before = [...h.files.keys()];
      await h.emit('session.start', { sessionId: 'sess-foreign-1' });
      await h.emit('turn.start', {});
      await h.emit('tool.call', { tool: 'Edit', input: { file_path: 'src/a.ts' } });
      await h.emit('turn.complete', { durationMs: 1_000, usage: { input_tokens: 10, output_tokens: 5 } });
      expect([...h.files.keys()]).toEqual(before);
      expect(crewRadarState.onlineSessions).toBe(1);
      await h.emit('session.end', { sessionId: 'sess-foreign-1' });
      expect([...h.files.keys()]).toEqual(before);
    });
  }

  const WORKTREE = { 'A:/wt/.git': 'gitdir: A:/main/.git/worktrees/wt\n', 'A:/main/.git/worktrees/wt/commondir': '../..\n' };
  for (const [name, start, files, roots] of [
    ['subfolder of a project', '/p/backend', { '/p/crew/CLAUDE_CONTEXT/x': '', '/p/.git/HEAD': '' }, ['/p', '/p']],
    ['worktree without crew/', 'A:/wt', { ...WORKTREE, 'A:/main/crew/CLAUDE_CONTEXT/x': '' }, ['A:/wt', 'A:/main']],
    ['its subfolder', 'A:/wt/backend', { ...WORKTREE, 'A:/main/crew/CLAUDE_CONTEXT/x': '' }, ['A:/wt', 'A:/main']],
    ['project only in the worktree', 'A:/wt', { ...WORKTREE, 'A:/wt/crew/CLAUDE_CONTEXT/x': '' }, ['A:/wt', 'A:/wt']],
    ['project below the git root', '/p/app', { '/p/app/crew/CLAUDE_CONTEXT/x': '', '/p/.git/HEAD': '' }, ['/p/app', '/p/app']],
    ['project above the git root', '/p/lib', { '/p/crew/CLAUDE_CONTEXT/x': '', '/p/lib/.git/HEAD': '' }, ['/p/lib', '/p/lib']],
    ['no project', '/p/backend', { '/p/.git/HEAD': '' }, ['/p/backend', '/p/backend']],
  ] as Array<[string, string, Record<string, string>, [string, string]]>) {
    test(`roots of the session, as crew_hook.py finds them: ${name}`, async () => {
      const h = createHarness(files);
      (h.api.env as { get: unknown }).get = (k: string) => (k === 'CLAUDE_PROJECT_DIR' ? start : undefined);
      await h.emit('session.start', { sessionId: 'sess-roots-1' });
      expect([crewRuntimeState.projectRoot, crewRuntimeState.mainRoot]).toEqual(roots);
      const project = `${roots[1]}/crew/CLAUDE_CONTEXT/x` in files;
      expect([...h.files.keys()].filter((f) => f.includes('/.claude/'))).toEqual(
        project ? [`${roots[1]}/.claude/crew-sessions.lock`] : [],
      );
      await h.emit('session.end', { sessionId: 'sess-roots-1' });
    });
  }

  test('the batch mods read the project of a session started in its subfolder, from the start', async () => {
    const h = createHarness({ '/p/crew/CLAUDE_CONTEXT/x': '', '/p/.git/HEAD': '' });
    (h.api.env as { get: unknown }).get = (k: string) => (k === 'CLAUDE_PROJECT_DIR' ? '/p/backend' : undefined);
    await h.emit('session.start', { sessionId: 'sess-sub-1' });
    expect(batchProgressState.hasCrewScaffold).toBe(true);
    await h.emit('session.end', { sessionId: 'sess-sub-1' });
  });

  test('two sessions started in a subfolder see that they edit the same file', async () => {
    const h = createHarness({ '/p/crew/CLAUDE_CONTEXT/x': '', '/p/.git/HEAD': '' });
    (h.api.env as { get: unknown }).get = (k: string) => (k === 'CLAUDE_PROJECT_DIR' ? '/p/backend' : undefined);
    await h.emit('session.start', { sessionId: 'sess-first-1' });
    await h.emit('tool.call', { tool: 'Edit', input: { file_path: '/p/backend/a.ts' } });
    crewRuntimeState.sessionId = 'sess-second-2';
    await h.emit('tool.call', { tool: 'Edit', input: { file_path: '/p/backend/a.ts' } });
    expect(h.toasts.length).toBe(1);
    fileLockMonitorState.alerts = [];
  });

  test('radar: TODO tasks listed in crew_ignored.json leave 📋 and move to 👤', async () => {
    const h = createHarness({
      'crew/TODO/mine.md': '# My task\n- [ ] x\n',
      'crew/TODO/theirs-1.md': '# Theirs\n- [ ] x\n',
      'crew/TODO/theirs-2.md': '# Theirs too\n- [ ] x\n',
      'crew/CLAUDE_CONTEXT/CREW_CONFIG.md': 'remote_claims : true\n',
      'crew/CLAUDE_CONTEXT/crew_ignored.json': JSON.stringify({ ignored: { 'theirs-1.md': 'Bob', 'theirs-2.md': 'Alice', 'already-deleted.md': 'Bob' } }),
    });
    await h.emit('session.start', { sessionId: 'sess-ign-1' });
    expect(crewRadarState.todoTasks).toBe(1);
    expect(crewRadarState.othersTasks).toBe(2);
    expect(formatCrewRadarCompact()).toContain('📋1');
    expect(formatCrewRadarCompact()).toContain('👤2');
    expect(formatCrewRadarCompact()).not.toContain('Bob');
    await h.emit('session.end', { sessionId: 'sess-ign-1' });
  });

  test('radar: team mode off -> base bar even if crew_ignored.json exists (no 👤, 📋 counts everything)', async () => {
    const h = createHarness({
      'crew/TODO/a.md': '# A\n- [ ] x\n',
      'crew/TODO/b.md': '# B\n- [ ] x\n',
      'crew/CLAUDE_CONTEXT/CREW_CONFIG.md': 'remote_claims : false\n',
      'crew/CLAUDE_CONTEXT/crew_ignored.json': JSON.stringify({ ignored: ['b.md'] }),
    });
    await h.emit('session.start', { sessionId: 'sess-ign-3' });
    expect(crewRadarState.todoTasks).toBe(2);
    expect(crewRadarState.othersTasks).toBe(0);
    expect(formatCrewRadarCompact()).not.toContain('👤');
    await h.emit('session.end', { sessionId: 'sess-ign-3' });
  });

  test('radar: older crew_ignored.json format (list) is still counted while team mode is on', async () => {
    const h = createHarness({
      'crew/TODO/a.md': '# A\n- [ ] x\n',
      'crew/TODO/b.md': '# B\n- [ ] x\n',
      'crew/CLAUDE_CONTEXT/CREW_CONFIG.md': '# cfg\nremote_claims : true\n',
      'crew/CLAUDE_CONTEXT/crew_ignored.json': JSON.stringify({ owner: 'Bob', ignored: ['b.md'] }),
    });
    await h.emit('session.start', { sessionId: 'sess-ign-4' });
    expect(crewRadarState.todoTasks).toBe(1);
    expect(crewRadarState.othersTasks).toBe(1);
    await h.emit('session.end', { sessionId: 'sess-ign-4' });
  });

  test('radar: without crew_ignored.json (or corrupt), no 👤 and 📋 counts everything', async () => {
    const h = createHarness({
      'crew/TODO/a.md': '# A\n- [ ] x\n',
      'crew/CLAUDE_CONTEXT/crew_ignored.json': '{not json',
    });
    await h.emit('session.start', { sessionId: 'sess-ign-2' });
    expect(crewRadarState.todoTasks).toBe(1);
    expect(crewRadarState.othersTasks).toBe(0);
    expect(formatCrewRadarCompact()).not.toContain('👤');
    await h.emit('session.end', { sessionId: 'sess-ign-2' });
  });

  test('/crew-ui: an internal error surfaces its message instead of generic text', async () => {
    const h = createHarness();
    await h.emit('session.start', { sessionId: 'sess-err-1' });
    (h.api.ui as { open: unknown }).open = async () => {
      throw new Error('boom-ui-open');
    };
    const res = await h.emit('command.run', { args: 'board on' }, 'command=crew-ui');
    expect(String(res.text)).toContain('boom-ui-open');
    await h.emit('session.end', { sessionId: 'sess-err-1' });
  });

  test("engine async env ($.env.get returns a promise): projectRoot stays a string", async () => {
    const h = createHarness({ '/proj/crew/CLAUDE_CONTEXT/AGENTS.md': '' });
    (h.api.env as { get: unknown }).get = async (k: string) => (k === 'CLAUDE_PROJECT_DIR' ? '/proj' : undefined);
    await h.emit('session.start', { sessionId: 'sess-env-1', cwd: '/proj' });
    expect(crewRuntimeState.projectRoot).toBe('/proj');
    const lock = JSON.parse(h.files.get('/proj/.claude/crew-sessions.lock') ?? h.files.get('.claude/crew-sessions.lock') ?? '{}');
    expect(typeof lock.sessions?.['sess-env-1']?.cwd).toBe('string');
    await h.emit('session.end', { sessionId: 'sess-env-1' });
  });
  test('weather: thresholds 49/50/74/75/89/90 % -> tier, never NaN', () => {
    const cases: Array<[number, string]> = [
      [49, '☀️ Clear'],
      [50, '⛅ Cloudy'],
      [74, '⛅ Cloudy'],
      [75, '⛈️ Storm'],
      [89, '⛈️ Storm'],
      [90, '🚨 Compact soon'],
    ];
    for (const [pct, label] of cases) {
      const snap = computeTokenWeather(pct * 1_500, 200_000);
      expect(snap.percent).toBe(pct);
      expect(snap.label).toBe(label);
    }
    // direct invalid inputs (see crew/PROBLEMS/token-weather-nan-entree-invalide.md)
    for (const bad of [-5, 0, Number.NaN, Number.POSITIVE_INFINITY]) {
      const snap = computeTokenWeather(bad, 0);
      expect(snap.line).not.toContain('NaN');
      expect(Number.isFinite(snap.percent)).toBe(true);
      expect(snap.label).toBe('☀️ Clear');
    }
    expect(computeTokenWeather(500_000, 200_000).percent).toBe(100);
  });

  test('weather: any window > 150k capped at 150k (crew policy)', () => {
    const big = computeTokenWeather(150_000, 1_000_000);
    expect(big.contextWindow).toBe(150_000);
    expect(big.percent).toBe(100);
    expect(big.label).toBe('🚨 Compact soon');
    expect(computeTokenWeather(60_000, 1_000_000).label).toBe('☀️ Clear');
    expect(computeTokenWeather(120_000, 1_000_000).label).toBe('⛈️ Storm');
    expect(computeTokenWeather(100_000, 200_000).contextWindow).toBe(150_000);
  });

  test('weather: session.usage() erroring or turn.complete without usage -> previous state kept', async () => {
    const h = createHarness();
    (h.api as unknown as Record<string, unknown>).session = {
      usage: async () => ({ context: { tokens: 90_000, window: 200_000, percent: 60 } }),
    };
    await h.emit('session.start', { sessionId: 'sess-weather-2' });
    await h.emit('turn.complete', { reason: 'answer', durationMs: 1_000 });
    expect(computeTokenWeather().percent).toBe(60);

    (h.api as unknown as Record<string, unknown>).session = {
      usage: async () => {
        throw new Error('indisponible');
      },
    };
    await h.emit('turn.complete', { reason: 'answer', durationMs: 1_000 });
    expect(computeTokenWeather().percent).toBe(60);
    await h.emit('session.end', { sessionId: 'sess-weather-2' });
  });

  // --- verif-mod-prompt-cache-control ---
  const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

  test('cache: default 1h; CLAUDE_CACHE_TTL=5m -> 300', async () => {
    const h1 = createHarness();
    (h1.api.env as { get: (k: string) => unknown }).get = (k) =>
      k === 'CLAUDE_CACHE_TTL' ? Promise.resolve('5m') : k === 'CLAUDE_PROJECT_DIR' ? '.' : undefined;
    await h1.emit('session.start', { sessionId: 'sess-cache-ttl-1h' });
    expect(promptCacheState.ttlSeconds).toBe(300);
    await h1.emit('session.end', { sessionId: 'sess-cache-ttl-1h' });

    const h2 = createHarness();
    await h2.emit('session.start', { sessionId: 'sess-cache-ttl-default' });
    expect(promptCacheState.ttlSeconds).toBe(3600);
    await h2.emit('session.end', { sessionId: 'sess-cache-ttl-default' });
  });

  test('cache: default 1h with countdown; a lone 5m write never downgrades', async () => {
    const h = createHarness();
    await h.emit('session.start', { sessionId: 'sess-cache-default' });
    await h.emit('turn.complete', {
      usage: { input_tokens: 10, cache_read_input_tokens: 50_000, cache_creation_input_tokens: 1_000 },
    });
    const dflt = computePromptCacheStatus((promptCacheState.lastRefreshAtMs || Date.now()) + 280_000);
    expect(dflt.ttlLabel).toBe('1h');
    expect(dflt.isExpiringSoon).toBe(false);

    await h.emit('turn.complete', {
      usage: { input_tokens: 10, cache_creation_input_tokens: 596, cache_creation: { ephemeral_5m_input_tokens: 596 } },
    });
    expect(computePromptCacheStatus(Date.now()).ttlLabel).toBe('1h');

    await h.emit('turn.complete', {
      usage: { input_tokens: 10, cache_creation_input_tokens: 1_000, cache_creation: { ephemeral_1h_input_tokens: 1_000 } },
    });
    await h.emit('turn.complete', {
      usage: { input_tokens: 10, cache_creation_input_tokens: 500, cache_creation: { ephemeral_5m_input_tokens: 500 } },
    });
    expect(computePromptCacheStatus(Date.now()).ttlLabel).toBe('1h');
    await h.emit('session.end', { sessionId: 'sess-cache-default' });
  });

  test('cache: no turn (lastRefreshAtMs null) -> placeholder, no toast; usage without cache fields -> no crash', async () => {
    const h = createHarness();
    await h.emit('session.start', { sessionId: 'sess-cache-edge' });
    const idle = computePromptCacheStatus(Date.now());
    expect(idle.line).toContain('--:--');
    expect(idle.isExpiringSoon).toBe(false);
    await sleep(1_300);
    expect(h.toasts.filter((t) => t.includes('Prompt cache expires'))).toHaveLength(0);

    await h.emit('turn.complete', { reason: 'answer', durationMs: 500, usage: { input_tokens: 10, output_tokens: 2 } });
    expect(Number.isFinite(computePromptCacheStatus().hitRatePercent)).toBe(true);
    expect(computePromptCacheStatus().line).not.toContain('NaN');
    await h.emit('session.end', { sessionId: 'sess-cache-edge' });
  });

  test('cache: < 60 s -> a single toast per refresh, nothing left after session.end', async () => {
    const h = createHarness();
    await h.emit('session.start', { sessionId: 'sess-cache-toast' });
    promptCacheState.ttlSeconds = 300; // TTL 5 min observed
    promptCacheState.lastRefreshAtMs = Date.now() - 245_000; // 55 s remaining
    await sleep(2_300);
    const alerts = () => h.toasts.filter((t) => t.includes('Prompt cache expires'));
    expect(alerts()).toHaveLength(1);

    await h.emit('session.end', { sessionId: 'sess-cache-toast' });
    // The timer goes on (a /clear ends the session, the process continues), but the old reading is forgotten.
    await tickCountdown(h.api);
    expect(alerts()).toHaveLength(1);
    expect(computePromptCacheStatus().line).toContain('unknown');
  });

  function withEngineCache(h: HarnessContext, read: () => unknown): void {
    (h.api as { session?: unknown }).session = {
      usage: async () => ({ context: {}, rateLimits: [], promptCache: read() }),
      id: () => 'sess-engine-cache',
    };
  }
  const cachePane = async (h: HarnessContext) =>
    collectTexts(await h.emit('ui.render', { requestId: 'crew-cache' }, 'component=Pane'));

  test('cache: the engine ttl and expiresAt win over the estimate and CLAUDE_CACHE_TTL', async () => {
    const h = createHarness();
    let cache: Record<string, unknown> = { isWarm: true, ttl: '5m', expiresAt: Date.now() + 200_000 };
    withEngineCache(h, () => cache);
    await h.emit('session.start', { sessionId: 'sess-engine-cache' });
    expect(await cachePane(h)).toMatch(/Cache \(5 min\) 03:(20|19)/);

    (h.api.env as { get: (k: string) => unknown }).get = (k) =>
      k === 'CLAUDE_CACHE_TTL' ? '5m' : k === 'CLAUDE_PROJECT_DIR' ? '.' : undefined;
    cache = { isWarm: true, ttl: '1h', expiresAt: Date.now() + 3_000_000 };
    await h.emit('turn.complete', { usage: { input_tokens: 10, cache_read_input_tokens: 1_000 } });
    const text = await cachePane(h);
    expect(text).toMatch(/Cache \(1h\) (50:00|49:59)/);
    expect(text).not.toContain('~');
    await h.emit('session.end', { sessionId: 'sess-engine-cache' });
  });

  test('cache: the pane names the first cause of the last miss', async () => {
    const h = createHarness();
    let causes: string[] | undefined;
    withEngineCache(h, () => ({ isWarm: true, ttl: '1h', expiresAt: Date.now() + 3_000_000, lastMissCauses: causes }));
    await h.emit('session.start', { sessionId: 'sess-engine-miss' });
    expect(await cachePane(h)).not.toContain('Last miss');
    causes = ['tools_changed', 'model_changed'];
    await h.emit('turn.complete', { usage: { input_tokens: 10 } });
    const text = await cachePane(h);
    expect(text).toContain('Last miss: tools changed');
    expect(text).not.toContain('model changed');
    await h.emit('session.end', { sessionId: 'sess-engine-miss' });
  });

  test('cache: without promptCache -> unknown before a response, then the estimate marked ~', async () => {
    const h = createHarness();
    withEngineCache(h, () => undefined);
    promptCacheState.lastRefreshAtMs = Date.now() - 3_590_000; // left by the session before a /clear
    promptCacheState.lastCacheReadTokens = 140_000;
    await h.emit('session.start', { sessionId: 'sess-engine-absent' });
    expect(await cachePane(h)).toContain('Cache (unknown) --:-- | cache_read: 0 ·');
    await h.emit('turn.complete', { usage: { input_tokens: 10, cache_read_input_tokens: 1_000 } });
    expect(await cachePane(h)).toMatch(/Cache \(~1h\) ~/);
    await h.emit('session.end', { sessionId: 'sess-engine-absent' });
  });

  test('cache: engine reading without expiresAt -> nothing cached, not a countdown', async () => {
    const h = createHarness();
    withEngineCache(h, () => ({ isWarm: false, ttl: '1h' }));
    await h.emit('session.start', { sessionId: 'sess-engine-cold' });
    await h.emit('turn.complete', { usage: { input_tokens: 10 } });
    const status = computePromptCacheStatus();
    expect(status.line).toContain('nothing cached');
    expect(status.isExpiringSoon).toBe(false);
    expect(status.isExpired).toBe(false);
    await h.emit('session.end', { sessionId: 'sess-engine-cold' });
  });

  test('cache: one toast per expiresAt, and none when a request has just moved it', async () => {
    const h = createHarness();
    const alerts = () => h.toasts.filter((t) => t.includes('Prompt cache expires'));
    let expiresAt = Date.now() + 40_000;
    withEngineCache(h, () => ({ isWarm: true, ttl: '5m', expiresAt }));
    await h.emit('session.start', { sessionId: 'sess-engine-toast' });
    expiresAt = Date.now() + 300_000; // moved inside a turn: the snapshot is stale when the timer fires
    await tickCountdown(h.api);
    expect(alerts()).toHaveLength(0);

    expiresAt = Date.now() + 50_000;
    await h.emit('turn.complete', { usage: { input_tokens: 10 } });
    await tickCountdown(h.api);
    expect(alerts()).toHaveLength(1);
    await h.emit('turn.complete', { usage: { input_tokens: 10 } }); // same expiry
    await tickCountdown(h.api);
    expect(alerts()).toHaveLength(1);

    expiresAt = Date.now() + 55_000;
    await h.emit('turn.complete', { usage: { input_tokens: 10 } });
    await tickCountdown(h.api);
    expect(alerts()).toHaveLength(2);
    await h.emit('session.end', { sessionId: 'sess-engine-toast' });
  });

  test('cache: a failed read keeps the last expiry between turns, but not past a new main turn', async () => {
    const h = createHarness();
    let fails = false;
    withEngineCache(h, () => {
      if (fails) throw new Error('usage unavailable');
      return { isWarm: true, ttl: '5m', expiresAt: Date.now() + 200_000 };
    });
    await h.emit('session.start', { sessionId: 'sess-engine-fail' });
    fails = true;
    await h.emit('turn.complete', { agentId: 'sub-1', usage: { input_tokens: 10 } });
    expect(await cachePane(h)).toMatch(/Cache \(5 min\) 03:/);
    await h.emit('turn.complete', { usage: { input_tokens: 10 } }); // this request moved the expiry
    expect(await cachePane(h)).toMatch(/Cache \(~1h\) ~/);
    await h.emit('session.end', { sessionId: 'sess-engine-fail' });
  });

  test('cache: the pane is redrawn when the engine drops the expiry', async () => {
    const h = createHarness();
    let expiresAt: number | undefined = Date.now() + 40_000; // < 60 s: re-read on the first tick
    withEngineCache(h, () => ({ isWarm: expiresAt !== undefined, ttl: '5m', expiresAt }));
    await h.emit('session.start', { sessionId: 'sess-engine-drop' });
    expiresAt = undefined;
    const before = h.invalidations;
    await tickCountdown(h.api);
    expect(computePromptCacheStatus().line).toContain('nothing cached');
    expect(h.invalidations).toBeGreaterThan(before);
    await h.emit('session.end', { sessionId: 'sess-engine-drop' });
  });

  test('cache: after a plugin reload (no session.start) the pane reads the engine itself', async () => {
    resetCacheReading();
    const h = createHarness();
    withEngineCache(h, () => ({ isWarm: true, ttl: '1h', expiresAt: Date.now() + 3_000_000 }));
    expect(await cachePane(h)).toMatch(/Cache \(1h\) (50:00|49:59)/);
  });

  test('cache: the countdown survives a /clear (session.end without session.start)', async () => {
    const h = createHarness();
    let expiresAt = Date.now() + 3_000_000;
    withEngineCache(h, () => ({ isWarm: true, ttl: '1h', expiresAt }));
    await h.emit('session.start', { sessionId: 'sess-engine-clear' });
    await h.emit('session.end', { reason: 'clear', sessionId: 'sess-engine-clear' });
    expect(promptCacheState.engine).toBeNull();
    expiresAt = Date.now() + 30_000;
    await h.emit('turn.complete', { usage: { input_tokens: 10 } });
    await sleep(1_300); // the real timer
    expect(h.toasts.filter((t) => t.includes('Prompt cache expires'))).toHaveLength(1);
  });

  test('session start: the 5 Zero-Token panes are open without stealing focus', async () => {
    const h = createHarness();
    await h.emit('session.start', { sessionId: 'sess-autostart-1' });
    expect([...h.openedPanes].sort()).toEqual(
      ['crew-agents', 'crew-board', 'crew-cache', 'crew-stack', 'crew-turns'],
    );
    await h.emit('session.end', { sessionId: 'sess-autostart-1' });
  });

  test("ui.open: the host only accepts focus:true or the field being absent (never focus:false)", async () => {
    const h = createHarness();
    const opened: Array<Record<string, unknown>> = [];
    const realOpen = h.api.ui.open;
    h.api.ui.open = async (opts: any) => {
      opened.push({ ...opts });
      return realOpen(opts);
    };
    await h.emit('session.start', { sessionId: 'sess-focus-1' });
    await h.emit('command.run', { args: 'all off' }, 'command=crew-ui');
    await h.emit('command.run', { args: 'all on' }, 'command=crew-ui');
    expect(opened.length).toBeGreaterThanOrEqual(10);
    for (const o of opened) {
      expect('focus' in o ? o.focus : true).toBe(true);
    }
    await h.emit('session.end', { sessionId: 'sess-focus-1' });
  });
});

describe('CLAUDE_BATCH.md unsorted section: English header, French legacy header', () => {
  const md = (header: string) =>
    `## Batch A
- \`a.md\`
Zone : \`src/a/\`

${header}
- \`loose.md\`
`;

  for (const header of ['## Unsorted', '## À classer', '### A classer']) {
    test(`'${header}' bounds the last batch and lists the loose task`, () => {
      const parsed = parseClaudeBatch(md(header));
      expect(parsed.sections.length).toBe(1);
      expect(parsed.sections[0].tasks.map((t) => t.slug)).toEqual(['a.md']);
      expect(parsed.unclassified).toContain('loose.md');
    });
  }
});

describe('/crew-version mod command (0-token, same text as the crew-version skill)', () => {
  const run = async (files: Record<string, string>) => {
    const h = createHarness(files);
    (h.api as unknown as { plugin: { root: string } }).plugin = { root: 'plug' };
    return h.emit('command.run', { command: 'crew-version', args: '' }, 'command=crew-version');
  };

  test('version found: v<version>', async () => {
    const res = await run({ 'plug/.claude-plugin/plugin.json': '{"name":"crew-mates","version":"1.7.1"}' });
    expect(res).toEqual({ text: 'v1.7.1' });
  });

  test('plugin.json missing: unknown version', async () => {
    expect(await run({})).toEqual({ text: 'unknown version' });
  });

  test('malformed JSON or no version field: unknown version, never a throw', async () => {
    expect(await run({ 'plug/.claude-plugin/plugin.json': '{not json' })).toEqual({ text: 'unknown version' });
    expect(await run({ 'plug/.claude-plugin/plugin.json': '{"name":"x"}' })).toEqual({ text: 'unknown version' });
  });

  test('registered as a slash command at session start', async () => {
    const h = createHarness();
    await h.emit('session.start', { sessionId: 'sess-ver-1' });
    expect(h.registeredCommands).toContain('crew-version');
    await h.emit('session.end', { sessionId: 'sess-ver-1' });
  });
});

describe('/crew-count mod command (0-token, same report as the crew-count skill)', () => {
  const run = async (proc: unknown, plugin: unknown = { root: 'plug' }) => {
    const h = createHarness();
    (h.api.env as { get: unknown }).get = async () => undefined; // as in the real host: no raw CLAUDE_PROJECT_DIR
    const api = h.api as unknown as Record<string, unknown>;
    api.plugin = plugin;
    if (proc !== undefined) api.process = proc;
    await h.emit('session.start', { sessionId: 'sess-cnt-run', cwd: '/repo' });
    return h.emit('command.run', { command: 'crew-count', args: '' }, 'command=crew-count');
  };

  test('prints the report field of crew_hook.py count', async () => {
    const calls: string[][] = [];
    const res = await run({
      run: async (argv: string[]) => {
        calls.push(argv);
        return { exitCode: 0, stdout: JSON.stringify({ report: '**2 terminals**' }), stderr: '' };
      },
    });
    expect(res).toEqual({ text: '**2 terminals**' });
    expect(calls[0].slice(1)).toEqual(['plug/scripts/crew_hook.py', 'count']);
  });

  test('runs with cwd = plugin root, the project through env, a timeout; no project root: unavailable, no spawn', async () => {
    const inits: any[] = [];
    const proc = { run: async (_a: string[], init: any) => (inits.push(init), { exitCode: 0, stdout: '{"report":"r"}', stderr: '' }) };
    const h = createHarness();
    (h.api.env as { get: unknown }).get = async () => undefined; // as in the real host: no raw CLAUDE_PROJECT_DIR
    const api = h.api as unknown as Record<string, any>;
    api.plugin = { root: 'plug' };
    api.process = proc;
    await h.emit('session.start', { sessionId: 'sess-cnt-env', cwd: '/repo' }); // raw env unset: the session cwd is the project
    await h.emit('command.run', { command: 'crew-count', args: '' }, 'command=crew-count');
    expect(inits.at(-1)).toMatchObject({ cwd: 'plug', env: { CLAUDE_PROJECT_DIR: '/repo' }, timeoutMs: 10_000 });
    await h.emit('session.start', { sessionId: 'sess-cnt-none' }); // no env, no cwd
    const spawned = inits.length; // the band may also spawn at session.start
    const res = (await h.emit('command.run', { command: 'crew-count', args: '' }, 'command=crew-count')) as { text: string };
    expect(res.text).toContain('no project root');
    expect(inits.length).toBe(spawned);
  });

  test('falls back to the next interpreter, then reports unavailable, never throws', async () => {
    let n = 0;
    const ok = await run({
      run: async () => (n++ === 0 ? { exitCode: 127, stdout: '', stderr: 'nope' } : { exitCode: 0, stdout: '{"report":"r"}', stderr: '' }),
    });
    expect(ok).toEqual({ text: 'r' });
    const bad = (await run({ run: async () => ({ exitCode: 0, stdout: 'not json', stderr: '' }) })) as { text: string };
    expect(bad.text).toContain('crew-count unavailable');
    const none = (await run(undefined, {})) as { text: string };
    expect(none.text).toContain('crew-count unavailable');
  });

  test('/crew-status runs the status subcommand', async () => {
    const h = createHarness();
    (h.api.env as { get: unknown }).get = async () => undefined; // as in the real host: no raw CLAUDE_PROJECT_DIR
    const calls: string[][] = [];
    const api = h.api as unknown as Record<string, unknown>;
    api.plugin = { root: 'plug' };
    await h.emit('session.start', { sessionId: 'sess-cnt-st', cwd: '/repo' });
    api.process = { run: async (argv: string[]) => (calls.push(argv), { exitCode: 0, stdout: '{"report":"**Crew status**"}', stderr: '' }) };
    expect(await h.emit('command.run', { command: 'crew-status', args: '' }, 'command=crew-status')).toEqual({ text: '**Crew status**' });
    expect(calls[0].slice(1)).toEqual(['plug/scripts/crew_hook.py', 'status']);
  });

  test('registered as a slash command at session start', async () => {
    const h = createHarness();
    (h.api.env as { get: unknown }).get = async () => undefined; // as in the real host: no raw CLAUDE_PROJECT_DIR
    await h.emit('session.start', { sessionId: 'sess-cnt-1' });
    expect(h.registeredCommands).toEqual(expect.arrayContaining(['crew-count', 'crew-status']));
    await h.emit('session.end', { sessionId: 'sess-cnt-1' });
  });

  test('the project of the session is still known after a turn', async () => {
    const h = createHarness();
    (h.api.env as { get: unknown }).get = async () => undefined; // as in the real host: no raw CLAUDE_PROJECT_DIR
    const projects: string[] = [];
    Object.assign(h.api, {
      plugin: { root: 'plug' },
      process: {
        run: async (_argv: string[], init: any) => (projects.push(init.env.CLAUDE_PROJECT_DIR), { exitCode: 0, stdout: JSON.stringify({ report: 'ok' }) }),
      },
    });
    const count = () => h.emit('command.run', { command: 'crew-count', args: '' }, 'command=crew-count');
    await h.emit('session.start', { sessionId: 'sess-cnt-2', cwd: '/repo' });
    await count();
    await h.emit('turn.complete', {});
    expect(await count()).toEqual({ text: 'ok' });
    expect([projects[0], projects.at(-1)]).toEqual(['/repo', '/repo']);
    await h.emit('session.end', { sessionId: 'sess-cnt-2' });
  });
});

describe('task metrics: one record per run, active time, subagent turns', () => {
  const METRICS = '.claude/crew-batch-metrics.json';
  const TASK = 'crew/CURRENT_TASKS/task-m.md';
  const batchMd = (line: string) => `# Batching\n## Batch M\nZone : \`src/\`\n- ${line}\n- \`task-n.md\`\n`;
  const metricsHarness = (metrics?: unknown) =>
    createHarness({
      ...(metrics === undefined
        ? {}
        : { [METRICS]: typeof metrics === 'string' ? metrics : JSON.stringify(metrics) }),
      'crew/CLAUDE_CONTEXT/crew_lock.json': JSON.stringify({
        sessions: {
          'sess-m': {
            batch: 'Batch M',
            tasks: ['task-m.md'],
            worktree: null,
            branch: null,
            since: new Date().toISOString(),
          },
        },
      }),
      [TASK]: '# Task M\n- [x] A\n- [ ] B\n',
      'crew/TODO/task-n.md': '# Task N\n- [ ] A\n',
      'crew/CLAUDE_BATCH.md': batchMd('`task-m.md`'),
    });
  const saved = (h: HarnessContext) => JSON.parse(h.files.get(METRICS) || '{}');
  const closeTask = async (h: HarnessContext) => {
    h.files.delete(TASK);
    await h.api.fs.write('crew/CLAUDE_BATCH.md', batchMd('~~`task-m.md`~~'));
  };
  const turn = (input: number, extra: Record<string, unknown> = {}) => ({
    durationMs: 60_000,
    usage: { input_tokens: input, output_tokens: 0 },
    ...extra,
  });

  test('a second session with a stale in-memory copy never closes the task again', async () => {
    const h = metricsHarness();
    await h.emit('session.start', { sessionId: 'sess-m' });
    await h.emit('turn.complete', turn(1_000));
    const staleMemory = structuredClone(batchEtaState.metrics);
    expect(staleMemory.inFlightTasks['task-m.md']).toBeDefined();

    await closeTask(h);
    await h.emit('turn.complete', turn(2_000)); // session A closes the task
    expect(saved(h).completedTasks.length).toBe(1);

    batchEtaState.metrics = staleMemory; // session B: loaded before the closure
    batchEtaState.ownRun = null;
    crewRuntimeState.activeTaskSlug = 'task-m.md';
    await h.emit('turn.complete', turn(3_000));
    await h.emit('turn.complete', turn(3_000));
    expect(saved(h).completedTasks.length).toBe(1);
    expect(saved(h).inFlightTasks['task-m.md']).toBeUndefined();
    await h.emit('session.end', { sessionId: 'sess-m' });
  });

  test('a session that still names a closed task as active adds no record', async () => {
    const h = metricsHarness();
    await h.emit('session.start', { sessionId: 'sess-m' });
    await closeTask(h);
    await h.emit('turn.complete', turn(2_000));
    expect(saved(h).completedTasks.length).toBe(1);
    // the lock still lists the task: resuming the session must not start a new run
    await h.emit('session.start', { sessionId: 'sess-m' });
    await h.emit('turn.complete', turn(2_000));
    expect(saved(h).completedTasks.length).toBe(1);
    await h.emit('session.end', { sessionId: 'sess-m' });
  });

  test('a task reopened later is a new record', async () => {
    const past = Date.now() - 3_600_000;
    const h = metricsHarness({
      completedTasks: [
        { slug: 'task-m.md', batchKey: 'Batch M', durationMs: 60_000, tokensUsed: 10, completedAtMs: past },
      ],
      inFlightTasks: {},
    });
    await h.emit('session.start', { sessionId: 'sess-m' });
    await h.emit('turn.complete', turn(1_000));
    await closeTask(h);
    await h.emit('turn.complete', turn(1_000));
    expect(saved(h).completedTasks.length).toBe(2);
    await h.emit('session.end', { sessionId: 'sess-m' });
  });

  test('the record holds the active time and the raw token classes, closing turn included', async () => {
    const h = metricsHarness();
    await h.emit('session.start', { sessionId: 'sess-m' });
    const usage = {
      input_tokens: 100,
      output_tokens: 20,
      cache_read_input_tokens: 1_000,
      cache_creation_input_tokens: 300,
    };
    await h.emit('turn.complete', { durationMs: 60_000, usage });
    await closeTask(h);
    await h.emit('tool.call', { tool: 'Bash', input: { command: 'python crew/crew_hook.py close' } });
    await h.emit('turn.complete', { durationMs: 30_000, usage });
    const [record] = saved(h).completedTasks;
    expect(record.activeMs).toBe(90_000);
    expect(record.tokens).toEqual({ input: 200, output: 40, cacheRead: 2_000, cacheWrite: 600 });
    expect(record.tokensUsed).toBe(1_040);
    expect(typeof record.durationMs).toBe('number');
    await h.emit('session.end', { sessionId: 'sess-m' });
  });

  test('load: old duplicates of one run collapse to the record with the most tokens', () => {
    const start = 1_797_983_558_630;
    const rec = (completedAtMs: number, tokensUsed: number, startedAtMs = start) => ({
      slug: 'dup.md',
      batchKey: 'B',
      durationMs: completedAtMs - startedAtMs,
      tokensUsed,
      completedAtMs,
    });
    const first = rec(start + 3_211_759, 455_083);
    const audited = [first, rec(start + 3_320_808, 33_329), rec(start + 3_324_072, 365_524)];
    expect(parseBatchMetrics(JSON.stringify({ completedTasks: audited })).completedTasks).toEqual([first]);

    const reopened = rec(start + 9_000_000, 5, start + 8_000_000);
    expect(
      parseBatchMetrics(JSON.stringify({ completedTasks: [...audited, reopened] })).completedTasks,
    ).toEqual([first, reopened]);
  });

  test('load: missing file, invalid JSON or malformed entries give usable metrics', async () => {
    const empty = { completedTasks: [], inFlightTasks: {} };
    expect(parseBatchMetrics('')).toEqual(empty);
    expect(parseBatchMetrics('{oops')).toEqual(empty);
    expect(parseBatchMetrics('null')).toEqual(empty);
    expect(parseBatchMetrics('{"completedTasks":[null],"inFlightTasks":{"a.md":null}}')).toEqual(empty);
  });

  test('ETA: active time wins over wall clock, which stays the fallback for old records', () => {
    const wall = { slug: 'old.md', batchKey: 'M', durationMs: 900 * 60_000, tokensUsed: 1_000, completedAtMs: 1 };
    const active = { ...wall, slug: 'new.md', activeMs: 10 * 60_000, completedAtMs: 2 };
    const eta = (metrics: Parameters<typeof computeBatchEta>[0]['metrics'], done = 0) =>
      computeBatchEta({
        batchKey: 'M',
        batchTotalTasks: 1,
        batchDoneTasks: 0,
        activeTaskSlug: 'cur.md',
        activeTaskDone: done,
        activeTaskTotal: 2,
        metrics,
        nowMs: 600 * 60_000,
      }).estimatedRemainingMs;

    expect(eta({ completedTasks: [wall], inFlightTasks: {} })).toBe(900 * 60_000);
    expect(eta({ completedTasks: [wall, active], inFlightTasks: {} })).toBe(10 * 60_000);
    expect(eta({ completedTasks: [wall, { ...active, batchKey: 'other' }], inFlightTasks: {} })).toBe(10 * 60_000);
    // only the running task has active time: 4 min for half of it, half left
    const inFlightTasks = {
      'cur.md': { slug: 'cur.md', batchKey: 'M', startedAtMs: 0, tokensUsed: 10, activeMs: 4 * 60_000 },
    };
    expect(eta({ completedTasks: [], inFlightTasks }, 1)).toBe(4 * 60_000);
    expect(eta({ completedTasks: [wall], inFlightTasks }, 1)).toBe(4 * 60_000);
  });

  test('subagent events: tokens count for the task, nothing else of the main turn moves', async () => {
    const h = metricsHarness();
    await h.emit('session.start', { sessionId: 'sess-m' });
    await h.emit('turn.complete', turn(1_000, { contextTokens: 40_000 }));
    await h.emit('turn.start', {});
    await h.emit('tool.call', { tool: 'Agent' });
    const refreshedAt = Date.now() - 50_000;
    promptCacheState.lastRefreshAtMs = refreshedAt;
    const turnCount = crewRuntimeState.turnCount;
    const turns = turnInspectorState.turns.length;
    const startMs = turnInspectorState.activeTurnStartMs;

    await h.emit('turn.start', { agentId: 'agent-1' });
    await h.emit('turn.complete', turn(500, { agentId: 'agent-1', contextTokens: 140_000 }));

    expect(crewRuntimeState.turnCount).toBe(turnCount);
    expect(turnInspectorState.turns.length).toBe(turns);
    expect(turnInspectorState.activeTurnStartMs).toBe(startMs);
    expect(turnInspectorState.activeTurnTools.get('Agent')).toBe(1);
    expect(promptCacheState.lastRefreshAtMs).toBe(refreshedAt);
    expect(computeTokenWeather().contextTokens).toBe(40_000);
    const inFlight = saved(h).inFlightTasks['task-m.md'];
    expect(inFlight.tokensUsed).toBe(1_500);
    expect(inFlight.activeMs).toBe(60_000);
    await h.emit('session.end', { sessionId: 'sess-m' });
  });

  test('a subagent turn never closes the task: the main turn still adds its tokens', async () => {
    const h = metricsHarness();
    await h.emit('session.start', { sessionId: 'sess-m' });
    await closeTask(h);
    await h.emit('turn.complete', turn(500, { agentId: 'agent-1' }));
    expect(saved(h).completedTasks.length).toBe(0);
    await h.emit('turn.complete', turn(1_000));
    expect(saved(h).completedTasks.length).toBe(1);
    expect(saved(h).completedTasks[0].tokensUsed).toBe(1_500);
    await h.emit('session.end', { sessionId: 'sess-m' });
  });

  test('closure recorded first by another session: the closing turn is added to that record, once', async () => {
    const h = metricsHarness();
    await h.emit('session.start', { sessionId: 'sess-m' });
    await h.emit('turn.complete', turn(1_000));
    const mine = structuredClone(batchEtaState);

    await closeTask(h);
    batchEtaState.metrics = { completedTasks: [], inFlightTasks: {} }; // unrelated session B
    batchEtaState.ownRun = null;
    crewRuntimeState.activeTaskSlug = null;
    await h.emit('turn.complete', turn(7));
    expect(saved(h).completedTasks[0].tokensUsed).toBe(1_000);

    Object.assign(batchEtaState, mine); // back in session A, a subagent then the closing turn
    crewRuntimeState.activeTaskSlug = 'task-m.md';
    await h.emit('turn.complete', turn(500, { agentId: 'agent-1' }));
    await h.emit('turn.complete', turn(2_000));
    await h.emit('turn.complete', turn(9_000)); // unrelated work afterwards
    expect(saved(h).completedTasks.length).toBe(1);
    expect(saved(h).completedTasks[0].tokensUsed).toBe(3_500);
    expect(saved(h).completedTasks[0].activeMs).toBe(120_000);
    await h.emit('session.end', { sessionId: 'sess-m' });
  });

  for (const withSubagent of [false, true]) {
    test(`a task started and closed in one turn gets that turn, not the next task (subagent: ${withSubagent})`, async () => {
      const h = metricsHarness();
      const lockPath = 'crew/CLAUDE_CONTEXT/crew_lock.json';
      const lock = h.files.get(lockPath) || '';
      h.files.set(lockPath, '{"sessions":{}}');
      h.files.delete(TASK);
      await h.api.fs.write('crew/TODO/task-m.md', '# Task M\n- [ ] A\n');
      await h.emit('session.start', { sessionId: 'sess-m' });
      expect(crewRuntimeState.activeTaskSlug).toBe(null);

      h.files.delete('crew/TODO/task-m.md');
      h.files.set(lockPath, lock);
      await h.api.fs.write(TASK, '# Task M\n- [ ] A\n');
      await h.emit('tool.call', { tool: 'Bash', input: { command: 'crew_hook.py start' } });
      await h.emit('tool.call', { tool: 'Read' });
      if (withSubagent) await h.emit('turn.complete', turn(500, { agentId: 'agent-1' }));

      h.files.set(lockPath, '{"sessions":{}}');
      await h.api.fs.write('crew/CURRENT_TASKS/task-z.md', '# Task Z\n- [ ] A\n');
      await closeTask(h);
      await h.emit('tool.call', { tool: 'Bash', input: { command: 'crew_hook.py close' } });
      expect(crewRuntimeState.activeTaskSlug).toBe('task-z.md');
      await h.emit('tool.call', { tool: 'Read' });
      await h.emit('turn.complete', turn(50_000));

      const { completedTasks, inFlightTasks } = saved(h);
      expect(completedTasks.map((t: { slug: string }) => t.slug)).toEqual(['task-m.md']);
      expect(completedTasks[0].tokensUsed).toBe(withSubagent ? 50_500 : 50_000);
      expect(completedTasks[0].activeMs).toBe(60_000);
      expect(inFlightTasks['task-z.md']).toBeUndefined();

      await h.emit('turn.complete', turn(3_000)); // the next turn does belong to task-z
      expect(saved(h).inFlightTasks['task-z.md'].tokensUsed).toBe(3_000);
      await h.emit('session.end', { sessionId: 'sess-m' });
    });
  }

  test('a task reopened within the same session is a new run', async () => {
    const h = metricsHarness();
    await h.emit('session.start', { sessionId: 'sess-m' });
    crewRuntimeState.sessionStartedAtMs = Date.now() - 10_000;
    await closeTask(h);
    await h.emit('turn.complete', turn(1_000));
    await new Promise((resolve) => setTimeout(resolve, 5)); // distinct timestamps

    await h.api.fs.write(TASK, '# Task M\n- [ ] A\n');
    await h.api.fs.write('crew/CLAUDE_BATCH.md', batchMd('`task-m.md`'));
    await h.emit('tool.call', { tool: 'Bash', input: { command: 'crew_hook.py start' } });
    await h.emit('turn.complete', turn(2_000));
    await closeTask(h);
    await h.emit('turn.complete', turn(4_000));
    expect(saved(h).completedTasks.map((t: { tokensUsed: number }) => t.tokensUsed)).toEqual([1_000, 6_000]);
    await h.emit('session.end', { sessionId: 'sess-m' });
  });

  test('an in-flight entry of the older version closes without a partial active time', async () => {
    const startedAtMs = Date.now() - 3_600_000;
    const h = metricsHarness({
      completedTasks: [],
      inFlightTasks: {
        'task-m.md': { slug: 'task-m.md', batchKey: 'Batch M', startedAtMs, tokensUsed: 100 },
      },
    });
    await h.emit('session.start', { sessionId: 'sess-m' });
    await closeTask(h);
    await h.emit('turn.complete', turn(1_000));
    const [record] = saved(h).completedTasks;
    expect(record.tokensUsed).toBe(1_100);
    expect(record.startedAtMs).toBe(startedAtMs);
    expect(record.activeMs).toBeUndefined();
    expect(record.tokens).toBeUndefined();
    await h.emit('session.end', { sessionId: 'sess-m' });
  });

  test('batch worktree: crew state and metrics are read from the main checkout', async () => {
    const h = metricsHarness();
    await h.emit('session.start', { sessionId: 'sess-m' });
    const roots = { projectRoot: crewRuntimeState.projectRoot, mainRoot: crewRuntimeState.mainRoot };
    // the worktree has no crew/ folder of its own
    Object.assign(crewRuntimeState, { projectRoot: 'wt', mainRoot: '.' });
    await h.emit('turn.complete', turn(1_000));
    expect(saved(h).completedTasks.length).toBe(0);
    expect(saved(h).inFlightTasks['task-m.md'].tokensUsed).toBe(1_000);
    await closeTask(h);
    await h.emit('turn.complete', turn(1_000));
    expect(saved(h).completedTasks.length).toBe(1);
    Object.assign(crewRuntimeState, roots);
    await h.emit('session.end', { sessionId: 'sess-m' });
  });

  test('a task closed while this session was idle keeps its record: the next turn goes to the new task', async () => {
    const h = metricsHarness();
    await h.emit('session.start', { sessionId: 'sess-m' });
    await h.emit('turn.start', {});
    await h.emit('turn.complete', turn(1_000));
    const idle = structuredClone(batchEtaState);
    await closeTask(h);
    await h.emit('turn.complete', turn(0, { durationMs: 0 })); // the owner's session records the closure
    Object.assign(batchEtaState, idle);

    const lockPath = 'crew/CLAUDE_CONTEXT/crew_lock.json';
    h.files.set(lockPath, (h.files.get(lockPath) || '').replace('task-m.md', 'task-n.md'));
    await h.emit('turn.start', { agentId: 'agent-1' });
    expect(batchEtaState.ownRun?.slug).toBe('task-m.md');
    await h.emit('turn.start', {});
    h.files.delete('crew/TODO/task-n.md');
    await h.api.fs.write('crew/CURRENT_TASKS/task-n.md', '# Task N\n- [ ] A\n');
    await h.emit('tool.call', { tool: 'Bash', input: { command: 'crew_hook.py start' } });
    await h.emit('tool.call', { tool: 'Read' });
    await h.emit('turn.complete', turn(50_000));

    expect(saved(h).completedTasks.length).toBe(1);
    expect(saved(h).completedTasks[0].tokensUsed).toBe(1_000);
    expect(saved(h).completedTasks[0].activeMs).toBe(60_000);
    expect(saved(h).inFlightTasks['task-n.md'].tokensUsed).toBe(50_000);
    await h.emit('session.end', { sessionId: 'sess-m' });
  });
});
