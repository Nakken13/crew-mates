/**
 * Mod 6 — crew-radar.ts (Compteurs globaux)
 *
 * Shows in the status bar (line above the prompt):
 * `🟢 X Sessions online | ⚡ Y Current Tasks | 📋 Z Todo`
 *
 * Uses a lightweight lock system (`.claude/crew-sessions.lock`) updated on
 * `session.start` / `session.end` (and heartbeat on every turn) and reads the
 * project's global task state (`crew/CURRENT_TASKS/`, `crew/TODO/`, `crew_lock.json`).
 *
 * 100% local / 0-token.
 */

import {
  coalesce,
  crewRuntimeState,
  crewUiState,
  dirnamePath,
  filterCrewTaskSlugs,
  isAbsolutePath,
  joinPath,
  parseCrewLock,
  parseGitdirPointer,
  parseSessionsLock,
  resolveSessionIdFromEvent,
  resolveWorktreeMainRoot,
  ensurePoller,
  touchesCrewState,
  type ModApi,
  type ModRegistrar,
  addBandSegments,
} from './shared.ts';

export const SESSIONS_LOCK_REL_PATH = '.claude/crew-sessions.lock';

/** Same rule as `has_project` of crew_hook.py: a repository may have a `crew/` folder of its own, or none. */
async function isCrewProject($: ModApi, root: string): Promise<boolean> {
  return Boolean(await $.fs.stat(joinPath(root, 'crew/CLAUDE_CONTEXT')).catch(() => null));
}

/** Main checkout of `root` when it is a worktree of a crew project, else `root` (`_resolve_main_root` of crew_hook.py). */
async function findMainRoot($: ModApi, root: string): Promise<string> {
  const gitdir = parseGitdirPointer(await $.fs.read(joinPath(root, '.git')).catch(() => '')); // a folder: no text
  if (!gitdir) return root;
  const absGitdir = isAbsolutePath(gitdir) ? gitdir : joinPath(root, gitdir);
  const commondir = await $.fs.read(joinPath(absGitdir, 'commondir')).catch(() => '');
  const mainRoot = commondir ? resolveWorktreeMainRoot(root, gitdir, commondir) : root;
  return (await isCrewProject($, mainRoot)) ? mainRoot : root;
}

/**
 * Roots of a session started in `start`, maybe a subfolder: the outermost crew project up to the git root
 * (`_project_root` of crew_hook.py), else the git root if its main checkout is a crew project, else `start`.
 */
async function findRoots($: ModApi, start: string): Promise<{ projectRoot: string; mainRoot: string }> {
  let project: string | null = null;
  let dir = start;
  for (;;) {
    if (await isCrewProject($, dir)) project = dir;
    const parent = dirnamePath(dir);
    if (!isAbsolutePath(parent)) break; // top of the disk, or a relative start
    if (await $.fs.stat(joinPath(dir, '.git')).catch(() => null)) break;
    dir = parent;
  }
  const projectRoot = project ?? dir;
  const mainRoot = await findMainRoot($, projectRoot);
  return project || mainRoot !== projectRoot ? { projectRoot, mainRoot } : { projectRoot: start, mainRoot: start };
}

/** Saves a state file of the mods in the main checkout, best effort. Only in a crew project: the plugin runs everywhere. */
export async function writeProjectState($: ModApi, relPath: string, state: unknown): Promise<void> {
  const mainRoot = crewRuntimeState.mainRoot || crewRuntimeState.projectRoot || '.';
  if (!(await isCrewProject($, mainRoot))) return;
  await $.fs.write(joinPath(mainRoot, relPath), JSON.stringify(state, null, 2) + '\n').catch(() => undefined);
}

export interface CrewRadarState {
  onlineSessions: number;
  currentTasks: number;
  todoTasks: number;
  /** TODO set aside locally (crew_ignored.json): another dev's tasks, excluded from todoTasks. */
  othersTasks: number;
  pausedTasks: number;
  sessionIds: string[];
  /** false until the first real count: the radar is hidden rather than showing default zeros. */
  known: boolean;
}

