# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Repository credentials per project: `spec.repository.credentialsRef` names the secret whose token
  clones and pushes over `https` and opens and reads pull and merge requests, on GitHub and GitLab.
  `credentialsRef: shop-repo` is read from `SHOP_REPO_TOKEN` in the worker's environment. The field
  was accepted before but ignored: a project that sets it now fails with the variable's name until
  the token is there. Without it, the worker's own logins are used as before.
- `epochvane check-access`: tries each project's clone, push, change request and check access without
  changing anything, and prints how to fix what fails. It also says when this machine's own login,
  which Paseo's pull request panel uses, cannot see a repository its project token can.
- `GET /runs/{ns}/{uid}/change-request`: the state, checks, conflicts, review and merge of the pull or
  merge request from a run's branch, also when it was opened by hand. Upgrade the worker before the
  API server.
- Epochvane Bridge: the overview shows that status until the change request is merged or closed, and
  the chat says when it is merged, closed, conflicts or fails its checks.
- README: "Adding a project", from creating the repository to seeing its pull requests in Paseo.
- Image attachments: a run request, a follow-up or a steering message can carry images
  (`attachments` on `POST /runs`, `POST /chats/route` and `POST /runs/{ns}/{uid}/messages`,
  and `--attach <file>` on `epochvane run` and `epochvane guide`). Accepted types are PNG,
  JPEG, WebP and GIF, at most 8 per request and 10 MB each after decoding; others are
  refused with `422` and a sentence. Images are stored in `<events>/attachments/<run uid>/`,
  outside the repository, never committed or published, and a continuing run gets a copy of
  its parent's images. Role sandboxes mount them read-only at `/attachments` (validation
  sandboxes do not). The planner, the per-task check, the reviewer and the chat router are
  told the paths, and the planner writes what each task needs from an image into the task's
  instructions. `AgentModel` accepts `spec.vision` (default `false`); a builder sees the
  paths only when its model has vision, or when steering carried the image, and a request
  with images, and a continuing run whose parent had images, is always planned when the
  builder's model has no vision, even with `skipPlanning` and no new image. Events record
  each image's name, type and size, never its data. Guarded by new workflow patches,
  `attachments` and `inherited-images`, so runs without images replay unchanged.
- Epochvane Bridge: `prompt.image` is declared, and image parts on a first message, a
  follow-up or a steering message are sent as attachments. The chat shows `1 image attached`;
  when an image is refused, the message is not sent, its text stays in the chat with the
  reason, and a run in progress goes on.
- Per-task checks, off by default: a profile opts in with `spec.limits.checkEachTask: true`, and
  after each task the task's `test` runs in the validation sandbox and the reviewer role checks
  the task on its diff and test output alone. The reviewer returns one of five decisions:
  `accept` (next task), `fix` (issues go back to the implementer, up to `maxRepairRounds` per
  task), `revise` (unfinished tasks are planned again, keeping finished ones, up to
  `maxPlanRevisions` per run), `take over` (the `takeover` role finishes the task, if the profile
  has one) or `ask` (a `check-N` decision: approve to go on, guidance to fix, reject to end the
  run). A progress watchdog interrupts a builder that repeats test runs with the same failures
  and no newly passing test (`maxRepeatedTestRuns`, default 6) or writes scratch files outside
  the repository (`maxScratchFiles`, default 10) without progress, counting tool events only,
  and checks the task early with that evidence. Each check emits a `task.check` event
  (`data.state`: `looping`, `accepted`, `fixing`, `revised`, `taken_over` or `asked`), shown on
  the task's row in Epochvane Bridge. Guarded by a new workflow patch, `check-each-task`, which
  only runs with the option on, so profiles without it replay unchanged.
- Runs emit a `plan` event with the plan's summary and tasks, whether or not the plan needs
  approval (a new workflow patch, `plan-events`, so runs already in flight still replay).
- `agent.tool` events carry the tool call's detail: the file and unified diff of an edit, with lines
  added and removed, and the command, exit code and output tail of a shell call. Large values are
  cut, and the event store redacts them like every event.
