/**
 * Mod 16 — crew-auto.ts
 *
 * `/crew-auto`: once a task is really closed, runs `/clear` then `/crew-start`, as if the user had typed them.
 *
 * At the end of a turn the engine says what happened (`crew_tools.py signals next`, one signal), CREW_AUTO_RULES says
 * what to do. Only TASK_DONE chains; whatever is not understood waits, because a wrong `/clear` costs the context
 * of a task. Off until typed; kept in memory, so a restart or a plugin reload turns it off.
 *
 * The only mod that makes the model work: see the golden rules in `register.ts`.
 */

import { addBandSegments, isSubagentEvent, runPluginScript } from './shared.ts';
import type { ModApi, ModRegistrar } from './shared.ts';

export const CREW_AUTO_COMMAND = 'crew-auto';
export const CREW_AUTO_ARGS = '[on|off|status]';
/** Time left to read the closing report, or to start typing. */
export const CREW_AUTO_DELAY_MS = 5_000;
/** Between two looks at a session that is still busy (background agent) or in a dialog. */
const BUSY_RETRY_MS = 1_000;
const SIGNAL_TIMEOUT_MS = 15_000;
/** Origins of the prompts nobody typed; any other one counts as the user's. */
const MACHINE_PROMPTS = ['task-notification', 'plugin'];
const MAX_FIVE_HOUR_PERCENT = 90;
const NOTE_MAX = 100;
const HOLD = 'on hold, /crew-auto to go on';
const BUSY = 'waiting for the session to be idle';

interface Facts {
  signal: string;
  task?: string;
  next?: string;
  reason?: string;
  /** Session the signal is about. */
  session?: string;
}

/** `wait`: the mode stays on, the user has the hand. `stop`: it turns off. `chain`: `/clear`, then `/crew-start`. */
interface Rule {
  reaction: 'wait' | 'stop' | 'chain';
  /** Reaction once the user has just typed `/crew-auto`; `start` runs `/crew-start` alone, the session is new. */
  typed?: 'chain' | 'start';
  /** A task was closed. */
  isClosure?: true;
  /** What the user is told; nothing when the conversation already shows it. */
  notice?: (facts: Facts) => string;
}

/** Signals of `crew/crewlib/signals.py`, then those that only Claude Code knows. No other code tests their names. */
export const CREW_AUTO_RULES: Record<string, Rule> = {
  NO_TASK: { reaction: 'wait', typed: 'start' },
  TASK_OPEN: { reaction: 'wait' },
  TASK_PAUSED: { reaction: 'wait', typed: 'chain', notice: (f) => `${f.task} is paused, /crew-auto to go on with another task` },
  TASK_NOT_MERGED: { reaction: 'stop', notice: (f) => `${f.task} is closed but not merged: ${f.reason}` },
  QUEUE_EMPTY: { reaction: 'stop', isClosure: true, notice: (f) => `nothing left to start: ${f.reason}` },
  TASK_DONE: { reaction: 'chain', isClosure: true },
  USER_STOP: { reaction: 'stop', notice: () => 'turn interrupted' },
  TURN_FAILED: { reaction: 'stop', notice: (f) => `the turn failed (${f.reason})` },
  QUOTA_HIGH: { reaction: 'stop', notice: (f) => `5-hour limit used at ${f.reason}` },
};
const NOT_UNDERSTOOD: Rule = { reaction: 'wait', notice: (f) => f.reason || `unknown signal ${f.signal}` };
const ruleOf = (facts: Facts): Rule => CREW_AUTO_RULES[facts.signal] ?? NOT_UNDERSTOOD;

export interface CrewAutoState {
  on: boolean;
  /** Tasks closed since the mode was turned on. */
  done: number;
  /** Shown in the band until the next turn: why it waits or stopped. */
  note: string | null;
  /** Changes with every prompt, turn and `/crew-auto`: a `/clear` prepared under an older one is dropped. */
  generation: number;
  /** The last prompt came from the user, not from a background task or this mod. */
  isUserPrompt: boolean;
  /** Closure (`session/task`) waiting for its `/clear`, the one the user interrupted, the last one counted. */
  scheduled: string | null;
  held: string | null;
  counted: string | null;
}

const initialState = (): CrewAutoState => ({
  on: false,
  done: 0,
  note: null,
  generation: 0,
  isUserPrompt: true,
  scheduled: null,
  held: null,
  counted: null,
});

export const crewAutoState: CrewAutoState = initialState();

/** The signals are read one at a time, in the order of the turns. */
let reading: Promise<unknown> = Promise.resolve();

/** Back to the state of a new process (tests). */
export function resetCrewAuto(): void {
  Object.assign(crewAutoState, initialState());
}

