PYTHON ?= python3.12
VENV := .venv
BIN := $(VENV)/bin
PLUGIN := integrations/paseo
IMAGE ?= epochvane/capsule
VERSION = $(shell $(BIN)/python scripts/release.py version)

.DEFAULT_GOAL := help
.PHONY: help setup lint fmt test plugin-check check image docs dist version changelog release-patch release-minor release-major ship

help:
	@grep -E '^[a-z% -]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "} {printf "  %-28s %s\n", $$1, $$2}'

setup: ## Create the venv and install engine and plugin dependencies
	$(PYTHON) -m venv $(VENV)
	$(BIN)/pip install -e "engine[dev]"
	cd $(PLUGIN) && npm install

lint: ## Lint and check formatting
	$(BIN)/ruff check engine scripts
	$(BIN)/ruff format --check engine scripts

fmt: ## Format Python sources
	$(BIN)/ruff check --fix engine scripts
	$(BIN)/ruff format engine scripts

test: ## Run the engine test suite
	$(BIN)/pytest engine

plugin-check: ## Typecheck and test the Paseo plugin
	cd $(PLUGIN) && npm run typecheck && npm test

check: lint test plugin-check ## Everything CI runs

image: ## Build the agent sandbox image
	docker build -t $(IMAGE):$(VERSION) -t $(IMAGE):dev worker-images/base

docs: ## Regenerate the flow animation
	$(BIN)/python scripts/render_flow.py docs/assets/flow.gif

dist: ## Build the engine wheel and plugin tarball into dist/
	$(BIN)/pip wheel --no-deps --wheel-dir dist ./engine
	cd $(PLUGIN) && npm pack --pack-destination ../../dist

version: ## Print the current version
	@echo $(VERSION)

changelog: ## List commits since the last tag to draft CHANGELOG entries
	@git log --no-merges --format='- %s' $$(git describe --tags --abbrev=0 2>/dev/null || git rev-list --max-parents=0 HEAD)..HEAD

release-patch release-minor release-major: release-%: check ## Bump version, date the changelog, commit and tag
	@test -z "$$(git status --porcelain)" || (echo "working tree not clean" && exit 1)
	$(eval NEW := $(shell $(BIN)/python scripts/release.py bump $*))
	git add engine/pyproject.toml $(PLUGIN)/package.json CHANGELOG.md
	git commit -m "Release v$(NEW)"
	git tag -a "v$(NEW)" -m "v$(NEW)"
	@echo "Tagged v$(NEW). Run 'make ship' to publish."

ship: ## Push the branch and release tag; CI publishes the image and GitHub release
	git push --follow-tags