- Epochvane Bridge: edits expand to their diff and shell calls show their output and exit code; the
  plan is a task list that advances as tasks start and finish, with repairs and the review as rows;
  each finished task lists its files with lines added and removed; the overview says when the run's
  changes cannot be shown in the chat's worktree.
- Epochvane Bridge: the chat's overview follows the run as it goes, not only when it ends: status,
  plan and publish decisions (Awaiting approval, Accepted, Rejected), lines and files changed,
  the latest validation round, and the review verdict. Reopened chats show them again, and
  replayed turns keep their footer metrics.
- Steering: runs accept guidance messages (`POST /runs/.../messages`, `epochvane guide`) that every
  later step follows. An interrupting message restarts the running step with it; a message while a
  plan or publish decision is pending revises the plan or applies the feedback before publishing.
- `epochvane stop` and `POST /runs/.../stop` end a run in the new `Stopped` phase.
- Agent and validation steps heartbeat, carrying the latest agent action, so they can be cancelled
  and a lost worker is detected within a minute.
- Run events start with the original request and include guidance; `?follow=false` reads events
  without following.
- Failure recovery: a failed agent step never fails the run. Transient failures (stalls, step
  timeouts, empty or truncated replies, upstream 5xx and rate limits, sandbox and git errors, lost
  workers) retry indefinitely with backoff capped at five minutes, and each retry resumes the same
  OpenCode session from state persisted per run and step. Hard failures (auth, unknown model,
  misconfiguration, three unparseable replies in a row) open a `failure-N` gate offering retry,
  retry with another permitted model, or abandon.
- Failures are classified (`timeout`, `empty_reply`, `model_error`, `runtime_crash`,
  `infrastructure`, `invalid_reply`) and raised as `epochvane.<kind>` errors with a redacted
  diagnostic: stderr tail, last OpenCode events, error events, exit code and elapsed time.
- Stall detection from model traffic: the model proxy records each run token's requests and streamed
  bytes, and a step is only stuck after neither it nor the runtime has shown progress for the role's
  `stallTimeout` (default `30m`).
- Events: `agent.retrying`, `agent.failed`, `agent.thinking` (a silent step that is still alive) and
  `decision.refused`.
- `AgentProfile` roles accept `timeout` (per-attempt ceiling, default `24h`), `stallTimeout`,
  `fallbackModelRef` (tried automatically before the gate) and `alternateModelRefs`. `AgentModel`
  accepts `maxOutputTokens`.
- Decisions accept `model` (API, `epochvane decide --model`); run status reports `failure` and the
  per-role `models` chosen at failure gates.
- Epochvane Bridge shows retries and failures in the chat and presents failure and budget gates as
  permission prompts; the chat stays usable while they wait.
- A step whose worker was killed or lost announces its retry (`agent.retrying` with `lost`), and its
  OpenCode session id is kept in the step's state directory so even a hard-killed attempt resumes.
- `GET /profiles` lists each profile with the model each role uses. Epochvane Bridge offers them in
  Paseo's model picker beside **Project default**; the choice is saved with the chat and applied to
  the next run.
- Per-role models: `POST /runs` accepts `models` and `epochvane run`/`resolve` take
  `--model role=AgentModel`, choosing one of the role's permitted models for the whole run; any
  other model is refused. `GET /profiles` lists each role's permitted `choices` and
  `GET /projects` each project's default profile. Epochvane Bridge adds Planner, Implementer and
  Reviewer selectors to the composer.
- Checkpoints: after each task a commit is recorded on `refs/epochvane/checkpoint` in the run's git
  directory, chained on the previous one, and a `checkpoint` event reports the commit and changed
  files. Epochvane Bridge fast-forwards the chat's worktree to each checkpoint when it is clean and
  its branch is an ancestor, so Paseo's change counts and diff show the run's work.
- Follow-ups: `AgentRun` accepts `spec.continues`, naming a finished run whose branch and work this
  run builds on (also `continues` on `POST /runs`). A continuing run starts from the parent's
  branch, base commit and latest checkpoint files; when it publishes it pushes to the parent's
  published branch and updates its open change request instead of opening a second one, so the
  result is one cumulative diff against the original base. With `push: OnRequest` it pushes
  nothing, so the change request is only updated when you ask to push. A parent that is still running is refused with `409`; an unknown
  parent or one from another project with `422`. The workspace setup runs under a new workflow
  patch, `continues`, which only continuing runs record, so existing runs replay unchanged.
