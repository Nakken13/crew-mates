---
name: component-libraries
description: Use when choosing or proposing a visual component for a web UI — hero or marketing section, text effect, background, transition, animated or base component — or when a screen looks generic ("AI slop"). Preloaded by the `designer` persona. Not for React Native or native apps.
---

# component-libraries — pick real components, look before recommending

Do not invent an effect from memory and do not recommend a component you have
not looked up. Find it in a library below, try it in a sandbox, then decide.

## Should there be an effect at all?

The default answer is **none**: a plain, well-spaced layout with the project's
tokens is not slop. The same animated background and animated title everywhere
is.

- Each effect has a **job** (guide the eye to the primary action, show a state
  change, explain a relation). No job → no effect.
- **At most one signature effect per screen.**
- **No decorative effect on work screens** (forms, tables, dashboards,
  settings): base components only.
- Recolor to the project's tokens and type. Never ship demo colors or demo copy.
- Every animated component gets a **reduced-motion** fallback
  (`prefers-reduced-motion`): check the source; if it has none, specify it.
- A heavy dependency (`three`, `ogl`, `gsap`…) the project does not already
  have → say so and hand it to `architect`.

## Stack gate (read `package.json` first; none → take the stack from the request, else ask)

| Stack | Libraries |
|---|---|
| React / Next.js | all six |
| Other web (HTML, Vue, Svelte…) | HyperUI only |
| React Native / native | none — say so and stop |

## Libraries — one role each

| Library | Use it for | Index (list of names) | Item (add with shadcn) |
|---|---|---|---|
| shadcn/ui | base components | `https://ui.shadcn.com/r/index.json` | `https://ui.shadcn.com/r/styles/new-york-v4/<name>.json` |
| React Bits | text effects, backgrounds | `https://reactbits.dev/llms.txt` | `https://reactbits.dev/r/<Name>-<JS\|TS>-<CSS\|TW>.json` |
| Magic UI | landing effects | `https://magicui.design/llms.txt` | `https://magicui.design/r/<name>.json` |
| Motion Primitives | transitions | `https://motion-primitives.com/c/registry.json` | `https://motion-primitives.com/c/<name>.json` |
| Tailark | hero and marketing sections | `https://tailark.com/r/registry.json` | `https://tailark.com/r/<name>.json` |
| HyperUI | projects without React (HTML + Tailwind) | `https://api.github.com/repos/markmead/hyperui/git/trees/main?recursive=1` (paths under `public/examples/`) | `https://raw.githubusercontent.com/markmead/hyperui/main/public/examples/<group>/<category>/<n>.html` |

Indexes are large (up to ~200 KB). **Save to a file, then `Grep` it**; never print
or load one whole. React Bits' index also lists paid entries: skip anything
pointing to `pro.reactbits.dev`. Both React Bits and Magic UI do text: prefer
React Bits for text, Magic UI for the rest of a landing page. `node` works
everywhere:

```bash
node -e 'fetch(process.argv[1]).then(async r=>{console.log("HTTP",r.status);if(!r.ok)process.exit(1);require("fs").writeFileSync(process.argv[2],await r.text())})' <url> <file>
```

## Sandbox

Everything happens in one temporary folder **outside the repository** (the
session scratchpad if there is one, else the OS temp dir). `Write`/`Edit` and
installs only there; the user's project is read-only. The one exception is the
npm and Playwright download caches in the user profile.

1. Before installing, save the item JSON and read its `dependencies` and file
   contents. Only the six sources above; no paid or licence-keyed registry
   (React Bits Pro, Tailark Pro…).
2. React: `npm create vite@latest sandbox -- --template react-ts`, then add
   `tailwindcss @tailwindcss/vite`, the Tailwind plugin in `vite.config.ts`, the
   `@/*` → `./src/*` alias (`paths` in `tsconfig.json` and `tsconfig.app.json`,
   `resolve.alias` in Vite). **Replace** `src/index.css` with
   `@import "tailwindcss";` (the template's own rules pollute the render). Write
   `components.json`:

```json
{"style":"new-york","tsx":true,"tailwind":{"css":"src/index.css","baseColor":"neutral","cssVariables":true},"aliases":{"components":"@/components","utils":"@/lib/utils"}}
```

   Then `npx -y shadcn@latest add <item url> --yes`.
   HyperUI: one `.html` file with the fragment and
   `<script src="https://cdn.jsdelivr.net/npm/@tailwindcss/browser@4"></script>`.
3. Render it with the project's colors, then screenshot mobile and desktop.
   Start and stop the server in the same command, and stop only that process.
   Keep `cd` on its own line: `cd x && node … &` backgrounds a wrapper shell and
   `kill` leaves the server running.

```bash
cd <sandbox>
node node_modules/vite/bin/vite.js --port 5199 --strictPort > vite.log 2>&1 & P=$!
sleep 4
npx -y playwright screenshot --wait-for-timeout=2000 --viewport-size=390,844 http://localhost:5199 mobile.png
npx -y playwright screenshot --wait-for-timeout=2000 --viewport-size=1440,900 http://localhost:5199 desktop.png
kill $P
```

   Missing browser: `npx -y playwright install chromium`, once.
4. `Read` both images and judge what is visible. If anything failed, write
   **"not seen"** and why — never claim a visual check.
5. A still shows no motion. Read the component source: are the keyframes in the
   CSS, do the animated properties apply to that element (no `transform` on
   `display: inline`)? Add the reduced-motion fallback in the sandbox if the
   source has none. State what you checked in code versus saw.

## Output block (one per recommended component)

| Field | Content |
|---|---|
| Library / component / variant | e.g. React Bits / SplitText / TS-TW |
| Install | the exact `npx -y shadcn@latest add <url> --yes` (HyperUI: the file URL) |
| Dependencies | new ones only |
| Job | why it is on the screen |
| Reduced motion | the static equivalent |
| Seen | screenshot paths, or "not seen" + reason |

Integration into the project is **not** yours: the implementation skill does it.

## Licences

All allow use in products. React Bits is MIT + Commons Clause: the components
must not be sold or redistributed on their own (template, library, port). Flag
it if the project is one of those.
