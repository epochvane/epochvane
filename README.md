# Epochvane

**Durable agents. Governed execution.**

Epochvane turns a one-line request into a reviewed pull request, using AI agents that follow your rules.
You describe projects, models, agents and guardrails as Kubernetes-style resources. Epochvane plans the
work, waits for your approval, runs agents in isolated sandboxes, checks the result with your own
tests and a reviewer agent, and only publishes when you say so.

It runs standalone with plain YAML files, or on Kubernetes with the same resource schema.

![How an Epochvane run works](docs/assets/flow.gif)

## What makes it different

| | |
| --- | --- |
| **Durable** | Runs are Temporal workflows. Workers can restart and approvals can wait for days without losing progress. |
| **Governed** | Every run executes against a frozen snapshot of its configuration. Tool access is default-deny. Humans approve the plan and the publish. |
| **Isolated** | Agents only run inside sandboxes. Git credentials, pushes and PR creation stay with the trusted worker. |
| **Verified** | A change is done only when your project's tests pass **and** a reviewer agent approves, within a bounded number of repair rounds. |
| **Swappable** | Interfaces, configuration, agent runtimes, models, sandboxes and Git hosts sit behind small ports. |

*Epoch* is time and durability; *vane* is direction. Epochvane steers autonomous work through time.

| Component | What it is | Status |
| --- | --- | --- |
| **Epochvane** | The orchestration engine: resources, snapshots, policy and the run workflow | Available |
| **Epochvane Runtime** | Adapters that drive coding agents such as OpenCode | Available |
| **Epochvane Capsule** | The isolated sandbox and its image, `epochvane/capsule` | Available (Docker) |
| **Epochvane Bridge** | The Paseo plugin for starting, following and approving runs | Available |
| **Epochvane Fleet** | Distributed workers that run activities across machines | Planned |
| **Epochvane Operator** | The Kubernetes operator that reconciles resources as CRDs | Planned |

## How a run flows

```mermaid
sequenceDiagram
    autonumber
    actor You
    participant UI as Paseo · CLI · API
    participant Core as Epochvane workflow
    participant Git as Trusted worker
    participant Capsule as Capsule sandbox
    participant AI as Agents and models

    You->>UI: "Add a maxLength option to slugify"
    UI->>Core: AgentRun (project, objective)
    Core->>Core: Resolve config into a frozen snapshot
    Core->>Git: Clone repo onto an epochvane/ branch
    Core->>Capsule: Claim sandbox over the workspace
    Capsule->>AI: Planner reads the code (read-only)
    AI-->>Core: Plan as structured JSON
    Core-->>You: Decision needed: plan-1
    You->>Core: Approve
    loop Until tests pass and review approves (max repair rounds)
        Capsule->>AI: Implementer edits the workspace
        Core->>Capsule: Run project validation commands
        Capsule->>AI: Reviewer checks diff and test output
        AI-->>Core: Approved, or issues to repair
    end
    Core-->>You: Decision needed: publish-1
    You->>Core: Approve
    Core->>Git: Commit, push, open draft PR/MR
    Core-->>UI: Every step streamed as live events
```

## Architecture: swappable by design

The core owns the workflow, policies, snapshots and events. Everything at the edges is a port with
replaceable adapters.

```mermaid
flowchart LR
    subgraph Interfaces["Interfaces (port: HTTP API + events)"]
        Paseo[Epochvane Bridge · Paseo]
        CLI[CLI]
        API[HTTP API]
    end

    subgraph Core["Epochvane core"]
        Resolve[Resolver and snapshot]
        Workflow[Temporal AgentRunWorkflow]
        Policy[Tool access policy]
        Events[Event stream]
    end

    subgraph Config["Configuration (port: ConfigurationProvider)"]
        YAML[YAML files]
        CRD[Kubernetes CRDs]
    end

    subgraph Runtimes["Agent runtimes (port: RuntimeAdapter)"]
        OpenCode[OpenCode]
        Claude[Claude Code]
        Codex[Codex]
    end

    subgraph Models["Models (resource: ModelProvider)"]
        Compatible[OpenAI-compatible gateway]
        Anthropic[Anthropic]
        OpenAI[OpenAI]
    end

    subgraph Sandboxes["Sandboxes (port: SandboxProvider)"]
        Local[Local process]
        Docker[Docker]
        K8s[K8s Agent Sandbox]
    end

    subgraph Delivery["Git delivery (scm)"]
        Git[Git]
        GitHub[GitHub]
        GitLab[GitLab]
    end

    Interfaces --> Core
    Config --> Resolve
    Workflow --> Runtimes
    Runtimes --> Models
    Workflow --> Sandboxes
    Workflow --> Delivery
    Workflow --> Events --> Interfaces

    classDef planned stroke-dasharray: 5 5,color:#888;
    class CRD,Claude,Codex,Anthropic,OpenAI,K8s planned;
```