- Epochvane Bridge: a message after a run finishes is routed against the chat's last run, so a
  question is answered without a new run, a publishing request publishes it, a small change starts
  a continuing run with planning skipped, and larger work starts a continuing run that updates its
  change request when the run publishes; with `push: OnRequest` the continuing run pushes nothing,
  so the change request is only updated when you ask to push. A new chat or a project switch
  starts fresh. A parent that is still closing over
  is retried briefly (`409`).
- `OnRequest` approvals: `approvals.push` and `approvals.pullRequest` accept `OnRequest`. With
  `push: OnRequest` a run asks nothing: it ends `Completed` with its work committed on its local
  branch and in its checkpoint, pushes nothing, and closes with a short message saying what
  changed. With only `pullRequest: OnRequest`, a run that pushes does not open a change request.
  Both still default to `Required`; the change is guarded by a new workflow patch,
  `publish-on-request`.
- Publish on request: `POST /runs/{namespace}/{uid}/publish` with `{pullRequest}` pushes a
  finished run's branch and opens or reuses its change request, and the request is the approval.
  It refuses with `404` for an unknown run, `409` while the run is still running, already being
  published, or its workspace is gone, `422` when the profile denies pushing or change requests,
  and `502` when git fails.
- Chat routing: `POST /chats/route` takes a message and the latest run's summary, plan and changed
  files, and the planner's runtime and model answer read-only with one of `answer`, `publish`,
  `change` or `work`, without starting a run. If routing fails it returns `work` with `error` set.
  Every agent step, including routing, stores a `usage` event with its token counts when the
  runtime reports them.
- `POST /runs` accepts `skipPlanning` (`spec.skipPlanning` in an AgentRun file): the run starts
  with one task from the request and no planner step, unless the profile requires plan approval.
  The change is guarded by a new workflow patch, `skip-planning`.
- Runs may name the branch they publish to: `branch` on `POST /runs`, `spec.branch` in an
  AgentRun file, and `--branch` on `epochvane run` and `epochvane resolve`; without it the name
  is generated as before. The branch is refused with `422` when it is not a valid branch name,
  is the project's default branch, is combined with `continues`, or already has commits that
  are not in the default branch, and with `502` when the repository cannot be read for that
  check; the check runs on the worker, so a worker must be running to start a run with `branch`
  and the worker should be upgraded before the API server. The push is never forced, so a push
  to the branch while the run works rejects the run's push and the publish fails. Runs with
  `branch`, and runs that continue them, publish their checkpoint commits, one per task; other
  runs still publish a single commit. `GET /projects` also returns `defaultBranch`.
  `AgentRunWorkflow` is unchanged, so runs already in flight replay as before and no new
  workflow patch is needed.
- Epochvane Bridge: when a chat starts a new run in a worktree, it sends the worktree's branch
  if the checkout's `origin` is the project's repository and the branch is not the default
  branch; a follow-up in the same chat keeps publishing to its parent's branch. After a push,
  the Bridge fetches the branch and fast-forwards the chat's worktree with `git merge --ff-only`,
  only when it is clean and on that branch; otherwise it leaves the worktree alone and the chat
  says why, so Paseo's own Changes view and pull request status, an editor or `gh pr status`
  show the run's work with no Epochvane-specific status. A new chat in a worktree whose branch
  already has published, unmerged commits is refused; continue in the original chat or use a
  new worktree.
- Update from the base: a follow-up asking to update, sync, rebase or resolve conflicts with the
  base branch is routed as `update` and starts a continuing run with `updateFromBase`
  (`spec.updateFromBase` in an AgentRun file; needs `continues`, else `422`). The worker merges
  the current base into the run's branch on the host, outside the sandbox. A clean merge is
  committed with two parents and validated, with no agent step unless validation fails or you
  send guidance. With conflicts, the builder gets one task to remove the conflict markers in
  the conflicted files, keeping both sides' intent; Epochvane then commits the merge with both
  parents and the reviewer checks only the resolved content. If markers remain after the
  repair rounds, a `conflicts-N` decision asks. Publishing follows the profile's approvals,
  with no plan to approve; a published branch is never rebased or force-pushed and an
  unfinished merge is never published. Guarded by a new workflow patch, `update-from-base`.
