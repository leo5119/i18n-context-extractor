#!/usr/bin/env python3
"""
suggest_translations.py  —  OPTIONAL LLM layer on top of the rule-based context

The rule-based extract_context.py gives the translator the CODE FACTS (this is
a toast.success; this is enum member Min next to Max/Sum/Average; this Copy is a
noun suffix producing "<name> (Copy)"). That is usually enough for a human to
reach the right translation.

This script goes one step further: it sends those facts to an LLM and asks for
an explicit, target-language translation suggestion plus a one-line rationale.
It is OPTIONAL and requires network + an Anthropic API key. The core skill works
fully offline without it.

It does NOT replace the translator — it produces a SUGGESTION the translator
reviews. It only sends the English source + the already-extracted code facts,
never the whole codebase.

Setup:
  pip install anthropic
  set ANTHROPIC_API_KEY=...      (Windows)   /   export ANTHROPIC_API_KEY=...

Usage:
  python suggest_translations.py context.json --target-lang zh-CN -o suggestions.json
  python suggest_translations.py context.json --target-lang zh-CN --only-flagged

Output adds a "suggestion" and "rationale" field to each string entry.
"""

import argparse
import json
import os
import sys


MODEL = "claude-opus-4-8"   # high quality for nuanced localisation judgement


def build_prompt(entries, target_lang):
    """One batched prompt for up to N strings; ask for strict JSON back."""
    lines = [
        f"You are a senior software localizer translating UI strings into "
        f"{target_lang}. For each item you are given the English source and "
        f"CODE FACTS extracted from the source code (how the string is actually "
        f"used). Use the code facts to choose the correct meaning — many of "
        f"these strings look simple but are ambiguous without the code "
        f"(e.g. 'Min' = minimum value vs minute; 'Copy' = noun 'duplicate' vs "
        f"verb; 'Grid' = table view vs geometric grid).",
        "",
        "Return ONLY a JSON array, one object per item, no prose, no markdown:",
        '[{"key": "...", "suggestion": "<translation>", '
        '"rationale": "<=20 words explaining the choice based on the code facts>"}]',
        "",
        "Items:",
    ]
    for e in entries:
        lines.append(json.dumps({
            "key": e["key"],
            "english": e["en"],
            "code_facts": e["description"],
        }, ensure_ascii=False))
    return "\n".join(lines)


def call_llm(client, prompt):
    resp = client.messages.create(
        model=MODEL,
        max_tokens=4000,
        messages=[{"role": "user", "content": prompt}],
    )
    text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
    text = text.strip()
    # strip accidental code fences
    if text.startswith("```"):
        text = text.split("```", 2)[1]
        if text.startswith("json"):
            text = text[4:]
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def main():
    ap = argparse.ArgumentParser(
        description="Optional LLM layer: turn code facts into translation suggestions.")
    ap.add_argument("context", help="context.json from extract_context.py (--tool internal/json)")
    ap.add_argument("--target-lang", default="zh-CN")
    ap.add_argument("--only-flagged", action="store_true",
                    help="Only suggest for strings that have flags or code context "
                         "(skip dead/unknown), to save tokens.")
    ap.add_argument("--batch-size", type=int, default=25)
    ap.add_argument("-o", "--output", required=True)
    args = ap.parse_args()

    if not os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit("ERROR: set ANTHROPIC_API_KEY to use the LLM layer. "
                 "(The core skill works without it — this step is optional.)")
    try:
        import anthropic
    except ImportError:
        sys.exit("ERROR: pip install anthropic")

    data = json.load(open(args.context, encoding="utf-8"))
    strings = data.get("strings", [])

    targets = []
    for e in strings:
        if args.only_flagged and e.get("context_type") != "code":
            continue
        targets.append(e)

    if not targets:
        sys.exit("No eligible strings to suggest for.")

    client = anthropic.Anthropic()
    suggestions = {}
    for i in range(0, len(targets), args.batch_size):
        batch = targets[i:i + args.batch_size]
        prompt = build_prompt(batch, args.target_lang)
        result = call_llm(client, prompt)
        if result:
            for r in result:
                if "key" in r:
                    suggestions[r["key"]] = r
        print(f"  processed {min(i+args.batch_size, len(targets))}/{len(targets)}")

    # Merge suggestions back into the entries
    for e in strings:
        s = suggestions.get(e["key"])
        if s:
            e["suggestion"] = s.get("suggestion", "")
            e["rationale"] = s.get("rationale", "")

    json.dump(data, open(args.output, "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)
    print(f"Wrote {args.output} with {len(suggestions)} suggestions")


if __name__ == "__main__":
    main()
