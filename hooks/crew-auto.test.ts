import { describe, expect, test } from 'claude-code/testing';
import {
  CREW_AUTO_DELAY_MS,
  CREW_AUTO_RULES,
  crewAutoPrompt,
  crewAutoState,
  crewAutoTurnEnd,
  crewAutoTurnStart,
  formatCrewAuto,
  registerCrewAuto,
  resetCrewAuto,
} from './mods/crew-auto.ts';
import { register } from './register.ts';

type Facts = Record<string, unknown>;
const DONE: Facts = { ok: true, signal: 'TASK_DONE', task: 'a1', next: 'b1' };
const OPEN: Facts = { ok: true, signal: 'TASK_OPEN', task: 'a1' };
const NONE: Facts = { ok: true, signal: 'NO_TASK' };

/** The mod as in a new process, on a bare engine: `facts` is what the script answers (a function to change it), `ran` the slash commands run. */
function engine({
  facts = DONE as Facts | (() => Facts),
  draft = '',
  names = ['clear', 'crew-mates:crew-start'],
  limits = [] as unknown[],
  runCommand = async (_name: string): Promise<void> => undefined,
} = {}) {
  resetCrewAuto();
  const ran: string[] = [];
  const toasts: string[] = [];
  const scripts: string[][] = [];
  const timers: Array<{ ms: number; fn: () => unknown }> = [];
  let session = 1;
  const box = { draft, status: 'idle' as string | undefined };
  const $ = {
    plugin: { root: '/plug' },
    session: {
      id: async () => `S${session}`,
      usage: async () => ({ rateLimits: limits }),
      info: async () => ({ state: box.status && { status: box.status } }),
    },
    prompt: { read: async () => ({ text: box.draft, cursor: 0 }) },
    clock: { after: (ms: number, fn: () => unknown) => (timers.push({ ms, fn }), { cancel: () => undefined }) },
    ui: { toast: (text: string) => toasts.push(text), invalidate: () => undefined },
    process: {
      run: async (argv: string[]) => {
        scripts.push(argv.slice(1));
        const out = typeof facts === 'function' ? facts() : facts;
        return { exitCode: out.ok === false ? 1 : 0, stdout: JSON.stringify(out), stderr: '' };
      },
    },
    command: {
      list: async () => names.map((name) => ({ name })),
      run: async ({ command }: { command: string }) => {
        ran.push(command);
        if (command === 'clear') session += 1;
        await runCommand(command);
        return {};
      },
    },
  };
  /** Runs the timers asked so far, and those they ask; returns their delays. */
  const settle = async () => {
    const waits: number[] = [];
    for (let timer = timers.shift(); timer; timer = timers.shift()) {
      waits.push(timer.ms);
      await timer.fn();
    }
    return waits;
  };
  const type = async (args = '') => {
    let handler: any;
    registerCrewAuto(((event: string, _matcher: unknown, fn: unknown) => event === 'command.run' && (handler = fn)) as any, () => undefined, () => '/repo');
    return ((await handler($, { command: 'crew-auto', args }, async () => undefined)) as { text: string }).text;
  };
  const end = async (event: Record<string, unknown> = { reason: 'answer' }) => {
    ended(event);
    return settle();
  };
  /** The end of a turn alone: `next()` then runs one timer (the reading of the signal, first). */
  const ended = (event: Record<string, unknown> = { reason: 'answer' }) => crewAutoTurnEnd($ as any, event, '/repo', crewAutoState.generation);
  const next = async () => void (await timers.shift()?.fn());
  return { $, ran, toasts, scripts, timers, box, settle, type, end, ended, next };
}

/** A prompt that starts a turn at once, sent by the user unless told otherwise. */
const prompt = (kind = 'composer') => {
  crewAutoPrompt({ text: 'x', origin: { kind } });
  crewAutoTurnStart({});
};

