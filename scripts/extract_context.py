#!/usr/bin/env python3
"""
extract_context.py  —  Forward pass of i18n-context-extractor

Scans a frontend codebase, finds where each i18n string key is used, derives
a translator-facing description from the surrounding code, and emits a
translation file with that context embedded.

Output is chosen by --tool:
  trados    -> sdlxliff  (SDL-native comments; survives Trados conversion) [default]
  other     -> xliff     (standard XLIFF 1.2 <note>; Crowdin/Phrase/Lokalise/memoQ)
  internal  -> json      (human-readable review map; no CAT tool)

Inputs are LOCAL paths. The developer's repo is already checked out locally
(that is how all development works), so point --src at that working copy.

Usage:
    python extract_context.py \
        --i18n ./locales/en.json \
        --src  ./src \
        --tool trados \
        --target-lang zh-CN \
        -o out.sdlxliff

Arguments:
    --i18n         Local path to source i18n file (en.json)
    --src          Local path to source code root
    --tool         trados | other | internal   (default: trados)
    --format       Optional explicit format; overrides --tool
    --target-lang  Target language code (default: zh-CN)
    -o, --output   Output file path

Supported call patterns auto-detected: t('key'), $t('key'), i18n.t('key'),
NSLocalizedString('key', ...), String(localized: 'key').
"""

import argparse
import json
import re
import sys
from pathlib import Path
from xml.sax.saxutils import escape
from datetime import datetime, timezone


TRANSLATION_CALL = re.compile(
    r"""(?:(?<![a-zA-Z])t|\$t|i18n\.t|NSLocalizedString|localized:\s*)\(?\s*['"]([\w.\-]+)['"]"""
)

# Flutter / Dart with easy_localization: LocaleKeys.some_key_path.tr()
# Key uses underscores in code but dots in the JSON, so we capture the
# underscore form and convert during lookup.
DART_LOCALEKEYS_CALL = re.compile(r"""LocaleKeys\.([A-Za-z0-9_]+)\.(?:tr|plural)\b""")

# Dynamic key built from a template string, e.g.  $t(`pushoversounds ${sound}`)
# or  t(`error.${code}`). The key NAME itself is concatenated at runtime, so the
# full key never appears as a literal and find-by-literal cannot see it. We
# capture the STATIC PREFIX (text before the first ${...}) so we can mark the
# en.json keys that start with it as dynamic-unresolvable rather than dead.
DYNAMIC_KEY_CALL = re.compile(
    r"""(?:\$t|(?<![a-zA-Z])t|i18n\.t|\.tr)\(\s*`([^`$]*)\$\{""")

SOURCE_GLOBS = ("*.vue", "*.ts", "*.tsx", "*.js", "*.jsx", "*.swift", "*.kt", "*.dart")

# Directories never worth scanning for translation usage. Excluded by default to
# cut noise and reduce false "collisions" from test fixtures / vendored code.
EXCLUDE_DIR_PARTS = (
    "node_modules", "/dist/", "\\dist\\", ".min.",
    "/test/", "\\test\\", "/tests/", "\\tests\\", "__tests__",
    "/vendor/", "\\vendor\\", "/.git/", "\\.git\\",
    "/build/", "\\build\\", "/coverage/", "\\coverage\\",
    ".spec.", ".test.", "/e2e/", "\\e2e\\",
)


def _excluded(path_str):
    return any(p in path_str for p in EXCLUDE_DIR_PARTS)


def flatten(d, prefix=""):
    out = {}
    for k, v in d.items():
        key = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            out.update(flatten(v, key))
        else:
            out[key] = v
    return out


# Known wrapper conventions, checked against the text immediately BEFORE a key
# literal. If one matches, we know this occurrence is a real translation call and
# its surrounding context is trustworthy. If none match, we still record the
# occurrence (found by literal) but mark its context confidence as lower.
WRAPPER_PATTERNS = [
    ("t()",                re.compile(r'(?:(?<![\w$])t|\$t|i18n\.t)\(\s*$')),
    (".tr() / LocaleKeys", re.compile(r'(?:LocaleKeys\.[\w]+|["\'][\w.]+["\'])\s*$')),  # handled separately for dart
    ("NSLocalizedString",  re.compile(r'NSLocalizedString\(\s*$')),
    ("String(localized:)", re.compile(r'localized:\s*$')),
    ("<Trans i18nKey>",    re.compile(r'i18nKey\s*=\s*["\']?$')),
    ("msg: (custom)",      re.compile(r'\bmsg\s*:\s*$')),
    ("template binding",   re.compile(r':\w[\w-]*\s*=\s*["\']$')),
]


def _learn_conventions(samples):
    """From a sample of (before_text) snippets, tally which wrapper conventions
    this project actually uses. Returns a Counter-like dict."""
    from collections import Counter
    tally = Counter()
    for before in samples:
        for name, pat in WRAPPER_PATTERNS:
            if pat.search(before):
                tally[name] += 1
                break
        else:
            tally["bare / unknown"] += 1
    return tally


