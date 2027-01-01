# Epochvane

**Durable agents. Governed execution.**

Epochvane turns a one-line request into a reviewed pull request, using AI agents that follow your rules.
You describe projects, models, agents and guardrails as Kubernetes-style resources. Epochvane plans the
work, runs agents in isolated sandboxes while you steer, checks the result with your own tests and
a reviewer agent, and only publishes when you say so.

It runs standalone with plain YAML files, or on Kubernetes with the same resource schema.

![How an Epochvane run works](docs/assets/flow.gif)

## What makes it different

| | |
| --- | --- |
| **Durable** | Runs are Temporal workflows. Workers can restart and approvals can wait for days without losing progress. |
| **Governed** | Every run executes against a frozen snapshot of its configuration. Humans approve the publish, and can require plan approval per profile. Tool access policies are default-deny (enforcement in agent runtimes is in progress). |
| **Isolated** | Agents only run inside sandboxes. Git and model credentials, pushes and PR creation stay with the trusted worker. |
| **Verified** | A change is done only when your project's tests pass **and** a reviewer agent approves, within a bounded number of repair rounds. A review that repeats the previous round's issue stops for a decision, where you can accept the change as it is, stop, or give guidance. |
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
    Core-->>You: Plan and tasks (steer at any time)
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
| Model gateway | `models.ModelGateway` | Worker proxy, static API keys | Other credential types |
| Events | `events.EventSink` | JSONL + SSE | Postgres or NATS |
| Git delivery | `scm` | Git, GitHub (`gh`), GitLab (`glab`) | |
| Interface | HTTP API + events | Paseo, CLI | Web UI |

Prompts, plan and review parsing, approvals and repair rounds live in the core. A new runtime adapter
only has to deliver a prompt and return the reply.

## When an agent fails

A failed agent, step or activity never fails the run. Slow open-weight models and slow local backends
are expected, so speed never decides whether work survives.

**Automatic recovery comes first.** Every agent step (plan, implement, validate, review) retries
transient failures indefinitely, with exponential backoff capped at five minutes, and every retry
**resumes the same OpenCode session**: OpenCode's data directory is persisted per run and step in
`<workspaces>/<uid>.state/<step>`, mounted into the sandbox, and the retry continues the session with
a short "continue, then give your final answer" prompt, so the context and the task at hand survive.
Each automatic retry emits an `agent.retrying` event with the classification, the attempt, whether
the session was resumed and a redacted diagnostic.

**Stalls, not slowness, are detected.** A step is only treated as stuck when it has produced no
runtime output **and** the worker's model proxy has seen no request or streamed byte for it for the
role's `stallTimeout` (default `30m`). A model that is still prefilling, reasoning or streaming is
never killed. While a step is silent but alive, `agent.thinking` events report it every couple of
minutes. A role's `timeout` (default `24h`) is only a ceiling for a single attempt; hitting it is a
transient failure that resumes the session too.

**Only hard failures stop for a decision.** They open a recoverable `failure-N` gate: the run waits in
`AwaitingDecision` with `pendingDecision.kind = "failure"`, `pendingDecision.failure` (kind, step,
role, model, message, diagnostic) and `pendingDecision.models` (the other models the role may use).
The run stays alive: status queries, guidance, steering and stop all work, and guidance given at the
gate is passed to the retried step. Answer it with:

| Decision `{approved, comment?, model?}` | Effect |
| --- | --- |
| `{"approved": true}` | Retry the same step, resuming its session |
| `{"approved": true, "model": "<AgentModel>"}` | Retry with another model the profile permits for the role; it is kept for the role for the rest of the run. A model the gate does not offer is refused (`422` from the API, a `decision.refused` event from the workflow) and the gate stays open |
| `{"approved": false}` | Abandon: the run ends in `Failed`, with `status.failure` describing why |

| Classification | Examples | Handling |
| --- | --- | --- |
| `timeout` | Stall window or per-attempt ceiling reached | Retried, session resumed |
| `empty_reply` | No final text, or the turn hit the output token limit | Retried, session resumed with a "final answer now" nudge |
| `model_error` | Upstream 5xx, 408/409/425/429, connection errors | Retried |
| `model_error` | 400/401/403/404 (bad request, auth, unknown model) | Gate |
| `runtime_crash` | OpenCode exits non-zero without an error event | Retried (a session that cannot be resumed is dropped) |
| `runtime_crash` | An unexpected error in Epochvane itself | Gate |
| `infrastructure` | Sandbox, Docker, git or filesystem errors; a lost worker | Retried |
| `infrastructure` | Misconfiguration: unknown role or runtime adapter, model proxy setup | Gate |
| `invalid_reply` | Unparseable plan or review | Retried with the parse error; gate after 3 in a row |

