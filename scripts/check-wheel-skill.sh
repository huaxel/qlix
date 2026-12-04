#!/usr/bin/env bash
# Verify the built wheel rather than importing the source checkout.
set -euo pipefail

if [[ $# != 1 || ! -f $1 || $1 != *.whl ]]; then
    printf 'Usage: %s QLIX_WHEEL\n' "$0" >&2
    exit 2
fi

expected=$(cd -- "$(dirname -- "$0")/.." && pwd -P)/src/qlix/SKILL.md
wheel=$(cd -- "$(dirname -- "$1")" && pwd -P)/$(basename -- "$1")
umask 077
smoke=$(mktemp -d)
uv venv --offline "$smoke/venv"
uv pip install --offline --python "$smoke/venv/bin/python" "$wheel"
cd -- "$smoke"
HOME="$smoke/empty-home" XDG_CONFIG_HOME="$smoke/empty-config" \
    QLIX_RUNTIME_DIR="$smoke/empty-runtime" "$smoke/venv/bin/qlix" skill > guide.md
cmp guide.md "$expected"
test ! -e "$smoke/empty-home"
test ! -e "$smoke/empty-config"
test ! -e "$smoke/empty-runtime"