/** Mode on, with a task in progress: nothing has been run yet. */
async function working(options: Parameters<typeof engine>[0] = {}) {
  let now: Facts = OPEN;
  const e = engine({ ...options, facts: () => now });
  await e.type();
  await e.settle();
  expect(e.ran).toEqual([]);
  return { ...e, answers: (facts: Facts) => (now = facts) };
}

describe('/crew-auto: chaining', () => {
  test('off until typed: a closed task runs nothing, and the script is not even read', async () => {
    const e = engine();
    expect(await e.end()).toEqual([]);
    expect([e.ran, e.scripts]).toEqual([[], []]);
    expect(formatCrewAuto()).toBe(null);
  });

  test('a closed task: /clear then /crew-start, once each, after the wait', async () => {
    const e = await working();
    e.answers(DONE);
    expect(await e.end()).toEqual([1, CREW_AUTO_DELAY_MS]);
    expect(e.ran).toEqual(['clear', 'crew-mates:crew-start']);
    expect(e.scripts.at(-1)).toEqual(['/plug/scripts/crew_tools.py', 'signals', 'next', '--session', 'S1']);
    expect(formatCrewAuto()).toBe('🔁 auto · 1 done');
  });

  test('the next task, in the session opened by /clear, is chained too', async () => {
    const e = await working();
    e.answers(DONE);
    await e.end();
    crewAutoTurnStart({});
    e.answers({ ...DONE, task: 'b1' });
    await e.end();
    expect(e.ran.length).toBe(4);
    expect(e.scripts.at(-1)?.at(-1)).toBe('S2');
    expect(crewAutoState.done).toBe(2);
  });

  test('the skill of a manual clone comes before the one of the plugin', async () => {
    const e = await working({ names: ['crew-mates:crew-start', 'crew-start'] });
    e.answers(DONE);
    await e.end();
    expect(e.ran).toEqual(['clear', 'crew-start']);
  });

  test('only TASK_DONE chains', () => {
    const chaining = Object.entries(CREW_AUTO_RULES).filter(([, rule]) => rule.reaction === 'chain').map(([name]) => name);
    expect(chaining).toEqual(['TASK_DONE']);
  });
});

describe('/crew-auto: waiting and stopping', () => {
  test('a question, a pause, an unknown signal or a script that fails: nothing runs, the mode stays on', async () => {
    for (const facts of [
      OPEN,
      NONE,
      { ok: true, signal: 'TASK_PAUSED', task: 'a1' },
      { ok: true, signal: 'SOMETHING_NEW' },
      { ok: false, error: 'store unavailable' },
    ]) {
      const e = await working();
      e.answers(facts);
      expect(await e.end()).toEqual([1]);
      expect(e.ran).toEqual([]);
      expect(crewAutoState.on).toBe(true);
    }
    expect(formatCrewAuto()).toContain('store unavailable');
  });

  test('an unmerged closure or an empty queue stops the mode and says why', async () => {
    for (const signal of ['TASK_NOT_MERGED', 'QUEUE_EMPTY']) {
      const e = await working();
      e.answers({ ok: true, signal, task: 'a1', reason: 'the reason' });
      await e.end();
      expect(e.ran).toEqual([]);
      expect(crewAutoState.on).toBe(false);
      expect(e.toasts.at(-1)).toContain('the reason');
      expect(formatCrewAuto()).toContain('auto off');
    }
  });

  test('an interrupted or failed turn stops the mode without reading the signal', async () => {
    for (const reason of ['aborted', 'error', 'refusal']) {
      const e = await working();
      const read = e.scripts.length;
      e.answers(DONE);
      await e.end({ reason });
      expect([e.ran, e.scripts.length, crewAutoState.on]).toEqual([[], read, false]);
      expect(e.toasts.length).toBe(1);
    }
  });

  test('the end of a subagent is not the end of the turn', async () => {
    const e = await working();
    e.answers(DONE);
    expect(await e.end({ reason: 'answer', agentId: 'agent-1' })).toEqual([]);
    expect(await e.end({ reason: 'error', agentId: 'agent-1' })).toEqual([]);
    expect(crewAutoState.on).toBe(true);
  });

  test('no task is started when the 5-hour window is nearly used up, unless it has been reset since', async () => {
    const window = (percentUsed: number, resetsAt: string) => [{ kind: 'seven_day', percentUsed: 99 }, { kind: 'five_hour', percentUsed, resetsAt }];
    for (const [limits, starts] of [
      [window(90, '2999-01-01T00:00:00Z'), false],
      [window(89.9, '2999-01-01T00:00:00Z'), true],
      [window(100, '2020-01-01T00:00:00Z'), true],
    ] as const) {
      const e = await working({ limits: [...limits] });
      e.answers(DONE);
      await e.end();
      expect([e.ran.length > 0, crewAutoState.on]).toEqual([starts, starts]);
    }
  });

  test('a command that is refused, or no /crew-start to run, stops the mode', async () => {
    const refused = await working({ runCommand: async () => Promise.reject(new Error('refused')) });
    refused.answers(DONE);
    await refused.end();
    expect(refused.ran).toEqual(['clear']);
    expect([crewAutoState.on, refused.toasts.at(-1)?.includes('refused')]).toEqual([false, true]);
    const missing = await working({ names: ['clear'] });
    missing.answers(DONE);
    await missing.end();
    expect([missing.ran, crewAutoState.on]).toEqual([[], false]);
  });
});

