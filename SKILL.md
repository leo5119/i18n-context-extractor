---
name: i18n-context-extractor
description: >
  Localization context tool, operating on a LOCAL checkout of the codebase. It
  reads how each i18n string is actually used in source code and turns that into
  translator-facing comments. For Trados: produces a context map, then injects
  the comments into the sdlxliff that Trados itself generates. For other CAT
  tools (Crowdin, Phrase, Lokalise, memoQ): produces standard XLIFF with notes.
  It also converts a finished translation back into the nested JSON resource.
  Use whenever a developer wants to "prepare strings for translation", "generate
  localization context", "add code context as comments for translators", "create
  a Trados handoff", or "convert a translated sdlxliff back to json". Also trigger
  when local source code sits alongside an i18n file and the task is localization
  handoff.
---

# i18n Context Extractor

Translators sit furthest from the code but need its context most. `Min` could be
"minimum" or "minute"; `Copy` could be the verb or the noun "duplicate"; `Grid`
could be a layout grid or a database table view. The string alone cannot tell
you — the call site can. This skill reads the call site and delivers that context
to the translator as comments, inside the file they already work in.

Three scripts in `scripts/` — run them directly, do not reimplement:
- `extract_context.py` — scan code, emit context (JSON for Trados, XLIFF otherwise)
- `inject_comments.py` — inject comments into a Trados-generated sdlxliff
- `sdlxliff_to_json.py` — convert a finished translation back to nested JSON

---

## First question: Trados, or another tool?

**BEFORE running any script, present the user with these options using AskUserQuestion (question: "使用哪个 CAT 工具？", header: "CAT Tool"):**

| Option | Label | What it does |
|--------|-------|--------------|
| **Trados** | Trados | Output `context.json` → wait for Trados to generate `.sdlxliff` → `inject_comments.py` injects comments into it |
| **Other CAT tools** | Crowdin / Phrase / Lokalise / memoQ | Output `en.xliff` (standard XLIFF 1.2 with `<note>`), import directly into these tools |
| **Internal review** | Review only (no CAT tool) | Output `context.json` for human reading |

Never assume — always ask. The entire workflow forks on this answer.

Why Trados is special: a valid Trados `.sdlxliff` embeds a base64 ZIP of the
source file plus proprietary structures (`fmt-defs`, `tag-defs`, `internal-file`)
that external tools cannot fabricate. You therefore **cannot hand-build an
sdlxliff** — Trados rejects it as corrupt. Instead, let Trados generate the
sdlxliff from the source JSON, then inject comments into that valid file.

---


---

## STEP 0 — Profile the project first (recommended)

Before scanning, profile how the project calls i18n and which keys are dead:
```bash
python scripts/detect_patterns.py --i18n ./locales/en.json --src ./src
```
It reports: total keys, how many are referenced in code, how many are **dead
keys** (never referenced — no point translating them), and which **call
conventions** the project uses. If it finds many non-standard calls (custom
markers like `msg:"key"`, template bindings, bare literals), it tells you to add
`--loose` to the scan. Run this first so the real scan is targeted, not blind.

Two useful flags on `extract_context.py` that follow from the profile:
- The scan is ADAPTIVE: it finds every key by its literal text first (works
  regardless of how the project wraps it), then learns this project's actual
  call conventions (t(), $t(), LocaleKeys.x.tr(), custom msg:, ...) from the
  matches themselves. Sites sitting in a recognised wrapper are high-confidence;
  sites found only as bare literals are flagged `context_unverified`. No manual
  `--loose` needed — coverage is high by default and honesty about confidence
  is built in. (e.g. Uptime Kuma: 48% → 84% with confidence tagging.)
- `--exclude-dead` — drop keys never referenced in source from the output, so
  the translator is not handed obsolete strings.

## TRADOS workflow (three steps)

### Step 1 — Extract context from code
```bash
python scripts/extract_context.py \
  --i18n ./locales/en.json \
  --src  ./src \
  --tool trados \
  -o     context.json
```
Inputs are LOCAL paths — the developer's repo is already checked out (that is how
all development works, regardless of where it is hosted). This script does not
fetch remote repos. It writes `context.json`: a map of source-English → description.

It auto-detects call patterns: `t('key')`, `$t('key')`, `i18n.t('key')`,
`NSLocalizedString('key', ...)`, `String(localized: 'key')`, and Flutter
`LocaleKeys.some_key.tr()` (underscore↔dot keys are reconciled automatically).