Activity failures carry the classification as the Temporal error type (`epochvane.<kind>`).

**Fallback models are opt-in.** Give a role a `fallbackModelRef` and a hard failure on its model is
retried once on the fallback before the gate opens. `alternateModelRefs` adds models a person may
choose at the gate; models bound to the profile's other roles are always offered.

```yaml
kind: AgentProfile
spec:
  roles:
    planner:
      runtimeRef: opencode
      modelRef: local-planner
      timeout: 36h          # per-attempt ceiling, default 24h
      stallTimeout: 45m     # no output and no model traffic for this long, default 30m
      fallbackModelRef: local-coder
      alternateModelRefs: [hosted-planner]
```

`AgentModel.spec.maxOutputTokens` sets OpenCode's output limit (default 8192, applied with
`contextWindow`); thinking models that spend the limit on reasoning need more.

**`maxRunDuration` is a budget, not a kill switch.** When a run exceeds it, the next agent step opens
a `budget-N` gate (`pendingDecision.kind = "budget"`): approve to continue for another
`maxRunDuration`, or reject to end the run in `Failed`.

## Checking each task

Checking each task is off by default. A profile opts in with `spec.limits.checkEachTask: true`.
It suits profiles with a strong reviewer model.

After each task, Epochvane runs the task's `test` in the validation sandbox. The reviewer role
sees only the task, that task's diff and the test output. A task without a test is checked on its
diff alone. The reviewer returns one decision:

| Decision | Effect |
| --- | --- |
| `accept` | Go on to the next task. |
| `fix` | The listed issues go back to the implementer for this task, up to `maxRepairRounds` per task. |
| `revise` | The unfinished tasks, including this one, are planned again. Finished tasks are kept, up to `maxPlanRevisions` per run. |
| `take over` | The `takeover` role finishes the task, if the profile has one. |
| `ask` | Open a `check-N` decision: approve to go on with the task as it is, send guidance to have it fixed, reject to end the run. |

An accept with a failing test counts as `fix`. When the fix rounds run out, the task is taken
over, or you are asked.

A progress watchdog interrupts a builder that loops without failing. It trips after
`maxRepeatedTestRuns` test runs (default 6) with the same failures and no newly passing test, or
after `maxScratchFiles` scratch files written outside the repository (default 10) without
progress. The step is interrupted and checked early, with the repeated commands and unchanged
failures as evidence. It counts tool events, never time, so a slow builder that makes progress is
not interrupted. It only sees what the runtime reports, and Claude Code builders have no shell, so
for them only file writes count.

The final review still runs, in a new reviewer session. The architect never answers approvals: a
revised plan waits for you when `approvals.plan` is `Required`, and publishing is unchanged.

Each check is a `task.check` event on the task, with `data.state` one of `looping`, `accepted`,
`fixing`, `revised`, `taken_over` or `asked`.

```yaml
kind: AgentProfile
spec:
  limits:
    checkEachTask: true
    maxRepairRounds: 2
    maxPlanRevisions: 3
    maxRepeatedTestRuns: 6
    maxScratchFiles: 10
```

## Updating from the base branch

Updating a run's branch from the base branch is Epochvane's job, not the builder's. A follow-up
asking to update, sync, rebase or resolve conflicts with the base is routed as `update` and starts
a continuing run with `updateFromBase` (`spec.updateFromBase` in an AgentRun file; it needs
`continues`, else `422`). The worker merges the current base into the run's branch on the host,
outside the sandbox, and records the merge itself.

A clean merge is committed with two parents and validated, with no agent step unless validation
fails or you send guidance. With conflicts, the builder gets one task: remove the conflict markers
in the conflicted files, keeping both sides' intent. Epochvane then commits the merge with both
parents, and the reviewer checks only the resolved content. If markers remain after the repair
rounds, a `conflicts-N` decision asks what to do next. Publishing follows the profile's approvals;
there is no plan to approve. A published branch is never rebased or force-pushed, and an unfinished
merge is never published.

## Attaching images

A request, a follow-up or a steering message can carry images, such as a screenshot of a
page to improve or a design to match. Accepted types are PNG, JPEG, WebP and GIF: at most
8 per request and 10 MB each after decoding. Others are refused with `422` and a sentence.