Dashed nodes are planned. Each port is a small Python protocol:

| Port | Code | Available | Planned |
| --- | --- | --- | --- |
| Configuration | `config.ConfigurationProvider` | YAML with `${VAR:-default}` | Kubernetes CRDs via the operator |
| Secrets | `config.SecretResolver` | Environment variables | OpenBao, Kubernetes Secrets |
| Agent runtime | `runtimes.RuntimeAdapter` | OpenCode, scripted | Claude Code, Codex |
| Model | `ModelProvider` resource | OpenAI-compatible endpoints | Native Anthropic and OpenAI |
| Sandbox | `sandboxes.SandboxProvider` | Local, Docker | Kubernetes Agent Sandbox |
| Events | `events.EventSink` | JSONL + SSE | Postgres or NATS |
| Git delivery | `scm` | Git, GitHub (`gh`), GitLab (`glab`) | |
| Interface | HTTP API + events | Paseo, CLI | Web UI |

Prompts, plan and review parsing, approvals and repair rounds live in the core. A new runtime adapter
only has to deliver a prompt and return the reply.

## Resources

| Kind | Purpose |
| --- | --- |
| `ModelProvider` | An inference endpoint, such as an OpenAI-compatible gateway |
| `AgentModel` | A model offered by a provider |
| `AgentRuntime` | An agent harness and the sandbox template it runs in |
| `AgentProfile` | Roles (planner, implementer, reviewer) bound to runtimes, models and tool policies, plus limits and approvals |
| `AgentProject` | Repository, context, validation commands and publishing rules |
| `AgentRun` | A request to do a piece of work |
| `ToolProvider` / `ToolAccessPolicy` / `CapabilityLease` | MCP tool registration and least-privilege access |

See [`examples/`](examples/) for complete configurations.

## Quick start

```sh
make setup
make check
```

### Run it for real

Seed a local demo repository (`/tmp/epochvane-demo.git`), then run OpenCode agents in Docker against any
OpenAI-compatible endpoint.

```sh
examples/seed-demo-repo.sh
make image
temporal server start-dev --headless &

export EPOCHVANE_MODEL_ENDPOINT=http://<your-gateway>/v1
export EPOCHVANE_MODEL=<model-name>
export MODEL_CREDENTIALS_API_KEY=...          # secretRef model-credentials/api-key
.venv/bin/epochvane worker --sandbox docker &
.venv/bin/epochvane serve -c examples/opencode &

WF=$(.venv/bin/epochvane run examples/opencode/slugify-truncate.yaml -c examples/opencode/epochvane.yaml)
.venv/bin/epochvane logs "${WF##*/}" --follow
.venv/bin/epochvane decide "$WF" plan-1 --approve
```

Config files support `${VAR}` and `${VAR:-default}`. Secrets referenced by `secretRef {name, key}` are
read from the environment as `NAME_KEY`. `examples/standalone` runs the same flow offline with a
scripted runtime.

### Paseo

`integrations/paseo` is Epochvane Bridge, a Paseo plugin. Install it on your daemon, set the API URL in its Connection
settings, and use the Epochvane sidebar entry to start runs, watch live activity and answer decisions.

```sh
cd integrations/paseo && npm install && npm run typecheck
paseo plugin install "$PWD"
```

## HTTP API