def build_call_index(src_root: Path, valid_keys: set, loose: bool = False) -> dict:
    """Map each key -> list of call-site records, the adaptive way.

    Instead of assuming a fixed set of call forms, this:
      1. FINDS every occurrence of each key as a quoted string literal (works
         regardless of how the project wraps it — high coverage).
      2. For each occurrence, inspects the text immediately before the literal to
         see whether it sits in a RECOGNISED wrapper (t(), $t(), LocaleKeys.x.tr(),
         msg:, etc.). This tells us how much to trust the surrounding context.

    Each call-site record carries `wrapper` (the convention name or None) and
    `trusted` (True if it sits in a recognised translation call). Downstream,
    context is read confidently from trusted sites and cautiously otherwise.

    `loose` is kept for backward compatibility but is now the default behaviour
    (find-by-literal always runs); it no longer gates coverage.
    """
    index = {}
    dynamic_prefixes = set()   # static prefixes of runtime-built keys
    files = []
    for pat in SOURCE_GLOBS:
        files.extend(src_root.rglob(pat))

    underscore_to_key = {k.replace(".", "_"): k for k in valid_keys}
    # Match quoted literals. We run TWO patterns — one for double-quoted, one for
    # single-quoted — rather than one alternation, because Vue template bindings
    # nest them: :label="$t('General Monitor Type')". A single greedy pattern
    # would grab the outer `"$t('` and miss the real inner key. Running both
    # captures the inner single-quoted key as well.
    LITERAL_DQ = re.compile(r'"([^"]{2,})"')
    LITERAL_SQ = re.compile(r"'([^']{2,})'")

    for fpath in sorted(set(files)):
        if _excluded(str(fpath)):
            continue
        try:
            lines = fpath.read_text(encoding="utf-8", errors="replace").splitlines()
        except Exception:
            continue
        is_dart = fpath.suffix == ".dart"

        for i, line in enumerate(lines):
            # Detect dynamic template-string keys and record their static prefix.
            for dm in DYNAMIC_KEY_CALL.finditer(line):
                prefix = dm.group(1)
                if prefix:  # non-empty static part before ${...}
                    dynamic_prefixes.add(prefix)

            # Stage 1: find keys on this line.
            #   - Dart: LocaleKeys.some_key.tr()  -> map underscore->dotted
            #   - Everyone: any quoted literal that equals a known key
            hits = []  # (key, start_index_of_literal)

            if is_dart:
                for m in DART_LOCALEKEYS_CALL.finditer(line):
                    key = underscore_to_key.get(m.group(1))
                    if key:
                        hits.append((key, m.start()))

            for lit in (LITERAL_DQ, LITERAL_SQ):
                for m in lit.finditer(line):
                    cand = m.group(1)
                    if cand in valid_keys:
                        hits.append((cand, m.start()))

            # Stage 2: for each hit, classify the wrapper right before it.
            seen_on_line = set()
            for key, pos in hits:
                if key in seen_on_line:
                    continue
                seen_on_line.add(key)
                before_text = line[:pos]
                wrapper = None
                if is_dart and f"LocaleKeys.{key.replace('.', '_')}" in line:
                    wrapper = ".tr() / LocaleKeys"
                else:
                    for name, pat in WRAPPER_PATTERNS:
                        if name == ".tr() / LocaleKeys":
                            continue
                        if pat.search(before_text):
                            wrapper = name
                            break
                index.setdefault(key, []).append({
                    "file": str(fpath),
                    "line": i + 1,
                    "before": lines[max(0, i - 10):i],
                    "call_line": line,
                    "wrapper": wrapper,
                    "trusted": wrapper is not None,
                })
    return index, dynamic_prefixes


def detect_flags(sites) -> list:
    flags = []
    for s in sites:
        call = s["call_line"]
        # Toast direction must come from the SAME line as the t() call — a
        # neighbouring toast.error (e.g. the sibling failure case a few lines
        # up) must not leak a contradictory flag onto a toast.success string.
        if "toast.success" in call: flags.append("toast_success")
        if "toast.error" in call:   flags.append("toast_error")
        # These are fine to detect from the wider window.
        window = "\n".join(s["before"]) + "\n" + call
        if re.search(r"catch\s*[\(\{]|\.catch\(", window): flags.append("error_handler")
        if re.search(r"confirm|Alert\.alert|dialog", window, re.I): flags.append("dialog")
        if re.search(r"\[[\s\S]{0,40}t\(", call): flags.append("screenshot_recommended")
    if len(sites) >= 3:
        flags.append(f"used_in_{len(sites)}_locations")
    return list(dict.fromkeys(flags))


def context_type(sites) -> str:
    if not sites:
        return "unknown"
    for s in sites:
        if re.search(r"\[[\s\S]{0,40}t\(", s["call_line"]):
            return "visual"
    return "code"


def _safe_en(key, en_by_underscore):
    """Return the English value for a key, or the key tail as fallback."""
    if en_by_underscore:
        v = en_by_underscore.get(key) or en_by_underscore.get(key.replace(".", "_"))
        if v:
            return v
    return key.split(".")[-1]


def template_to_example(template, en_val):
    """Turn a suffix template like ' (${...})' into ' (Copy)' for display."""
    return re.sub(r"\$\{[^}]*\}", en_val, template)


def _enum_siblings(enum_name, member, filepath, en_by_underscore, file_cache):
    """Scan the file containing this enum switch for sibling members, rendered
    as English values where possible (max ~8, to keep the comment readable)."""
    if file_cache is None:
        return []
    text = file_cache.get(filepath)
    if text is None:
        try:
            text = Path(filepath).read_text(encoding="utf-8", errors="replace")
        except Exception:
            text = ""
        file_cache[filepath] = text
    if not text:
        return []
    arms = re.findall(
        re.escape(enum_name) + r"\.([A-Za-z0-9]+)\s*=>\s*[\s\S]{0,80}?"
        r"LocaleKeys\.([A-Za-z0-9_]+)\.tr",
        text)
    out = []
    for mem, lk in arms:
        if mem == member:
            continue
        en_val = None
        if en_by_underscore:
            en_val = (en_by_underscore.get(lk)
                      or en_by_underscore.get(lk.replace("_", ".")))
        out.append(en_val if en_val else mem)
        if len(out) >= 8:
            break
    return out


def _toast_pair_nearby(site, opposite, en_by_underscore):
    """Find a `toast.<opposite>(t("key"))` within the captured context window of
    this call site (the ~10 lines before plus the call line). Restricting to the
    local window avoids mis-pairing across a large file — we only claim a pair
    when the opposite toast is genuinely close to this one (same code block)."""
    window = "\n".join(site.get("before", [])) + "\n" + site.get("call_line", "")
    m = re.search(r"toast\." + opposite + r"\(\s*t\(\s*['\"]([\w.]+)['\"]", window)
    if not m:
        return None
    pkey = m.group(1)
    if en_by_underscore:
        return (en_by_underscore.get(pkey)
                or en_by_underscore.get(pkey.replace(".", "_")))
    return None