Images are stored in `<events>/attachments/<run uid>/`, outside the repository. They are
never committed or published. The API server, the worker and the CLI must share the same
event directory (`EPOCHVANE_EVENTS`). A continuing run gets a copy of its parent's images.
They are not removed automatically; delete the directory with the run's workspace. Events
record each image's name, type and size, never its data.

Role sandboxes mount the images read-only at `/attachments`; validation sandboxes do not.
With `--sandbox local`, agents read them at their real path. The planner, the per-task
check, the reviewer and the chat router are told the files' paths. The planner writes what
each task needs from an image into that task's instructions, so a builder whose model
  cannot see images still has the layout, sizes, colours and text. The builder gets the
  paths only when its `AgentModel` has `spec.vision: true` (default `false`), or when a
  steering message carried the image. A request with images, and a continuing run whose
  parent had images, is always planned when the builder's model has no vision, even with
  `skipPlanning` and no new image. Use a planner model that can see images.

```yaml
kind: AgentModel
spec:
  providerRef: gateway
  model: <model-that-sees-images>
  vision: true
```

## Resources

| Kind | Purpose |
| --- | --- |
| `ModelProvider` | An inference endpoint, such as an OpenAI-compatible gateway |
| `AgentModel` | A model offered by a provider; `spec.vision: true` when it can see images |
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
OpenAI-compatible endpoint. Sandboxes join an internal Docker network whose only reachable target is
the worker's model proxy (see [Sandbox security](#sandbox-security)).

```sh
examples/seed-demo-repo.sh
make image
temporal server start-dev --headless &

docker network create --internal --subnet 172.30.0.0/24 \
  -o com.docker.network.bridge.name=epv-sandbox epochvane-sandbox
sudo iptables -I INPUT -i epv-sandbox -j DROP     # sandboxes reach only the proxy on the host
sudo iptables -I INPUT -i epv-sandbox -d 172.30.0.1 -p tcp --dport 8788 -j ACCEPT
export EPOCHVANE_SANDBOX_NETWORK=epochvane-sandbox
export EPOCHVANE_MODEL_PROXY_LISTEN=172.30.0.1:8788  # the network's gateway address
export EPOCHVANE_MODEL_PROXY_URL=http://172.30.0.1:8788

export EPOCHVANE_MODEL_ENDPOINT=http://<your-endpoint>/v1   # reached by the worker, not the sandbox
export EPOCHVANE_MODEL=<model-name>
export MODEL_CREDENTIALS_API_KEY=...          # secretRef model-credentials/api-key
.venv/bin/epochvane worker --sandbox docker &
.venv/bin/epochvane serve -c examples/opencode &

WF=$(.venv/bin/epochvane run examples/opencode/slugify-truncate.yaml -c examples/opencode/epochvane.yaml)
.venv/bin/epochvane logs "${WF##*/}" --follow
.venv/bin/epochvane decide "$WF" publish-1 --approve
```

Config files support `${VAR}` and `${VAR:-default}`. Secrets referenced by `secretRef {name, key}` are
read from the environment as `NAME_KEY`. `examples/standalone` runs the same flow offline with a
scripted runtime.

### Adding a project

A project is a repository that Epochvane can clone, push a branch to and open a pull or merge
request on.

1. **Create the repository** on GitHub, GitLab or any Git server, with at least one commit on its
   default branch.
2. **Give the worker access.** The worker does all Git work, never a sandbox. Choose one:

   | | Clone and push | Pull and merge requests |
   | --- | --- | --- |
   | **The machine's logins** (simplest) | the worker user's SSH key, or `gh auth setup-git` for `https` URLs | `gh auth login` or `glab auth login` as the worker's user |
   | **A token per project** (`credentialsRef`) | that token for `https://` URLs, still the SSH key for SSH URLs | that token |

   Use a token per project when no single login can, or should, reach every repository: a
   fine-grained GitHub token covers one account or organization only. The token needs:

   | Provider | Permissions |
   | --- | --- |
   | GitHub, fine-grained | Contents: read and write (`https` URLs only), Pull requests: read and write. To show check results, Checks, Commit statuses and Actions: read |
   | GitLab | `api` scope, and `write_repository` for `https` URLs, as a Developer or higher |

