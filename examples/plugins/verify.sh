#!/usr/bin/env bash
# Run from a checkout with Plugin.filter_assistant_text. Nothing is uploaded.
set -eu
unset OPENAI_API_KEY PYTHONOPTIMIZE
src=$(cd "$(dirname "$0")" && pwd)
if [[ ! -f "$src/../../src/agents/plugins.py" ]]; then
    echo "Apply the Python plugin runtime change (API 1) before running this example." >&2
    exit 1
fi
out=${1:-"$src/../../.tmp/plugin-wheels"}
mkdir -p "$out"
out=$(cd "$out" && pwd)
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
wheels="$scratch/wheels"
mkdir -p "$wheels"
uv build --wheel --out-dir "$wheels" "$src/../.."
for project in cache lookup turn redact; do
    uv build --wheel --out-dir "$wheels" "$src/$project"
done

# Reconstruct the reported off-by-one bug in a temporary release fixture.
cp -R "$src/turn" "$scratch/old"
sed 's/version = "1.0.1"/version = "1.0.0"/' "$src/turn/pyproject.toml" > "$scratch/old/pyproject.toml"
sed 's/ctx.turn != turn:/ctx.turn != turn - 1:/' "$src/turn/src/demo_turn/__init__.py" > "$scratch/old/src/demo_turn/__init__.py"
uv build --wheel --out-dir "$scratch/previous" "$scratch/old"

cp "$src/app.py" "$src/private_app.py" "$src/fixtures.py" "$src/checks.py" "$src/turn/test_turn.py" "$scratch/"
cd "$scratch"
export PYTHONPATH="$scratch"
uv venv --no-project "$scratch/venv"
py="$scratch/venv/bin/python"
uv pip install --python "$py" "$wheels"/openai_agents-*.whl "$wheels"/openai_agents_read_cache-*.whl "$wheels"/demo_lookup-*.whl "$wheels"/demo_redact-*.whl "$scratch"/previous/demo_turn-*.whl
uv run --no-project --python "$py" python -c 'import asyncio, test_turn; assert asyncio.run(test_turn.turn_probe()) == ["Second", None]' >&2

uv pip install --python "$py" --no-index "$wheels"/demo_turn-*.whl
uv pip check --python "$py"
uv run --no-project --python "$py" python -m unittest -v checks test_turn >&2
uv run --no-project --python "$py" python -c 'import asyncio, app; asyncio.run(app.main())' > "$scratch/proof.json"
uv run --no-project --python "$py" python -c 'import asyncio, private_app; asyncio.run(private_app.main())' > "$scratch/private-proof.json"

uv pip uninstall --python "$py" demo-turn
uv run --no-project --python "$py" python -c 'import importlib.util; assert importlib.util.find_spec("demo_turn") is None'
uv run --no-project --python "$py" python -m unittest -v checks.PluginChecks.test_error_then_retry
cp "$wheels"/*.whl "$scratch/proof.json" "$scratch/private-proof.json" "$out/"
cat "$out/private-proof.json"
