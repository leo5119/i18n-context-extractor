# i18n Context Extractor

A localization-context tool — and a [Claude Code](https://claude.com/claude-code) skill — that reads how each i18n string is **actually used in source code** and turns that into translator-facing comments, delivered inside the file the translator already works in.

Translators sit furthest from the code but need its context most. `Min` could be "minimum" or "minute"; `Copy` could be the verb or the noun "duplicate"; `Grid` could be a layout grid or a database table view. The string alone cannot tell you — the call site can. This tool reads the call site and hands that context to the translator.

## What it does

- **Trados** → produces a context map (`context.json`), then injects the comments into the `.sdlxliff` that Trados itself generates.
- **Other CAT tools** (Crowdin, Phrase, Lokalise, memoQ) → produces standard **XLIFF 1.2** with a `<note>` per unit; import directly.
- **Reverse** → converts a finished translation back into the original **nested JSON** resource, preserving key order, nesting, and indentation for a clean diff.

It auto-detects call patterns — `t('key')`, `$t('key')`, `i18n.t('key')`, `NSLocalizedString(...)`, `String(localized:)`, Flutter `LocaleKeys.x.tr()` — and tags each result by confidence (`code` / `visual` / `unknown`, plus `dead_key` / `dynamic_key_unresolvable` / `context_unverified`). It never fabricates a description from the English text alone.

## Requirements

- Python 3.9+
- Optional LLM suggestion layer: `pip install anthropic` and an `ANTHROPIC_API_KEY`

## Usage

Profile the project first (optional but recommended):

```bash
python scripts/detect_patterns.py --i18n ./locales/en.json --src ./src
```

### Trados (three steps)

```bash
# 1. Extract context from code
python scripts/extract_context.py --i18n ./locales/en.json --src ./src --tool trados -o context.json

# 2. Let Trados generate en.json.sdlxliff from the source JSON (Trados does this)

# 3. Inject the comments into Trados's sdlxliff
python scripts/inject_comments.py en.json.sdlxliff context.json -o en.json.commented.sdlxliff
```

A valid Trados `.sdlxliff` embeds proprietary structures that cannot be hand-built, so this tool injects into Trados's own output rather than fabricating the file.

Matching is by source text. `inject_comments.py` reports any segments it could **not** match (commonly because Trados split one JSON string into several segments, or a `{placeholder}` became an inline tag) and lists context entries that landed on no segment. By default it also writes a short placeholder note onto each unmatched segment so the translator is warned rather than left guessing; pass `--no-mark-unmatched` to leave those segments blank.

### Other CAT tools (one step)

```bash
python scripts/extract_context.py --i18n ./locales/en.json --src ./src --tool other -o en.xliff
```

### Reverse — translation back to JSON

```bash
python scripts/sdlxliff_to_json.py translated.sdlxliff ./locales/en.json -o zh-CN.json --report
```

`--fallback` controls untranslated keys: `source` (default), `empty`, or `skip`.

### Optional — LLM translation suggestions

```bash
python scripts/suggest_translations.py context.json --target-lang zh-CN -o suggestions.json
```

Sends each English source plus its extracted code facts (never the whole codebase) to an LLM and adds a `suggestion` + `rationale`. The core tool works fully offline; this is a quality boost, not a dependency.

## Use as a Claude Code skill

Place this directory under `~/.claude/skills/i18n-context-extractor` (or a project's `.claude/skills/`). `SKILL.md` carries the trigger metadata; Claude Code invokes the scripts as documented above.

## License

Copyright 2026 leoliu. Licensed under the [Apache License 2.0](LICENSE).