3. **Describe it.** `credentialsRef: shop-repo` reads the token from `SHOP_REPO_TOKEN` in the
   worker's environment; leave it out to use the machine's logins.

   ```yaml
   apiVersion: epochvane.io/v1alpha1
   kind: AgentProject
   metadata: {name: shop, namespace: epochvane}
   spec:
     repository:
       provider: GitHub            # GitHub, GitLab, or Git for push without change requests
       url: https://github.com/acme/shop.git
       defaultBranch: main
       credentialsRef: shop-repo   # optional
     defaultProfileRef: private-development
     validation:
       commands: [make test]
   ```

4. **Check it** as the worker's user, with the worker's environment. Nothing is pushed or opened:

   ```console
   $ epochvane check-access -c config/ --project shop
   shop  GitHub  https://github.com/acme/shop.git
     ok       credentials     token from SHOP_REPO_TOKEN
     ok       clone           main
     ok       push            dry run, nothing pushed
     ok       pull requests   can read; opening one is not tried here
     ok       check results
     warning  machine login   gh failed: GraphQL: Could not resolve to a Repository ...
              fix: runs and chat status do not need this, but tools using this machine's own login, ...
   ```

5. **To use it from Paseo**, clone the repository on the machine that runs Paseo and add that folder
   as a project (`paseo project create <path>`). The clone's `origin` must be the same repository as
   `url`; `https` and SSH forms match each other. Start chats in a worktree, so the run publishes to
   that worktree's branch.

   A run's pull or merge request, its checks and its merge appear in the chat with the project's
   access. Paseo's own pull request panel is separate: it uses the `gh` or `glab` login of the user
   that runs Paseo. If the panel is empty for a repository, that login cannot see it; the
   `machine login` line above says so.

### Paseo

`integrations/paseo` is Epochvane Bridge, a Paseo plugin that adds **Epochvane as an agent
provider**. Each run is a normal Paseo chat:

- Pick **Epochvane** as the agent in a workspace. The project is matched from the workspace's git
  remote, or chosen in the composer.
- Pick the **profile** in Paseo's model picker: **Project default** runs with the project's
  `defaultProfileRef`, and every `AgentProfile` is listed with the model each role uses. The choice
  is saved with the chat and applies to the next run it starts.
- Mix models per role with the **Planner**, **Implementer** and **Reviewer** selectors in the
  composer. Each offers only the role's permitted models: its own, its `alternateModelRefs` and
  `fallbackModelRef`, and the other roles' models in the profile. A model reaches a role only if
  the profile lists it, so list a hosted model only where you mean to send code to it.
- Your first message is the request. Agent output, tool use, validation and review stream into the
  chat; the plan is a task list that advances. Publish approvals (and plan approvals, on a profile
  that requires them) appear as Paseo permission prompts. On a profile with `push: OnRequest`, a run
  asks nothing and finishes with the work on its branch, ready to push on request.