> [!WARNING]
> `epochvane serve` has no authentication yet (tracked in #4). Anyone who can reach it can start runs
> and approve plans and publishes. Keep it bound to loopback (the default `--host 127.0.0.1`) and do
> not expose it beyond localhost, or behind a shared proxy or network, until authentication lands.

| Endpoint | Purpose |
| --- | --- |
| `GET /projects` | Configured projects |
| `POST /runs` | Start a run `{project, objective, name?, profile?}` |
| `GET /runs` | Recent runs with status |
| `GET /runs/{ns}/{uid}` | Run status |
| `POST /runs/{ns}/{uid}/decisions/{id}` | Answer a decision `{approved, comment}` |
| `GET /runs/{ns}/{uid}/events` | Server-sent event stream |

## CLI

| Command | Purpose |
| --- | --- |
| `epochvane validate PATH...` | Load and validate resources |
| `epochvane resolve RUN -c CONFIG` | Print the resolved run snapshot |
| `epochvane run RUN -c CONFIG` | Start a run and print its workflow id |
| `epochvane status ID` | Show run phase, progress and pending decision |
| `epochvane decide ID DECISION --approve/--reject` | Answer a pending decision |
| `epochvane worker [--sandbox local\|docker]` | Run the engine worker |
| `epochvane serve -c CONFIG` | Run the HTTP API |
| `epochvane logs UID [-f]` | Print or follow run events |

Commands that talk to Temporal (`run`, `status`, `decide`, `worker`, `serve`) take `--address`
(`TEMPORAL_ADDRESS`, default `localhost:7233`) and `--namespace` (`TEMPORAL_NAMESPACE`, default `default`).

### Worker options

| Option | Environment | Default | Purpose |
| --- | --- | --- | --- |
| `--sandbox local\|docker` | | `local` | Sandbox provider |
| `--image` | | `epochvane/capsule:dev` | Docker sandbox image |
| `--sandbox-network` | `EPOCHVANE_SANDBOX_NETWORK` | `bridge` | Docker network sandboxes join |
| `--sandbox-cpus` | `EPOCHVANE_SANDBOX_CPUS` | `2` | CPU limit per sandbox |
| `--sandbox-memory` | `EPOCHVANE_SANDBOX_MEMORY` | `4g` | Memory limit per sandbox |
| `--workspaces` | | `.epochvane/workspaces` | Where run workspaces are cloned |
| `--events` | `EPOCHVANE_EVENTS` | `.epochvane/events` | Run event store |
| `--address` | `TEMPORAL_ADDRESS` | `localhost:7233` | Temporal frontend |
| `--namespace` | `TEMPORAL_NAMESPACE` | `default` | Temporal namespace |

## Sandbox security

Each run's repository is cloned with its git directory beside the worktree (`<workspaces>/<uid>.git`),
not inside it. Only the worktree is mounted read-write into the sandbox; the git directory is mounted
read-only at the same path, so agents can run `git status`, `git diff` and `git log` but cannot plant
hooks or config. The worker always runs git with an explicit `--git-dir` and `--work-tree`, hooks and
fsmonitor disabled and submodules ignored, so nothing an agent writes into the worktree (a `.git`
file or directory, a nested repository) is ever executed on the host. Workspaces created by older
versions, with a `.git` directory inside the worktree, are refused; delete them and start the run again.

Docker sandboxes join the `bridge` network by default, which can reach everything the host can,
including its LAN. On a shared host, point `--sandbox-network` at a dedicated network and size
`--sandbox-cpus` and `--sandbox-memory` for the host.

## Development

`make help` lists every target.

| Target | Purpose |
| --- | --- |
| `make setup` | Create the venv and install engine and plugin dependencies |
| `make check` | Lint, tests and plugin typecheck, as CI runs them |
| `make fmt` | Format Python sources |
| `make image` | Build the agent sandbox image |
| `make docs` | Regenerate `docs/assets/flow.gif` |
| `make dist` | Build the engine wheel and plugin tarball |

## Releasing

Versions follow [SemVer](https://semver.org) and changes are recorded in [CHANGELOG.md](CHANGELOG.md).

1. Add entries under `## [Unreleased]` (`make changelog` lists commits since the last tag).
2. `make release-patch`, `make release-minor` or `make release-major` runs the checks, bumps the
   engine and plugin versions, dates the changelog, commits and tags `vX.Y.Z`.
3. `make ship` pushes the tag. CI publishes the sandbox image and a GitHub release with the changelog
   notes.

Every release is signed and attested in CI, with no long-lived keys:

- `ghcr.io/epochvane/epochvane-capsule` is a multi-arch OCI index (amd64, arm64) with OCI annotations,
  an SBOM and SLSA provenance, signed keylessly with [Sigstore cosign](https://docs.sigstore.dev).
- The wheel, plugin tarball and `SHA256SUMS` carry GitHub build provenance attestations.

```bash
cosign verify ghcr.io/epochvane/epochvane-capsule:<version> \
  --certificate-identity-regexp '^https://github.com/epochvane/epochvane/' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
gh attestation verify epochvane-<version>-py3-none-any.whl --repo epochvane/epochvane
```

## Status

Early development. The `epochvane.io` API group is provisional.

## License

[Apache License 2.0](LICENSE)