export const crewRadarState: CrewRadarState = {
  onlineSessions: 1,
  currentTasks: 0,
  todoTasks: 0,
  othersTasks: 0,
  pausedTasks: 0,
  sessionIds: [],
  known: false,
};

export function formatCrewRadarLine(state: CrewRadarState = crewRadarState): string {
  const base = `🟢 ${state.onlineSessions} Sessions online | ⚡ ${state.currentTasks} Current Tasks | 📋 ${state.todoTasks} Todo`;
  return state.pausedTasks > 0 ? `${base} | ⏸️ ${state.pausedTasks} Paused` : base;
}

/** Short version for the band: `🟢2 ⚡1 📋5 ⏸0` (sessions, in progress, todo, paused); 0 is shown, never omitted; ` 👤N` appended if collab mode sets aside N tasks of other devs. */
export function formatCrewRadarCompact(state: CrewRadarState = crewRadarState): string {
  const others = state.othersTasks > 0 ? ` 👤${state.othersTasks}` : '';
  return `🟢${state.onlineSessions} ⚡${state.currentTasks} 📋${state.todoTasks} ⏸️${state.pausedTasks}${others}`;
}

/** Slugs of `crew/CLAUDE_CONTEXT/crew_ignored.json` ({"ignored": {"x.md": "name"}} or the older list); missing/corrupt -> empty. */
export function parseIgnoredSlugs(text: string): Set<string> {
  try {
    const raw = JSON.parse(text)?.ignored;
    if (Array.isArray(raw)) return new Set(raw.filter((x: unknown): x is string => typeof x === 'string'));
    return raw && typeof raw === 'object' ? new Set(Object.keys(raw)) : new Set();
  } catch {
    return new Set();
  }
}

/** Team mode is on = `remote_claims : true` in crew/CLAUDE_CONTEXT/CREW_CONFIG.md (set by /crew-collab on). */
export function parseCollabOn(configText: string): boolean {
  return /^\s*remote_claims\s*[:=]\s*(true|1|yes|oui|on)\s*$/im.test(configText);
}

/**
 * Real id of the live session (`$.session.id()`, which changes after a `/clear`), falling back to the
 * id the mod generated at load. Returns every id of this process that must not outlive the switch
 * (previous fallback / previous real id) so the caller can drop them from the lock.
 */
async function syncSessionId(
  $: { session?: { id?: () => string | Promise<string> } },
): Promise<{ sid: string; stale: string[] }> {
  const previous = crewRuntimeState.sessionId;
  let real = '';
  try {
    const got = await $.session?.id?.();
    if (typeof got === 'string') real = got.trim();
  } catch {
    // keep the fallback
  }
  const sid = real || previous;
  crewRuntimeState.sessionId = sid;
  return { sid, stale: previous !== sid ? [previous] : [] };
}

/**
 * Re-reads sessions + task state (no write) and refreshes the radar. Called after session.start /
 * turn.complete, after a tool that touches crew state, and every CREW_POLL_MS (other sessions).
 */