describe('/crew-auto: the user comes first', () => {
  test('a draft in the prompt box holds the chain until /crew-auto is typed again', async () => {
    const e = await working();
    e.answers(DONE);
    e.box.draft = 'one more thing';
    await e.end();
    await e.end();
    expect(e.ran).toEqual([]);
    expect(formatCrewAuto()).toContain('on hold');
    e.box.draft = '';
    await e.type();
    await e.settle();
    expect(e.ran).toEqual(['clear', 'crew-mates:crew-start']);
    expect(crewAutoState.done).toBe(1); // one closure, counted once
  });

  test('a prompt sent at any moment after the closure holds it, and its answer is not cleared either', async () => {
    const queued = (kind = 'composer') => crewAutoPrompt({ text: 'x', origin: { kind }, turnId: 't1' });
    const moments: Record<string, (e: Awaited<ReturnType<typeof working>>) => Promise<void>> = {
      'typed during the closing turn, started before the signal is asked': async (e) => {
        queued();
        e.ended();
        crewAutoTurnStart({});
        await e.settle();
      },
      'typed during the closing turn, before a background task ends in that same turn': async (e) => {
        queued();
        queued('task-notification');
        e.ended();
        crewAutoTurnStart({});
        await e.settle();
      },
      'while the signal is read': async (e) => {
        e.ended();
        const reading = e.next();
        prompt();
        await reading;
        await e.settle();
      },
      'while the signal is read, before a background task ends in the turn of the prompt': async (e) => {
        e.ended();
        const reading = e.next();
        prompt();
        queued('task-notification');
        await reading;
        await e.settle();
      },
      'during the wait': async (e) => {
        e.ended();
        await e.next();
        expect(e.timers.map((t) => t.ms)).toEqual([CREW_AUTO_DELAY_MS]);
        prompt();
        await e.settle();
      },
      'Enter just before the end of the wait, its turn not started yet': async (e) => {
        e.ended();
        await e.next();
        crewAutoPrompt({ text: 'x', origin: { kind: 'composer' } });
        await e.settle();
        crewAutoTurnStart({});
      },
    };
    for (const [moment, happens] of Object.entries(moments)) {
      const e = await working();
      e.answers(DONE);
      await happens(e);
      await e.end(); // the end of the user's own turn
      expect([moment, e.ran, crewAutoState.on]).toEqual([moment, [], true]);
      expect(formatCrewAuto()).toContain('on hold');
      await e.type();
      await e.settle();
      expect([moment, e.ran.length]).toEqual([moment, 2]);
    }
  });

  test('/crew-auto typed again wins over a hold that is still being found', async () => {
    const e = await working();
    e.answers(DONE);
    e.ended();
    prompt();
    const reading = e.next();
    await e.type();
    await reading;
    await e.settle();
    expect(e.ran.length).toBe(2);
  });

  test('a prompt queued while the task was open does not hold its closure', async () => {
    const e = await working();
    e.ended();
    prompt(); // the user answers, the task is closed in that turn
    await e.settle();
    e.answers(DONE);
    await e.end();
    expect(e.ran.length).toBe(2);
  });

  test('a background task that wakes the session delays the chain, it does not hold it', async () => {
    const e = await working();
    e.answers(DONE);
    e.ended();
    await e.next();
    prompt('task-notification');
    await e.settle();
    expect(e.ran).toEqual([]);
    await e.end();
    expect(e.ran).toEqual(['clear', 'crew-mates:crew-start']);
  });

  test('nothing runs while the session is busy: a background agent, a dialog', async () => {
    const e = await working();
    e.answers(DONE);
    e.ended();
    await e.next();
    for (const status of ['busy', 'waiting']) {
      e.box.status = status;
      await e.next();
      expect([e.ran, e.timers.length]).toEqual([[], 1]);
      expect(formatCrewAuto()).toContain('waiting for the session to be idle');
    }
    e.box.status = 'idle';
    await e.settle();
    expect(e.ran.length).toBe(2);
    expect(formatCrewAuto()).toBe('🔁 auto · 1 done');
  });

  test('a subagent that starts during the wait does not hold it', async () => {
    const e = await working();
    e.answers(DONE);
    e.ended();
    await e.next();
    crewAutoTurnStart({ agentId: 'agent-1' });
    await e.settle();
    expect(e.ran.length).toBe(2);
  });

  test('/crew-auto off during the wait, or between the two commands, runs nothing more', async () => {
    const e = await working();
    e.answers(DONE);
    e.ended();
    await e.next();
    expect(await e.type('off')).toContain('off');
    await e.settle();
    expect(e.ran).toEqual([]);
    const late = await working({ runCommand: async () => void (await late.type('off')) });
    late.answers(DONE);
    await late.end();
    expect(late.ran).toEqual(['clear']);
  });
});

