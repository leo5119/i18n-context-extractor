#!/usr/bin/env python3
"""
sdlxliff_to_json.py

Reverse-converts a translated Trados SDLXLIFF file back into a localized
JSON resource file (e.g. zh-CN.json), restoring the original nested key
structure of the source en.json.

This closes the round-trip:
    en.json  --[i18n-context-extractor]-->  *.sdlxliff   (translate in Trados)
    *.sdlxliff  --[this script]-->  zh-CN.json            (back into the repo)

Usage:
    python sdlxliff_to_json.py translated.sdlxliff en.json -o zh-CN.json

Arguments:
    sdlxliff        Path to the translated .sdlxliff exported from Trados
    reference_json  Path to the ORIGINAL en.json (used to restore nesting
                    and ordering; values are replaced with translations)

Options:
    -o, --output    Output path (default: <target-lang>.json)
    --fallback      What to do when a key has no translation:
                      'source'  -> keep the English source (default)
                      'empty'   -> empty string
                      'skip'    -> omit the key entirely
    --report        Print a coverage report (translated / missing / total)
"""

import argparse
import json
import re
import sys
from xml.etree import ElementTree as ET


SDL_NS = "http://sdl.com/FileTypes/SdlXliff/1.0"
XLIFF_NS = "urn:oasis:names:tc:xliff:document:1.2"


def strip_ns(tag: str) -> str:
    """Remove namespace prefix from an XML tag."""
    return tag.split("}")[-1] if "}" in tag else tag


def extract_text_from_target(target_el) -> str:
    """
    Pull translated text out of a <target> element. Trados wraps segment
    text in <mrk mtype="seg"> elements; there may be one or several. We
    concatenate all text content in document order, including text inside
    inline tags.
    """
    parts = []

    def walk(el):
        if el.text:
            parts.append(el.text)
        for child in el:
            walk(child)
            if child.tail:
                parts.append(child.tail)

    walk(target_el)
    return "".join(parts).strip()


def parse_sdlxliff(path: str) -> dict:
    """
    Parse a translated SDLXLIFF and return {key: translated_text}.
    The key is taken from the trans-unit's `resname` attribute (preferred)
    or its `id` attribute as a fallback.
    """
    try:
        tree = ET.parse(path)
    except ET.ParseError as e:
        sys.exit(f"ERROR: could not parse SDLXLIFF: {e}")

    root = tree.getroot()
    translations = {}

    for tu in root.iter():
        if strip_ns(tu.tag) != "trans-unit":
            continue

        key = tu.get("resname") or tu.get("id")
        if not key:
            continue

        target_el = None
        for child in tu:
            if strip_ns(child.tag) == "target":
                target_el = child
                break

        if target_el is None:
            translations[key] = None
            continue

        text = extract_text_from_target(target_el)
        translations[key] = text if text else None

    return translations


def set_nested(d: dict, dotted_key: str, value):
    """Set a value in a nested dict using a dot-separated key path."""
    parts = dotted_key.split(".")
    cur = d
    for p in parts[:-1]:
        cur = cur.setdefault(p, {})
        if not isinstance(cur, dict):
            # Key collision: a leaf exists where we need a branch.
            return False
    cur[parts[-1]] = value
    return True


def rebuild_json(reference: dict, translations: dict, fallback: str):
    """
    Walk the reference (en.json) structure and produce a new dict with the
    same shape, replacing each leaf value with its translation.
    """
    stats = {"translated": 0, "missing": 0, "total": 0}
    missing_keys = []

    def walk(node, prefix=""):
        if isinstance(node, dict):
            return {k: walk(v, f"{prefix}.{k}" if prefix else k)
                    for k, v in node.items()}
        # leaf
        stats["total"] += 1
        key = prefix
        translated = translations.get(key)
        if translated:
            stats["translated"] += 1
            return translated
        # no translation
        stats["missing"] += 1
        missing_keys.append(key)
        if fallback == "source":
            return node
        elif fallback == "empty":
            return ""
        elif fallback == "skip":
            return None  # marked for removal below
        return node

    result = walk(reference)

    if fallback == "skip":
        result = prune_none(result)

    return result, stats, missing_keys


def prune_none(node):
    """Remove keys whose value is None (used by --fallback skip)."""
    if isinstance(node, dict):
        return {k: prune_none(v) for k, v in node.items() if v is not None}
    return node


def main():
    ap = argparse.ArgumentParser(
        description="Convert a translated Trados SDLXLIFF back into a JSON resource file."
    )
    ap.add_argument("sdlxliff", help="Translated .sdlxliff exported from Trados")
    ap.add_argument("reference_json", help="Original en.json (for structure)")
    ap.add_argument("-o", "--output", help="Output JSON path")
    ap.add_argument("--fallback", choices=["source", "empty", "skip"],
                    default="source",
                    help="What to use for untranslated keys (default: source)")
    ap.add_argument("--report", action="store_true",
                    help="Print a coverage report")
    args = ap.parse_args()

    with open(args.reference_json, encoding="utf-8") as f:
        reference = json.load(f)

    translations = parse_sdlxliff(args.sdlxliff)

    result, stats, missing = rebuild_json(reference, translations, args.fallback)

    # Determine target language from the SDLXLIFF for default filename
    out_path = args.output
    if not out_path:
        try:
            tree = ET.parse(args.sdlxliff)
            file_el = next(el for el in tree.getroot().iter()
                           if strip_ns(el.tag) == "file")
            lang = file_el.get("target-language", "translated")
            out_path = f"{lang}.json"
        except Exception:
            out_path = "translated.json"

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
        f.write("\n")

    print(f"Wrote {out_path}")

    if args.report:
        pct = stats["translated"] * 100 // stats["total"] if stats["total"] else 0
        print()
        print("Coverage report")
        print("───────────────")
        print(f"  Total keys      : {stats['total']}")
        print(f"  Translated      : {stats['translated']} ({pct}%)")
        print(f"  Missing         : {stats['missing']}")
        print(f"  Fallback used   : {args.fallback}")
        if missing and stats["missing"] <= 40:
            print()
            print("  Untranslated keys:")
            for k in missing:
                print(f"    - {k}")
        elif missing:
            print()
            print(f"  ({stats['missing']} untranslated keys — first 40 shown)")
            for k in missing[:40]:
                print(f"    - {k}")


if __name__ == "__main__":
    main()
