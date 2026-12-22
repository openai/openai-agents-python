#!/usr/bin/env bash
# Check each example as a buyer who installs it on its own.
set -euo pipefail

trial=$(mktemp -d)
trap 'rm -rf -- "$trial"' EXIT

build_wheel() {
    uv build "$1" --out-dir "$2" --require-hashes \
        --build-constraints .github/release-build-requirements.txt
}

build_wheel . "$trial/sdk"
uv export --frozen --no-default-groups --no-emit-project > "$trial/runtime.txt"

check_installed_example() {
    local project=$1 module=$2
    local target="$trial/$project"
    local python="$target/app/bin/python"

    build_wheel "examples/plugins/$project" "$target"
    uv venv "$target/app"
    uv pip sync --python "$python" --only-binary :all: --require-hashes "$trial/runtime.txt"
    uv pip install --python "$python" --no-index "$trial"/sdk/*.whl "$target"/*.whl
    uv pip check --python "$python"
    (cd "$target" && "$python" -I -m "$module")
}

check_installed_example receipt_style receipt_style
check_installed_example turn_note example_turn_note
check_installed_example finance_review finance_review
check_installed_example tool_cache agents_tool_cache
"$trial/tool_cache/app/bin/python" -I examples/plugins/tool_cache/tests/parcel_collection.py
check_installed_example private_reply private_reply