describe('/crew-auto: the command', () => {
  test('in a session without a task it runs /crew-start at once, and keeps the conversation', async () => {
    const e = engine({ facts: NONE });
    expect(await e.type()).toContain('on');
    expect(await e.settle()).toEqual([1]);
    expect(e.ran).toEqual(['crew-mates:crew-start']);
  });

  test('typed after a closure or a pause, it goes on with the next task', async () => {
    for (const facts of [DONE, { ok: true, signal: 'TASK_PAUSED', task: 'a1' }]) {
      const e = engine({ facts });
      await e.type('on');
      await e.settle();
      expect(e.ran).toEqual(['clear', 'crew-mates:crew-start']);
    }
  });

  test('typed with nothing to start, it says why and stays off', async () => {
    const e = engine({ facts: { ok: true, signal: 'QUEUE_EMPTY', task: 'a1', reason: 'TODO is empty' } });
    expect(await e.type()).toContain('TODO is empty');
    expect([crewAutoState.on, await e.settle()]).toEqual([false, []]);
  });

  test('status, off when off, and an unknown argument run nothing', async () => {
    const e = engine();
    for (const args of ['status', 'off', 'faster']) expect((await e.type(args)).length > 0).toBe(true);
    expect([e.ran, e.scripts, crewAutoState.on]).toEqual([[], [], false]);
  });
});

test('register.ts wires the command, the prompts and both turn events', async () => {
  const events: string[] = [];
  register(((event: string, matcher: any) => events.push(matcher?.command ? `${event}:${matcher.command}` : event)) as any);
  expect(events.filter((name) => name === 'command.run:crew-auto').length).toBe(1);
  expect(events.filter((name) => ['prompt.submit', 'turn.start', 'turn.complete'].includes(name)).length).toBe(3);
});
