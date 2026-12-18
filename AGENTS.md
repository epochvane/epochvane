# AGENTS.md

## Commands
- Setup: `python3.12 -m venv .venv && .venv/bin/pip install -e "engine[dev]"` (use 3.12 explicitly)
- Test: `.venv/bin/pytest engine`
- Lint/format: `.venv/bin/ruff check engine && .venv/bin/ruff format engine`

## Layout
`engine/epochvane/` — one package per concern, ports (Protocols) beside their adapters:
`resources` (KRM models) → `config` → `resolution` → `policies` / `sandboxes` / `runtimes` / `scm` / `agents` → `models` (model gateway) → `orchestration` (Temporal) → `cli`.
Lower layers never import higher ones.

## Conventions
- No comments or docstrings unless something is genuinely non-obvious. Names carry intent.
- Small modules, small functions, no speculative abstractions.
- Resource models are frozen and strict (`extra="forbid"`), camelCase on the wire via aliases.
- Every behaviour change ships with a test in `engine/tests/`.

## Invariants
- Workflow code is deterministic: no I/O, clocks or randomness outside activities.
- Secrets are resolved inside activities and never enter workflow payloads or history.
- Runs execute against the immutable `RunSnapshot`; tool policy defaults to deny. Runtimes do not route tool calls through `ToolAccessEvaluator` yet, so never weaken a runtime's own permission config.
- Events pass through the store's `Redactor`; never write run output anywhere that bypasses it.
- Git operations (clone, commit, push, PR) are trusted and run on the worker, never inside a sandbox.
- Agent runtimes only ever touch the run workspace through a `SandboxProvider`.
- Model credentials stay on the worker. Sandboxes see only the model gateway URL and a per-run token.