def _disambiguate(key, en_value, structural_desc, siblings, parent, site):
    """For short/ambiguous strings (1-3 words), add a semantic guess about
    what the word means in this context.  Each guess carries a confidence
    marker: [Confident] when multiple signals agree, [Likely] when the
    pattern matches well, [Guess] when we have only a weak signal."""
    if not en_value or not isinstance(en_value, str):
        return ""

    word_count = len(en_value.split())
    char_count = len(en_value)
    if word_count > 4 or char_count > 60:
        return ""

    ev = en_value.strip().lower()
    kn = key.lower()
    siblings_text = " ".join(siblings).lower() if siblings else ""
    parent_name = parent.lower() if parent else ""
    file_name = Path(site.get("file", "")).stem.lower()
    all_context = f"{kn} {ev} {siblings_text} {parent_name} {file_name}"

    guesses = []  # (text, confidence: "confident" | "likely" | "guess")

    # ── Pricing / Plans context ────────────────────────────────────
    if ("pric" in kn or "plan" in kn or "pric" in all_context
            or "plan" in file_name or "plan" in parent_name):
        if ev in ("pricing", "price", "prices", "rate", "rates", "fee", "fees",
                   "cost", "costs", "charge", "charges"):
            # Confidence: key + value both signal pricing
            sigs = sum([1 for s in ["pric" in kn, "plan" in kn,
                       "plan" in file_name, "plan" in parent_name,
                       "pric" in all_context.replace(kn, "")]])
            conf = "Confident" if sigs >= 2 else "Likely"
            guesses.append((conf,
                f"Refers to trip/package pricing — what customers pay for the "
                f"travel plans. Translate as a NOUN (cost/rate/pricing), not a verb."))

    # ── Services context ───────────────────────────────────────────
    if "service" in kn or "service" in file_name:
        if ev in ("services", "service", "offerings", "offer", "offers"):
            sigs = sum([1 for s in ["service" in kn, "service" in file_name]])
            conf = "Confident" if sigs >= 2 else "Likely"
            guesses.append((conf,
                f"Refers to the services the travel company provides (tour guides, "
                f"booking, trip planning). Translate as a NOUN."))

    # ── Trips / Destinations context ──────────────────────────────
    if "trip" in kn or "dest" in kn or "trip" in file_name:
        if ev in ("trips", "trip", "journey", "journeys", "tour", "tours",
                   "destination", "destinations", "travel", "voyage"):
            sigs = sum([1 for s in ["trip" in kn, "dest" in kn,
                       "trip" in file_name]])
            conf = "Confident" if sigs >= 2 else "Likely"
            guesses.append((conf,
                f"Refers to travel trips / tour packages to different "
                f"destinations. Translate as a NOUN."))

    # ── Testimonials / Reviews context ────────────────────────────
    if "testimonial" in kn or "review" in kn or "testimonial" in all_context:
        if ev in ("testimonials", "testimonial", "reviews", "review",
                   "feedback", "stories"):
            conf = "Confident" if "testimonial" in kn else "Likely"
            guesses.append((conf,
                f"Refers to customer testimonials / reviews — feedback from "
                f"past travelers about their experience."))

    # ── Contact context ───────────────────────────────────────────
    if "contact" in kn or "contact" in file_name:
        if ev in ("contact", "contact us", "reach us", "get in touch"):
            conf = "Confident" if "contact" in kn and "contact" in ev else "Likely"
            guesses.append((conf,
                f"Refers to contacting the company — an invitation for the "
                f"user to reach out for inquiries or support."))

    # ── Button / Action words ─────────────────────────────────────
    button_words = {"book now", "buy", "order", "reserve", "submit", "send",
                    "cancel", "ok", "yes", "no", "save", "delete", "edit",
                    "add", "create", "remove", "confirm", "next", "back",
                    "continue", "start", "stop", "retry", "close", "done",
                    "apply", "search", "filter", "sort", "share", "copy",
                    "download", "upload", "sign in", "login", "logout",
                    "sign up", "register", "subscribe", "pay", "checkout"}
    if ev in button_words:
        guesses.append(("Confident",
            f"This is a button or action label — the user clicks it to "
            f"perform the action. Translate as a verb/imperative."))

    # ── Days / duration words ─────────────────────────────────────
    if "day" in kn or "day" in ev or "duration" in kn:
        if ev in ("days", "day", "days at", "night", "nights", "week", "weeks"):
            sigs = sum([1 for s in ["day" in kn, "day" in ev, "duration" in kn]])
            conf = "Confident" if sigs >= 2 else "Likely"
            guesses.append((conf,
                f"Refers to trip duration — how many days/nights the "
                f"traveler stays. Part of a price/duration display."))

    # ── Person / per person ───────────────────────────────────────
    if "person" in kn or "person" in ev:
        if ev in ("person", "per person", "per adult", "per child", "guest",
                   "guests", "traveler", "travelers", "passenger", "passengers"):
            conf = "Confident" if "person" in kn and "person" in ev else "Likely"
            guesses.append((conf,
                f"Refers to a person/traveler in pricing context — "
                f"'per person', not a generic 'human being'."))

    # ── IT / Monitoring context (uptime, servers, networks) ───────
    it_signals = ("monitor" in kn or "status" in kn or "uptime" in kn
                  or "ping" in kn or "cert" in kn or "maintenance" in kn
                  or "monitor" in file_name or "status" in file_name
                  or "uptime" in file_name or "maintenance" in file_name
                  or "monitor" in parent_name or "status" in parent_name
                  or "monitor" in structural_desc.lower()
                  or "status" in structural_desc.lower())
    if it_signals:
        if ev in ("up", "down", "pending", "maintenance", "pause", "paused",
                   "resume", "resumed", "ping", "uptime", "cert exp.",
                   "cert", "monitor", "monitors", "status", "status page"):
            guesses.append(("Confident",
                f"IT monitoring status term. '{ev}' is a server/service state — "
                f"Up=online/healthy, Down=offline/failed, Pending=waiting for result, "
                f"Maintenance=scheduled downtime. "
                f"Translate as a STATUS LABEL, not a verb or direction."))

    # ── Monitoring color indicators ───────────────────────────────
    if ev in ("red", "green", "yellow", "orange", "blue", "gray", "grey"):
        color_map = {"red": "critical/down", "green": "healthy/up",
                     "yellow": "warning/slow", "orange": "degraded",
                     "blue": "info/neutral", "gray": "disabled/inactive",
                     "grey": "disabled/inactive"}
        conf = "Confident" if it_signals else "Likely"
        guesses.append((conf,
            f"Status color indicator. '{ev}' likely means "
            f"'{color_map.get(ev, 'a status')}' in a monitoring dashboard. "
            f"Translate as a color adjective, or keep as-is if the UI uses colors directly."))

    # ── URL / Path / Port ─────────────────────────────────────────
    if kn.lower() in ("url", "port", "path", "host", "keyword", "expected value",
                       "invert keyword", "primary base url", "friendly name"):
        guesses.append(("Confident",
            f"Technical configuration field label. '{ev}' is a settings/input "
            f"field name — translate as a technical UI label."))

    # ── Weak signal: generic single-word in nav context ───────────
    if word_count == 1 and not guesses:
        key_parts = kn.split(".")
        if len(key_parts) >= 2:
            section = key_parts[-2]
            if section in ("navbar", "nav", "menu", "sidebar", "header"):
                guesses.append(("Guess",
                    f"Probably a navigation label. Keep it short (1-2 words) "
                    f"to fit in the nav bar. Confirm meaning with a screenshot."))

    # ── Format output with confidence markers ─────────────────────
    out = []
    for conf, text in guesses:
        if conf == "Confident":
            out.append(text)
        elif conf == "Likely":
            out.append(f"Likely: {text[0].lower()}{text[1:]}")
        else:
            out.append(f"Possibly: {text[0].lower()}{text[1:]}")
    return " ".join(out)


