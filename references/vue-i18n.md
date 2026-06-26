# Vue + vue-i18n patterns

## Translation calls detected
{{ $t('key') }} in templates · t('key') in <script setup> · this.$t('key')

## Context inside SFCs
Check the component's emits/props and surrounding v-if for meaning.
toast.success(t('key')) / toast.error(t('key')) from composables/toast.ts
determine semantic direction.

## Hoppscotch-style repos
Flat keys in locales/*.json. Most usages live in src/components/ and
src/composables/. Also scan src/helpers/ and src/platform/ for full
coverage — missing these is the usual cause of high "unknown" counts.
