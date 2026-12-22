# V2 — Claude Code capability matrix

Checked 2026-12-22 against Claude Code **2.1.356**. Sources: **T** = type contract shipped with the installed build
(`plugin-authoring/types/claude-code.d.ts`); **D** = official docs quoted (`code.claude.com/docs/en/{hooks,sub-agents,skills,statusline}.md`);
**D~** = same docs through a summary, not read verbatim; **R** = already used in this repository.
Nothing here was exercised in a live session except **R** rows. "Spike" = question of `v2-spike-live-capabilities`.

| Capability | Status | Detail | Source |
|---|---|---|---|
| Subagent model | Native | order: call parameter → agent frontmatter → `CLAUDE_CODE_SUBAGENT_MODEL` → parent; an `agent.spawn` mod hook outranks the call | D, T |
| Subagent effort | Native | `effort: low\|medium\|high\|xhigh\|max` in frontmatter; not in the list of fields ignored for plugin agents (`hooks`, `mcpServers`, `permissionMode`, `initialPrompt`) | D |
| Skill effort / model | Native, limited | `effort` lasts for the rest of the turn; `model` applies when the user types `/name`, not when Claude runs the skill | D |
| Change the main session's model or effort from a settings hook | Unsupported | hooks can only block or observe a switch (`PreModelSwitch`, `PostModelSwitch`) | D |
| Rewrite model/effort of one request from a mod | Public interface, **rejected** (decision D7) | `turn.step`: `next({ ...e, model, effort })` | T |
| Replace a tool's result, hook | Public interface | `PostToolUse` → `updatedToolOutput`, built-in tools included, must match the tool's output shape; needs one process per call | D, T |
| Replace a tool's result, mod | Public interface, spike | `tool.call`: act on `await next(e)` in-process; Bash result shape to confirm | T |
| Rewrite a tool's input | Public interface | `PreToolUse` → `updatedInput` (whole object); permission rules apply to the rewritten input | D |
| Lifecycle events | Native | SessionStart, UserPromptSubmit, Pre/PostToolUse, PostToolBatch, SubagentStart/Stop, Stop, Pre/PostCompact, SessionEnd, WorktreeCreate/Remove… | D, T |
| Context injection | Native | `additionalContext` (SessionStart used today) | R, D |
| Turn token usage | Native | `turn.complete.usage`: sum of the turn's requests, with `ephemeral_1h/5m` split and model; also fires for subagents (`agentId`) | T |
| Token usage in settings-hook input | Not documented | the engine reads `transcript_path` today | D, R |
| Transcript parsing | Experimental | format stability is not documented: needs a format guard and a fallback | D, R |
| Cache state | Native | `$.session.usage().promptCache`: `isWarm`, `expiresAt`, `ttl`, `lastMissCauses` | T |
| Context window | Native | `$.session.usage().context`; `breakdown: 'summary'` is computed locally, `full` sends token-count requests (never use it) | T |
| Subscription usage | Native, partial | `rateLimits` (5h, 7d) as percentages, only on some plans and after a first response. **No token → quota conversion exists** | T, D |
| Session cost | Estimate only | `cost.usd` is a list-price estimate, not subscription consumption | T |
| Trigger a compaction | Public interface, **not used** | `$.session.compact()`; excluded: never compact without the user | T |
| Add instructions to a compaction | Public interface, spike | PreCompact stdout, or a `session.compact` mod hook | D~, T |
| Start or clear a session for the user | Advisory only | tell the user to run `/clear` | — |
| Skill activation | Native | `description`, `paths`, `disable-model-invocation`; `` !`cmd` `` injection | D, R |
| Agent isolation | Native | `isolation: worktree`; crew-mates keeps its per-batch worktrees | D, R |
| Plugin UI | Native | bands, panes, `command.run` answered with 0 token | R |
| Processes from a mod | Native | `$.process.run` waits for the exit | R |
| Permission boundaries | Native | deny and ask rules still apply whatever a hook returns | D |
| Session handoff | Local helper | no native cross-session handoff used: checkpoint file | — |
| Available RAM / CPU | Local helper | standard library, OS-specific, may be unknown | — |

**Fallback rule.** A feature built on a "spike", "experimental" or "public interface" row must turn itself off, with a
line in `doctor`, when the interface is absent or has another shape. It never blocks a turn, a tool call or a closure.
