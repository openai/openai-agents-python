.PHONY: sync format format-check lint typecheck tests check

SOURCES = native/codex/python native/codex/tests

sync:
	uv sync --locked --all-extras --group dev --config-setting 'build-args=--profile dev'

format:
	uv run --no-sync ruff format $(SOURCES)
	uv run --no-sync ruff check --fix $(SOURCES)

format-check:
	uv run --no-sync ruff format --check $(SOURCES)
	cargo fmt --manifest-path native/codex/Cargo.toml --check

lint:
	uv run --no-sync ruff check $(SOURCES)

typecheck:
	uv run --no-sync mypy native/codex/python
	uv run --no-sync mypy --platform win32 native/codex/python
	uv run --no-sync pyright

tests:
	uv run --no-sync python -I -m pytest native/codex/tests

.PHONY: tests-repo-skills
tests-repo-skills:
	env -u OPENAI_API_KEY uv run --no-project --python 3.11 python .github/scripts/run_repo_skill_tests.py

check: format-check lint typecheck tests
