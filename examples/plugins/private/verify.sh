#!/usr/bin/env bash
# Build and exercise all six wheels outside the source tree.
set -euo pipefail
unset OPENAI_API_KEY PYTHONOPTIMIZE PYTHONPATH VIRTUAL_ENV
out=${1:?Usage: bash verify.sh NEW_DIRECTORY}
mkdir "$out"
out=$(cd "$out" && pwd)
here=$(cd "$(dirname "$0")" && pwd)
wheels="$out/wheels"
bash "$here/build.sh" "$wheels" >&2
app=$(mktemp -d)
trap 'rm -rf "$app"' EXIT
uv venv --no-project "$app/venv" >&2
py="$app/venv/bin/python"

# The SDK may need public dependencies. Resolve the private names locally.
uv pip install --python "$py" "$wheels"/openai_agents-*.whl >&2
uv pip install --python "$py" --no-index --find-links "$wheels" \
    demo-lookup openai-agents-read-cache demo-turn demo-redact example-agents-handoff-limit >&2
uv pip check --python "$py" >&2
cp "$here"/../{private_app,fixtures,checks,app}.py "$here/../turn/test_turn.py" "$app/"
cd "$app"
export PYTHONPATH="$app"
"$py" -I "$here/author-kit/test_installed.py" >&2
"$py" -I "$here/compose.py" >&2
"$py" -m unittest -v checks test_turn >&2
"$py" -I "$here/responses_probe.py" > "$out/responses.jsonl"
"$py" -c 'import asyncio, app; asyncio.run(app.main())' > "$out/client-only.json"
"$py" -c 'import asyncio, private_app; asyncio.run(private_app.main())' > "$out/private-proof.json"
cat "$out/private-proof.json"
