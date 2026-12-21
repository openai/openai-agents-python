#!/usr/bin/env bash
# Make private wheels in an empty directory. Only the build copies get new metadata.
set -euo pipefail
dest=${1:?Usage: bash build.sh NEW_DIRECTORY}
mkdir "$dest"
out=$(cd "$dest" && pwd)
here=$(cd "$(dirname "$0")" && pwd)
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
examples=$(cd "$here/.." && pwd)
repo=$(cd "$examples/../.." && pwd)
sdk=0.28.0+plugins.d.2

mkdir "$stage/sdk"
cp -R "$repo"/{src,README.md,LICENSE} "$stage/sdk/"
sed "s/^version = \"0.28.0\"$/version = \"$sdk\"/" "$repo/pyproject.toml" > "$stage/sdk/pyproject.toml"
grep -Fxq "version = \"$sdk\"" "$stage/sdk/pyproject.toml"
uv build --wheel "$stage/sdk" --out-dir "$out"

# The lookup is an ordinary tool without a dependency on the plugin API.
uv build --wheel "$examples/lookup" --out-dir "$out"
uv build --wheel "$here/author-kit" --out-dir "$out"
for source in "$examples"/{cache,turn,redact}; do
    project="$stage/${source##*/}"
    mkdir "$project"
    cp -R "$source/src" "$project/"
    sed -e '/^version = /s/"$/+plugins.d.2"/' \
        -e "s/openai-agents>=0.28,<0.29/openai-agents==$sdk/" \
        "$source/pyproject.toml" > "$project/pyproject.toml"
    grep -Fxq "dependencies = [\"openai-agents==$sdk\"]" "$project/pyproject.toml"
    uv build --wheel "$project" --out-dir "$out"
done
