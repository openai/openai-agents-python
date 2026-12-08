.PHONY: sync format format-check lint typecheck tests check

SOURCES = src/openai_agents native/codex/tests build_support

sync:
	uv sync --locked --all-extras --no-extra codex-modal --group dev --config-setting 'build-args=--profile dev'

format:
	uv run --no-sync ruff format $(SOURCES)
	uv run --no-sync ruff check --fix $(SOURCES)

format-check:
	uv run --no-sync python build_support/classic.py --check
	uv run --no-sync ruff format --check $(SOURCES)
	cargo fmt --manifest-path native/codex/Cargo.toml --check

lint:
	uv run --no-sync ruff check $(SOURCES)

typecheck:
	uv run --no-sync mypy src/openai_agents
	uv run --no-sync mypy --platform win32 src/openai_agents
	uv run --no-sync pyright

tests:
	uv run --no-sync python -I -m pytest native/codex/tests

.PHONY: tests-repo-skills
tests-repo-skills:
	env -u OPENAI_API_KEY uv run --no-project --python 3.11 python .github/scripts/run_repo_skill_tests.py

check: format-check lint typecheck tests

V0_DIR ?= .tmp/v0
V0_DOCS_SRC := $(abspath $(V0_DIR)/src)
DOCS_ENV := $(abspath .tmp/docs-venv)
DOCS_UV = env UV_PROJECT_ENVIRONMENT="$(DOCS_ENV)" V0_DOCS_SRC="$(V0_DOCS_SRC)" uv
DOCS_RUN = $(DOCS_UV) run --no-sync --project "$(V0_DIR)"

.PHONY: docs-env build-docs build-versioned-docs build-full-docs serve-docs
docs-env:
	@test -f "$(V0_DOCS_SRC)/agents/agent.py" || { echo "V0_DIR must contain v0 source at src/agents/agent.py: $(V0_DIR)" >&2; exit 1; }
	$(DOCS_UV) sync --project "$(V0_DIR)" --frozen --group dev --no-install-project

build-docs: docs-env
	$(DOCS_RUN) python docs/scripts/generate_ref_files.py
	$(DOCS_RUN) mkdocs build
	$(DOCS_RUN) python docs/scripts/build_v1_docs.py
	$(DOCS_RUN) python docs/scripts/combine_versions.py site .tmp/v1-site

build-versioned-docs: build-docs

build-full-docs: docs-env
	$(DOCS_RUN) python docs/scripts/translate_docs.py
	$(MAKE) build-docs V0_DIR="$(V0_DIR)"

serve-docs: docs-env
	$(DOCS_RUN) mkdocs serve