/** Text of the band; null when the mode is off and has nothing to say. */
export function formatCrewAuto(): string | null {
  const { on, done, note } = crewAutoState;
  if (!on && !note) return null;
  const text = on ? `🔁 auto · ${done} done` : '🔁 auto off';
  return note ? `${text} · ${note.length > NOTE_MAX ? `${note.slice(0, NOTE_MAX - 1)}…` : note}` : text;
}

function turnOff(note: string | null): void {
  Object.assign(crewAutoState, { on: false, note, scheduled: null, held: null, generation: crewAutoState.generation + 1 });
}

const closureOf = (facts: Facts) => `${facts.session}/${facts.task}`;

/** Counts a closure once, however many turns follow it. */
function countClosure(facts: Facts, typed: boolean): void {
  if (!ruleOf(facts).isClosure || crewAutoState.counted === closureOf(facts)) return;
  crewAutoState.counted = closureOf(facts);
  if (!typed) crewAutoState.done += 1; // typed: it was closed before the mode was on
}

/** Tells the user, once: the band keeps the same text until the next turn. */
function tell($: any, message: string | null | undefined): void {
  if (message) $.ui.toast(`🔁 crew-auto: ${message}`);
  $.ui.invalidate('ui.render');
}

async function readSignal($: any, project: string): Promise<Facts> {
  const session = String(await $.session.id());
  const output = await runPluginScript($ as ModApi, {
    label: 'crew signal',
    script: 'crew_tools.py',
    args: ['signals', 'next', '--session', session],
    project,
    timeoutMs: SIGNAL_TIMEOUT_MS,
  });
  if (typeof output === 'string') return { signal: 'UNREADABLE', reason: output, session };
  return { ...output, signal: String(output.signal), session } as Facts;
}

/** Use of the 5-hour window in percent; 0 when unknown, or reset since it was read. */
async function fiveHourPercent($: any): Promise<number> {
  try {
    const limits = (await $.session.usage()).rateLimits as Array<{ kind: string; percentUsed: number; resetsAt?: string }>;
    const window = limits.find((limit) => limit.kind === 'five_hour');
    return window && !(Date.parse(window.resetsAt ?? '') < Date.now()) ? window.percentUsed : 0;
  } catch {
    return 0;
  }
}

/** Applies the rule of a signal and returns what to tell the user. `typed`: they have just asked to go on. */
async function react($: any, facts: Facts, typed: boolean): Promise<string | null> {
  const state = crewAutoState;
  const rule = ruleOf(facts);
  const reaction = (typed && rule.typed) || rule.reaction;
  const notice = rule.notice?.(facts) ?? null;
  countClosure(facts, typed);
  if (reaction === 'stop') {
    turnOff(notice);
    return `off, ${notice}`;
  }
  if (reaction === 'wait') {
    state.note = notice;
    return notice;
  }
  if (!typed && state.held === closureOf(facts)) {
    state.note = HOLD;
    return null;
  }
  const generation = state.generation;
  const used = await fiveHourPercent($);
  if (state.generation !== generation) return null;
  if (used >= MAX_FIVE_HOUR_PERCENT) return react($, { signal: 'QUOTA_HIGH', reason: `${used} %` }, false);
  Object.assign(state, { scheduled: closureOf(facts), held: null });
  // From a timer: the engine refuses a command run from a hook it is waiting for.
  const withClear = reaction === 'chain';
  $.clock.after(withClear ? CREW_AUTO_DELAY_MS : 1, () => launch($, generation, withClear));
  if (!withClear) return 'on, starting a task';
  return `${facts.task} ${rule.isClosure ? 'closed' : 'paused'}, next task in ${CREW_AUTO_DELAY_MS / 1000} s (type to hold)`;
}

/** `/clear` (unless the session is new) then `/crew-start`, given up as soon as the user does something else. */
async function launch($: any, generation: number, withClear: boolean): Promise<void> {
  const state = crewAutoState;
  const isCurrent = () => state.on && state.generation === generation;
  if (!isCurrent()) return;
  try {
    // A command waits for the session to be idle: asked during a turn, `/clear` would erase the answer to come.
    const status = (await $.session.info()).state?.status ?? 'idle';
    if (!isCurrent()) return;
    if (status !== 'idle') {
      $.clock.after(BUSY_RETRY_MS, () => launch($, generation, withClear));
      if (state.note === BUSY) return;
      state.note = BUSY;
      return tell($, null);
    }
    const names = ((await $.command.list()) as Array<{ name: string }>).map((command) => command.name);
    const draft = await $.prompt.read();
    if (!isCurrent()) return;
    if (String(draft?.text ?? '').trim()) {
      Object.assign(state, { held: state.scheduled, scheduled: null, note: HOLD });
      return tell($, HOLD);
    }
    const start = names.find((name) => name === 'crew-start') ?? names.find((name) => name.endsWith(':crew-start'));
    if (!start) throw new Error('/crew-start not found');
    Object.assign(state, { scheduled: null, note: null });
    if (withClear) await $.command.run({ command: 'clear' });
    if (isCurrent()) await $.command.run({ command: start });
  } catch (err) {
    if (!isCurrent()) return;
    turnOff(`could not go on: ${(err as Error)?.message ?? err}`);
    tell($, `off, ${state.note}`);
  }
}

