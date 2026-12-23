import { describe, expect, test } from 'claude-code/testing';
import { EFFICIENCY_PROGRESS_MS, EFFICIENCY_TIMEOUT_MS, registerCrewEfficiencyCommand } from './mods/crew-efficiency.ts';
import { register } from './register.ts';

type Run = (argv: string[], init: any) => Promise<unknown>;

const REPORT = 'Efficiency · last 7 days, 2 tasks, 3 sessions';
const answers = (dict: object, exitCode = 0): Run => async () => ({ exitCode, stdout: JSON.stringify(dict), stderr: '' });

/** A `$.clock` whose wait never ends, or ends at once with `due`; records the waits asked and cancelled. */
const idleClock = (due = false) => {
  const waits: number[] = [];
  const cancelled: number[] = [];
  return { waits, cancelled, after: (ms: number, fn: () => void) => (waits.push(ms), due && fn(), { cancel: () => cancelled.push(ms) }) };
};

/** Runs `/crew-efficiency <args>` on a bare engine; `statuses` and `spawned` record what it did beside answering. */
async function command(
  args: string,
  run: Run | null = answers({ ok: true, report: REPORT }),
  { root = '/plug' as string | null, project = '/repo' as string | null, sessionId = 'sess-1' as unknown, clock = idleClock() as unknown, timeoutMs = undefined as number | undefined } = {},
) {
  let handler: any;
  registerCrewEfficiencyCommand(
    ((_event: string, _matcher: unknown, fn: unknown) => (handler = fn)) as any,
    () => project ?? undefined,
    timeoutMs,
  );
  const spawned: Array<{ argv: string[]; init: any }> = [];
  const statuses: Array<string | undefined> = [];
  const api = {
    plugin: { root },
    session: { id: async () => sessionId },
    clock,
    ui: { status: (text: string | undefined) => statuses.push(text) },
    ...(run ? { process: { run: (argv: string[], init: any) => (spawned.push({ argv, init }), run(argv, init)) } } : {}),
  };
  let passedOn = false;
  const result = (await handler(api, { command: 'crew-efficiency', args }, async () => (passedOn = true))) as { text: string };
  expect(passedOn).toBe(false); // answered here: nothing beneath, no model turn
  expect(Object.keys(result)).toEqual(['text']);
  return { text: result.text, spawned, statuses };
}

/** Keeps the thread busy: the engine's test kit has neither timers nor a `Date.now` that can be replaced. */
const spend = (ms: number) => {
  for (const until = Date.now() + ms; Date.now() < until; );
};

/** An attempt that lasts until the engine kills it. */
const killed: Run = async (_argv, init) => {
  spend(init.timeoutMs);
  throw new Error('killed');
};