def _extract_jsx_info(site, key, en_by_underscore):
    """Produce a plain-language description of where and how this string
    appears in the UI.  Translators are NOT developers — no code snippets,
    no tag names, no technical jargon.  Just: what is this text, where
    does it appear on the page, and how does it relate to nearby text."""
    call = site.get("call_line", "").strip()
    before = site.get("before", [])
    window = "\n".join(before) + "\n" + call
    parent = _find_parent_element(before, call)
    siblings = _find_sibling_strings(before, call, key, en_by_underscore)

    # ── 1. Detect the USAGE PATTERN ──────────────────────────────────
    #    prop={t(...)}  vs  >{t(...)}<  vs  data-file literal
    prop_name = None
    prop_m = re.search(
        r'(\w[\w-]*)\s*=\s*\{[^}]*?'
        r'(?:\$t|(?<![\w$])t|i18n\.t)\s*\(\s*[\'"]'
        + re.escape(key) + r'[\'"]',
        call)
    if prop_m:
        prop_name = prop_m.group(1)

    is_content = bool(re.search(
        r'>[\s\S]*?\{\s*'
        r'(?:\$t|(?<![\w$])t|i18n\.t)\s*\(\s*[\'"]'
        + re.escape(key) + r'[\'"]',
        window))

    # Data-file literal: the key string appears as a quoted value in an
    # object/array (e.g., title: "navbar.trips" or "navbar.trips" in an
    # array), NOT inside a t() call or JSX prop.
    is_bare_literal = (
        not prop_name and not is_content
        and bool(re.search(r""":\s*['"]""" + re.escape(key) + r"""['"]""", call))
    )

    # ── 2. Build the description ────────────────────────────────────
    return _build_plain_description(
        key, prop_name, is_content, is_bare_literal,
        parent, siblings, call, window, en_by_underscore)


def _infer_data_structure_role(call, window, en_by_underscore, key):
    """For strings found in data objects/arrays (not t() calls), infer the
    likely UI role from the surrounding data structure.  Each return value
    is (description, confidence) where confidence is "confident", "likely",
    or "guess"."""
    var_m = re.search(r'(?:export\s+(?:const|let|var)\s+|const\s+|let\s+|var\s+)'
                      r'(\w*[Dd]ata\w*|\w*[Ll]ist\w*|\w*[Ii]tems?\w*|\w*[Mm]enu\w*)',
                      window)
    var_name = var_m.group(1) if var_m else ""
    all_keys_in_structure = set(re.findall(r"(\w+)\s*:", window))
    vn = var_name.lower()
    kn = key.lower()

    def fmt(conf, text):
        prefixes = {"confident": "", "likely": "Likely: ", "guess": "Possibly: "}
        return prefixes[conf] + text

    # ── Navigation ─────────────────────────────────────────────────
    nav_var = "navbar" in vn or "nav" in vn or "menu" in vn
    nav_key = "nav" in kn
    nav_shape = bool(all_keys_in_structure & {"path", "href", "url", "link", "to"})
    if nav_var or nav_key or nav_shape:
        sigs = sum([nav_var, nav_key, nav_shape])
        conf = "confident" if sigs >= 2 else ("likely" if sigs == 1 else "guess")
        return (fmt(conf,
            "Navigation menu item. Displayed as a clickable link in the "
            "navigation bar or menu. Clicking takes the user to the "
            "corresponding page or section."), conf)

    # ── Pricing / Plans ────────────────────────────────────────────
    plan_var = "plan" in vn or "pric" in vn
    plan_key = "plan" in kn or "pric" in kn
    if plan_var or plan_key:
        sigs = sum([plan_var, plan_key])
        conf = "confident" if sigs >= 2 else "likely"
        return (fmt(conf,
            "Pricing plan detail. Shown on a pricing comparison card. "
            "Translates as a plan name, price label, or feature bullet point."), conf)

    # ── Services / Features ────────────────────────────────────────
    svc_var = "service" in vn or "feature" in vn
    svc_key = "service" in kn
    svc_shape = ("title" in all_keys_in_structure and "text" in all_keys_in_structure
                 and "img" in all_keys_in_structure)
    if svc_var or svc_key or svc_shape:
        sigs = sum([svc_var, svc_key, svc_shape])
        conf = "confident" if sigs >= 2 else ("likely" if sigs == 1 else "guess")
        return (fmt(conf,
            "Service or feature description. Shown in a card or grid layout. "
            "Describes what the service or feature offers to the user."), conf)

    # ── Testimonials / Reviews ─────────────────────────────────────
    test_var = "testimonial" in vn or "review" in vn
    test_key = "testimonial" in kn
    if test_var or test_key:
        sigs = sum([test_var, test_key])
        conf = "confident" if sigs >= 2 else "likely"
        return (fmt(conf,
            "Testimonial or review quote. Shown in a customer feedback section."), conf)

    # ── Footer ─────────────────────────────────────────────────────
    footer_var = "footer" in vn
    footer_key = "footer" in kn
    if footer_var or footer_key:
        sigs = sum([footer_var, footer_key])
        conf = "confident" if sigs >= 2 else "likely"
        has_items = bool(all_keys_in_structure & {"items"})
        if has_items:
            return (fmt(conf,
                "Footer section heading or link. Displayed at the bottom of "
                "the page in the site footer."), conf)
        return (fmt(conf,
            "Footer text. Displayed at the bottom of the page."), conf)

    # ── Weak / generic fallback ────────────────────────────────────
    if "title" in all_keys_in_structure and len(all_keys_in_structure) <= 5:
        return ("Possibly: a label or menu item from a data list. "
                "Confirm meaning and UI placement with a screenshot.", "guess")

    return ("", "")


