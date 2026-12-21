#!/usr/bin/env bash
# Run with the previous SDK wheel. Use only wheels you trust.
set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1
unset OPENAI_API_KEY PYTHONOPTIMIZE VIRTUAL_ENV PYTHONPATH
export PIP_DISABLE_PIP_VERSION_CHECK=1
wheels=$(cd "${1:?Pass the wheel directory}" && pwd)
old=${2:?Pass a path to the original 0.28.0 or first preview SDK wheel}
test -f "$old"
here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

# Recreate the off-by-one bug from ../verify.sh for this private SDK.
old_turn="$work/turn"
mkdir -p "$old_turn/src/demo_turn"
sed -e 's/version = "1.0.1"/version = "1.0.0+plugins.d.2"/' \
    -e 's/openai-agents>=0.28,<0.29/openai-agents==0.28.0+plugins.d.2/' \
    "$here/../turn/pyproject.toml" > "$old_turn/pyproject.toml"
sed 's/ctx.turn != turn:/ctx.turn != turn - 1:/' \
    "$here/../turn/src/demo_turn/__init__.py" > "$old_turn/src/demo_turn/__init__.py"
uv build --wheel "$old_turn" --out-dir "$work/previous"

for tool in pip uv; do
    app="$work/$tool"
    uv venv --no-project --seed "$app"
    py="$app/bin/python"
    uv pip install --python "$py" "$old" "$wheels"/demo_lookup-*.whl
    if [[ "$tool" = pip ]]; then
        install=("$py" -I -m pip install --no-index)
        remove=("$py" -I -m pip uninstall -y)
    else
        install=(uv pip install --python "$py" --no-index)
        remove=(uv pip uninstall --python "$py")
    fi
    snapshot() { "$py" -I -m pip list --format=freeze | sort; }
    snapshot > "$app/original"
    for wheel in "$wheels"/{demo_redact,demo_turn,openai_agents_read_cache,example_agents_handoff_limit}-*.whl; do
        if "${install[@]}" "$wheel" >"$app/error" 2>&1; then
            echo "Unexpected success with incompatible SDK: $wheel" >&2
            exit 1
        fi
        grep -Fq '0.28.0+plugins.d.2' "$app/error" || { cat "$app/error" >&2; exit 1; }
        echo "$tool rejected ${wheel##*/} without the matching SDK"
    done
    snapshot > "$app/check"
    cmp "$app/original" "$app/check"
    "${install[@]}" --find-links "$wheels" demo-redact
    "$py" -I -m pip check
    "$py" -I "$here/responses_probe.py"
    snapshot > "$app/before"
    "${install[@]}" "$work"/previous/demo_turn-*.whl
    "$py" -IB - "$here/../turn/test_turn.py" <<'PYTHON'
import asyncio
import runpy
import sys

probe = runpy.run_path(sys.argv[1])["turn_probe"]
assert asyncio.run(probe()) == ["Second", None]
PYTHON
    snapshot > "$app/broken"
    grep -Fxq 'demo-turn==1.0.0+plugins.d.2' "$app/broken"
    grep -v '^demo-turn==' "$app/broken" | cmp - "$app/before"
    "${install[@]}" --find-links "$wheels" 'demo-turn==1.0.1+plugins.d.2'
    "$py" -IB -m unittest discover -s "$here/../turn" -p test_turn.py -v
    snapshot > "$app/fixed"
    grep -Fxq 'demo-turn==1.0.1+plugins.d.2' "$app/fixed"
    grep -v '^demo-turn==' "$app/fixed" | cmp - "$app/before"
    "${remove[@]}" demo-turn
    snapshot > "$app/after"
    cmp "$app/before" "$app/after"
    "$py" -I -m pip check
    echo "$tool installed the matching SDK, ran the redactor, upgraded and removed the turn plugin"
done
