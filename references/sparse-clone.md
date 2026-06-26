# Sparse-clone recipe for GitHub repos

When given a repo URL, fetch only locale + source dirs to keep it small:

    git clone --depth 1 --filter=blob:none --sparse <repo-url> repo
    cd repo
    git sparse-checkout set \
        <path/to/locales> \
        <path/to/src/components> \
        <path/to/src/composables> \
        <path/to/src/helpers> \
        <path/to/src/platform>
    git checkout

Include every directory that calls the translation function. Omitting a
source dir shows up as a high "not found in source" count — widen the
sparse set and re-run rather than shipping a low-coverage file.