def _build_plain_description(key, prop_name, is_content, is_bare_literal,
                             parent, siblings, call, window, en_by_underscore):
    """Compose a plain-language UI description from the detected patterns."""

    # ── Data-file / bare literal patterns ─────────────────────────
    if is_bare_literal:
        data_hint, _ = _infer_data_structure_role(call, window, en_by_underscore, key)
        if data_hint:
            return data_hint
        if siblings:
            nearby = siblings[0]
            return (f"Text in a data structure. "
                    f"Appears near \"{nearby}\" in the same group. "
                    f"Confirm exact UI placement with a screenshot.")
        return ("Text in a data structure. "
                "Cannot determine the exact UI placement — "
                "confirm with a screenshot.")

    # ── Resolve sibling descriptions ──────────────────────────────
    sibling_desc = ""
    if siblings and prop_name:
        # Describe the relationship based on prop roles
        role_map = {
            "title": ("heading", "below the heading"),
            "subtitle": ("subtitle", "above the subtitle"),
            "text": ("body text", "alongside"),
            "description": ("description", "together with"),
            "label": ("label", "next to the label"),
            "placeholder": ("placeholder", "inside"),
        }
        for sib in siblings:
            # sib is like 'title="A collection of our services"'
            for role_key, (_, rel) in role_map.items():
                if sib.startswith(f'{role_key}="'):
                    val = sib[len(role_key)+2:-1]
                    sibling_desc = f" Displayed {rel} \"{val}\" on the same component."
                    break
            if sibling_desc:
                break
        if not sibling_desc:
            sibling_desc = f" On the same component: {', '.join(siblings)}."

    # ── Prop-based patterns ───────────────────────────────────────
    # Only include the parent component if it adds information beyond what
    # the prop name already tells the translator.
    parent_desc = _humanize_component(parent) if parent else ""
    # Don't repeat: "section heading of the section heading"
    if parent_desc in ("section heading", "body text", "button", "link", "input field"):
        parent_desc = ""
    parent_hint = f" of the {parent_desc}" if parent_desc else ""

    if prop_name == "title":
        base = f"Section heading / title{parent_hint}"
        return base + "." + sibling_desc

    if prop_name == "subtitle":
        base = f"Section subtitle{parent_hint}"
        return base + "." + sibling_desc

    if prop_name == "text":
        if any("title" in s for s in (siblings or [])):
            base = f"Body text / subtitle displayed below the section heading{parent_hint}"
        else:
            base = f"Body text{parent_hint}"
        return base + "." + sibling_desc

    if prop_name == "description":
        return f"Supplementary description text{parent_hint}." + sibling_desc

    if prop_name == "label":
        return f"UI label{parent_hint}." + sibling_desc

    if prop_name == "placeholder":
        return (f"Placeholder text shown inside an empty input field{parent_hint}. "
                f"The text disappears when the user starts typing."
                + sibling_desc)

    if prop_name == "button":
        return f"Button label{parent_hint}." + sibling_desc

    if prop_name:
        return f"Value of the '{prop_name}' property{parent_hint}." + sibling_desc

    # ── Content-based patterns (text between tags) ─────────────────
    if is_content:
        if parent and parent.lower() in ("h1",):
            return "Main page heading. The largest, most prominent heading on the page." + sibling_desc
        if parent and parent.lower() in ("h2", "h3", "h4", "h5", "h6"):
            return f"Sub-heading of the {_humanize_component(parent)}." + sibling_desc
        if parent and parent.lower() == "button":
            return "Text displayed on a clickable button." + sibling_desc
        if parent and parent.lower() == "a":
            return "Clickable link text." + sibling_desc
        if parent and parent.lower() == "label":
            return "Form field label." + sibling_desc

        # Detect price/unit pattern: "${price} / {t(...)}"
        if re.search(r'\$\{.*\}\s*/\s*\{?\s*t\s*\(', window):
            en_val = _safe_en(key, en_by_underscore)
            return (f"Unit label displayed after a price (e.g. '$850 / {en_val}'). "
                    f"Translate as a pricing unit, not as a standalone word.")

        # Detect interpolation in content: "{t(...)}" with {{...}} nearby
        if re.search(r'\{\{', window) or re.search(r'name1|name2', window):
            return (f"Body text with placeholders (like a name or year). "
                    f"Keep the {{placeholder}} syntax unchanged — only translate the surrounding text."
                    + sibling_desc)

        base = "Body text / paragraph text"
        if parent and parent.lower() not in ("p", "span", "div"):
            base += f" in the {_humanize_component(parent)}"
        return base + "." + sibling_desc

    # ── Fallback ──────────────────────────────────────────────────
    return ""


