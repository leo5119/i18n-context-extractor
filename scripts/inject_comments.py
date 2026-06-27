#!/usr/bin/env python3
"""
inject_comments.py  —  Add translator-context comments into a Trados-generated SDLXLIFF

The correct Trados workflow does NOT hand-build sdlxliff (that file embeds a
base64 ZIP of the original plus Trados-proprietary structures that external
tools cannot fabricate). Instead:

  1. Trados imports the source en.json and generates a valid *.sdlxliff itself.
  2. THIS script injects comments into that already-valid file.

It adds, modeled exactly on a Trados-written comment:
  - a <cmt-defs> block inside <doc-info>
  - an <mrk mtype="x-sdl-comment" sdl:cid="GUID"> wrapper around the matching
    source segment text

Comments are matched to segments by SOURCE TEXT (since the JSON key is not
preserved as a segment attribute after Trados import). The context map is the
JSON produced by extract_context.py (--tool internal / json output), i.e.
{ "<source english>": "<description>" } or the full strings[] structure.

Usage:
  python inject_comments.py input.sdlxliff context.json -o output.sdlxliff
"""

import argparse
import json
import re
import sys
import uuid
from datetime import datetime, timezone
from xml.sax.saxutils import escape


SDL_NS = "http://sdl.com/FileTypes/SdlXliff/1.0"


def load_context(path):
    """Return {source_english_text: description}.

    When several keys share the same English source (e.g. 'Copy' used in many
    places), Trados cannot tell which key a segment came from — injection matches
    by source text. We therefore keep ONE description per source string, choosing
    the most informative: a real code-derived description beats a "not found"
    placeholder, and a longer description beats a shorter one. When genuinely
    distinct meanings collide, we merge them so the translator sees both.
    """
    with open(path, encoding="utf-8") as f:
        data = json.load(f)

    def better(existing, candidate):
        if existing is None:
            return candidate
        placeholder = "Not found in scanned source"
        ex_ph = existing.startswith(placeholder)
        ca_ph = candidate.startswith(placeholder)
        if ex_ph != ca_ph:
            return existing if not ex_ph else candidate
        # both real or both placeholder: prefer the longer (more specific) one,
        # but if both are substantial and clearly different, merge them.
        if not ex_ph and candidate not in existing and existing not in candidate:
            if len(existing) > 30 and len(candidate) > 30:
                return existing + "  |  (alt use) " + candidate
        return existing if len(existing) >= len(candidate) else candidate

    out = {}
    if isinstance(data, dict) and "strings" in data:
        for e in data["strings"]:
            en = e.get("en")
            desc = e.get("description")
            if en and desc:
                out[en] = better(out.get(en), desc)
    elif isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, str):
                out[k] = better(out.get(k), v)
    return out


def iso_now():
    # Match Trados format: 2026-06-07T22:35:13.1185877+08:00
    return datetime.now(timezone.utc).astimezone().isoformat()


# Note attached to a source segment whose text matched nothing in the context
# map, so the translator is warned rather than left guessing why a neighbouring
# segment has context and this one does not. Common causes: Trados split one
# JSON string into several segments (sentence segmentation), or a {placeholder}
# became an inline tag so the literal source text no longer matches.
UNMATCHED_NOTE = ("⚠ No source-code context was auto-matched for this "
                  "string (it may have been split by segmentation or contains "
                  "an inline tag/placeholder). Translate using the on-screen UI "
                  "and surrounding meaning.")


