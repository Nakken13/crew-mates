/**
 * Mod 15 — crew-efficiency.ts
 *
 * `/crew-efficiency [task [NAME]|week|all]` answered locally: run the plugin's own `scripts/crew_tools.py efficiency`
 * and print its `report` as is. 0 LLM call. The first run of a project imports all its transcripts and can be long:
 * it says so after EFFICIENCY_PROGRESS_MS, and stops after EFFICIENCY_TIMEOUT_MS with the command to run in a
 * terminal (what was imported is kept).
 */

import { runPluginReport } from './shared.ts';
import type { ModRegistrar } from './shared.ts';

export const CREW_EFFICIENCY_COMMAND = 'crew-efficiency';
export const EFFICIENCY_TIMEOUT_MS = 30_000;
export const EFFICIENCY_PROGRESS_MS = 2_000;

export const EFFICIENCY_ARGS = '[task [NAME]|week|all]';

const USAGE = `Usage: /${CREW_EFFICIENCY_COMMAND} ${EFFICIENCY_ARGS}`;

/** For what the answer can do without: a missing or refused `$` call gives undefined. */
async function attempt<T>(fn: () => T | Promise<T>): Promise<T | undefined> {
  try {
    return await fn();
  } catch {
    return undefined;
  }
}

/** Arguments for the script (none: its own default period), or null when they are not understood. */
function parseEfficiencyArgs(raw: string): string[] | null {
  const [scope, name, ...rest] = raw.trim().split(/\s+/);
  if (!scope) return [];
  const known = scope.toLowerCase();
  if (!['task', 'week', 'all'].includes(known) || rest.length) return null;
  if (name === undefined) return [known];
  return known === 'task' && /^[\p{L}\p{N}_][\p{L}\p{M}\p{N}_.-]*$/u.test(name) ? [known, name] : null;
}

/** What to run by hand to get the same answer: a PowerShell line for a Windows path, else a POSIX shell one. */
function terminalHint([python = '', script = '', ...args]: string[], project: string): string {
  const windows = /^([A-Za-z]:|\\\\)/.test(script);
  const quote = (path: string) => `'${path.replace(/'/g, windows ? "''" : "'\\''")}'`;
  const variable = windows ? `$env:CLAUDE_PROJECT_DIR=${quote(project)};` : `CLAUDE_PROJECT_DIR=${quote(project)}`;
  const line = [variable, python, quote(script), ...args].join(' ');
  return `Run this in ${windows ? 'PowerShell' : 'a terminal'}, then /${CREW_EFFICIENCY_COMMAND} again:\n${line}`;
}

/** `projectDir`: see `registerCrewCountCommand`. */
export function registerCrewEfficiencyCommand(
  on: ModRegistrar,
  projectDir: () => string | undefined,
  timeoutMs = EFFICIENCY_TIMEOUT_MS,
): void {
  on('command.run', { command: CREW_EFFICIENCY_COMMAND }, async ($, e) => {
    const args = parseEfficiencyArgs(String((e as { args?: unknown })?.args ?? ''));
    if (!args) return { text: USAGE };
    const project = projectDir() || '';
    // `task` alone means the latest task of this session: the script reads its id in the environment.
    const session = await attempt(() => ($ as any).session.id());
    const progress = await attempt(() =>
      ($ as any).clock.after(EFFICIENCY_PROGRESS_MS, () =>
        attempt(() =>
          ($ as any).ui.status(`${CREW_EFFICIENCY_COMMAND}: reading the transcripts of this project (longer the first time)…`),
        ),
      ),
    );
    try {
      const text = await runPluginReport($, {
        label: CREW_EFFICIENCY_COMMAND,
        script: 'crew_tools.py',
        args: ['efficiency', ...args],
        project,
        timeoutMs,
        env: typeof session === 'string' && session ? { CLAUDE_CODE_SESSION_ID: session } : {},
        onTimeout: (argv) => `${CREW_EFFICIENCY_COMMAND}: no answer after ${timeoutMs / 1000} s. ${terminalHint(argv, project)}`,
      });
      return { text };
    } finally {
      progress?.cancel();
      await attempt(() => ($ as any).ui.status(undefined));
    }
  });
}