async function readCrewRadar($: ModApi): Promise<void> {
  const mainRoot = crewRuntimeState.mainRoot || crewRuntimeState.projectRoot || '.';
  const projectRoot = crewRuntimeState.projectRoot || mainRoot;
  const nowMs = Date.now();
  const parsedLock = parseSessionsLock(
    await $.fs.read(joinPath(mainRoot, SESSIONS_LOCK_REL_PATH)).catch(() => ''),
    nowMs,
  );
  const crewLocks = parseCrewLock(
    await $.fs.read(joinPath(mainRoot, 'crew/CLAUDE_CONTEXT/crew_lock.json')).catch(() => ''),
    nowMs,
  );
  const allSessionIds = new Set<string>([
    crewRuntimeState.sessionId,
    ...Object.keys(parsedLock.sessions),
    ...Object.keys(crewLocks),
  ]);

  const currentSlugsMain = filterCrewTaskSlugs(
    await $.fs.list(joinPath(mainRoot, 'crew/CURRENT_TASKS')).catch(() => []),
  );
  const currentSlugsLocal =
    projectRoot !== mainRoot
      ? filterCrewTaskSlugs(await $.fs.list(joinPath(projectRoot, 'crew/CURRENT_TASKS')).catch(() => []))
      : [];
  const lockedSlugs = Object.values(crewLocks).flatMap((s) => s.tasks);
  const uniqueCurrentTasks = new Set<string>([...currentSlugsMain, ...currentSlugsLocal, ...lockedSlugs]);

  const todoAll = filterCrewTaskSlugs(await $.fs.list(joinPath(mainRoot, 'crew/TODO')).catch(() => []));
  const collabOn = parseCollabOn(
    await $.fs.read(joinPath(mainRoot, 'crew/CLAUDE_CONTEXT/CREW_CONFIG.md')).catch(() => ''),
  );
  const ignored = collabOn
    ? parseIgnoredSlugs(
        await $.fs.read(joinPath(mainRoot, 'crew/CLAUDE_CONTEXT/crew_ignored.json')).catch(() => ''),
      )
    : new Set<string>();
  const todoSlugs = todoAll.filter((slug) => !ignored.has(slug));
  const pausedSlugs = filterCrewTaskSlugs(await $.fs.list(joinPath(mainRoot, 'crew/PAUSED')).catch(() => []));
  // A paused task is counted once, as paused.
  for (const p of pausedSlugs) uniqueCurrentTasks.delete(p);

  const before = crewRadarState.known ? formatCrewRadarCompact() : '';
  crewRadarState.sessionIds = Array.from(allSessionIds).sort();
  crewRadarState.onlineSessions = crewRadarState.sessionIds.length;
  crewRadarState.currentTasks = uniqueCurrentTasks.size;
  crewRadarState.todoTasks = todoSlugs.length;
  crewRadarState.othersTasks = todoAll.length - todoSlugs.length;
  crewRadarState.pausedTasks = pausedSlugs.length;
  crewRadarState.known = true;

  crewRuntimeState.onlineSessionsCount = crewRadarState.onlineSessions;
  crewRuntimeState.currentTasksCount = crewRadarState.currentTasks;
  crewRuntimeState.todoTasksCount = crewRadarState.todoTasks;
  crewRuntimeState.pausedTasksCount = crewRadarState.pausedTasks;
  // Re-render only on a visible change (the poller runs every few seconds).
  if (formatCrewRadarCompact() !== before) $.ui.invalidate('ui.render');
}

/** Serialized: a run started before a move never overwrites a fresher one (see `coalesce`). */
export const pollCrewRadar = coalesce(readCrewRadar);

