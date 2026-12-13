# Designer: component libraries — design

Status: approved 2026-12-13. Changed after review: Tailark comes from its free
GitHub repository, its `tailark.com` blocks being paid.

## Intent

The `designer` persona should stop producing generic ("AI slop") UI. It picks real,
high-quality components (text effects, hero sections, transitions, backgrounds) from
known free libraries, installs them in a throwaway sandbox, looks at the result, and
only then recommends.

## Goals / non-goals / anti-goals

- Goal: a recommendation the implementer can apply as is (component, install command).
- Non-goals: integrating into the user's code (stays with the implementation skills);
  paid tiers (React Bits Pro, etc.); React Native.
- Anti-goal: the same animated background and animated title on every screen.

## Approaches

| | Approach | Trade-off |
|---|---|---|
| A | Designer picks, implementer installs | Stays read-only, but picks without seeing the render |
| **B (chosen)** | Designer installs and tries in a sandbox | Better visual judgement; loses read-only |
| C | Catalog skill for implementers only | Simplest, but no help at decision time |

## Libraries (six, one role each)

| Library | Role | Source |
|---|---|---|
| shadcn/ui | base components | `ui.shadcn.com/r/styles/new-york-v4/{name}.json` |
| React Bits | text effects, backgrounds | `reactbits.dev/r/{name}.json`, name = `<Component>-<JS\|TS>-<CSS\|TW>` |
| Magic UI | landing effects | `magicui.design/r/{name}.json` |
| Motion Primitives | transitions | `motion-primitives.com/c/{name}.json` |
| Tailark | hero and marketing sections | GitHub `tailark/blocks` |
| HyperUI | projects without React (HTML + Tailwind) | GitHub `markmead/hyperui` |

The React Bits, Magic UI, Motion Primitives and shadcn item URLs answered 200 on
2026-12-13. Tailark's registry blocks answer 401 (paid), hence GitHub.

## Parts

1. New skill `skills/component-libraries/SKILL.md`: the table above, how to find a
   component in each index, the selection rules, the sandbox procedure, the output block.
   Short; preloaded by `designer`. React Bits' `llms.txt` is ~105 KB: save it to a file
   and search it, never load it whole.
2. `agents/designer.md`: add the skill and the `Write`, `Edit` tools; rewrite
   "read-only", "no UI code" and "lib choice → architect" (choosing a component among
   the six is the designer's; a new heavy dependency such as `three` or `gsap` is
   flagged for `architect`).
3. Routing text: `CLAUDE.md`, `template/CLAUDE.md`, both `LIFECYCLE.md`, README,
   CHANGELOG, plugin version 1.9.0.
4. Mirrors: `.claude/agents/designer.md` and `.claude/skills/` stay identical.

## Selection rules (anti-slop)

- Default is no effect. Each effect has a stated job (guide the eye, show a state change).
- At most one signature effect per screen.
- No decorative effect on work screens (forms, tables, dashboards).
- Recolor to the project's tokens; never ship the demo colors or copy.
- Reduced-motion fallback stated for every animated component.

## Sandbox

- A temporary folder outside the repository (Vite + React + Tailwind; plain HTML for HyperUI).
- Install only from the six sources; read the registry item and its dependency list
  first; no paid or licence-keyed registry.
- Screenshot at mobile and desktop widths, read the image, then decide.
- Stop only the server it started. If rendering fails, say "not seen"; never claim a
  visual check.

Output block: library, component, variant, install command, dependencies, job,
reduced-motion fallback, screenshot path (or "not seen").

## Constraints and risks

- `designer` gains write access and runs third-party packages. "Sandbox only" is an
  instruction, not an enforced restriction.
- React Bits is MIT + Commons Clause: use in products is fine, redistributing the
  components is not. The plugin ships names and URLs only, never component code.
- Stack gate: React gets all six; other web stacks get HyperUI; React Native gets none.

## Left to the builder

Screenshot command, per-library index URLs (verify each), exact wording.
