/**
 * Mod 14 — crew-count-command.ts
 *
 * `/crew-count` and `/crew-status` answered locally: run the plugin's own `scripts/crew_hook.py count|status`
 * and print its pre-rendered `report` (same text as the matching skill). 0 LLM call. Like the band, it only runs the
 * script shipped with the plugin, never one found in the open repo; the project goes through CLAUDE_PROJECT_DIR.
 */

import type { ModRegistrar } from './shared.ts';

export const CREW_COUNT_COMMAND = 'crew-count';
export const CREW_STATUS_COMMAND = 'crew-status';

type Runner = (argv: string[], init?: object) => Promise<{ exitCode?: number; stdout?: unknown; stderr?: unknown }>;

/** The `report` text of `crew_hook.py <sub>`; a one-line failure notice otherwise, never a throw. */
export async function runCrewReport(
  sub: 'count' | 'status',
  run: Runner | undefined,
  pluginRoot: string | undefined,
  project: string,
): Promise<string> {
  const unavailable = `crew-${sub} unavailable`;
  if (!run || !pluginRoot) return `${unavailable} (no plugin runtime)`;
  if (!project) return `${unavailable} (no project root)`;
  let last = 'no python';
  for (const py of ['python3', 'python', 'py']) {
    try {
      const r = await run([py, `${pluginRoot.replace(/[\\/]+$/, '')}/scripts/crew_hook.py`, sub], {
        cwd: pluginRoot,
        env: { CLAUDE_PROJECT_DIR: project },
        timeoutMs: 10_000,
      });
      if (r?.exitCode !== 0) {
        last = `${py} exit ${r?.exitCode} ${String(r?.stderr ?? '')}`;
        continue;
      }
      // The interpreter ran: the same script would answer the same with another one, so bad output is final.
      const report = (JSON.parse(String(r.stdout)) as { report?: unknown })?.report;
      return typeof report === 'string' && report ? report : `${unavailable} (no report)`;
    } catch (err) {
      if (err instanceof SyntaxError) return `${unavailable} (bad json)`;
      last = `${py}: ${(err as Error)?.message ?? err}`;
    }
  }
  return `${unavailable} (${last.replace(/\s+/g, ' ').slice(0, 70)})`;
}

/** `projectDir`: the session's project root (env, else the session cwd): the raw env is not set in a command context. */
export function registerCrewCountCommand(on: ModRegistrar, projectDir: () => string | undefined): void {
  for (const [command, sub] of [[CREW_COUNT_COMMAND, 'count'], [CREW_STATUS_COMMAND, 'status']] as const) {
    on('command.run', { command }, async ($) => {
      const root = ($ as any).plugin.root; // a string; spelled plainly (the validator refuses optional access on `$`)
      const project = projectDir() || '';
      const run: Runner = (argv, init) => ($ as any).process.run(argv, init);
      return { text: await runCrewReport(sub, run, typeof root === 'string' ? root : undefined, project) };
    });
  }
}
