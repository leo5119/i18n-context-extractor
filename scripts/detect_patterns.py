#!/usr/bin/env python3
"""
detect_patterns.py  —  Reconnaissance step, run BEFORE extract_context.py

Answers two questions about a codebase before you scan it for context:

  1. HOW does this project call i18n? (t("k"), $t("k"), LocaleKeys.k.tr(),
     msg:"k"+msgi18n, template bindings, etc.) — so you know whether the
     standard extractor patterns will catch them or you need --loose.

  2. WHICH keys are never referenced in code at all? These are likely dead
     keys — there is no point translating them. The script lists them so you
     can drop them from the handoff.

It does NOT guess context. It only profiles the project so the real scan is
targeted instead of blind.

Usage:
  python detect_patterns.py --i18n ./locales/en.json --src ./src
  python detect_patterns.py --i18n ./en.json --src . --list-dead -o dead_keys.txt
"""

import argparse
import json
import re
from pathlib import Path
from collections import Counter


SOURCE_GLOBS = ("*.vue", "*.ts", "*.tsx", "*.js", "*.jsx", "*.svelte",
                "*.swift", "*.kt", "*.dart")


def flatten(d, prefix=""):
    out = {}
    for k, v in d.items():
        key = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            out.update(flatten(v, key))
        else:
            out[key] = v
    return out


def load_keys(i18n_path):
    with open(i18n_path, encoding="utf-8") as f:
        data = json.load(f)
    flat = flatten(data)
    # Dart/easy_localization uses underscores in code; remember both forms.
    return flat


def collect_source(src_root):
    files = []
    for pat in SOURCE_GLOBS:
        files.extend(src_root.rglob(pat))
    texts = {}
    for f in sorted(set(files)):
        if any(p in str(f) for p in ("node_modules", "/dist/", "\\dist\\", ".min.")):
            continue
        try:
            texts[f] = f.read_text(encoding="utf-8", errors="replace")
        except Exception:
            pass
    return texts


def classify_callsite(before):
    """Given the ~20 chars before a quoted key, name the calling convention."""
    if re.search(r'\$t\(\s*$', before):           return '$t("key")'
    if re.search(r'(?<![\w$])t\(\s*$', before):    return 't("key")'
    if re.search(r'i18n\.t\(\s*$', before):        return 'i18n.t("key")'
    if re.search(r'\.tr\(\s*$', before):           return '.tr() (dart)'
    if re.search(r'LocaleKeys\.\s*$', before):     return 'LocaleKeys.x'
    if re.search(r'NSLocalizedString\(\s*$', before): return 'NSLocalizedString'
    if re.search(r'localized:\s*$', before):       return 'String(localized:)'
    if re.search(r'i18nKey\s*=\s*["\']?$', before): return '<Trans i18nKey>'
    if re.search(r'msg\s*:\s*$', before):          return 'msg: "key" (custom)'
    if re.search(r'key\s*:\s*$', before):          return 'key: "key"'
    if re.search(r':\w[\w-]*\s*=\s*["\']?$', before): return 'template binding'
    if re.search(r'[\[,]\s*$', before):            return 'array/list item'
    return 'other / bare literal'


