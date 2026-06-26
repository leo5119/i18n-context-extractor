# React + i18next patterns

## Translation calls detected
t('key') · t('ns:key') · i18n.t('key') · <Trans i18nKey="key">

## Wrapping context that sets meaning
toast.success(t('key'))  → flag toast_success
toast.error(t('key'))    → flag toast_error
enqueueSnackbar(t('key'), { variant: 'success' }) → toast_success
catch (e) { setError(t('key')) } → error_handler

## Namespaces
Keys like `common:save` may live in separate JSON files. Provide all
namespace files, or note which file each namespace maps to.

## Dynamic keys (cannot fully resolve)
t(`error.${code}`) — flagged; describe all literal branches when both
sides of a ternary are static: t(cond ? 'a' : 'b').
