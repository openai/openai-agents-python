#!/usr/bin/env bash
# Run from the SDK root. Install the built wheels, never the source packages.
set -euo pipefail
unset OPENAI_API_KEY VIRTUAL_ENV PYTHONPATH
out=${1:-.tmp/plugin-wheels}
mkdir -p "$out"
out=$(cd "$out" && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
plugins=examples/plugins
uv build --wheel -o "$out" .
for package in cache lookup turn redact; do
    uv build --wheel -o "$out" "$plugins/$package"
done
uv build --wheel -o "$tmp" "$plugins/releases/turn-1.0.0"

uv venv "$tmp/env"
py="$tmp/env/bin/python"
uv export --frozen --no-dev --no-emit-project -o "$tmp/requirements.txt" --quiet
uv pip install --python "$py" --require-hashes -r "$tmp/requirements.txt" --quiet
uv pip install --python "$py" --no-index "$out"/openai_agents-[0-9]*.whl \
    "$out"/openai_agents_read_cache-*.whl
uv pip install --python "$py" --no-index "$out"/{orchard_lookup,harbor_redact}-*.whl "$tmp"/northstar_turn-*.whl
"$py" -I "$plugins/turn/checks" --reproduce
uv pip install --python "$py" --no-index --upgrade "$out"/northstar_turn-*.whl
uv pip check --python "$py"
"$py" -I "$plugins/turn/checks"
"$py" -I "$plugins/checks"
"$py" -I "$plugins/redact/checks"
"$py" -I "$plugins/app"