def _humanize_component(name):
    """Turn a component/element name into human-readable form.

    e.g. 'SectionTitle' -> 'section title', 'PlanCard' -> 'pricing card',
    'h1' -> 'page heading', 'p' -> 'body text', 'Footer' -> 'footer'
    """
    if not name:
        return "page"
    COMPONENT_NAMES = {
        "SectionTitle": "section heading",
        "PlanCard": "pricing plan card",
        "ServiceCard": "service card",
        "SliderCard": "destination card",
        "Hero": "hero / banner",
        "Navbar": "navigation bar",
        "NavMenu": "navigation menu",
        "Footer": "footer",
        "Footer": "footer",
        "Plans": "pricing plans",
        "Services": "services",
        "Trips": "trips / destinations",
        "Sidebar": "sidebar",
        "LanguageSelector": "language selector",
        "Logo": "logo",
        "Home": "home page",
        "h1": "main heading",
        "h2": "sub-heading",
        "h3": "sub-heading",
        "h4": "sub-heading",
        "button": "button",
        "p": "body text",
        "span": "inline text",
        "div": "page section",
        "a": "link",
        "img": "image",
        "input": "input field",
    }
    return COMPONENT_NAMES.get(name, name.replace("_", " ").replace("-", " "))


def _find_parent_element(before_lines, call_line):
    """Find the nearest JSX/HTML opening tag before the call line.

    Scans backwards through preceding lines and also the call line itself
    for self-closing / closing tags."""
    # Check call_line for a closing tag like </p>
    close_m = re.search(r'</(\w[\w.-]*)>', call_line)
    if close_m:
        return close_m.group(1)
    # Check call_line for a self-closing tag or opening tag
    tag_m = re.search(r'<(\w[\w.-]*)\b[^/>]*>', call_line)
    if tag_m:
        return tag_m.group(1)
    # Scan backwards
    candidates = []
    for line in reversed(before_lines):
        for m in re.finditer(r'<(\w[\w.-]*)\b[^/>]*>?', line):
            candidates.append(m.group(1))
            if len(candidates) >= 3:
                break
        if len(candidates) >= 3:
            break
    return candidates[0] if candidates else None


def _find_sibling_strings(before_lines, call_line, own_key, en_by_underscore):
    """Find other i18n keys used on the SAME JSX element as this one.

    Scans the call line and immediately adjacent lines (same element
    often spans 2-3 lines) for sibling t() / $t() calls, and resolves
    them to their English values.  Returns a list of "prop: 'English'" or
    "'English'" strings (max 5)."""
    # Build a search window: the call line plus up to 3 lines before.
    window_lines = before_lines[-3:] + [call_line] if before_lines else [call_line]
    window = "\n".join(window_lines)

    # Find the element boundaries: from the nearest opening <Tag to the
    # nearest /> or > that closes this element.
    all_calls = re.findall(
        r'(?:(\w[\w-]*)\s*=\s*\{[^}]*?)?'   # optional prop name
        r'(?:\$t|(?<![\w$])t|i18n\.t)\s*\(\s*[\'"]'
        r'([\w.\-]+)'                         # the key
        r'[\'"]',
        window)
    # all_calls is a list of (prop_name_or_None, key) tuples.
    seen = set()
    out = []
    for prop, sk in all_calls:
        if sk == own_key or sk in seen:
            continue
        seen.add(sk)
        en_val = None
        if en_by_underscore:
            en_val = (en_by_underscore.get(sk)
                      or en_by_underscore.get(sk.replace(".", "_")))
        label = en_val if en_val else sk
        if prop:
            out.append(f'{prop}="{label}"')
        else:
            out.append(f'"{label}"')
        if len(out) >= 5:
            break
    return out


def _classify_usage(call, window, parent):
    """Classify how the string is used: heading, button, label, etc."""
    # Prop-based classification (most reliable)
    prop_m = re.search(r'(\w[\w-]*)\s*=\s*\{[^}]*?t\s*\(\s*[\'"]', call)
    if prop_m:
        prop = prop_m.group(1).lower()
        PROP_ROLES = {
            "title":    "heading / title text",
            "header":   "header text",
            "subtitle": "subtitle text",
            "text":     "body text / subtitle",
            "description": "description / supplementary text",
            "label":    "UI label",
            "placeholder": "input placeholder (shown when empty)",
            "button":   "text on a button",
            "tooltip":  "tooltip / hover text",
            "aria-label": "screen-reader accessibility label",
            "alt":      "image alt text (screen-reader)",
            "hint":     "hint / helper text",
            "message":  "message shown to the user",
        }
        return PROP_ROLES.get(prop, f"'{prop}' property value")

    # Element-based classification
    if parent:
        p = parent.lower()
        if p in ("h1", "h2", "h3", "h4", "h5", "h6"):
            return "heading text"
        if p in ("button",):
            return "button text"
        if p in ("label",):
            return "label text"
        if p in ("a", "link"):
            return "link text"
        if p in ("p", "span", "div", "li", "td", "th"):
            return "inline / body text"

    return "text content"


