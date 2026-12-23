/**
 * Mod 14 — crew-count-command.ts
 *
 * `/crew-count` and `/crew-status` answered locally: run the plugin's own `scripts/crew_hook.py count|status`
 * and print its pre-rendered `report` (same text as the matching skill). 0 LLM call. Like the band, it only runs the
 * script shipped with the plugin, never one found in the open repo; the project goes through CLAUDE_PROJECT_DIR.
 */

import { runPluginReport } from './shared.ts';
import type { ModRegistrar } from './shared.ts';

export const CREW_COUNT_COMMAND = 'crew-count';
export const CREW_STATUS_COMMAND = 'crew-status';

/** `projectDir`: the session's project root (env, else the session cwd): the raw env is not set in a command context. */
export function registerCrewCountCommand(on: ModRegistrar, projectDir: () => string | undefined): void {
  for (const [command, sub] of [[CREW_COUNT_COMMAND, 'count'], [CREW_STATUS_COMMAND, 'status']] as const) {
    on('command.run', { command }, async ($) => ({
      text: await runPluginReport($, {
        label: command,
        script: 'crew_hook.py',
        args: [sub],
        project: projectDir() || '',
        timeoutMs: 10_000,
      }),
    }));
  }
}