def inject(sdlxliff_text, ctx_map, user="i18n-context-extractor",
           mark_unmatched=True):
    """Inject comments into a Trados sdlxliff.

    Returns (new_text, matched, total, unmatched_texts, unused_ctx):
      matched         — segments that got a real code-context comment
      total           — total source segments seen
      unmatched_texts — source texts with no context match (in file order)
      unused_ctx      — context.json entries that matched no segment
    """

    cmt_defs = []          # cmt-def XML fragments
    matched = 0
    matched_texts = set()
    unmatched_texts = []

    def add_comment(inner, open_tag, close_tag, description, severity):
        """Wrap a segment's source in an x-sdl-comment mrk carrying description."""
        cid = str(uuid.uuid4())
        desc = escape(description)
        cmt_defs.append(
            f'<cmt-def id="{cid}"><Comments>'
            f'<Comment severity="{severity}" user="{escape(user)}" '
            f'date="{iso_now()}" version="1.0">{desc}</Comment>'
            f'</Comments></cmt-def>')
        wrapped = f'<mrk mtype="x-sdl-comment" sdl:cid="{cid}">{inner}</mrk>'
        return f"{open_tag}{wrapped}{close_tag}"

    # We attach comments to <mrk mtype="seg" ...>SOURCE</mrk> inside <seg-source>.
    # Find each seg-source ... /seg-source and process its segment marks.
    seg_source_pat = re.compile(r"(<seg-source>)(.*?)(</seg-source>)", re.DOTALL)
    seg_mrk_pat = re.compile(
        r'(<mrk\b[^>]*\bmtype="seg"[^>]*>)(.*?)(</mrk>)', re.DOTALL)

    def process_seg_source(m):
        nonlocal matched
        head, body, tail = m.group(1), m.group(2), m.group(3)

        def wrap(mm):
            nonlocal matched
            open_tag, inner, close_tag = mm.group(1), mm.group(2), mm.group(3)
            # inner is the source text; unescape minimal entities for matching
            text = (inner.replace("&amp;", "&").replace("&lt;", "<")
                         .replace("&gt;", ">").replace("&quot;", '"')
                         .replace("&apos;", "'")).strip()
            if not text:
                return mm.group(0)          # empty/structural segment — skip
            if text in ctx_map:
                matched += 1
                matched_texts.add(text)
                return add_comment(inner, open_tag, close_tag,
                                   ctx_map[text], "Low")
            # No context for this segment.
            unmatched_texts.append(text)
            if mark_unmatched:
                return add_comment(inner, open_tag, close_tag,
                                   UNMATCHED_NOTE, "Medium")
            return mm.group(0)

        new_body = seg_mrk_pat.sub(wrap, body)
        return f"{head}{new_body}{tail}"

    new_text = seg_source_pat.sub(process_seg_source, sdlxliff_text)
    total = len(seg_source_pat.findall(sdlxliff_text))
    unused_ctx = [t for t in ctx_map if t not in matched_texts]

    if not cmt_defs:
        return new_text, 0, total, unmatched_texts, unused_ctx

    # Insert <cmt-defs> as the FIRST child of <doc-info>.
    cmt_block = "<cmt-defs>" + "".join(cmt_defs) + "</cmt-defs>"

    # doc-info may already exist (with rep-defs etc.) or be absent.
    doc_info_open = re.search(r"<doc-info\b[^>]*>", new_text)
    if doc_info_open:
        insert_at = doc_info_open.end()
        new_text = new_text[:insert_at] + cmt_block + new_text[insert_at:]
    else:
        # create a doc-info right after the <xliff ...> root open tag
        xliff_open = re.search(r"<xliff\b[^>]*>", new_text)
        if not xliff_open:
            raise SystemExit("ERROR: no <xliff> root found — not an sdlxliff?")
        di = f'<doc-info xmlns="{SDL_NS}">{cmt_block}</doc-info>'
        insert_at = xliff_open.end()
        new_text = new_text[:insert_at] + di + new_text[insert_at:]

    return new_text, matched, total, unmatched_texts, unused_ctx


def main():
    ap = argparse.ArgumentParser(
        description="Inject translator-context comments into a Trados-generated SDLXLIFF.")
    ap.add_argument("sdlxliff", help="Trados-generated .sdlxliff (comments will be added)")
    ap.add_argument("context", help="context.json from extract_context.py (--tool internal)")
    ap.add_argument("-o", "--output", required=True)
    ap.add_argument("--user", default="i18n-context-extractor")
    ap.add_argument(
        "--mark-unmatched", action=argparse.BooleanOptionalAction, default=True,
        help="Also add a placeholder note to segments with no matched context "
             "so the translator is warned (default: on; use --no-mark-unmatched "
             "to leave them blank).")
    args = ap.parse_args()

    raw = open(args.sdlxliff, "rb").read()
    bom = raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")

    ctx = load_context(args.context)
    if not ctx:
        sys.exit("ERROR: context file has no usable {source: description} pairs.")

    new_text, matched, total, unmatched, unused = inject(
        text, ctx, user=args.user, mark_unmatched=args.mark_unmatched)

    out_bytes = (b"\xef\xbb\xbf" if bom else b"") + new_text.encode("utf-8")
    with open(args.output, "wb") as f:
        f.write(out_bytes)

    def preview(s, n=70):
        s = " ".join(s.split())
        return s if len(s) <= n else s[:n - 1] + "…"

    print(f"Wrote {args.output}")
    print(f"  Segments in file : {total}")
    print(f"  Comments injected: {matched}")

    # A1 — list the segments that matched no context, for the developer.
    if unmatched:
        tail = (" (a placeholder note was added to each)"
                if args.mark_unmatched else " (left blank)")
        print(f"  Unmatched segments: {len(unmatched)}{tail}")
        for t in unmatched:
            print(f"      - {preview(t)}")

    # Context entries that never landed on a segment — usually segmentation /
    # inline-tag mismatches, or strings Trados did not expose as segments.
    if unused:
        print(f"  Context unused    : {len(unused)} "
              f"(in context.json but matched no segment)")
        for t in unused:
            print(f"      · {preview(t)}")

    if matched == 0:
        print("  WARNING: no source texts matched the context map. Check that the "
              "context.json 'en' values exactly match the source segments.")


if __name__ == "__main__":
    main()
