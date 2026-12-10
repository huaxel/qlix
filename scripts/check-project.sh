#!/usr/bin/env bash
# Verify the project and build the release artifact pair in one place.
# CI, the publish build job and the local release checklist all call this script,
# so the check set and its order stay identical everywhere.
set -euo pipefail

usage() {
    printf 'Usage: %s OUTPUT_DIR\n' "$0" >&2
    printf 'OUTPUT_DIR must be an existing, empty directory that receives the one\n' >&2
    printf 'built wheel and sdist, for example one made with mktemp -d.\n' >&2
}

if [[ $# != 1 || -z $1 ]]; then
    usage
    exit 2
fi

# An exported CDPATH would let a bare relative cd resolve somewhere else and
# would print the resolved directory to stdout, which corrupts the captured
# path, so both resolutions disable it.
root=$(unset CDPATH; cd -- "$(dirname -- "$0")/.." && pwd -P)

# Resolve the caller's path before changing to the repository root, so a
# relative OUTPUT_DIR keeps meaning what it meant in the caller's directory.
parent=$(unset CDPATH; cd -- "$(dirname -- "$1")" 2>/dev/null && pwd -P) || {
    printf 'Output directory does not exist: %s\n' "$1" >&2
    exit 2
}
out="$parent/$(basename -- "$1")"
if [[ ! -d $out ]]; then
    printf 'Output path is not a directory: %s\n' "$1" >&2
    exit 2
fi

# Dotfiles count as contents: a leftover .DS_Store or .gitkeep is not an
# artifact pair, and this script never deletes or reuses what it finds.
shopt -s nullglob dotglob
existing=("$out"/*)
shopt -u nullglob dotglob
if (( ${#existing[@]} != 0 )); then
    printf 'Output directory is not empty: %s\n' "$1" >&2
    printf 'Leave the existing files alone and choose a fresh directory, such as mktemp -d.\n' >&2
    exit 2
fi

export UV_PYTHON=${UV_PYTHON:-3.12}
cd -- "$root"

# The loopback mutual TLS tests mint certificates with openssl and skip without
# it. Those tests cover every direct PEM writer, so a pass here must include them.
if ! command -v openssl >/dev/null; then
    printf 'openssl is required: without it the mutual TLS tests are skipped.\n' >&2
    printf 'Put an openssl binary on PATH and run this script again.\n' >&2
    exit 1
fi

# Select the suites explicitly so a renamed or missing pattern fails here
# instead of silently reducing coverage.
shopt -s nullglob
node_suites=(tests/*.test.mjs)
shopt -u nullglob
if (( ${#node_suites[@]} == 0 )); then
    printf 'No Node test suites matched tests/*.test.mjs\n' >&2
    exit 1
fi

uv sync --locked --extra browser --extra direct
uv run --locked --extra browser --extra direct ruff check src tests
uv run --locked --extra browser --extra direct ruff format --check src tests
uv run --locked --extra browser --extra direct mypy src
uv run --locked --extra browser --extra direct pytest -q
node --test "${node_suites[@]}"
# uv writes a .gitignore into the output directory unless told otherwise, which
# would be a third entry here and travel inside the uploaded artifact.
uv build --out-dir "$out" --no-create-gitignore

shopt -s nullglob dotglob
entries=("$out"/*)
shopt -u nullglob dotglob
wheels=()
sdists=()
if (( ${#entries[@]} == 0 )); then
    printf 'The build left no artifacts in %s\n' "$out" >&2
    exit 1
fi
for entry in "${entries[@]}"; do
    if [[ -L $entry || ! -f $entry ]]; then
        printf 'Unexpected build output: %s\n' "$entry" >&2
        exit 1
    fi
    case $entry in
        *.whl) wheels+=("$entry") ;;
        *.tar.gz) sdists+=("$entry") ;;
        *)
            printf 'Unexpected build output: %s\n' "$entry" >&2
            exit 1
            ;;
    esac
done
if (( ${#wheels[@]} != 1 || ${#sdists[@]} != 1 )); then
    printf 'Expected exactly one wheel and one sdist in %s, found %d and %d\n' \
        "$out" "${#wheels[@]}" "${#sdists[@]}" >&2
    exit 1
fi

wheel=${wheels[0]}
sdist=${sdists[0]}
uv run --locked twine check --strict "$wheel" "$sdist"
bash scripts/check-wheel-skill.sh "$wheel"

printf 'Artifacts: %s\n' "$out"
printf '  %s\n  %s\n' "$wheel" "$sdist"
