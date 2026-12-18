# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- KRM resources (`epochvane.io/v1alpha1`): `ModelProvider`, `AgentModel`, `AgentRuntime`, `AgentProfile`,
  `AgentProject`, `AgentRun`, `ToolProvider`, `ToolAccessPolicy`, `CapabilityLease`.
- YAML configuration provider with `${VAR:-default}` interpolation and environment secret resolution.
- Immutable, digested run snapshots with idempotent workflow ids.
- Default-deny tool access evaluation with time-boxed capability leases.
- Temporal `AgentRunWorkflow`: plan, approval gates, implementation, validation, review with bounded
  repair rounds, and publishing.
- Shared git run workspace with trusted clone, commit, push and GitHub/GitLab pull request creation.
- OpenCode runtime adapter driven by generated, isolated configuration.
- Local and hardened Docker sandbox providers, and the Epochvane Capsule sandbox image (`epochvane/capsule`).
- Run event stream (JSONL store, SSE) and `epochvane logs`.
- HTTP API (`epochvane serve`) for projects, runs, decisions and events.
- Epochvane Bridge, a Paseo plugin to start runs, follow live activity, answer decisions and receive notifications.
- Signed releases: multi-arch OCI sandbox image with SBOM, provenance and cosign keyless
  signature; build provenance attestations for release artefacts.
- CLI: `validate`, `resolve`, `run`, `status`, `decide`, `worker`, `serve`, `logs`.
