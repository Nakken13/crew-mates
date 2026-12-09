/**
 * Mod 13 — crew-version.ts
 *
 * `/crew-version` answered locally: reads `<plugin root>/.claude-plugin/plugin.json` and prints
 * `v<version>`, or `unknown version` (same text as the crew-version skill / `crew-run.py version`).
 * 0 LLM call, 0 subprocess.
 */

import type { ModRegistrar } from './shared.ts';

export const CREW_VERSION_COMMAND = 'crew-version';
export const UNKNOWN_VERSION = 'unknown version';

type Reader = (path: string) => Promise<string>;

/** `v<version>` from the plugin's manifest; `unknown version` when absent, unreadable or malformed. */
export async function readCrewVersion(read: Reader, pluginRoot: string | undefined): Promise<string> {
  if (!pluginRoot) return UNKNOWN_VERSION;
  try {
    const raw = await read(`${pluginRoot.replace(/[\\/]+$/, '')}/.claude-plugin/plugin.json`);
    const version = (JSON.parse(raw) as { version?: unknown })?.version;
    return typeof version === 'string' && version ? `v${version}` : UNKNOWN_VERSION;
  } catch {
    return UNKNOWN_VERSION;
  }
}

/**
 * Registered on the engine registrar directly (not the mod bus): a plain command, no pane. The engine
 * gives `$.plugin.root` as a string (spelled plainly: the validator refuses optional access on `$`).
 */
export function registerCrewVersionCommand(on: ModRegistrar): void {
  on('command.run', { command: CREW_VERSION_COMMAND }, async ($) => {
    const root = ($ as any).plugin.root;
    return { text: await readCrewVersion((p) => $.fs.read(p), typeof root === 'string' ? root : undefined) };
  });
}
