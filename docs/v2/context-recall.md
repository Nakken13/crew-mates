# Are the suggested files the right ones?

**Decision: no-go.** On the newer half of the sample, the suggested files reach a median recall of 1.00, but so does a plain search for the words of the title in paths and symbol names. The rule asked for at least 0.15 more than the best simple reference; the difference is 0.00. `crew_tools.py context` stays available by hand and `/crew-start` is not changed.

The rule was written before the measurement and was not touched after it.

**This decision depends on one choice.** "Files matched by the title's words" can be read two ways. The script searches paths *and symbol names*; that was written before the first run, but not discussed at the time. With paths only, the best simple reference has a median of 0.62, the difference is 0.38, and the same rule says **go**. That variant was computed after the result was known, so it is shown below and does not decide: choosing the reference that gives the preferred answer would be changing the rule. The owner may weigh it differently.

## Method

Figures are `measured`, by `python scripts/dev/eval_context_recall.py` (about 20 s, no API call, read-only).

- **Sample:** the 100 most recent usable commits up to `8f748c2`, 50 older and 50 newer. The last commit is fixed in the script, so the figures do not move when the history grows.
- **Usable commit:** no merge, 2 to 20 changed files once generated mirrors (`scripts/`, `skills/` and `agents/` copies), generated files and the `INDEX.md` files of `crew/` are left out, and at least 2 of them already existed. Commits of more than 30 files, mirrors included, are not read, as in the engine.
- **State:** the parent commit, read from Git objects. Symbols, imports and co-changes come from the parent and its ancestors only.
- **Task given:** the commit title and the first changed file. **Files to find:** the other changed files that existed before the commit. A file created by the commit cannot be suggested and is not counted.
- **Lists compared:** each goes through the same rendering, with the same limits (1500 tokens, 25 files). A listed mirror counts as its source.
  - *suggested files*: the engine, with its weights as they are;
  - *same folder*: files next to the one given;
  - *title words*: files whose path or symbol names share words with the title, most words first;
  - *title words, paths only*: the same without symbol names, for information.

## Results

Older half, `d53e9de` to `9307fd6` (50 commits):

| list | median recall | mean recall | mean precision | median rank of first useful file | lists with none useful | mean length |
|---|---|---|---|---|---|---|
| suggested files | 1.00 | 0.81 | 0.14 | 2 | 0% | 22.2 |
| same folder | 0.00 | 0.10 | 0.06 | none | 80% | 2.7 |
| title words | 0.33 | 0.39 | 0.12 | 3 | 18% | 18.2 |
| title words, paths only | 0.33 | 0.35 | 0.17 | 13 | 26% | 16.9 |

Newer half, `1fc1d7c` to `6a74411` (50 commits), the one that decides:

| list | median recall | mean recall | mean precision | median rank of first useful file | lists with none useful | mean length |
|---|---|---|---|---|---|---|
| suggested files | 1.00 | 0.84 | 0.13 | 2 | 4% | 18.3 |
| same folder | 0.00 | 0.20 | 0.08 | none | 78% | 3.4 |
| title words | 1.00 | 0.71 | 0.13 | 2 | 16% | 18.7 |
| title words, paths only | 0.62 | 0.57 | 0.16 | 8 | 28% | 15.8 |

**Weights:** `--tune` tried 0, 0.25, 0.5, 2 and 4 times the points of each kind of link that this kind of task can produce, on the older half only. None raised the mean recall by 0.005 or more, so the table is unchanged. `Zone :` and `Context:` lines, folders, closed tasks and history are not exercised by a commit title: their weights are not validated here.

## Worst cases of the newer half

| commit | recall | why |
|---|---|---|
| `34e2008` shared local store and Git state helpers | 0.00 | The only file to find is the architecture document, edited along with the code. Nothing links it to the test file given. |
| `6a74411` add the usage snapshot to the 1.10.0 notes | 0.00 | The release note fragment is a candidate, at rank 36: files often changed with `CHANGELOG.md` fill the list first. |
| `dd9f3c4` bump 1.10.0 | 0.14 | The release merges and deletes 12 fragments, with little history of their own. Two are candidates, at ranks 40 and 41; the others are not. |
| `d18a18a` one cleanup run in deep closures | 0.20 | A rule repeated in four Markdown files (`CLAUDE.md`, `LIFECYCLE.md` and their templates). The index has no links between documents, and the persona given had too few shared commits with them. |
| `8116c43` crewlib package, CLI and packaging | 0.40 | The file given is the CI workflow: no symbols, no imports, few shared commits. |

Four of the five are about files that are not code, where only shared commits and words can help.

## What the figures do and do not say

- The suggestions are not bad: 13 commits of the newer half have a better recall than with title words, 29 the same, 8 a worse one. The mean is 0.13 higher, and an empty-handed list is rarer (4% against 16%).
- The median cannot show it: both lists find every file on more than half of the newer commits (35 and 29 of 50), those with several files to find included, so both medians are at the maximum of 1.00. With a reference at 1.00, no list could have passed. This is a limit of the rule, noted for a future measurement, not a reason to change it now.
- Title words rise from 0.39 to 0.71 on average between the halves. A likely cause, not measured: part of the older titles are in French while the code is in English. The newer commits also have fewer files to find.
- About 7 files out of 8 in the list were not changed by the commit. They may still be worth reading; this measurement cannot tell.
- One repository of 112 to 207 files, where 25 suggestions cover a large share: nothing here predicts the result on a larger project.
- The engine leaves out a copy of a file already listed. `template/` files identical to their original still count as files to find, which lowers its mean recall by about 0.01 and changes neither the medians nor the decision.
- A commit title and one file are not a crew task, which usually has a `Zone :` line and more text.

A new measurement needs a new sample and a rule set beforehand, for example on mean recall.