Report the coverage it prints. If "not found in source" exceeds 20%, name the
likely-missing directories (platform packages, separate app modules) and offer to
re-run with a wider `--src`. Do not present a low-coverage result as final.

### Step 2 — Let Trados generate the sdlxliff
The developer (or translator) imports the **source `en.json`** into Trados as
normal. Trados produces a valid `en.json.sdlxliff`. This skill does not touch
this step — Trados must create the file.

### Step 3 — Inject the comments
```bash
python scripts/inject_comments.py \
  en.json.sdlxliff \
  context.json \
  -o en.json.commented.sdlxliff
```
This adds a `<cmt-defs>` block to `<doc-info>` and wraps each matching source
segment in `<mrk mtype="x-sdl-comment" sdl:cid="…">`, exactly as Trados writes
comments itself. Comments attach to the **source** segment, so they are visible
before any translation exists. Matching is by source-English text (the JSON key
is not preserved as a segment attribute after Trados import). The translator
opens the commented sdlxliff and sees the context on each segment.

---

## OTHER CAT tools (one step)
```bash
python scripts/extract_context.py \
  --i18n ./locales/en.json \
  --src  ./src \
  --tool other \
  -o     en.xliff
```
Produces standard XLIFF 1.2 with `<note>` per trans-unit. Import directly into
Crowdin / Phrase / Lokalise / memoQ — they render the notes natively. No inject
step needed.

---

## REVERSE — translation back to JSON
After translation, convert the finished file back into the repo's resource file.
```bash
python scripts/sdlxliff_to_json.py \
  translated.sdlxliff \
  ./locales/en.json \
  -o zh-CN.json \
  --report
```
The original `en.json` is the structural template. Translations align by `resname`
(the key), not segment order, and the script restores the exact nesting, key
order, and indentation, so the result is a clean diff. `--fallback` handles
untranslated keys: `source` (default, keep English), `empty`, or `skip`.
`--report` prints coverage as a QA check.

---


---

## OPTIONAL — LLM translation suggestions

The rule-based context above gives translators the CODE FACTS. If you also want
explicit translation suggestions, run the optional LLM layer:
```bash
python scripts/suggest_translations.py context.json --target-lang zh-CN -o suggestions.json
```
It sends each English source + its extracted code facts (never the whole
codebase) to an LLM and adds a `suggestion` + `rationale` to each entry. Requires
`pip install anthropic` and `ANTHROPIC_API_KEY`. The core skill works fully
offline without this — it is a quality boost, not a dependency. Suggestions are
for the translator to review, not to apply blindly.


## Dead vs dynamic vs unverified (avoid deleting live keys)

A key with no direct call site is classified into one of three states, NOT just
"dead":
- **`dead_key`** — never referenced anywhere. Safe to consider obsolete.
- **`dynamic_key_unresolvable`** — matches the static prefix of a runtime-built
  key, e.g. `t(`pushoversounds ${sound}`)`. The full key never appears as a
  literal, so it looks unreferenced, but it is almost certainly still in use.
  These are NEVER dropped by `--exclude-dead` and are flagged for the translator.
- **`context_unverified`** — found, but only as a bare literal outside any
  recognised wrapper; the surrounding context may be a name collision.

`detect_patterns.py` reports dead and dynamic counts separately and writes the
dead-key list with a warning header ("review before deleting; dynamic keys
already excluded"). This is what lets developers safely delete obsolete keys
without removing live dynamic ones.

## Three classifications in the context output
- **code** — call site found; description grounded in real logic
- **visual** — string sits in a static list/array; code adds nothing; description
  says a screenshot is needed
- **unknown** — key not found in scanned files; description flags that honestly

The script never fabricates a description from the English text alone.

---

## What this skill does NOT do
- It does not translate.
- It does not extract strings from, or write strings into, arbitrary codebases —
  the i18n file already exists; that is the build system's job.
- It does not hand-build sdlxliff — Trados generates it; this skill only injects
  comments into Trados's output.
- For `visual` / `unknown` strings it cannot invent context; it flags them for a
  screenshot or developer follow-up.

---

## Framework notes
Read the matching reference before running if needed:
- React / i18next → `references/react-i18next.md`
- Vue / vue-i18n → `references/vue-i18n.md`
- Swift / Xcode String Catalogs → `references/xcode.md`
- Flutter / Dart `LocaleKeys` → handled automatically (underscore↔dot keys)
- Sparse-clone recipe for evaluating a not-yet-checked-out repo → `references/sparse-clone.md`