- Blocked plans: when the planner finds a request needs something a run cannot do, it returns
  `blocked` with the reason and the run opens a `blocked-N` decision instead of planning around
  it, starting no task. Guarded by a new workflow patch, `blocked-plans`.
- Repeated reviews: when a review repeats the previous round's issue (the reviewer's typed
  `repeats` field) and the change since did not affect it, the run stops repairing and opens a
  `repeated-N` decision naming the repeated issue, offering accept as is, stop, or guidance
  instead of another repair round or the takeover role. Guarded by a new workflow patch,
  `repeated-reviews`.
- Stop messages: a chat message that only says stop (such as "stop" or "cancel this") stops
  the run like the Stop button and says so in the chat, instead of steering the current step.
  Guarded by a new workflow patch, `stop-messages`.

### Changed
- Messages after a finished run are handled conversationally in Epochvane Bridge: every such
  message gets a short reply first, then it is answered, published, made as a small change with
  planning skipped, or planned as a continuing run. A run's closing message is a summary in plain
  sentences, not the raw review JSON.
- A refused continuing run now appears as a failed turn in Epochvane Bridge, instead of only a
  message reported in the chat.
- Plans no longer wait for approval by default (`approvals.plan` defaults to `NotRequired`): a run
  goes from plan to implementation and you steer it with messages. Set `plan: Required` on a
  profile to keep the plan gate. Publishing still asks by default.
- Epochvane Bridge is now a Paseo agent provider: each run is a native chat with permission prompts
  for decisions, steering, stop and resume. The separate runs screens and the decision poller are
  removed.
- `GET /projects` returns each project's name and repository.
- `maxRunDuration` is a soft budget: an exceeded run asks to continue or abandon (`budget-N`) instead
  of being terminated by a Temporal execution timeout.
- An interrupting message restarts the running step by continuing its agent session with the new
  guidance, instead of starting the step over.
- The OpenCode step timeout is now a `24h` ceiling (was `45m`); stalls are detected separately.
- OpenCode runs with `--thinking`, so reasoning counts as progress, and a step timeout keeps the
  output produced so far for the diagnostic.
- The `repairs-N` decision for a used-up repair budget now says plainly that approving runs more
  repair rounds.
- Generated branches are named after the request, for example
  `epochvane/add-basket-totals-5e08724a`, instead of
  `epochvane/run-5e08724a-5e08724a`. Pull and merge requests take their title from the planner and a
  description with the summary, the changes and the original request, and commits are titled after the
  change or the task instead of the run id. A continuing run keeps the title and adds its changes to the
  description used if a change request is opened later; one that is already open is not rewritten.
  Existing runs and requested branches keep their names. The worker and the API server must be
  upgraded together.

### Fixed
- Guidance already used at a `repeated-N` or `repairs-N` decision is not applied again as feedback
  at the publish decision (or for `push: OnRequest`) after the next repeated review is accepted;
  guidance sent later still is. Guarded by a new workflow patch, `consumed-guidance`.
- A chat message that only looks like a stop request after dropping digits or non-ASCII letters
  (such as "cancel #12") no longer stops the run.
- `completedTasks` counts tasks, not repair rounds, so it never exceeds `totalTasks`.
- Epochvane Bridge: decision prompts for repairs, repeated reviews, blocked plans and
  unresolved conflicts were shown with the "Proposed plan" heading; they now name the decision.
- A follow-up now starts from the base its parent ended with, not the base recorded when the
  parent started.
- Paseo plugin: a message sent while a run works steers the step in progress even when Paseo
  shows the chat as idle (as it can after a plugin reload); it was queued for the next step. A
  message at a decision is still feedback for that decision.