export function registerCrewRadar(on: ModRegistrar): void {
  on('session.start', async ($, e, next) => {
    const previousSid = crewRuntimeState.sessionId;
    resolveSessionIdFromEvent(e as Record<string, unknown>);
    const { sid } = await syncSessionId($);
    const { projectRoot, mainRoot } = await findRoots($, $.env.get('CLAUDE_PROJECT_DIR') || '.');
    crewRuntimeState.projectRoot = projectRoot;
    crewRuntimeState.mainRoot = mainRoot;

    const nowMs = Date.now();
    const nowIso = new Date(nowMs).toISOString();
    const lockPath = joinPath(mainRoot, SESSIONS_LOCK_REL_PATH);
    const rawLock = await $.fs.read(lockPath).catch(() => '');
    const parsedLock = parseSessionsLock(rawLock, nowMs);
    // The fallback id generated when the mod loads is replaced by the real id: do not leave a ghost.
    if (previousSid !== sid) delete parsedLock.sessions[previousSid];

    const existing = parsedLock.sessions[sid];
    parsedLock.sessions[sid] = {
      sessionId: sid,
      startedAt: existing?.startedAt || nowIso,
      updatedAt: nowIso,
      cwd: projectRoot,
      activeTask: existing?.activeTask ?? crewRuntimeState.activeTaskSlug,
      batch: existing?.batch ?? crewRuntimeState.activeBatchKey,
      activeFiles: existing?.activeFiles ?? {},
    };

    await writeProjectState($, SESSIONS_LOCK_REL_PATH, parsedLock);

    await pollCrewRadar($);
    ensurePoller('crew-radar', () => pollCrewRadar($));
    return next(e);
  });

  on('turn.complete', async ($, e, next) => {
    // After a `/clear` the process continues under a new session id (no session.start): follow it.
    const { sid, stale } = await syncSessionId($);
    const mainRoot = crewRuntimeState.mainRoot || crewRuntimeState.projectRoot || '.';
    const projectRoot = crewRuntimeState.projectRoot || mainRoot;
    const nowMs = Date.now();
    const nowIso = new Date(nowMs).toISOString();

    const lockPath = joinPath(mainRoot, SESSIONS_LOCK_REL_PATH);
    const rawLock = await $.fs.read(lockPath).catch(() => '');
    const parsedLock = parseSessionsLock(rawLock, nowMs);
    for (const old of stale) delete parsedLock.sessions[old];

    const existing = parsedLock.sessions[sid];
    parsedLock.sessions[sid] = {
      sessionId: sid,
      startedAt: existing?.startedAt || nowIso,
      updatedAt: nowIso,
      cwd: projectRoot,
      activeTask: crewRuntimeState.activeTaskSlug,
      batch: crewRuntimeState.activeBatchKey,
      activeFiles: existing?.activeFiles ?? {},
    };

    await writeProjectState($, SESSIONS_LOCK_REL_PATH, parsedLock);

    await pollCrewRadar($);
    ensurePoller('crew-radar', () => pollCrewRadar($));
    return next(e);
  });

  // A task moved during the turn (git mv, /crew-start, Write under crew/): show it right after the tool.
  on('tool.call', async ($, e, next) => {
    const result = await next(e);
    if (touchesCrewState(e as Record<string, unknown>)) await pollCrewRadar($); // coalesce never rejects
    return result;
  });

  on('session.end', async ($, e, next) => {
    // Drop every id this process registered (generated fallback, previous real id and the ending one);
    // after a `/clear` the next turn registers the new session id.
    const ending = (e as { sessionId?: string } | null)?.sessionId;
    const ids = new Set<string>([crewRuntimeState.sessionId, ...(ending ? [ending] : [])]);
    const mainRoot = crewRuntimeState.mainRoot || crewRuntimeState.projectRoot || '.';
    const lockPath = joinPath(mainRoot, SESSIONS_LOCK_REL_PATH);
    const rawLock = await $.fs.read(lockPath).catch(() => '');
    const parsedLock = parseSessionsLock(rawLock, Date.now());

    let removed = false;
    for (const id of ids) {
      if (parsedLock.sessions[id]) {
        delete parsedLock.sessions[id];
        removed = true;
      }
    }
    if (removed) {
      await writeProjectState($, SESSIONS_LOCK_REL_PATH, parsedLock);
    }

    crewRadarState.sessionIds = Object.keys(parsedLock.sessions).sort();
    crewRadarState.onlineSessions = crewRadarState.sessionIds.length;
    crewRuntimeState.onlineSessionsCount = crewRadarState.onlineSessions;

    return next(e);
  });

  on('ui.render', { component: 'AbovePrompt' }, async (_$, e, next) => {
    const prev = await next(e);
    if (!crewUiState.bands.radar || !crewRadarState.known) return prev;
    return addBandSegments(prev, {
      slot: 'left',
      order: 10,
      color: 'cyan',
      bold: true,
      text: formatCrewRadarCompact(),
    });
  });
}

export const register = registerCrewRadar;