def main():
    ap = argparse.ArgumentParser(
        description="Profile a project's i18n call patterns and find dead keys.")
    ap.add_argument("--i18n", required=True, help="LOCAL path to en.json")
    ap.add_argument("--src", required=True, help="LOCAL source code root")
    ap.add_argument("--list-dead", action="store_true",
                    help="Print the full list of unreferenced (dead) keys")
    ap.add_argument("-o", "--output",
                    help="Write dead-key list to this file (one key per line)")
    args = ap.parse_args()

    keys = load_keys(Path(args.i18n))
    key_set = set(keys)
    # also index the underscore form for Dart
    underscore_form = {k.replace(".", "_"): k for k in key_set}

    texts = collect_source(Path(args.src))
    blob = "\n".join(texts.values())

    # --- 1. Which keys appear at all (any quoted-literal form)? ---
    referenced = set()
    for k in key_set:
        if f'"{k}"' in blob or f"'{k}'" in blob:
            referenced.add(k)
    # Dart underscore form
    for u, k in underscore_form.items():
        if k not in referenced and (f"LocaleKeys.{u}" in blob):
            referenced.add(k)

    # --- 1b. Dynamic template-string keys: t(`prefix ${...}`) ---
    # Collect static prefixes so we can separate "dynamic-unresolvable" keys
    # from genuinely dead ones (the former are probably still in use).
    dyn_prefix = re.compile(r"""(?:\$t|(?<![a-zA-Z])t|i18n\.t|\.tr)\(\s*`([^`$]*)\$\{""")
    dynamic_prefixes = {m.group(1) for m in dyn_prefix.finditer(blob) if m.group(1)}

    def is_dynamic(key):
        for p in dynamic_prefixes:
            if (key.startswith(p) or key.replace(".", " ").startswith(p)
                    or key.replace("_", " ").startswith(p)):
                return True
        return False

    unreferenced = key_set - referenced
    dynamic = {k for k in unreferenced if is_dynamic(k)}
    dead = unreferenced - dynamic

    # --- 2. How are referenced keys called? (sample for speed) ---
    patterns = Counter()
    sample = [k for k in referenced if len(k) > 6][:300]
    for k in sample:
        esc = re.escape(k)
        for m in re.finditer(r'(.{0,22})["\']' + esc + r'["\']', blob):
            patterns[classify_callsite(m.group(1))] += 1
            break  # one classification per key is enough for a profile

    total = len(key_set)
    print("i18n PROFILE")
    print("============")
    print(f"Total keys in en.json      : {total}")
    print(f"Referenced in code         : {len(referenced)} ({len(referenced)*100//total}%)")
    print(f"Dynamic (runtime-built)    : {len(dynamic)} ({len(dynamic)*100//total}%)")
    print(f"Dead (never referenced)    : {len(dead)} ({len(dead)*100//total}%)")
    print()
    print("Call conventions found (by sampled key):")
    for pat, cnt in patterns.most_common():
        print(f"  {cnt:5}  {pat}")
    print()

    # Guidance — extract_context.py now finds by literal adaptively (no --loose).
    print("RECOMMENDATION: extract_context.py finds keys by their literal text "
          "and learns this project's conventions automatically. Sites inside a "
          "recognised wrapper are high-confidence; bare-literal sites are flagged "
          "context_unverified for the translator to double-check.")

    if dynamic:
        print()
        print(f"DYNAMIC KEYS: {len(dynamic)} keys appear to be built at runtime "
              f"(e.g. t(`prefix ${{var}}`)). They are NOT dead — the tool just "
              f"can't resolve the full key statically. Do NOT delete these.")

    if dead:
        print()
        print(f"DEAD KEYS: {len(dead)} keys are never referenced (and are not "
              f"dynamic). Likely obsolete. Review before deleting — static "
              f"analysis can still miss unusual usages.")

    if args.list_dead:
        print("\n--- dead keys (review before deleting) ---")
        for k in sorted(dead):
            print(k)

    if args.output:
        header = ("# Dead keys: never referenced in scanned source AND not "
                  "matched by any dynamic-key prefix.\n"
                  "# REVIEW before deleting — static analysis can miss unusual "
                  "usages (reflection, build-time codegen, etc.).\n"
                  "# Dynamic/runtime-built keys have already been excluded from "
                  "this list.\n")
        Path(args.output).write_text(
            header + "\n".join(sorted(dead)) + "\n", encoding="utf-8")
        print(f"\nWrote dead-key list to {args.output} ({len(dead)} keys, with "
              f"review warning header)")


if __name__ == "__main__":
    main()