def make_description(key, sites, en_by_underscore=None, file_cache=None) -> str:
    if not sites:
        return ("Not found in scanned source files. May be in files not "
                "provided or a dynamically constructed key. Screenshot recommended.")
    site = sites[0]
    ctx = "\n".join(site["before"]) + "\n" + site["call_line"]
    call = site["call_line"]
    parts = []

    if "toast.success" in call:
        pair = _toast_pair_nearby(site, "error", en_by_underscore)
        if pair:
            parts.append(
                f'Success notification (toast.success). Paired in the same function '
                f'with the failure case "{pair}" (toast.error) — translate the two '
                f'as an opposite pair: this one CONFIRMS success, that one REPORTS '
                f'failure. Do not give this one error-sounding wording.')
        else:
            parts.append("Success notification (toast.success). Confirms an action "
                         "succeeded — use positive, completed wording.")
    elif "toast.error" in call:
        pair = _toast_pair_nearby(site, "success", en_by_underscore)
        if pair:
            parts.append(
                f'Error notification (toast.error). Paired in the same function with '
                f'the success case "{pair}" (toast.success) — this one REPORTS a '
                f'failure; use error/warning wording.')
        else:
            parts.append("Error notification (toast.error) shown on failure.")
    elif re.search(r"catch\s*[\(\{]", ctx):
        parts.append("Error message surfaced inside a catch block.")
    elif re.search(r"confirm|Alert\.alert", ctx, re.I):
        parts.append("Appears inside a confirmation dialog.")
    elif re.search(r"placeholder|label|aria", ctx, re.I):
        parts.append("UI label or placeholder text.")
    elif context_type(sites) == "visual":
        parts.append("Item in a static list/menu; visual position matters.")

    # Dart/enum signal: the call sits in a `switch`/`=>` arm keyed on an enum
    # member, e.g. `CalculationType.Min => LocaleKeys.grid_..._min.tr()`.
    enum_arm = re.search(r"([A-Z][A-Za-z0-9]+)\.([A-Za-z0-9]+)\s*=>", call)
    if not enum_arm:
        for line in reversed(site["before"][-4:]):
            enum_arm = re.search(r"([A-Z][A-Za-z0-9]+)\.([A-Za-z0-9]+)\s*=>", line)
            if enum_arm:
                break
    if enum_arm:
        enum_name, member = enum_arm.group(1), enum_arm.group(2)
        # Try to list the SIBLING members (and their English values) by scanning
        # the whole file for other `EnumName.X => LocaleKeys.y.tr()` arms. Seeing
        # the siblings is what lets a translator tell 'Min' (minimum, next to Max/
        # Sum/Average) apart from 'minute'.
        siblings = _enum_siblings(enum_name, member, site["file"],
                                  en_by_underscore, file_cache)
        if siblings:
            sib_str = ", ".join(siblings)
            parts.append(
                f"One option in the {enum_name} set. Sibling options: {sib_str}. "
                f"Translate '{_safe_en(key, en_by_underscore)}' consistently with these.")
        else:
            parts.append(
                f"Maps to enum member {enum_name}.{member} — one option in a set; "
                f"translate consistently with its sibling members.")

    # Concatenation/suffix signal: the call is used as a suffix/prefix appended
    # to another string, e.g. `suffix: ' (${LocaleKeys.x.tr()})'`.
    suffix_m = re.search(r"(suffix|prefix)\s*:\s*(['\"])(.*?)\2", ctx)
    key_u = key.replace(".", "_")
    if suffix_m:
        role = suffix_m.group(1)
        template = suffix_m.group(3)
        en_val = _safe_en(key, en_by_underscore)
        example = template_to_example(template, en_val).strip()
        parts.append(
            f'Concatenated as a {role} onto another string, producing e.g. '
            f'"<name> {example}". This is a NOUN label appended to a name, '
            f'not an action verb.')
    elif re.search(r"['\"][^'\"]*\$\{[^}]*" + re.escape(key_u), ctx):
        parts.append(
            "Concatenated into another string (interpolation). Likely a noun "
            "label, not an action verb.")

    # ── Structural context from the call line itself ──────────────────
    # Parse the call line and immediate surroundings to extract facts the
    # translator cares about: which HTML/JSX element this string appears in,
    # what prop or attribute it fills, whether it's a button, heading, label,
    # etc.  We only report structural facts derivable from the call site —
    # no guessing about enclosing functions or if-conditions (those heuristics
    # were removed because they often latched onto unrelated code and produced
    # misleading noise).
    jsx_info = _extract_jsx_info(site, key, en_by_underscore)
    if jsx_info:
        parts.append(jsx_info)

    # ── Semantic disambiguation for short/ambiguous strings ────────────
    en_val = _safe_en(key, en_by_underscore)
    parent = _find_parent_element(
        site.get("before", []), site.get("call_line", ""))
    siblings = _find_sibling_strings(
        site.get("before", []), site.get("call_line", ""), key,
        en_by_underscore)
    ambiguity = _disambiguate(key, en_val, jsx_info, siblings, parent, site)
    if ambiguity:
        parts.append(ambiguity)

    # Fallback: at minimum, name the file/component the string lives in.
    component = Path(site["file"]).stem
    parts.append(f"Found in {component}.")

    if len(sites) > 1:
        others = list({Path(s["file"]).stem for s in sites[1:3]})
        others = [o for o in others if o != component]
        if others:
            parts.append(f"Also used in: {', '.join(others)}.")

    return " ".join(parts)


def analyze(i18n_path: Path, src_root: Path, loose: bool = False,
            exclude_dead: bool = False):
    """Returns (entries, profile). profile summarises the wrapper conventions
    this project uses, learned from the actual matches."""
    with open(i18n_path, encoding="utf-8") as f:
        en = flatten(json.load(f))
    index, dynamic_prefixes = build_call_index(src_root, set(en.keys()), loose=loose)

    en_by_underscore = {}
    for k, v in en.items():
        en_by_underscore[k] = v
        en_by_underscore[k.replace(".", "_")] = v
    file_cache = {}

    # Learn the project's conventions from all matched sites.
    from collections import Counter
    profile = Counter()
    for sites in index.values():
        for s in sites:
            profile[s.get("wrapper") or "bare / unknown"] += 1

    def is_dynamic(key):
        """True if this key likely matches a runtime-built (template) key — i.e.
        it starts with a static prefix we saw in a `t(`...${...}`)` call. Such
        keys are probably still in use; they must NOT be treated as dead."""
        for p in dynamic_prefixes:
            # prefixes may be dotted ("error.") or spaced ("pushoversounds ")
            if key.startswith(p) or key.replace(".", " ").startswith(p) \
               or key.replace("_", " ").startswith(p):
                return True
        return False

    entries = []
    for key, en_val in en.items():
        sites = index.get(key, [])
        sites = sorted(sites, key=lambda s: not s.get("trusted", False))
        ctype = context_type(sites)

        # Three-state classification for keys with no direct call site:
        #   - dynamic_key_unresolvable : matches a template-key prefix → keep
        #   - dead                     : genuinely unreferenced → safe to drop
        dynamic = (not sites) and is_dynamic(key)

        if exclude_dead and not sites and not dynamic:
            continue  # only TRUE dead keys are dropped, never dynamic ones

        flags = detect_flags(sites)
        if not sites:
            if dynamic:
                flags.insert(0, "dynamic_key_unresolvable")
            else:
                flags.insert(0, "not_found_in_source")
                flags.insert(1, "dead_key")
        # Found only outside a recognised wrapper → lower-confidence context.
        if sites and not any(s.get("trusted") for s in sites):
            flags.append("context_unverified")
        loc = None
        if sites:
            rel = sites[0]["file"]
            try:
                rel = str(Path(sites[0]["file"]).relative_to(src_root.parent))
            except ValueError:
                pass
            loc = f"{rel}:{sites[0]['line']}"
        if not sites and dynamic:
            desc = ("Key built dynamically at runtime (e.g. t(`prefix ${var}`)). "
                    "Still in use — the tool cannot resolve the full key from "
                    "static code. Translate normally; do not treat as obsolete.")
        else:
            desc = make_description(key, sites, en_by_underscore, file_cache)
        entries.append({
            "key": key, "en": en_val,
            "description": desc,
            "context_type": ctype, "flags": flags,
            "source_location": loc,
        })
    return entries, profile