describe('/crew-efficiency', () => {
  test('prints the report of the plugin script as is', async () => {
    const { text, spawned } = await command('');
    expect(text).toBe(REPORT);
    expect(spawned.length).toBe(1);
    expect(spawned[0].argv.slice(1)).toEqual(['/plug/scripts/crew_tools.py', 'efficiency']);
    expect(spawned[0].init).toMatchObject({ cwd: '/plug', timeoutMs: 30_000, env: { CLAUDE_PROJECT_DIR: '/repo' } });
  });

  test('passes the scope, and the name of a task', async () => {
    for (const [args, expected] of [
      ['week', ['week']],
      [' ALL ', ['all']],
      ['task', ['task']],
      ['task v2-Store.md', ['task', 'v2-Store.md']],
      ['task refonte-éditeur', ['task', 'refonte-éditeur']],
    ] as const) {
      expect((await command(args)).spawned[0].argv.slice(2)).toEqual(['efficiency', ...expected]);
    }
  });

  test('tells the script which session asks, so that `task` means the task of this one', async () => {
    expect((await command('task')).spawned[0].init.env.CLAUDE_CODE_SESSION_ID).toBe('sess-1');
    const { spawned } = await command('task', answers({ ok: true, report: 'r' }), { sessionId: null });
    expect('CLAUDE_CODE_SESSION_ID' in spawned[0].init.env).toBe(false);
  });

  test('an argument it does not know prints the usage and runs nothing', async () => {
    for (const args of ['month', 'week extra', 'task a b', 'task --help', '--help']) {
      const { text, spawned } = await command(args);
      expect(text).toBe('Usage: /crew-efficiency [task [NAME]|week|all]');
      expect(spawned).toEqual([]);
    }
  });

  test('shows the error of the script once, without trying the other interpreters', async () => {
    const { text, spawned } = await command('task nope', answers({ ok: false, error: "no recorded work on task 'nope'" }, 1));
    expect(text).toBe("crew-efficiency unavailable (no recorded work on task 'nope')");
    expect(spawned.length).toBe(1);
  });

  test('tries the next interpreter when Python itself made the script fail', async () => {
    let n = 0;
    const broken = { ok: false, error: "efficiency: ModuleNotFoundError: No module named 'sqlite3'" };
    const { text } = await command('', async (argv, init) =>
      (n++ === 0 ? answers(broken, 1) : answers({ ok: true, report: REPORT }))(argv, init));
    expect(text).toBe(REPORT);
    const everywhere = await command('', answers(broken, 1));
    expect(everywhere.spawned.length).toBe(3);
    expect(everywhere.text).toBe(`crew-efficiency unavailable (${broken.error})`);
    const alone = await command('', async (argv, init) => {
      if (argv[0] !== 'python3') throw new Error(`ENOENT ${argv[0]}`);
      return answers(broken, 1)(argv, init);
    });
    expect(alone.text).toBe(everywhere.text); // a missing interpreter does not hide what the script said
  });

  test('an error of the script itself is final: the import is not run again', async () => {
    const { text, spawned } = await command('', answers({ ok: false, error: 'efficiency: PermissionError: denied' }, 1));
    expect(text).toBe('crew-efficiency unavailable (efficiency: PermissionError: denied)');
    expect(spawned.length).toBe(1);
  });

  test('the interpreters share one time budget', async () => {
    const slow: Run = async () => (spend(550), { exitCode: 1, stdout: '', stderr: 'broken' });
    const { text, spawned } = await command('', slow, { timeoutMs: 1000 });
    expect(spawned.length).toBe(2);
    expect(spawned[1].init.timeoutMs).toBeLessThanOrEqual(450);
    expect(text).toContain('no answer after 1 s');
  });

  test('keeps the reason of a failure, not the interpreter path before it', async () => {
    const stderr = `C:\\${'long\\'.repeat(60)}python.exe: warning\n[Errno 2] No such file or directory\n`;
    const { text } = await command('', async () => ({ exitCode: 2, stdout: '', stderr }));
    expect(text).toBe('crew-efficiency unavailable (py exit 2 [Errno 2] No such file or directory)');
  });

  test('one line when nothing can run', async () => {
    const failures = [
      await command('', answers({ ok: true, report: REPORT }), { root: null }),
      await command('', null),
      await command('', async () => { throw new Error('ENOENT\nno such file'); }),
      await command('', async () => ({ exitCode: 9009, stdout: '', stderr: 'Python\nwas not found' })),
      await command('', async () => ({ exitCode: 0, stdout: 'not json', stderr: '' })),
      await command('', answers({ ok: true, report: REPORT }), { project: null }),
    ];
    for (const { text } of failures) {
      expect(text).toMatch(/^crew-efficiency unavailable \(.+\)$/);
    }
  });

  test('a timeout is final and gives the command to run by hand', async () => {
    const { text, spawned } = await command('task it-1', killed, { root: "/my plug", project: "/l'été", timeoutMs: 200 });
    expect(spawned.length).toBe(1);
    expect(text).toContain('no answer after 0.2 s');
    expect(text).toContain('in a terminal');
    expect(text).toContain(
      `CLAUDE_PROJECT_DIR='/l'\\''été' ${spawned[0].argv[0]} '/my plug/scripts/crew_tools.py' efficiency task it-1`,
    );
  });

  test('on Windows the command to run by hand is written for PowerShell', async () => {
    const { text, spawned } = await command('all', killed, { root: 'C:\\my plug\\', project: "C:\\l'app", timeoutMs: 200 });
    expect(text).toContain('in PowerShell');
    expect(text).toContain(
      `$env:CLAUDE_PROJECT_DIR='C:\\l''app'; ${spawned[0].argv[0]} 'C:\\my plug/scripts/crew_tools.py' efficiency all`,
    );
  });

  test('says it is working when the answer is long to come, then clears it', async () => {
    const due = idleClock(true);
    const { statuses, text } = await command('week', undefined, { clock: due });
    expect(text).toBe(REPORT);
    expect(due.waits).toEqual([EFFICIENCY_PROGRESS_MS]);
    expect(statuses.length).toBe(2);
    expect(statuses[0]).toContain('crew-efficiency');
    expect(statuses[1]).toBe(undefined);
    expect(EFFICIENCY_PROGRESS_MS).toBeLessThan(EFFICIENCY_TIMEOUT_MS);
  });

  test('a quick answer cancels the progress line', async () => {
    const clock = idleClock();
    expect((await command('week', undefined, { clock })).statuses.filter(Boolean)).toEqual([]);
    expect(clock.cancelled).toEqual([EFFICIENCY_PROGRESS_MS]);
  });

  test('without a clock only the progress line is lost', async () => {
    const { statuses, text } = await command('week', undefined, { clock: null });
    expect(text).toBe(REPORT);
    expect(statuses.filter(Boolean)).toEqual([]);
  });

  test('is listed and served by the plugin', async () => {
    const handlers = new Map<string, any>();
    register(((event: string, matcher: any, fn: any) =>
      handlers.set(typeof matcher === 'function' ? event : `${event}:${matcher.command}`, fn ?? matcher)) as any);
    const registered: Array<{ name: string; argumentHint?: string }> = [];
    const anything: any = new Proxy(() => undefined, { get: (_t, key) => (key === 'then' ? undefined : anything), apply: () => Promise.resolve() });
    const api = new Proxy({ command: { register: async (spec: any) => void registered.push(spec) } } as any, {
      get: (target, key) => target[key] ?? anything,
    });
    await Promise.resolve(handlers.get('session.start')(api, { sessionId: 's' }, async () => undefined)).catch(() => undefined);
    expect(registered.find((spec) => spec.name === 'crew-efficiency')?.argumentHint).toBe('[task [NAME]|week|all]');
    expect(typeof handlers.get('command.run:crew-efficiency')).toBe('function');
  });
});