- **Attach images.** Send an image with your first message, a follow-up or steering guidance;
  the chat shows `1 image attached` (see [Attaching images](#attaching-images)).
- **Steer** at any time. A message while the agent works interrupts the current step, which
  continues its agent session with your guidance; the guidance also applies to every later step. A
  message while a plan or publish decision is pending revises it instead: the plan is redrawn, or
  your feedback is applied before publishing is asked again. There is no publish decision to revise
  when `push: OnRequest` finishes a run without asking. A message that only asks to stop is not
  guidance: it stops the run, as the **Stop** button does.
- **Failures** never end the chat. Automatic retries show as notes ("resuming the session (attempt
  2)"), and a hard failure appears as a permission prompt with the classification and a short
  diagnostic, offering **Retry**, **Retry with** each permitted model, and **Abandon**. You can keep
  steering while it waits; your guidance reaches the retried step.
- **Stop** ends the run. Typing a message while a run works never stops it: Paseo interrupts the
  turn before delivering a typed message, so the Bridge waits a few seconds before stopping, and a
  message in that window interrupts the current step instead. The step continues its agent session
  with your message, so nothing it has done so far is lost. A message that only says stop, such as
  "stop" or "cancel this", stops the run like the Stop button and the chat says so. A message after
  a run finishes gets a short reply first, then it is handled as a conversation: a question about
  the work is answered with no new run, a request to push or open a pull or merge request
  publishes the run, a request to update, sync, rebase or resolve conflicts with the base branch
  starts a continuing run that merges the base in (see
  [Updating from the base branch](#updating-from-the-base-branch)),
  a small clear change starts a continuing run with planning skipped, and anything larger starts a
  continuing run with a plan, as before. A continuing run keeps the earlier work: it runs on the
  same branch from the base the parent ended with, starting from the files of the parent's latest
  checkpoint, so the result is one cumulative diff against that base. When the run publishes, an
  open change request is updated instead of duplicated; with `push: OnRequest` the continuing run
  pushes nothing, so an open change request is only updated when you ask to push.
- Chats survive restarts: reopening replays the run and resumes a run that is still going. A new
  chat starts fresh, and switching a chat to another project starts fresh in that project.
- **Changes show in the workspace.** After each task the engine records a checkpoint commit on
  `refs/epochvane/checkpoint` in the run's git directory, each one building on the last; the
  branch and what publish commits are untouched, except that a run with `branch` publishes its
  checkpoint commits themselves, one per task. The Bridge fetches each checkpoint into the chat's
  worktree and fast-forwards its branch, so Paseo's change counts, file list and diff show the
  run's work. It never overwrites anything: a worktree with uncommitted changes, or a branch with
  commits the run does not have, is left alone and the chat says why. This needs the Paseo daemon
  to read the worker's workspaces, as when both run on the same host.
- **See the pull or merge request.** Once a run has pushed, the overview shows the change request as
  draft, open, merged or closed, with its checks, conflicts and review. The chat says when it is
  merged, closed, starts to conflict or fails its checks. It is looked up every five minutes, or every
  minute while checks run, until it is merged or closed.
- **Publish to the worktree's branch.** When a chat starts a new run in a worktree, the Bridge
  sends that worktree's branch as `branch`, if the checkout's `origin` is the project's repository
  and the branch is not the project's default branch; a follow-up in the same chat keeps
  publishing to its parent's branch. After the run pushes, the Bridge fetches the branch and
  fast-forwards the chat's worktree with `git merge --ff-only`, only when the worktree is clean
  and on that branch; otherwise it leaves the worktree alone and the chat says why. Paseo's own
  Changes view and pull request status, an editor or `gh pr status` then show the run's work,
  with no Epochvane-specific status. A new chat in a worktree whose branch already has
  published, unmerged commits is refused; continue in the original chat or use a new worktree.
  The push is never forced, so if someone pushes to the branch while the run works, the push is
  rejected and the publish fails. Runs with `branch` publish their checkpoint commits, one per
  task, so a worktree that followed the checkpoints can fast-forward to the pushed branch; other
  runs still publish a single commit.

A follow-up has limits. A follow-up starts from the base its parent ended with, not the base it
started from. The parent's workspace must still be on the worker for publishing or for a continuing
run; a run stopped mid-task loses edits made after its last completed task's checkpoint, and those
are not carried over. If the published branch has commits the parent run did not make, the
continuing run fails early with that message instead of building on it. If the change request was
merged or closed, a new one is opened.

Branches generated by a run take the project's `publishing.branchPrefix`, a few words of the request,
and a short run id, as in `epochvane/add-basket-totals-5e08724a`. A branch you request with `branch`
is used unchanged. The pull or merge request takes its title from the planner, and its description
contains the plan's summary, what changed, and the original request.

A profile can finish without asking to publish:

```yaml
kind: AgentProfile
spec:
  approvals:
    push: OnRequest
```

The run then ends `Completed` with its work committed on its local branch and in its checkpoint,
pushes nothing, and closes with a short message in plain sentences saying what changed and that you
can ask to push or open a pull or merge request. The raw review is not shown. Set only
`pullRequest: OnRequest` and a run that pushes still does not open a change request. Both default
to `Required`.

```sh
cd integrations/paseo && npm install && npm run typecheck && npm test
paseo plugin install "$PWD"
```

Set the API URL (and namespace) under the plugin's Connection settings.

## HTTP API

> [!WARNING]
> `epochvane serve` has no authentication yet (tracked in #4). Anyone who can reach it can start runs
> and approve plans and publishes, and can now also publish finished runs. Keep it bound to loopback
> (the default `--host 127.0.0.1`) and do not expose it beyond localhost, or behind a shared proxy or
> network, until authentication lands.

| Endpoint | Purpose |
| --- | --- |
| `GET /projects` | Configured projects with their default profile and `defaultBranch` |
| `GET /profiles` | Profiles with each role's model and permitted `choices`; `?namespace=` (default `epochvane`) |
| `POST /runs` | Start a run `{project, objective, name?, profile?, models?, continues?, branch?, skipPlanning?, updateFromBase?, attachments?}`; `attachments` is `[{name, mimeType, data}]` with base64 `data` (see [Attaching images](#attaching-images)); `models` maps a role to one of its permitted AgentModels, and `continues` names a finished run from the same project whose branch and work this run builds on. `skipPlanning` starts with one task from the request and no planner step, unless the profile requires plan approval. `updateFromBase` merges the current base into the continued run's branch (see [Updating from the base branch](#updating-from-the-base-branch)); it needs `continues`, else `422`. A parent that is still running is refused with `409`; an unknown parent or one from another project with `422`. `branch` names the branch to publish to instead of a generated one; it is refused with `422` when it is not a valid branch name, is the project's default branch, is combined with `continues`, or already has commits that are not in the default branch, and with `502` when the repository cannot be read for that check. The check runs on the worker, so a worker must be running to start a run with `branch`; upgrade the worker before the API server |
| `GET /runs` | Recent runs with status |
| `GET /runs/{ns}/{uid}` | Run status |
| `GET /runs/{ns}/{uid}/change-request` | The newest pull or merge request from the run's branch, however it was opened, or `null`: `{number, url, title, state, checks, conflicts, review, mergedAt, mergeCommit}`. `state` is `draft`, `open`, `merged` or `closed`; `checks` is `passing`, `failing`, `pending`, `none`, or `unknown` when the credentials may not read check results. Looked up on the worker with the project's own access. `404` for an unknown run or project; `502` with the reason when the provider refuses |
| `POST /runs/{ns}/{uid}/publish` | Publish a finished run `{pullRequest}`: push its branch and, when asked, open or reuse its change request. The request is the approval; no decision is asked. `404` for an unknown run; `409` while it is still running, already being published, or its workspace is gone; `422` when the profile denies pushing or change requests; `502` when git fails |
| `POST /chats/route` | Route a message after a finished run `{namespace?, run, message, summary?, plan?, files?, clientMessageId?, attachments?}` and return `{kind, reply, pullRequest, error}`, where `kind` is `answer`, `publish`, `change`, `update` or `work`. `attachments` is `[{name, mimeType, data}]` with base64 `data`. The planner's runtime and model answer read-only and no run is started. `update` starts a continuing run with `updateFromBase`, merging the current base into the run's branch. If routing fails it returns `work` with `error` set. Like every agent step, routing stores a `usage` event with its token counts when the runtime reports them |
| `POST /runs/{ns}/{uid}/decisions/{id}` | Answer a decision `{approved, comment?, model?}`; `model` retries a failed step with another permitted model |
| `POST /runs/{ns}/{uid}/messages` | Send guidance `{text, interrupt?, clientMessageId?, attachments?}`; `attachments` is `[{name, mimeType, data}]` with base64 `data`; revises a pending decision |
| `POST /runs/{ns}/{uid}/stop` | Stop the run |
| `GET /runs/{ns}/{uid}/events` | Server-sent events; `?after=N`, `?follow=false` to read and close |

## CLI

| Command | Purpose |
| --- | --- |
| `epochvane validate PATH...` | Load and validate resources |
| `epochvane check-access -c CONFIG` | Try each project's clone, push, change request and check access and print how to fix what fails; `--project NAME` (repeatable) picks projects. Pushes and opens nothing. Exits `1` when something a run needs fails |
| `epochvane resolve RUN -c CONFIG` | Print the resolved run snapshot; `--branch <branch>` publishes to that branch instead of a generated one, as with `spec.branch` in an AgentRun file |
| `epochvane run RUN -c CONFIG` | Start a run and print its workflow id; `--model role=AgentModel` (repeatable) picks a permitted model per role, `--branch <branch>` publishes to that branch instead of a generated one, and `--attach <file>` (repeatable) attaches an image. An AgentRun file may name the run it continues with `spec.continues: <run uid>`, publish to a branch with `spec.branch`, skip planning with `spec.skipPlanning: true`, and update from the base with `spec.updateFromBase: true` (needs `spec.continues`); refusals are reported as errors |
| `epochvane status ID` | Show run phase, progress and pending decision |
| `epochvane decide ID DECISION --approve/--reject [--model M]` | Answer a pending decision; `--model` retries a failed step with another permitted model |
| `epochvane guide ID TEXT [--interrupt] [--attach <file>]` | Steer a run; `--interrupt` makes the running step continue its session with the guidance now, and `--attach <file>` (repeatable) attaches an image |
| `epochvane stop ID` | Stop a run |
| `epochvane worker [--sandbox local\|docker]` | Run the engine worker |
| `epochvane serve -c CONFIG` | Run the HTTP API |
| `epochvane logs UID [-f]` | Print or follow run events |

Commands that talk to Temporal (`run`, `status`, `decide`, `guide`, `stop`, `worker`, `serve`) take `--address`
(`TEMPORAL_ADDRESS`, default `localhost:7233`) and `--namespace` (`TEMPORAL_NAMESPACE`, default `default`).

### Worker options

| Option | Environment | Default | Purpose |
| --- | --- | --- | --- |
| `--sandbox local\|docker` | | `local` | Sandbox provider |
| `--image` | | `epochvane/capsule:dev` | Docker sandbox image |
| `--sandbox-network` | `EPOCHVANE_SANDBOX_NETWORK` | `bridge` | Docker network sandboxes join; must exist |
| `--allow-bridge-network` | `EPOCHVANE_ALLOW_BRIDGE_NETWORK` | off | Allow Docker's default `bridge` network |
| `--sandbox-cpus` | `EPOCHVANE_SANDBOX_CPUS` | `2` | CPU limit per sandbox |
| `--sandbox-memory` | `EPOCHVANE_SANDBOX_MEMORY` | `4g` | Memory limit per sandbox |
| `--workspaces` | | `.epochvane/workspaces` | Where run workspaces are cloned |
| `--events` | `EPOCHVANE_EVENTS` | `.epochvane/events` | Run event store; attached images are kept there too, under `attachments/` |
| `--address` | `TEMPORAL_ADDRESS` | `localhost:7233` | Temporal frontend |
| `--namespace` | `TEMPORAL_NAMESPACE` | `default` | Temporal namespace |
| `--model-proxy-listen` | `EPOCHVANE_MODEL_PROXY_LISTEN` | `127.0.0.1:8788` | Where the model proxy listens |
| `--model-proxy-url` | `EPOCHVANE_MODEL_PROXY_URL` | `http://` + listen address | Proxy URL handed to sandboxes; required with `--sandbox docker` |

## Sandbox security

Each run's repository is cloned with its git directory beside the worktree (`<workspaces>/<uid>.git`),
not inside it. Only the worktree is mounted read-write into the sandbox; the git directory is mounted
read-only at the same path, so agents can run `git status`, `git diff` and `git log` but cannot plant
hooks or config. The worker always runs git with an explicit `--git-dir` and `--work-tree`, hooks and
fsmonitor disabled and submodules ignored, so nothing an agent writes into the worktree (a `.git`
file or directory, a nested repository) is ever executed on the host. Workspaces created by older
versions, with a `.git` directory inside the worktree, are refused; delete them and start the run again.

Attached images are mounted read-only at `/attachments` in role sandboxes, and not at all in validation sandboxes.

### Model credentials

Model credentials never enter a sandbox. The worker runs a small reverse proxy for model traffic. For
every agent step it mints an opaque per-run token, valid only while that step's sandbox exists and
revoked when it is released, including on failure. The agent harness is configured with just the
proxy URL and that token. The proxy:

- accepts only live tokens, and only paths under the provider endpoint's path (typically `/v1/`),
  always forwarding to the configured endpoint's host;
- drops the inbound `Authorization`, `x-api-key`, cookies and hop-by-hop headers, then sets
  `Authorization: Bearer <key>` from the `secretRef`;
- never follows redirects (a 3xx becomes 502), streams responses (including SSE) through, scrubs
  upstream error bodies of the key and other credential-shaped strings, and logs no headers or bodies.

Tokens and keys are resolved inside activities and never appear in workflow inputs, results, history
or run events. Static API keys for OpenAI-compatible endpoints are supported today; other credential
types are planned.

The proxy listens on `--model-proxy-listen` (default `127.0.0.1:8788`, unreachable from containers).
With Docker sandboxes, bind it to the sandbox network's gateway address and set `--model-proxy-url`
to match; the worker refuses to start with Docker sandboxes and no proxy URL. Find the gateway with
`docker network inspect -f '{{(index .IPAM.Config 0).Gateway}}' <network>`. On Docker Desktop,
where the host cannot bind the network's gateway, this setup does not apply as is.

### Sandbox network

Docker's default `bridge` network lets sandboxes reach everything the host can, including its LAN,
so a Docker worker refuses it unless you pass `--allow-bridge-network`, refuses `host` outright, and
checks that the configured network exists. Give sandboxes a dedicated network and size
`--sandbox-cpus` and `--sandbox-memory` for the host. The two setups below are host configuration the operator applies;
Epochvane does not enforce or verify them. Both need host `INPUT` rules: even an `--internal`
network gives the host an address on its bridge, so without them a sandbox can reach every host
service listening on all interfaces. Name the bridge interface so the rules can match it.

**(a) Internal network plus the proxy (recommended).** No internet access; the only thing sandboxes
can reach is the model proxy on the network's gateway address. Use it for runs whose validation
needs no downloads.

```sh
docker network create --internal --subnet 172.30.0.0/24 \
  -o com.docker.network.bridge.name=epv-sandbox epochvane-sandbox

iptables -I INPUT -i epv-sandbox -j DROP
iptables -I INPUT -i epv-sandbox -d 172.30.0.1 -p tcp --dport 8788 -j ACCEPT

epochvane worker --sandbox docker --sandbox-network epochvane-sandbox \
  --model-proxy-listen 172.30.0.1:8788 --model-proxy-url http://172.30.0.1:8788
```

**(b) Internet-only egress plus the proxy.** For validation that downloads dependencies (`npm ci`, Go
modules). Use an ordinary bridge network with the same `INPUT` rules, plus `DOCKER-USER` rules that
drop private, link-local and CGNAT destinations, allow DNS to a resolver you choose, and accept
replies on established connections:

```sh
docker network create --subnet 172.31.0.0/24 \
  -o com.docker.network.bridge.name=epv-egress epochvane-egress

iptables -I INPUT -i epv-egress -j DROP
iptables -I INPUT -i epv-egress -d 172.31.0.1 -p tcp --dport 8788 -j ACCEPT

for range in 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 169.254.0.0/16 100.64.0.0/10; do
  iptables -I DOCKER-USER -i epv-egress -d "$range" -j DROP
done
iptables -I DOCKER-USER -i epv-egress -d <resolver-ip> -p udp --dport 53 -j ACCEPT
iptables -I DOCKER-USER -i epv-egress -d <resolver-ip> -p tcp --dport 53 -j ACCEPT
iptables -I DOCKER-USER -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
```

`-I` inserts at the top of a chain, so each accept is added after the drop it must precede. Mirror
the rules with `ip6tables` or disable IPv6 on the network, persist them with your distribution's
firewall tooling, and check them from a sandbox: the proxy answers, host services and LAN addresses
do not, and (in mode b) the internet does.

## Operating notes

- **Tool access.** `ToolAccessPolicy` and `CapabilityLease` are resolved into each run's snapshot and
  evaluated default-deny, but agent runtimes do not route their tool calls through the evaluator yet.
  Until they do, the OpenCode runtime is limited by its own permissions: planners and reviewers cannot
  edit or run commands, and web fetches are always denied.
- **Event redaction.** Credential-shaped strings, and the values of the worker's `*_API_KEY`, `*_TOKEN`,
  `*_SECRET` and `*_PASSWORD` environment variables, are masked before an event is stored, so they
  never reach the API or the Paseo Bridge.
- **Upgrading the worker.** Workflow changes are guarded with Temporal patches (`failure-gates`,
  `run-budget`, `continues`, `publish-on-request`, `skip-planning`, `check-each-task`,
  `update-from-base`, `blocked-plans`, `repeated-reviews`, `stop-messages`, `consumed-guidance`, `attachments`, `inherited-images`), and histories recorded
  before them are replayed in the test suite, so
  runs started on older code keep replaying after an upgrade and pick up failure gates for any later
  failure. Upgrade the worker before the API server and the Bridge. Runs
  started before this release still carry `maxRunDuration` as a Temporal execution timeout and are
  terminated at it; only new runs get the budget gate. Changes without a patch still need a drain:
  let in-flight runs finish (or reject their pending decisions) before upgrading.
- **Agent state.** `<workspaces>/<uid>.state/` holds each step's OpenCode sessions so retries can
  resume them. It never contains the git directory, and the per-run model token is scrubbed from it
  after every attempt (the token is also revoked when the attempt ends). Remove it with the workspace.

## Development

`make help` lists every target.

| Target | Purpose |
| --- | --- |
| `make setup` | Create the venv and install engine and plugin dependencies |
| `make check` | Lint, tests, plugin typecheck and plugin tests, as CI runs them |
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