- Reviewing a change whose diff exceeded 128 KiB failed with "Argument list too long" and retried
  forever, because the review prompt carried the whole diff as one command-line argument. The
  prompt now carries whole per-file diffs up to 48 KB and lists the remaining files for the
  reviewer to read; a prompt over 120 KB fails at once into the failure gate, and `E2BIG` is no
  longer retried.
- Epochvane Bridge: typing a message while a run worked stopped the run and started a new one,
  because Paseo interrupts the turn before delivering a typed message. The run now keeps going and
  the message interrupts the current step; only an interrupt with no message after it stops the run.
- OpenCode failures no longer discard stderr and stdout, and their diagnostics are redacted with the
  run's token before they reach events, workflow history or logs.
- Opening a pull or merge request names the repository explicitly (`--repo`), so `gh` and `glab`
  no longer depend on discovering it from the trusted git directory's remotes.
- A retried publish no longer reports "not pushed" when the commit was made on the first attempt.
- A change request that cannot be opened is reported in the publication (`error`) and as an event,
  instead of failing silently.
- Following run events sends a keep-alive every 15 seconds, so idle streams are not dropped by
  client timeouts.

### Security
- The Docker sandbox no longer passes an agent step's environment as `docker exec --env`
  arguments, which exposed OpenCode's config and the run's model token in the host's process list
  while a step ran. It goes through an owner-only temporary file (`--env-file`) removed when the
  command ends.
- Workflow actions are pinned to commit SHAs, CI runs with a read-only token, and checkouts do not
  keep credentials. Dependabot watches actions, Python, npm and image dependencies.
- `SECURITY.md` describes private vulnerability reporting.

## [0.1.0] - 2026-12-18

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
- `--namespace` (`TEMPORAL_NAMESPACE`, default `default`) on `run`, `status`, `decide`, `worker` and
  `serve` selects the Temporal namespace.

### Changed
- Epochvane Bridge requires Paseo `>=0.21.4` (was `>=0.21.6`) and is typechecked against the 0.21.4
  plugin API, which it fully supports.

### Security
- Run workspaces keep their git directory outside the sandbox mount (`<workspaces>/<uid>.git`), mounted
  read-only into Docker sandboxes. Host git always uses the trusted git directory with hooks and
  fsmonitor disabled, and refuses to stage nested repositories, so an agent can no longer run code on
  the worker through `.git` hooks, config or a tampered `.git` pointer. Pull request tooling gets the
  same pinned git environment. Workspaces from older versions are refused with a clear error.
- `epochvane worker --sandbox-network`, `--sandbox-cpus` and `--sandbox-memory`
  (`EPOCHVANE_SANDBOX_NETWORK`, `EPOCHVANE_SANDBOX_CPUS`, `EPOCHVANE_SANDBOX_MEMORY`) choose the Docker
  network and resource limits for sandboxes instead of always using `bridge`.
- Model credentials no longer enter sandboxes. The worker runs a credential-injecting model proxy
  (`--model-proxy-listen`, `--model-proxy-url`; `EPOCHVANE_MODEL_PROXY_LISTEN`,
  `EPOCHVANE_MODEL_PROXY_URL`) behind the new `models.ModelGateway` port. Each agent step gets a
  per-run token, revoked when its sandbox is released; the OpenCode config carries only the proxy URL
  and that token. The proxy allows only the endpoint's host and path, replaces inbound auth headers,
  refuses redirects, streams SSE and scrubs credentials from upstream errors. Docker workers require
  `--model-proxy-url`. `httpx` is now a runtime dependency.
- `epochvane worker --sandbox docker` refuses Docker's default `bridge` network unless
  `--allow-bridge-network` (`EPOCHVANE_ALLOW_BRIDGE_NETWORK`) is set, refuses the `host` network, and
  fails fast when the configured network does not exist. The README quick start uses an internal
  network with the model proxy.
- Run events are redacted before they are stored: credential-shaped strings and the values of the
  worker's secret-named environment variables are masked, so they never reach the API or the Bridge.
- The README and agent guide now state that tool access policies are not yet enforced inside agent
  runtimes, and document how to upgrade a worker without failing in-flight runs.
