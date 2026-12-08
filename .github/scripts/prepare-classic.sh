#!/usr/bin/env bash
# These CI jobs inspect the source tree before installing the v1 project.
set -euo pipefail
python -m pip install --upgrade --no-deps --only-binary=:all: --require-hashes \
  --target .tmp/classic -r build_support/classic.txt
python build_support/classic.py .tmp/classic/agents