/** `generation`: the one to act for. If the user has sent a prompt since, the closure found is put on hold. */
async function readAndReact($: any, project: string, typed: boolean, generation: number): Promise<string | null> {
  const state = crewAutoState;
  const read = reading.then(() => readSignal($, project));
  reading = read.catch(() => undefined);
  const facts = await read.catch((err): Facts => ({ signal: 'UNREADABLE', reason: String(err?.message ?? err) }));
  if (state.generation === generation) return react($, facts, typed);
  if (ruleOf(facts).reaction === 'chain' && state.isUserPrompt) state.held = closureOf(facts);
  return null;
}

async function turnEnded($: any, facts: Facts | null, project: string, generation: number): Promise<void> {
  if (!crewAutoState.on) return;
  tell($, facts ? await react($, facts, false) : await readAndReact($, project, false, generation));
}

/**
 * Called at the end of every turn; the work is done from a timer, so the turn never waits for it.
 * `generation`: read as soon as the turn ended, a queued prompt may have started another one since.
 */
export function crewAutoTurnEnd($: any, event: unknown, project: string, generation: number): void {
  if (!crewAutoState.on || isSubagentEvent(event)) return;
  const reason = String((event as { reason?: unknown })?.reason ?? 'answer');
  const ended = reason === 'aborted' ? { signal: 'USER_STOP' } : reason === 'answer' ? null : { signal: 'TURN_FAILED', reason };
  $.clock.after(1, () => turnEnded($, ended, project, generation));
}

/** Drops the `/clear` to come, if any; after a prompt of the user it stays on hold. */
function interrupt(): void {
  const state = crewAutoState;
  state.generation += 1;
  if (state.scheduled && state.isUserPrompt) state.held = state.scheduled;
  state.scheduled = null;
}

/** Called for every prompt, as soon as it is sent: its turn may start later. */
export function crewAutoPrompt(event: unknown): void {
  const { origin, command, turnId } = event as { origin?: { kind?: string }; command?: { name?: string }; turnId?: string };
  const isMachine = MACHINE_PROMPTS.includes(origin?.kind ?? '');
  // With a `turnId` it joins the turn that is running, and starts none: the user's prompt before it still counts.
  if (command?.name === CREW_AUTO_COMMAND || (isMachine && turnId)) return;
  crewAutoState.isUserPrompt = !isMachine;
  interrupt();
}

/** Called at the start of every turn, also for a prompt sent during the turn before. */
export function crewAutoTurnStart(event: unknown): void {
  if (isSubagentEvent(event)) return;
  crewAutoState.note = null;
  interrupt();
}

async function typedCommand($: any, args: string, project: string): Promise<string> {
  const state = crewAutoState;
  if (args === 'off') {
    turnOff(null);
    return 'crew-auto: off';
  }
  if (args === 'status') {
    return `crew-auto: ${state.on ? `on, ${state.done} task(s) closed` : 'off'}${state.note ? `, ${state.note}` : ''}`;
  }
  if (args && args !== 'on') return `Usage: /${CREW_AUTO_COMMAND} ${CREW_AUTO_ARGS}`;
  if (!state.on) state.done = 0;
  Object.assign(state, { on: true, note: null, held: null, scheduled: null, generation: state.generation + 1 });
  const answer = await readAndReact($, project, true, state.generation);
  return `crew-auto: ${answer ?? 'on, the next task starts once this one is closed'}`;
}

/** `on`: the engine's registrar; `bus`: the one of the mods, for the band; `projectDir`: see `registerCrewCountCommand`. */
export function registerCrewAuto(on: ModRegistrar, bus: ModRegistrar, projectDir: () => string | undefined): void {
  on('command.run', { command: CREW_AUTO_COMMAND }, async ($, e) => {
    const args = String((e as { args?: unknown })?.args ?? '').trim().toLowerCase();
    const text = await typedCommand($, args, projectDir() || '');
    $.ui.invalidate('ui.render');
    return { text };
  });
  on('prompt.submit', (_, e, next) => {
    crewAutoPrompt(e);
    return next(e);
  });
  bus('ui.render', { component: 'AbovePrompt' }, async (_, e, next) => {
    const prev = await next(e);
    const text = formatCrewAuto();
    return text ? addBandSegments(prev, { slot: 'left', bold: crewAutoState.on, text, order: 50 }) : prev;
  });
}