# ── Emitters ────────────────────────────────────────────────────────────

def emit_json(entries, target_lang):
    code = sum(1 for e in entries if e["context_type"] == "code")
    vis  = sum(1 for e in entries if e["context_type"] == "visual")
    unk  = sum(1 for e in entries if e["context_type"] == "unknown")
    return json.dumps({
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "target_language": target_lang,
        "summary": {"total_keys": len(entries), "context_type_code": code,
                    "context_type_visual": vis, "context_type_unknown": unk,
                    "flagged": sum(1 for e in entries if e["flags"])},
        "strings": entries,
    }, ensure_ascii=False, indent=2)


def emit_xliff(entries, target_lang):
    now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    L = ['<?xml version="1.0" encoding="UTF-8"?>',
         '<xliff version="1.2" xmlns="urn:oasis:names:tc:xliff:document:1.2">',
         f'  <file original="en.json" source-language="en-US" '
         f'target-language="{target_lang}" datatype="plaintext" date="{now}">',
         '    <header><tool tool-id="i18n-context-extractor" '
         'tool-name="i18n-context-extractor" tool-version="1.0"/></header>',
         '    <body>']
    for e in entries:
        note = escape(e["description"])
        if e["flags"]:
            note += f' | Flags: {escape(", ".join(e["flags"]))}'
        if e["source_location"]:
            note += f' | {escape(e["source_location"])}'
        # The en value can be a string or a list (e.g. features array).
        en_val = e["en"]
        if isinstance(en_val, list):
            en_val = " | ".join(str(v) for v in en_val)
        L += [f'      <trans-unit id="{escape(e["key"])}" '
              f'resname="{escape(e["key"])}" xml:space="preserve">',
              f'        <source>{escape(str(en_val))}</source>',
              f'        <target state="needs-translation"></target>',
              f'        <note from="developer" annotates="source" priority="2">{note}</note>',
              f'      </trans-unit>']
    L += ['    </body>', '  </file>', '</xliff>']
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser(description="Extract code context into a translation file.")
    ap.add_argument("--i18n", required=True,
                    help="LOCAL path to the source i18n file (e.g. ./locales/en.json)")
    ap.add_argument("--src", required=True,
                    help="LOCAL path to the source code root directory (e.g. ./src)")
    # --tool is the friendly selector.
    #   trados -> context JSON, consumed by inject_comments.py AFTER Trados
    #             generates the real sdlxliff (Trados sdlxliff cannot be hand-built).
    #   other  -> standard XLIFF 1.2 with <note> (Crowdin/Phrase/Lokalise/memoQ).
    #   internal -> the same context JSON, for review without a CAT tool.
    ap.add_argument("--tool", choices=["trados", "other", "internal"],
                    default="trados",
                    help="Target CAT tool: 'trados' -> context JSON for inject_comments.py; "
                         "'other' -> xliff (standard <note>); "
                         "'internal' -> context JSON for review")
    # --format still works for advanced users; if given, it overrides --tool.
    ap.add_argument("--format", choices=["xliff", "json"],
                    default=None,
                    help="Explicit output format. Overrides --tool if set.")
    ap.add_argument("--target-lang", default="zh-CN")
    ap.add_argument("--loose", action="store_true",
                    help="(Deprecated — find-by-literal is now always on. Kept for "
                         "backward compatibility; has no additional effect.)")
    ap.add_argument("--exclude-dead", action="store_true",
                    help="Omit keys that are never referenced in source (dead keys) "
                         "from the output — no point translating unused strings.")
    ap.add_argument("-o", "--output", required=True)
    args = ap.parse_args()

    # Resolve format from --tool unless --format explicitly overrides it.
    # NOTE: 'trados' produces a context JSON, NOT an sdlxliff. A valid Trados
    # sdlxliff embeds a base64 ZIP of the source plus proprietary structures and
    # must be generated by Trados itself; we inject comments into that file
    # afterwards with inject_comments.py.
    tool_to_format = {"trados": "json", "other": "xliff", "internal": "json"}
    fmt = args.format or tool_to_format[args.tool]

    entries, profile = analyze(Path(args.i18n), Path(args.src),
                               exclude_dead=args.exclude_dead)

    emitters = {"json": emit_json, "xliff": emit_xliff}
    content = emitters[fmt](entries, args.target_lang)
    Path(args.output).write_text(content, encoding="utf-8")

    code = sum(1 for e in entries if e["context_type"] == "code")
    unk  = sum(1 for e in entries if e["context_type"] == "unknown")
    unverified = sum(1 for e in entries if "context_unverified" in e["flags"])
    print(f"Wrote {args.output} ({fmt}, for: {args.tool})")
    print(f"  Total keys : {len(entries)}")
    print(f"  With code context : {code} ({code*100//len(entries) if entries else 0}%)")
    print(f"  Not found in source : {unk} ({unk*100//len(entries) if entries else 0}%)")
    if unverified:
        print(f"  Context unverified (found outside a known wrapper) : {unverified}")
    if profile:
        print("  i18n call conventions learned from this project:")
        for name, cnt in profile.most_common():
            print(f"    {cnt:6}  {name}")
    if args.tool == "trados":
        print(f"  NEXT: import the source en.json into Trados to generate the sdlxliff,")
        print(f"        then run inject_comments.py to add these comments into it.")
    if unk > len(entries) * 0.2:
        print(f"  WARNING: >20% of keys not found. Add more source directories "
              f"to --src for better coverage before handing off.")


if __name__ == "__main__":
    main()
