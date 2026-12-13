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

- No **job** → no effect (`ux-intuitive` § 6 and D3 define jobs and the
  reduced-motion rule; check the library source for the latter).
- **At most one signature effect per screen.**
- **No decorative effect on work screens** (forms, tables, dashboards,
  settings): base components only.
- Recolor to the project's tokens and type. Never ship demo colors, copy, or
  logos: demo blocks show real brands, which would be fake social proof.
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
| Tailark | hero and marketing sections | GitHub tree of `tailark/blocks` | raw files (see sandbox.md; `tailark.com` blocks are paid) |
| HyperUI | projects without React (HTML + Tailwind) | `https://api.github.com/repos/markmead/hyperui/git/trees/main?recursive=1` (paths under `public/examples/`) | `https://raw.githubusercontent.com/markmead/hyperui/main/public/examples/<group>/<category>/<n>.html` |

Indexes are large (up to ~200 KB). **Save to a file, then `Grep` it** (GitHub
tree indexes are one single line: keep only `tree[].path`, one per line); never print
or load one whole. React Bits' index also lists paid entries: skip anything
pointing to `pro.reactbits.dev`. Both React Bits and Magic UI do text: prefer
React Bits for text, Magic UI for the rest of a landing page. `node` works
everywhere:

```bash
node -e 'fetch(process.argv[1]).then(async r=>{console.log("HTTP",r.status);if(!r.ok)process.exit(1);let t=await r.text();if(process.argv[1].includes("/git/trees/"))t=JSON.parse(t).tree.map(x=>x.path).join("\n");require("fs").writeFileSync(process.argv[2],t)})' <url> <file>
```

## Sandbox

Try every candidate before recommending it: **read
[references/sandbox.md](references/sandbox.md) and follow its commands.** The
user's project is read-only; `Write`/`Edit` and installs happen only in the
temporary folder (npm and Playwright caches excepted). Only the six libraries;
no paid or licence-keyed item.

`Read` both screenshots and judge what is visible. If anything failed, write
**"not seen"** and why — never claim a visual check. A still shows no motion:
read the source (keyframes present, no `transform` on a `display: inline`
element), add a reduced-motion fallback if it has none, and state what was
checked in code versus seen.

## Output block (one per recommended component)

| Field | Content |
|---|---|
| Library / component / variant | e.g. React Bits / SplitText / TS-TW |
| Install | the exact `npx -y shadcn@latest add <url> --yes` (HyperUI: the file URL; Tailark: the block path in `tailark/blocks`, fetched as in sandbox.md) |
| Dependencies | new ones only |
| Job | why it is on the screen |
| Reduced motion | the static equivalent |
| Seen | screenshot paths, or "not seen" + reason |

Integration into the project is **not** yours: the implementation skill does it.

## Licences

All allow use in products. React Bits is MIT + Commons Clause: the components
must not be sold or redistributed on their own (template, library, port). Flag
it if the project is one of those.
