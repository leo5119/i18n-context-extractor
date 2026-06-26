# Swift + Xcode String Catalog patterns

## Translation calls detected
Text("key") · String(localized: "key") · NSLocalizedString("key", comment:)

## Context signals
Alert(...) primaryButton: .destructive(...) → destructive_action
Button(role: .destructive) → destructive_action
.navigationTitle("key") → screen title in nav bar

## Existing comments
If the .xcstrings already has Xcode 26 auto-generated comments, note them
and supplement where empty rather than overwriting.
