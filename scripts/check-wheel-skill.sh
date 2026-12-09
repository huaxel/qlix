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
root=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
# Resolve dependencies to the locked versions. This needs the package index
# unless UV_OFFLINE=1 and the local uv cache already holds index metadata.
uv export --project "$root" --frozen --no-dev --no-emit-project --no-hashes \
    --extra browser --extra direct -o "$smoke/constraints.txt" > /dev/null
uv venv "$smoke/venv"
uv pip install --python "$smoke/venv/bin/python" -c "$smoke/constraints.txt" "$wheel"
cd -- "$smoke"
unset PYTHONPATH PYTHONHOME  # Import the wheel, not an editable checkout from the environment.
HOME="$smoke/empty-home" XDG_CONFIG_HOME="$smoke/empty-config" \
    QLIX_RUNTIME_DIR="$smoke/empty-runtime" "$smoke/venv/bin/qlix" skill > guide.md
cmp guide.md "$expected"
cp -- "$root/examples/synthetic-smoke.yaml" sheets.yaml
HOME="$smoke/empty-home" XDG_CONFIG_HOME="$smoke/empty-config" \
    QLIX_RUNTIME_DIR="$smoke/empty-runtime" QLIX_FUNCTIONS= QLIX_POLICY_FILE= \
    "$smoke/venv/bin/python" "$root/scripts/check-wheel-authoring.py" "$smoke/venv/bin/qlix"
(
    export HOME="$smoke/empty-home" XDG_CONFIG_HOME="$smoke/empty-config"
    export QLIX_RUNTIME_DIR="$smoke/empty-runtime" QLIX_POLICY_FILE=
    "$smoke/venv/bin/qlix" init starter > init.json
    cd -- starter
    "$smoke/venv/bin/qlix" app check > ../starter-check.json
)
test ! -e "$smoke/empty-home"
test ! -e "$smoke/empty-config"
test ! -e "$smoke/empty-runtime"
