import type {
  ProviderEvent,
  ProviderInput,
  ProviderPersistence,
} from "@getpaseo/plugin/server/provider";
import assert from "node:assert/strict";
import { test } from "node:test";
import { isTerminal, type RunEvent } from "../shared/epochvane";
import { ApiError, type EpochvaneApi } from "../server/api";
import { createEpochvaneProvider, permissionRequest } from "../server/provider";
import { timelineItem } from "../server/timeline";

const RUN = { namespace: "epochvane", uid: "run-1" };
const PATH = "/runs/epochvane/run-1";

const FAILURE = {
  kind: "model_error",
  step: "plan",
  role: "planner",
  model: "local-planner",
  message: "opencode error: forbidden (status 403)",
  diagnostic: "stderr (tail):\napiKey [redacted]",
};

const PENDING = {
  id: "failure-1",
  summary: "plan (planner, local-planner) failed: model_error",
  kind: "failure",
  failure: FAILURE,
  models: ["local-coder"],
};

const BIG = { name: "big", model: "big" };
const FAST = { name: "fast", model: "big:fast" };
const SMALL = { name: "small", model: "small" };

class FakeApi {
  posts: Array<{ path: string; body: unknown }> = [];
  status: Record<string, unknown> = {
    phase: "Planning",
    pendingDecision: null,
    publication: null,
  };
  reject?: (path: string) => Error | undefined;
  profiles = [
    {
      name: "default",
      roles: { planner: "big", implementer: "big:fast", reviewer: "big" },
      choices: {
        planner: [BIG, FAST],
        implementer: [FAST, BIG],
        reviewer: [BIG, FAST],
      },
    },
    {
      name: "small",
      roles: { planner: "small", implementer: "small", reviewer: "small" },
      choices: { planner: [SMALL], implementer: [SMALL], reviewer: [SMALL] },
    },
  ];
  profileQueries: string[] = [];
  projects: Array<{ name: string; repository: string; profile: string; defaultBranch?: string }> = [
    { name: "demo", repository: "r", profile: "default" },
  ];
  runUids: string[] = ["run-1", "run-2", "run-3"];
  usable: Record<string, boolean> = {};
  statuses: Record<string, unknown> = {};
  history: Record<string, RunEvent[]> = {};
  routes: unknown[] = [];
  publication?: unknown;
  private listener?: (event: RunEvent) => void;
  private seq = 0;

  async get<T>(path: string): Promise<T> {
    if (path === "/projects") return this.projects as T;
    if (path.startsWith("/profiles")) {
      this.profileQueries.push(path);
      return this.profiles as T;
    }
    const match = /^\/runs\/epochvane\/(run-\d+)$/.exec(path);
    if (match && this.statuses[match[1]]) return this.statuses[match[1]] as T;
    return this.status as T;
  }

  async post<T>(path: string, body: unknown = {}): Promise<T> {
    const refused = this.reject?.(path);
    if (refused) throw refused;
    this.posts.push({ path, body });
    if (path === "/chats/route") return (await (this.routes.shift() ?? {})) as T;
    if (path.endsWith("/publish"))
      return (
        this.publication ?? {
          branch: "epochvane/run-1",
          pushed: true,
          url: "https://example.test/pull/1",
          error: null,
        }
      ) as T;
    if (path !== "/runs") return {} as T;
    const uid = this.runUids.shift() ?? `run-${this.posts.length}`;
    // a created run is not usable until it reaches a terminal phase
    delete this.usable[uid];
    return { namespace: "epochvane", uid } as T;
  }

  events(
    run: unknown,
    options: { signal?: AbortSignal; follow?: boolean },
    onEvent: (event: RunEvent) => void,
  ): Promise<void> {
    this.listener = onEvent;
    const uid = uidOf(run);
    if (this.usable[uid])
      onEvent({
        run: uid,
        seq: 0,
        at: new Date(0).toISOString(),
        kind: "phase",
        message: "Completed",
        role: null,
        step: null,
        data: {},
      });
    const history = this.history[uid];
    if (history && !options.signal?.aborted)
      for (const event of history) onEvent(event);
    if (!options.follow && history) return Promise.resolve();
    return new Promise((resolve) =>
      options.signal?.addEventListener("abort", () => resolve(), {
        once: true,
      }),
    );
  }

  push(
    kind: string,
    message: string,
    step: string | null = null,
    data = {},
    run = RUN.uid,
  ): void {
    this.seq += 1;
    const event: RunEvent = {
      run,
      seq: this.seq,
      at: new Date(0).toISOString(),
      kind,
      message,
      role: null,
      step,
      data,
    };
    if (kind === "phase" && isTerminal(message)) this.usable[run] = true;
    if (run !== RUN.uid)
      (this.history[run] ??= []).push(event);
    this.listener?.(event);
  }
}

function uidOf(run: unknown): string {
  return typeof run === "object" && run !== null && "uid" in run
    ? String(run.uid)
    : RUN.uid;
}

async function started(
  stopGraceMs = 50,
  capabilities = ["prompt.message", "prompt.steer", "permission"],
) {
  const api = new FakeApi();
  const events: ProviderEvent[] = [];
  const provider = createEpochvaneProvider({
    api: api as unknown as EpochvaneApi,
    namespace: async () => "epochvane",
    origin: async () => undefined,
    stopGraceMs,
    // a clean worktree, so no test depends on where it runs (CI's /repo is no git worktree)
    git: async (_cwd, args) => (args[0] === "rev-parse" && args[1] === "HEAD" ? "b".repeat(40) : ""),
  });
  const connection = await provider.connect({ versions: [1], capabilities });
  connection.onEvent((event) => void events.push(event));
  const send = async (input: ProviderInput) => {
    await connection.send(input);
    await settle();
  };
  await send({
    type: "session.open",
    requestId: "open",
    sessionId: "s1",
    history: "skip",
    config: {
      cwd: "/repo",
      env: {},
      mcpServers: {},
      settings: {},
      providerOptions: { project: "demo" },
      persist: true,
    },
  });
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m1",
      delivery: "auto",
      input: {
        type: "message",
        content: [{ type: "text", text: "Write a report" }],
      },
    },
  });
  return { api, events, send, connection };
}

async function startedWithPersistence(
  persistence: ProviderPersistence | undefined,
  options: Record<string, string>,
  deps: Omit<Partial<Parameters<typeof createEpochvaneProvider>[0]>, "api"> & { api?: FakeApi } = {},
) {
  const api = deps.api ?? new FakeApi();
  const events: ProviderEvent[] = [];
  const { api: _ignored, ...providerDeps } = deps;
  void _ignored;
  const provider = createEpochvaneProvider({
    api: api as unknown as EpochvaneApi,
    namespace: async () => "epochvane",
    origin: async () => undefined,
    stopGraceMs: 50,
    ...providerDeps,
    git: async (_cwd, args) => (args[0] === "rev-parse" && args[1] === "HEAD" ? "b".repeat(40) : ""),
  });
  const connection = await provider.connect({ versions: [1], capabilities: ["prompt.message"] });
  connection.onEvent((event) => void events.push(event));
  const send = async (input: ProviderInput) => {
    await connection.send(input);
    await settle();
  };
  await send({
    type: "session.open",
    requestId: "open",
    sessionId: "s1",
    history: "skip",
    persistence,
    config: { cwd: "/repo", env: {}, mcpServers: {}, settings: {}, providerOptions: options, persist: true },
  });
  const prompt = (id: string) =>
    send({
      type: "session.prompt",
      sessionId: "s1",
      prompt: { clientMessageId: id, delivery: "auto", input: { type: "message", content: [{ type: "text", text: "Do it" }] } },
    });
  return { api, events, send, connection, prompt };
}

async function inWorktree(
  branch: string,
  options?: { origin?: string; defaultBranch?: string },
) {
  const api = new FakeApi();
  api.projects = [
    {
      name: "demo",
      repository: "git@github.com:acme/app.git",
      profile: "default",
      ...(options && "defaultBranch" in options
        ? { defaultBranch: options.defaultBranch }
        : { defaultBranch: "main" }),
    },
  ];
  const events: ProviderEvent[] = [];
  const provider = createEpochvaneProvider({
    api: api as unknown as EpochvaneApi,
    namespace: async () => "epochvane",
    origin: async () => options?.origin ?? "https://github.com/acme/app",
    stopGraceMs: 50,
    git: async (_cwd, args) => {
      if (args[0] === "branch" && args[1] === "--show-current") return `${branch}\n`;
      if (args[0] === "rev-parse" && args[1] === "HEAD") return "b".repeat(40);
      return "";
    },
  });
  const connection = await provider.connect({
    versions: [1],
    capabilities: ["prompt.message"],
  });
  connection.onEvent((event) => void events.push(event));
  const send = async (input: ProviderInput) => {
    await connection.send(input);
    await settle();
  };
  await send({
    type: "session.open",
    requestId: "open",
    sessionId: "s1",
    history: "skip",
    config: {
      cwd: "/repo",
      env: {},
      mcpServers: {},
      settings: {},
      providerOptions: { project: "demo" },
      persist: true,
    },
  });
  const prompt = (id: string) =>
    send({
      type: "session.prompt",
      sessionId: "s1",
      prompt: {
        clientMessageId: id,
        delivery: "auto",
        input: { type: "message", content: [{ type: "text", text: "Do it" }] },
      },
    });
  return { api, events, send, connection, prompt };
}

function runBody(api: FakeApi, index = 0): Record<string, unknown> {
  const post = api.posts.filter((p) => p.path === "/runs")[index];
  return post?.body as Record<string, unknown>;
}

function settle(): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, 10));
}

function held<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

function permissions(events: ProviderEvent[]) {
  return events.flatMap((event) =>
    event.type === "session.permission" ? [event.request] : [],
  );
}

function turns(events: ProviderEvent[]) {
  return events.flatMap((event) =>
    event.type === "session.turn" ? [event] : [],
  );
}

function assistantText(
  items: ReturnType<typeof timelineItems>,
  id: string,
): string | undefined {
  const item = items.find((entry) => entry.id === id);
  return item?.type === "assistant_message" ? item.text : undefined;
}

function timelineItems(events: ProviderEvent[]) {
  return events.flatMap((e) => (e.type === "timeline.item" ? [e.item] : []));
}

test("a failure gate becomes a decision prompt and keeps the turn open", async () => {
  const { api, events, send, connection } = await started();
  api.push(
    "agent.failed",
    "forbidden [model_error]; giving up after 1 attempt",
    "plan",
  );
  api.push("phase", "AwaitingDecision");
  api.push("decision.requested", PENDING.summary, "failure-1", {
    kind: "failure",
    failure: FAILURE,
    models: ["local-coder"],
  });
  await settle();

  const [prompt] = permissions(events);
  assert.equal(prompt.id, "failure-1");
  assert.equal(prompt.name, "failure");
  assert.match(prompt.title ?? "", /plan failed \(model_error\)/);
  assert.deepEqual(
    prompt.actions?.map((action) => [action.id, action.behavior]),
    [
      ["retry", "allow"],
      ["retry:local-coder", "allow"],
      ["abandon", "deny"],
    ],
  );
  assert.deepEqual(
    turns(events).map((turn) => turn.state),
    ["started"],
  );

  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "steer",
      input: { type: "message", content: [{ type: "text", text: "Be brief" }] },
    },
  });
  assert.deepEqual(api.posts.at(-1), {
    path: `${PATH}/messages`,
    body: { text: "Be brief", interrupt: true, clientMessageId: "m2" },
  });

  await send({
    type: "session.permission",
    sessionId: "s1",
    permissionId: "failure-1",
    response: { behavior: "allow", selectedActionId: "retry:local-coder" },
  });
  assert.deepEqual(api.posts.at(-1), {
    path: `${PATH}/decisions/failure-1`,
    body: { approved: true, comment: "", model: "local-coder" },
  });
  await connection.close();
});

test("a message typed mid-turn guides the same run instead of stopping it", async () => {
  const { api, events, send, connection } = await started();
  api.push("phase", "AwaitingDecision");
  api.push("decision.requested", PENDING.summary, "failure-1", {
    kind: "failure",
    failure: FAILURE,
    models: ["local-coder"],
  });
  api.status = { ...api.status, pendingDecision: PENDING };
  await settle();

  await send({ type: "session.interrupt", requestId: "i1", sessionId: "s1" });
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "What is the status?" }] },
    },
  });
  await new Promise((resolve) => setTimeout(resolve, 100));

  const paths = api.posts.map((post) => post.path);
  assert.ok(!paths.includes(`${PATH}/stop`));
  assert.equal(paths.filter((path) => path === "/runs").length, 1);
  assert.deepEqual(api.posts.at(-1), {
    path: `${PATH}/messages`,
    body: { text: "What is the status?", interrupt: true, clientMessageId: "m2" },
  });
  assert.deepEqual(
    turns(events).map((turn) => turn.state),
    ["started", "canceled", "started"],
  );
  assert.deepEqual(
    permissions(events).map((prompt) => prompt.id),
    ["failure-1", "failure-1"],
  );
  await connection.close();
});

test("an interrupt with no message after it stops the run", async () => {
  const { api, send, connection } = await started();
  await send({ type: "session.interrupt", requestId: "i1", sessionId: "s1" });
  assert.ok(!api.posts.some((post) => post.path === `${PATH}/stop`));
  await new Promise((resolve) => setTimeout(resolve, 100));
  assert.equal(api.posts.at(-1)?.path, `${PATH}/stop`);
  await connection.close();
});

test("abandoning ends the turn as failed with the failure", async () => {
  const { api, events, send, connection } = await started();
  api.push("decision.requested", PENDING.summary, "failure-1", {
    kind: "failure",
    failure: FAILURE,
    models: [],
  });
  await settle();
  await send({
    type: "session.permission",
    sessionId: "s1",
    permissionId: "failure-1",
    response: {
      behavior: "deny",
      selectedActionId: "abandon",
      message: "nope",
    },
  });
  assert.deepEqual(api.posts.at(-1), {
    path: `${PATH}/decisions/failure-1`,
    body: { approved: false, comment: "" },
  });

  api.status = {
    phase: "Failed",
    pendingDecision: null,
    publication: null,
    failure: FAILURE,
  };
  api.push("phase", "Failed");
  await settle();
  const last = turns(events).at(-1);
  assert.equal(last?.state, "failed");
  assert.equal(
    last?.state === "failed" && last.error?.message,
    "plan failed (model_error): opencode error: forbidden (status 403)",
  );
  await connection.close();
});

test("a refused model asks again", async () => {
  const { api, events, send, connection } = await started();
  api.status = {
    phase: "AwaitingDecision",
    pendingDecision: PENDING,
    publication: null,
  };
  api.push("decision.requested", PENDING.summary, "failure-1", {
    kind: "failure",
    failure: FAILURE,
    models: ["local-coder"],
  });
  await settle();
  api.reject = () => new ApiError("model x is not permitted", 422);
  await send({
    type: "session.permission",
    sessionId: "s1",
    permissionId: "failure-1",
    response: { behavior: "allow", selectedActionId: "retry:x" },
  });

  assert.equal(permissions(events).length, 2);
  assert.ok(
    events.some(
      (event) =>
        event.type === "session.notice" &&
        /not permitted/.test(event.notice.description ?? ""),
    ),
  );
  await connection.close();
});

test("only finished phases are terminal", () => {
  assert.equal(isTerminal("AwaitingDecision"), false);
  assert.equal(isTerminal("Reviewing"), false);
  assert.equal(isTerminal("Failed"), true);
  assert.equal(isTerminal("Stopped"), true);
});

test("retries and failures are visible in the timeline", () => {
  const event = (kind: string, message: string, data = {}): RunEvent => ({
    run: "r",
    seq: 1,
    at: "",
    kind,
    message,
    role: "planner",
    step: "plan",
    data,
  });
  assert.deepEqual(
    timelineItem(
      event(
        "agent.retrying",
        "stalled [timeout]; resuming the session (attempt 2)",
      ),
    ),
    {
      type: "notification",
      id: "r-1",
      level: "warning",
      message:
        "planner/plan: stalled [timeout]; resuming the session (attempt 2)",
    },
  );
  const requested = timelineItem(
    event("decision.requested", "plan failed", { kind: "failure" }),
  );
  assert.equal(
    requested?.type === "assistant_message" &&
      requested.text.startsWith("**Step failed**"),
    true,
  );
  const answered = timelineItem({
    ...event("decision.answered", "retry with local-coder"),
    step: "failure-1",
  });
  assert.equal(
    answered?.type === "notification" && answered.message,
    "failure-1: Retrying with local-coder",
  );
});

test("a used-up budget asks to continue or abandon", () => {
  const request = permissionRequest({
    id: "budget-1",
    summary: "the run has used its 4:00:00 maxRunDuration budget",
    kind: "budget",
    models: [],
  });
  assert.equal(request.name, "budget");
  assert.deepEqual(
    request.actions?.map((action) => [action.id, action.behavior]),
    [
      ["continue", "allow"],
      ["abandon", "deny"],
    ],
  );
});

test("a task check decision asks to go on or end the run", () => {
  const request = permissionRequest({
    id: "check-1",
    summary: "s",
    kind: "approval",
    models: [],
  });
  assert.equal(request.id, "check-1");
  assert.equal(request.name, "check");
  assert.equal(request.kind, "other");
  assert.equal(request.title, "This task needs your decision. Go on?");
  assert.equal(
    request.description,
    "Go on with the task as it is, or end the run. Reply in the chat to have the task fixed instead.",
  );
  assert.deepEqual(
    request.actions?.map((action) => [action.id, action.label, action.behavior, action.variant]),
    [
      ["approve", "Go on", "allow", "primary"],
      ["reject", "End run", "deny", "danger"],
    ],
  );
});

test("repairs, repeated, blocked and conflicts decisions are named for their subject", () => {
  const cases = [
    {
      subject: "repairs",
      title: "Repair rounds used up. Run more?",
      description:
        "Approving runs more repair rounds. Reply in the chat to steer the next one, or end the run.",
      approveLabel: "Run more rounds",
      rejectLabel: "End run",
    },
    {
      subject: "repeated",
      title: "The review keeps asking for the same thing. Accept it as it is?",
      description:
        "Accept the change as it is, or stop the run. Reply in the chat with guidance to have it changed.",
      approveLabel: "Accept as is",
      rejectLabel: "Stop run",
    },
    {
      subject: "blocked",
      title: "A run cannot do this request. Plan again?",
      description:
        "Reply in the chat to plan again with your guidance, plan again as it is, or end the run.",
      approveLabel: "Plan again",
      rejectLabel: "End run",
    },
    {
      subject: "conflicts",
      title: "Conflicts are still unresolved. Try again?",
      description:
        "Try again, or end the run. Reply in the chat to steer the resolution.",
      approveLabel: "Try again",
      rejectLabel: "End run",
    },
  ];
  for (const { subject, title, description, approveLabel, rejectLabel } of cases) {
    const request = permissionRequest({
      id: `${subject}-1`,
      summary: "s",
      kind: "approval",
      models: [],
    });
    assert.equal(request.id, `${subject}-1`);
    assert.equal(request.name, subject);
    assert.equal(request.kind, "other");
    assert.equal(request.title, title);
    assert.equal(request.description, description);
    assert.deepEqual(
      request.actions?.map((action) => [
        action.id,
        action.label,
        action.behavior,
        action.variant,
      ]),
      [
        ["approve", approveLabel, "allow", "primary"],
        ["reject", rejectLabel, "deny", "danger"],
      ],
    );
  }
});

test("a repeated review decision offers no more rounds", () => {
  const request = permissionRequest({
    id: "repeated-1",
    summary: "s",
    kind: "approval",
    models: [],
  });
  const shown = [request.title, request.description, ...(request.actions ?? []).map((a) => a.label)]
    .join(" ");
  assert.ok(!/rounds/i.test(shown));
});

test("a repeated decision shows as a repeated issue in the timeline", () => {
  const item = timelineItem({
    run: "r",
    seq: 1,
    at: "",
    kind: "decision.requested",
    message: "The same issue again.",
    role: null,
    step: "repeated-1",
    data: {},
  });
  assert.equal(item?.type === "assistant_message" && item.text.includes("The review repeats an issue"), true);
});

test("decision headings name repairs, blocked and conflicts in the timeline", () => {
  const headings: Array<[string, string]> = [
    ["repairs-1", "Repair rounds used up"],
    ["blocked-1", "A run cannot do this"],
    ["conflicts-1", "Conflicts left to resolve"],
  ];
  for (const [step, heading] of headings) {
    const item = timelineItem({
      run: "r",
      seq: 1,
      at: "",
      kind: "decision.requested",
      message: "s",
      role: null,
      step,
      data: {},
    });
    assert.equal(item?.type === "assistant_message" && item.text.includes(heading), true, step);
  }
});

test("a plan decision still asks to approve the plan", () => {
  const request = permissionRequest({
    id: "plan-1",
    summary: "s",
    kind: "approval",
    models: [],
  });
  assert.equal(request.name, "plan");
  assert.equal(request.title, "Approve this plan?");
});

async function opened(model?: string, options: Record<string, string> = {}) {
  const api = new FakeApi();
  const events: ProviderEvent[] = [];
  const provider = createEpochvaneProvider({
    api: api as unknown as EpochvaneApi,
    namespace: async () => "epochvane",
    origin: async () => undefined,
  });
  const connection = await provider.connect({
    versions: [1],
    capabilities: ["prompt.message", "session.configure", "session.persistence"],
  });
  connection.onEvent((event) => void events.push(event));
  const send = async (input: ProviderInput) => {
    await connection.send(input);
    await settle();
  };
  await send({
    type: "session.open",
    requestId: "open",
    sessionId: "s1",
    history: "skip",
    config: {
      cwd: "/repo",
      env: {},
      mcpServers: {},
      settings: {},
      providerOptions: { project: "demo", ...options },
      persist: true,
      ...(model ? { model } : {}),
    },
  });
  const prompt = (id: string) =>
    send({
      type: "session.prompt",
      sessionId: "s1",
      prompt: {
        clientMessageId: id,
        delivery: "auto",
        input: { type: "message", content: [{ type: "text", text: "Do it" }] },
      },
    });
  const runs = () =>
    api.posts
      .filter((post) => post.path === "/runs")
      .map((post) => (post.body as { profile?: string }).profile);
  const configure = (requestId: string, model: string | null) =>
    send({
      type: "session.configure",
      requestId,
      sessionId: "s1",
      changes: { model },
    });
  const choose = (requestId: string, providerOptions: Record<string, string | null>) =>
    send({
      type: "session.configure",
      requestId,
      sessionId: "s1",
      changes: { providerOptions },
    });
  const runModels = () =>
    api.posts
      .filter((post) => post.path === "/runs")
      .map((post) => (post.body as { models?: Record<string, string> }).models);
  return { api, events, send, prompt, runs, configure, choose, runModels };
}

function lastConfig(events: ProviderEvent[]) {
  const configs = events.flatMap((e) =>
    e.type === "session.config" ? [e.config] : [],
  );
  return configs.at(-1);
}

test("the catalog offers the project default and each profile", async () => {
  const { send, events, api } = await opened();
  await send({ type: "catalog", requestId: "c1" });
  const catalog = events.find((e) => e.type === "catalog");
  assert.ok(catalog?.type === "catalog");
  assert.equal(catalog.catalog.defaultModel, "epochvane");
  assert.deepEqual(
    catalog.catalog.models.map((m) => [m.id, m.description]),
    [
      ["epochvane", "The profile the Epochvane project names"],
      ["default", "planner: big · implementer: big:fast · reviewer: big"],
      ["small", "Every role on small"],
    ],
  );
  assert.ok(api.profileQueries.every((q) => q.endsWith("?namespace=epochvane")));
});

test("the model a chat opens with is the run's profile", async () => {
  const { prompt, runs, events } = await opened("small");
  await prompt("m1");
  assert.deepEqual(runs(), ["small"]);
  assert.equal(lastConfig(events)?.model, "small");
  const saved = events.filter((e) => e.type === "session.persistence").at(-1);
  assert.ok(saved?.type === "session.persistence");
  assert.equal((saved.persistence.data as { profile?: string }).profile, "small");
});

test("the project default sends no profile", async () => {
  const { prompt, runs } = await opened();
  await prompt("m1");
  assert.deepEqual(runs(), [undefined]);
});

test("changing the model applies to the next run and refuses unknown profiles", async () => {
  const { prompt, runs, configure, events } = await opened();
  await configure("r1", "small");
  assert.ok(events.some((e) => e.type === "request.completed" && e.requestId === "r1"));
  assert.equal(lastConfig(events)?.model, "small");

  await configure("r2", "nope");
  const failed = events.find((e) => e.type === "request.failed" && e.requestId === "r2");
  assert.ok(failed?.type === "request.failed");
  assert.match(failed.error.message, /Unknown Epochvane profile: nope/);
  assert.equal(lastConfig(events)?.model, "small");

  await prompt("m1");
  await configure("r3", null);
  assert.equal(lastConfig(events)?.model, "epochvane");
  assert.deepEqual(runs(), ["small"]);
});

test("each checkpoint is brought into the chat's worktree, or explained once", async () => {
  const api = new FakeApi();
  const events: ProviderEvent[] = [];
  const calls: string[][] = [];
  let dirty = false;
  const provider = createEpochvaneProvider({
    api: api as unknown as EpochvaneApi,
    namespace: async () => "epochvane",
    origin: async () => undefined,
    git: async (cwd, args) => {
      calls.push([cwd, ...args]);
      if (args[0] === "status") return dirty ? " M mine.txt\n" : "";
      if (args[0] === "rev-parse" && args[1] === "HEAD") return "b".repeat(40);
      return "";
    },
  });
  const connection = await provider.connect({ versions: [1], capabilities: ["prompt.message"] });
  connection.onEvent((event) => void events.push(event));
  const send = async (input: ProviderInput) => {
    await connection.send(input);
    await settle();
  };
  await send({
    type: "session.open",
    requestId: "open",
    sessionId: "s1",
    history: "skip",
    config: { cwd: "/repo", env: {}, mcpServers: {}, settings: {}, providerOptions: { project: "demo" }, persist: true },
  });
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: { clientMessageId: "m1", delivery: "auto", input: { type: "message", content: [{ type: "text", text: "Do it" }] } },
  });
  const data = { commit: "c".repeat(40), ref: "refs/epochvane/checkpoint", gitDir: "/runs/r.git", files: [] };
  api.push("checkpoint", "1 file changed (+2 -0)", "task-01", data);
  await settle();
  assert.ok(calls.some((c) => c.includes("merge") && c.includes("c".repeat(40))));
  assert.ok(calls.every((c) => c[0] === "/repo"));
  const notes = () =>
    events.flatMap((e) =>
      e.type === "timeline.item" && e.item.type === "notification" ? [e.item.message] : [],
    );
  assert.ok(notes().includes("task-01 done: 1 file changed (+2 -0)"));

  dirty = true;
  api.push("checkpoint", "2 files changed", "task-02", data);
  api.push("checkpoint", "3 files changed", "task-03", data);
  await settle();
  const refused = notes().filter((n) => n.startsWith("The run's changes are not shown"));
  assert.equal(refused.length, 1);
  assert.match(refused[0], /uncommitted changes/);
});

test("each role offers its profile's permitted models in the composer", async () => {
  const { events } = await opened();
  const config = lastConfig(events);
  const roles = config?.controls?.filter((c) => c.key.endsWith("Model"));
  assert.deepEqual(
    roles?.map((c) => [c.key, c.label]),
    [
      ["plannerModel", "Planner"],
      ["implementerModel", "Implementer"],
      ["reviewerModel", "Reviewer"],
    ],
  );
  const implementer = roles?.[1];
  assert.ok(implementer?.type === "select");
  assert.deepEqual(
    implementer.choices.map((c) => [c.value, c.description]),
    [
      ["default", "fast (big:fast)"],
      ["fast", "big:fast"],
      ["big", "big"],
    ],
  );
  assert.equal(config?.providerOptions?.implementerModel, "default");
});

test("a chosen model per role is sent with the next run and saved", async () => {
  const { api, choose, prompt, runModels, events } = await opened();
  await choose("r1", { implementerModel: "big" });
  assert.ok(events.some((e) => e.type === "request.completed" && e.requestId === "r1"));
  assert.equal(lastConfig(events)?.providerOptions?.implementerModel, "big");
  await prompt("m1");
  assert.deepEqual(runModels(), [{ implementer: "big" }]);
  const saved = events.filter((e) => e.type === "session.persistence").at(-1);
  assert.ok(saved?.type === "session.persistence");
  assert.deepEqual((saved.persistence.data as { models?: unknown }).models, {
    implementer: "big",
  });

  api.push("phase", "Completed");
  await settle();
  await choose("r2", { implementerModel: "default" });
  await prompt("m2");
  assert.deepEqual(runModels(), [{ implementer: "big" }, undefined]);
});

test("a follow-up message after a finished run continues it", async () => {
  const { api, send, connection } = await started();
  api.push("phase", "Completed");
  await settle();
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "Now also add tests" }] },
    },
  });
  const created = () => api.posts.filter((post) => post.path === "/runs");
  assert.equal(created().length, 2);
  assert.deepEqual(created()[1].body, {
    project: "demo",
    objective: "Now also add tests\n\nContext: this follows an earlier request in the same conversation:\nWrite a report",
    namespace: "epochvane",
    continues: "run-1",
    clientMessageId: "m2",
  });
  api.push("phase", "Completed");
  await settle();
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m3",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "And docs" }] },
    },
  });
  assert.equal(created().length, 3);
  assert.deepEqual(
    created().map((post) => (post.body as { continues?: string }).continues),
    [undefined, "run-1", "run-2"],
  );
  await connection.close();
});

test("create a PR after a finished run publishes without a new run", async () => {
  const { api, events, send, connection } = await started();
  api.push("phase", "Completed");
  await settle();
  api.routes = [
    { kind: "publish", reply: "Pushing the branch and opening a PR.", pullRequest: true },
  ];
  api.publication = {
    branch: "epochvane/report",
    pushed: true,
    url: "https://example.test/pull/1",
    error: null,
  };
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "create a PR" }] },
    },
  });
  assert.deepEqual(
    api.posts.filter((post) => post.path.endsWith("/publish")),
    [{ path: `${PATH}/publish`, body: { pullRequest: true } }],
  );
  assert.equal(api.posts.filter((post) => post.path === "/runs").length, 1);
  const items = events.flatMap((e) => (e.type === "timeline.item" ? [e.item] : []));
  const replyIndex = items.findIndex((item) => item.id === "reply-m2");
  const publishedIndex = items.findIndex((item) => item.id === "published-m2");
  assert.ok(replyIndex !== -1 && publishedIndex !== -1 && replyIndex < publishedIndex);
  assert.equal(
    items[replyIndex]?.type === "assistant_message" ? items[replyIndex].text : undefined,
    "Pushing the branch and opening a PR.",
  );
  assert.equal(
    items[publishedIndex]?.type === "assistant_message" ? items[publishedIndex].text : undefined,
    "The pull request is open: https://example.test/pull/1",
  );
  assert.equal(turns(events).at(-1)?.state, "completed");
  await connection.close();
});

test("a question after a finished run gets an answer without a run or publish", async () => {
  const { api, events, send, connection } = await started();
  api.push("phase", "Completed");
  await settle();
  api.routes = [{ kind: "answer", reply: "It changed git.py." }];
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "what did you change in git.py?" }] },
    },
  });
  assert.equal(api.posts.filter((post) => post.path === "/runs").length, 1);
  assert.ok(!api.posts.some((post) => post.path.endsWith("/publish")));
  const items = events.flatMap((e) => (e.type === "timeline.item" ? [e.item] : []));
  const answer = items.find((item) => item.id === "reply-m2");
  assert.equal(answer?.type === "assistant_message" ? answer.text : undefined, "It changed git.py.");
  assert.equal(turns(events).at(-1)?.state, "completed");
  await connection.close();
});

test("a small change after a finished run continues it without planning", async () => {
  const { api, send, connection } = await started();
  api.push("phase", "Completed");
  await settle();
  api.routes = [{ kind: "change", reply: "Sure, making that small change." }];
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "Fix the typo in the report" }] },
    },
  });
  const created = api.posts.filter((post) => post.path === "/runs");
  assert.equal(created.length, 2);
  assert.deepEqual(created[1].body, {
    project: "demo",
    objective: "Fix the typo in the report\n\nContext: this follows an earlier request in the same conversation:\nWrite a report",
    namespace: "epochvane",
    continues: "run-1",
    skipPlanning: true,
    clientMessageId: "m2",
  });
  await connection.close();
});

test("an update after a finished run continues it with updateFromBase", async () => {
  const { api, send, connection } = await started();
  api.push("phase", "Completed");
  await settle();
  api.routes = [{ kind: "update", reply: "Merging main into the branch." }];
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "Resolve the conflicts with main" }] },
    },
  });
  const created = api.posts.filter((post) => post.path === "/runs");
  assert.equal(created.length, 2);
  assert.deepEqual(created[1].body, {
    project: "demo",
    objective: "Resolve the conflicts with main\n\nContext: this follows an earlier request in the same conversation:\nWrite a report",
    namespace: "epochvane",
    continues: "run-1",
    updateFromBase: true,
    clientMessageId: "m2",
  });
  await connection.close();
});

test("larger work after a finished run continues it with a plan, reply first", async () => {
  const { api, events, send, connection } = await started();
  api.push("phase", "Completed");
  await settle();
  api.routes = [{ kind: "work", reply: "Planning the larger change." }];
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "Rewrite the whole report" }] },
    },
  });
  const created = api.posts.filter((post) => post.path === "/runs");
  assert.equal(created.length, 2);
  assert.deepEqual(created[1].body, {
    project: "demo",
    objective: "Rewrite the whole report\n\nContext: this follows an earlier request in the same conversation:\nWrite a report",
    namespace: "epochvane",
    continues: "run-1",
    clientMessageId: "m2",
  });
  api.push("request", "Rewrite the whole report", null, {}, "run-2");
  api.push("phase", "Planning", null, {}, "run-2");
  await settle();
  const items = events.flatMap((e) => (e.type === "timeline.item" ? [e.item] : []));
  assert.equal(
    items.filter((item) => item.type === "user_message" && item.clientMessageId === "m2").length,
    1,
  );
  const replyIndex = events.findIndex(
    (e) => e.type === "timeline.item" && e.item.id === "reply-m2",
  );
  const planningIndex = events.findIndex(
    (e) =>
      e.type === "timeline.item" &&
      e.item.type === "notification" &&
      e.item.message === "Planning",
  );
  assert.ok(replyIndex !== -1 && planningIndex !== -1 && replyIndex < planningIndex);
  assert.deepEqual(
    turns(events)
      .filter((turn) => turn.turnId === "turn-m2")
      .map((turn) => turn.state),
    ["started"],
  );
  await connection.close();
});

test("a follow-up with an image posts attachments to the router and to a continuing run", async () => {
  const { api, events, send, connection } = await started();
  api.push("phase", "Completed");
  await settle();
  api.routes = [{ kind: "work", reply: "Planning the larger change." }];
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "auto",
      input: {
        type: "message",
        content: [
          { type: "text", text: "Match this screenshot" },
          { type: "image", data: PNG, mimeType: "image/png" },
        ],
      },
    },
  });
  const routePost = api.posts.find((post) => post.path === "/chats/route");
  assert.deepEqual(
    (routePost?.body as { attachments?: unknown }).attachments,
    [{ name: "image-1.png", mimeType: "image/png", data: PNG }],
  );
  const created = api.posts.filter((post) => post.path === "/runs");
  assert.equal(created.length, 2);
  assert.deepEqual(created[1].body, {
    project: "demo",
    objective:
      "Match this screenshot\n\nContext: this follows an earlier request in the same conversation:\nWrite a report",
    namespace: "epochvane",
    continues: "run-1",
    clientMessageId: "m2",
    attachments: [{ name: "image-1.png", mimeType: "image/png", data: PNG }],
  });
  const item = timelineItems(events).find((entry) => entry.id === "guidance-m2");
  assert.equal(
    item?.type === "user_message" ? item.text : undefined,
    "Match this screenshot\n\n_1 image attached_",
  );
  assert.ok(!JSON.stringify(timelineItems(events)).includes(PNG));
  await connection.close();
});

test("a follow-up with an image that gets an answer starts no run", async () => {
  const { api, events, send, connection } = await started();
  api.push("phase", "Completed");
  await settle();
  api.routes = [{ kind: "answer", reply: "It changed git.py." }];
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "auto",
      input: {
        type: "message",
        content: [
          { type: "text", text: "What does this screenshot show?" },
          { type: "image", data: PNG, mimeType: "image/png" },
        ],
      },
    },
  });
  const routePost = api.posts.find((post) => post.path === "/chats/route");
  assert.deepEqual(
    (routePost?.body as { attachments?: unknown }).attachments,
    [{ name: "image-1.png", mimeType: "image/png", data: PNG }],
  );
  assert.equal(api.posts.filter((post) => post.path === "/runs").length, 1);
  const item = timelineItems(events).find((entry) => entry.id === "guidance-m2");
  assert.equal(
    item?.type === "user_message" ? item.text : undefined,
    "What does this screenshot show?\n\n_1 image attached_",
  );
  assert.equal(assistantText(timelineItems(events), "reply-m2"), "It changed git.py.");
  await connection.close();
});

test("a refused continuing run with an image shows the engine's sentence", async () => {
  const { api, events, send, connection } = await started();
  api.push("phase", "Completed");
  await settle();
  api.routes = [{ kind: "work", reply: "Planning the larger change." }];
  api.reject = (path) =>
    path === "/runs"
      ? new ApiError('POST /runs: {"detail":"image-1.png is not a PNG, JPEG, WebP or GIF image."}', 422)
      : undefined;
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "auto",
      input: {
        type: "message",
        content: [
          { type: "text", text: "Match this screenshot" },
          { type: "image", data: PNG, mimeType: "image/png" },
        ],
      },
    },
  });
  assert.equal(api.posts.filter((post) => post.path === "/runs").length, 1);
  const item = timelineItems(events).find((entry) => entry.id === "guidance-m2");
  assert.equal(
    item?.type === "user_message" ? item.text : undefined,
    "Match this screenshot\n\n_1 image attached_",
  );
  const failed = turns(events).find(
    (turn) => turn.turnId === "turn-m2" && turn.state === "failed",
  );
  assert.equal(failed?.state === "failed" ? failed.error?.message : undefined,
    "image-1.png is not a PNG, JPEG, WebP or GIF image.");
  await connection.close();
});

test("an interrupt during routing cancels the turn and drops the routed result", async () => {
  const { api, events, send, connection } = await started();
  api.push("phase", "Completed");
  await settle();
  const route = held<unknown>();
  api.routes = [route.promise];
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "Rewrite the whole report" }] },
    },
  });
  assert.ok(api.posts.some((post) => post.path === "/chats/route"));
  await send({ type: "session.interrupt", requestId: "i1", sessionId: "s1" });
  route.resolve({ kind: "work", reply: "Planning the larger change." });
  await new Promise((resolve) => setTimeout(resolve, 100));
  assert.equal(api.posts.filter((post) => post.path === "/runs").length, 1);
  const items = events.flatMap((e) => (e.type === "timeline.item" ? [e.item] : []));
  assert.ok(!items.some((item) => item.id === "reply-m2"));
  assert.deepEqual(
    turns(events)
      .filter((turn) => turn.turnId === "turn-m2")
      .map((turn) => turn.state),
    ["started", "canceled"],
  );
  await connection.close();
});

test("a message after routing grace expires is routed without the abandoned route returning", async () => {
  const { api, events, send, connection } = await started();
  api.push("phase", "Completed");
  await settle();
  const route = held<unknown>();
  api.routes = [
    route.promise,
    { kind: "answer", reply: "It changed git.py and added tests." },
  ];
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "Rewrite the whole report" }] },
    },
  });
  assert.ok(api.posts.some((post) => post.path === "/chats/route"));
  await send({ type: "session.interrupt", requestId: "i1", sessionId: "s1" });
  await new Promise((resolve) => setTimeout(resolve, 100));
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m3",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "and what about tests?" }] },
    },
  });
  assert.equal(api.posts.filter((post) => post.path === "/chats/route").length, 2);
  assert.equal(api.posts.filter((post) => post.path === "/runs").length, 1);
  assert.ok(!api.posts.some((post) => post.path.endsWith("/publish")));
  const items = timelineItems(events);
  assert.equal(assistantText(items, "reply-m3"), "It changed git.py and added tests.");
  assert.equal(assistantText(items, "reply-m2"), undefined);
  assert.deepEqual(
    turns(events)
      .filter((turn) => turn.turnId === "turn-m2")
      .map((turn) => turn.state),
    ["started", "canceled"],
  );
  assert.equal(
    turns(events).filter((turn) => turn.turnId === "turn-m3").at(-1)?.state,
    "completed",
  );
  await connection.close();
});

test("a second message during routing is steered into the run the first one starts", async () => {
  const { api, send, connection } = await started();
  api.push("phase", "Completed");
  await settle();
  const route = held<unknown>();
  api.routes = [route.promise];
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "Rewrite the whole report" }] },
    },
  });
  assert.ok(api.posts.some((post) => post.path === "/chats/route"));
  void connection.send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m3",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "Be brief" }] },
    },
  });
  await settle();
  route.resolve({ kind: "work", reply: "Planning the larger change." });
  await settle();
  await settle();
  assert.equal(api.posts.filter((post) => post.path === "/runs").length, 2);
  assert.deepEqual(api.posts.at(-1), {
    path: "/runs/epochvane/run-2/messages",
    body: { text: "Be brief", interrupt: true, clientMessageId: "m3" },
  });
  await connection.close();
});

test("a steer during an answer routes as a new conversational message", async () => {
  const { api, events, send, connection } = await started();
  api.push("phase", "Completed");
  await settle();
  const route = held<unknown>();
  api.routes = [
    route.promise,
    { kind: "answer", reply: "It changed git.py and added tests." },
  ];
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "what did you change in git.py?" }] },
    },
  });
  assert.ok(api.posts.some((post) => post.path === "/chats/route"));
  void connection.send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m3",
      delivery: "steer",
      input: { type: "message", content: [{ type: "text", text: "and what about tests?" }] },
    },
  });
  await settle();
  route.resolve({ kind: "answer", reply: "It changed git.py." });
  await new Promise((resolve) => setTimeout(resolve, 60));

  assert.equal(api.posts.filter((post) => post.path === "/chats/route").length, 2);
  assert.equal(api.posts.filter((post) => post.path === "/runs").length, 1);
  assert.ok(!api.posts.some((post) => post.path.endsWith("/publish")));
  const items = timelineItems(events);
  assert.equal(assistantText(items, "reply-m2"), "It changed git.py.");
  assert.equal(assistantText(items, "reply-m3"), "It changed git.py and added tests.");
  assert.ok(
    !events.some(
      (e) =>
        e.type === "session.prompt_result" &&
        e.clientMessageId === "m3" &&
        e.result.type === "failed",
    ),
  );
  assert.equal(
    turns(events).filter((turn) => turn.turnId === "turn-m3").at(-1)?.state,
    "completed",
  );
  await connection.close();
});

test("a steer during a publish routes as a new conversational message", async () => {
  const { api, events, send, connection } = await started();
  api.push("phase", "Completed");
  await settle();
  const publication = held<unknown>();
  api.publication = publication.promise;
  api.routes = [
    { kind: "publish", reply: "Pushing the branch and opening a PR.", pullRequest: true },
    { kind: "answer", reply: "The PR is open." },
  ];
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "create a PR" }] },
    },
  });
  assert.ok(api.posts.some((post) => post.path.endsWith("/publish")));
  void connection.send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m3",
      delivery: "steer",
      input: { type: "message", content: [{ type: "text", text: "what did you push?" }] },
    },
  });
  await settle();
  publication.resolve({
    branch: "epochvane/run-1",
    pushed: true,
    url: "https://example.test/pull/1",
    error: null,
  });
  await new Promise((resolve) => setTimeout(resolve, 60));

  assert.equal(api.posts.filter((post) => post.path.endsWith("/publish")).length, 1);
  assert.equal(api.posts.filter((post) => post.path === "/chats/route").length, 2);
  assert.equal(api.posts.filter((post) => post.path === "/runs").length, 1);
  const items = timelineItems(events);
  assert.equal(
    assistantText(items, "published-m2"),
    "The pull request is open: https://example.test/pull/1",
  );
  assert.equal(assistantText(items, "reply-m3"), "The PR is open.");
  assert.ok(
    !events.some(
      (e) =>
        e.type === "session.prompt_result" &&
        e.clientMessageId === "m3" &&
        e.result.type === "failed",
    ),
  );
  await connection.close();
});

test("an interrupt during routing followed by a new message handles both", async () => {
  const { api, events, send, connection } = await started();
  api.push("phase", "Completed");
  await settle();
  const route = held<unknown>();
  api.routes = [route.promise];
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "Rewrite the whole report" }] },
    },
  });
  assert.ok(api.posts.some((post) => post.path === "/chats/route"));
  await send({ type: "session.interrupt", requestId: "i1", sessionId: "s1" });
  void connection.send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m3",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "and also add docs" }] },
    },
  });
  await settle();
  route.resolve({ kind: "work", reply: "Planning the larger change." });
  await new Promise((resolve) => setTimeout(resolve, 60));

  assert.ok(!api.posts.some((post) => post.path.endsWith("/stop")));
  assert.equal(api.posts.filter((post) => post.path === "/runs").length, 2);
  assert.deepEqual(api.posts.at(-1), {
    path: "/runs/epochvane/run-2/messages",
    body: { text: "and also add docs", interrupt: true, clientMessageId: "m3" },
  });
  assert.equal(assistantText(timelineItems(events), "reply-m2"), "Planning the larger change.");
  assert.deepEqual(
    turns(events)
      .filter((turn) => turn.turnId === "turn-m2")
      .map((turn) => turn.state),
    ["started", "canceled", "started"],
  );
  await connection.close();
});

test("a second interrupt during routing cancels the route despite an intervening message", async () => {
  const { api, events, send, connection } = await started();
  api.push("phase", "Completed");
  await settle();
  const route = held<unknown>();
  api.routes = [
    route.promise,
    { kind: "answer", reply: "It changed git.py and added tests." },
  ];
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "create a PR" }] },
    },
  });
  assert.ok(api.posts.some((post) => post.path === "/chats/route"));
  await send({ type: "session.interrupt", requestId: "i1", sessionId: "s1" });
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m3",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "and also add docs" }] },
    },
  });
  await send({ type: "session.interrupt", requestId: "i2", sessionId: "s1" });
  await new Promise((resolve) => setTimeout(resolve, 100));
  route.resolve({ kind: "publish", reply: "Pushing the branch and opening a PR.", pullRequest: true });
  await new Promise((resolve) => setTimeout(resolve, 60));

  assert.equal(api.posts.filter((post) => post.path === "/chats/route").length, 2);
  assert.ok(!api.posts.some((post) => post.path.endsWith("/publish")));
  assert.equal(api.posts.filter((post) => post.path === "/runs").length, 1);
  assert.equal(assistantText(timelineItems(events), "published-m2"), undefined);
  assert.equal(assistantText(timelineItems(events), "reply-m3"), "It changed git.py and added tests.");
  assert.deepEqual(
    turns(events)
      .filter((turn) => turn.turnId === "turn-m2")
      .map((turn) => turn.state),
    ["started", "canceled", "canceled"],
  );
  await connection.close();
});

test("a chat reopened from persistence routes with its run's plan, closing and files", async () => {
  const api = new FakeApi();
  api.history["run-1"] = [
    {
      run: "run-1",
      seq: 1,
      at: new Date(0).toISOString(),
      kind: "plan",
      message: "Add the report",
      role: "planner",
      step: "plan",
      data: {
        tasks: [
          { id: "task-01", title: "Write the report" },
          { id: "task-02", title: "Add tests" },
        ],
      },
    },
    {
      run: "run-1",
      seq: 2,
      at: new Date(0).toISOString(),
      kind: "checkpoint",
      message: "2 files changed (+12 -0)",
      role: "implementer",
      step: "task-01",
      data: {
        commit: "c".repeat(40),
        ref: "refs/epochvane/checkpoint",
        gitDir: "/g",
        files: [
          { path: "git.py", added: 3, removed: 0 },
          { path: "engine/foo.py", added: 9, removed: 0 },
        ],
      },
    },
    {
      run: "run-1",
      seq: 3,
      at: new Date(0).toISOString(),
      kind: "closing",
      message: "Changed git.py and added tests. Ask me to push or open a PR.",
      role: null,
      step: null,
      data: {},
    },
    {
      run: "run-1",
      seq: 4,
      at: new Date(0).toISOString(),
      kind: "phase",
      message: "Completed",
      role: null,
      step: null,
      data: {},
    },
  ];
  const chat = await startedWithPersistence(
    {
      version: 1,
      data: {
        runs: [{ namespace: "epochvane", uid: "run-1", project: "demo" }],
        project: "demo",
      },
    },
    { project: "demo" },
    { api },
  );
  await settle();
  api.routes = [{ kind: "answer", reply: "It changed git.py." }];
  await chat.prompt("m1");
  assert.deepEqual(api.posts.find((post) => post.path === "/chats/route"), {
    path: "/chats/route",
    body: {
      namespace: "epochvane",
      run: "run-1",
      message: "Do it",
      clientMessageId: "m1",
      summary: "Changed git.py and added tests. Ask me to push or open a PR.",
      plan: "Add the report\n- Write the report\n- Add tests",
      files: ["git.py", "engine/foo.py"],
    },
  });
  await chat.connection.close();
});

async function replayedFollowUp(childRequestData: Record<string, unknown>) {
  const api = new FakeApi();
  const event = (
    run: string,
    seq: number,
    kind: string,
    message: string,
    overrides: Partial<RunEvent> = {},
  ): RunEvent => ({
    run,
    seq,
    at: new Date(0).toISOString(),
    kind,
    message,
    role: null,
    step: null,
    data: {},
    ...overrides,
  });
  api.history["run-1"] = [
    event("run-1", 1, "request", "Write a report"),
    event("run-1", 2, "closing", "Done."),
    event("run-1", 3, "phase", "Completed"),
    event("run-1", 4, "chat.message", "Rewrite the whole report", {
      step: "route",
      data: { clientMessageId: "m2" },
    }),
    event("run-1", 5, "chat.reply", "Planning the larger change.", {
      role: "planner",
      step: "route",
    }),
  ];
  api.history["run-2"] = [
    event(
      "run-2",
      1,
      "request",
      "Rewrite the whole report\n\nContext: this follows an earlier request in the same conversation:\nWrite a report",
      { data: childRequestData },
    ),
    event("run-2", 2, "agent.text", "Rewrote the report.", {
      role: "implementer",
      step: "task-01",
    }),
    event("run-2", 3, "phase", "Completed"),
  ];
  const events: ProviderEvent[] = [];
  const provider = createEpochvaneProvider({
    api: api as unknown as EpochvaneApi,
    namespace: async () => "epochvane",
    origin: async () => undefined,
    stopGraceMs: 50,
  });
  const connection = await provider.connect({
    versions: [1],
    capabilities: ["prompt.message"],
  });
  connection.onEvent((event) => void events.push(event));
  await connection.send({
    type: "session.open",
    requestId: "open",
    sessionId: "s1",
    history: "replay",
    persistence: {
      version: 1,
      data: {
        runs: [
          { namespace: "epochvane", uid: "run-1", project: "demo" },
          { namespace: "epochvane", uid: "run-2", project: "demo" },
        ],
        project: "demo",
      },
    },
    config: {
      cwd: "/repo",
      env: {},
      mcpServers: {},
      settings: {},
      providerOptions: { project: "demo" },
      persist: true,
    },
  });
  await settle();
  const texts = timelineItems(events).flatMap((item) =>
    item.type === "user_message" || item.type === "assistant_message"
      ? [`${item.type}:${item.text}`]
      : [],
  );
  return { api, events, connection, texts };
}

test("a replayed follow-up shows the message once, before its reply and run output", async () => {
  const { connection, texts } = await replayedFollowUp({ clientMessageId: "m2" });
  assert.deepEqual(texts, [
    "user_message:Write a report",
    "assistant_message:Done.",
    "user_message:Rewrite the whole report",
    "assistant_message:Planning the larger change.",
    "assistant_message:Rewrote the report.",
  ]);
  await connection.close();
});

test("a replayed follow-up without a client message id still shows the message once", async () => {
  const { connection, texts } = await replayedFollowUp({});
  assert.deepEqual(texts, [
    "user_message:Write a report",
    "assistant_message:Done.",
    "user_message:Rewrite the whole report",
    "assistant_message:Planning the larger change.",
    "assistant_message:Rewrote the report.",
  ]);
  await connection.close();
});

test("a refused publish shows the engine's detail and creates no run", async () => {
  const { api, events, send, connection } = await started();
  api.push("phase", "Completed");
  await settle();
  api.routes = [
    { kind: "publish", reply: "Pushing the branch and opening a PR.", pullRequest: true },
  ];
  api.reject = (path) =>
    path.endsWith("/publish")
      ? new ApiError(
          'POST /runs/epochvane/run-1/publish: {"detail":"the profile denies push"}',
          409,
        )
      : undefined;
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "create a PR" }] },
    },
  });
  assert.equal(api.posts.filter((post) => post.path === "/runs").length, 1);
  const items = events.flatMap((e) => (e.type === "timeline.item" ? [e.item] : []));
  const published = items.find((item) => item.id === "published-m2");
  assert.equal(
    published?.type === "assistant_message" ? published.text : undefined,
    "the profile denies push",
  );
  assert.equal(turns(events).at(-1)?.state, "completed");
  await connection.close();
});

test("a publish stopped in flight still shows its outcome", async () => {
  const { api, events, send, connection } = await started();
  api.push("phase", "Completed");
  await settle();
  const publication = held<unknown>();
  api.publication = publication.promise;
  api.routes = [
    { kind: "publish", reply: "Pushing the branch and opening a PR.", pullRequest: true },
  ];
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "create a PR" }] },
    },
  });
  assert.ok(api.posts.some((post) => post.path.endsWith("/publish")));
  await send({ type: "session.interrupt", requestId: "i1", sessionId: "s1" });
  await new Promise((resolve) => setTimeout(resolve, 100));
  publication.resolve({
    branch: "epochvane/run-1",
    pushed: true,
    url: "https://example.test/pull/1",
    error: null,
  });
  await new Promise((resolve) => setTimeout(resolve, 60));

  assert.equal(
    assistantText(timelineItems(events), "published-m2"),
    "The pull request is open: https://example.test/pull/1",
  );
  assert.deepEqual(
    turns(events)
      .filter((turn) => turn.turnId === "turn-m2")
      .map((turn) => turn.state),
    ["started", "canceled"],
  );
  assert.equal(api.posts.filter((post) => post.path === "/runs").length, 1);
  await connection.close();
});

test("a publish refusal stopped in flight still shows its refusal", async () => {
  const { api, events, send, connection } = await started();
  api.push("phase", "Completed");
  await settle();
  let rejectPublication!: (error: unknown) => void;
  api.publication = new Promise<unknown>((_, reject) => {
    rejectPublication = reject;
  });
  api.routes = [
    { kind: "publish", reply: "Pushing the branch and opening a PR.", pullRequest: true },
  ];
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "create a PR" }] },
    },
  });
  assert.ok(api.posts.some((post) => post.path.endsWith("/publish")));
  await send({ type: "session.interrupt", requestId: "i1", sessionId: "s1" });
  await new Promise((resolve) => setTimeout(resolve, 100));
  rejectPublication(
    new ApiError(
      'POST /runs/epochvane/run-1/publish: {"detail":"the profile denies push"}',
      409,
    ),
  );
  await new Promise((resolve) => setTimeout(resolve, 60));

  assert.equal(assistantText(timelineItems(events), "published-m2"), "the profile denies push");
  assert.deepEqual(
    turns(events)
      .filter((turn) => turn.turnId === "turn-m2")
      .map((turn) => turn.state),
    ["started", "canceled"],
  );
  await connection.close();
});

test("a chat reopened from persistence continues its last run", async () => {
  const first = await started();
  first.api.push("phase", "Completed");
  await settle();
  await first.send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "Now also add tests" }] },
    },
  });
  const savedEvent = [...first.events].reverse().find(
    (e) => e.type === "session.persistence",
  );
  assert.ok(savedEvent?.type === "session.persistence");
  await first.connection.close();

  const reopened = await startedWithPersistence(savedEvent.persistence, { project: "demo" });
  await reopened.prompt("m3");
  const created = () =>
    reopened.api.posts.filter((post) => post.path === "/runs");
  assert.equal(created().length, 1);
  assert.deepEqual(
    (created()[0].body as { continues?: string }).continues,
    "run-2",
  );
  await reopened.connection.close();
});

test("a chat saved without per-run projects still continues its last run", async () => {
  const api = new FakeApi();
  const events: ProviderEvent[] = [];
  const provider = createEpochvaneProvider({
    api: api as unknown as EpochvaneApi,
    namespace: async () => "epochvane",
    origin: async () => undefined,
  });
  const connection = await provider.connect({ versions: [1], capabilities: ["prompt.message"] });
  connection.onEvent((event) => void events.push(event));
  const send = async (input: ProviderInput) => {
    await connection.send(input);
    await settle();
  };
  await send({
    type: "session.open",
    requestId: "open",
    sessionId: "s1",
    history: "skip",
    persistence: {
      version: 1,
      data: { runs: [{ namespace: "epochvane", uid: "run-9" }], project: "demo" },
    },
    config: { cwd: "/repo", env: {}, mcpServers: {}, settings: {}, providerOptions: { project: "demo" }, persist: true },
  });
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: { clientMessageId: "m1", delivery: "auto", input: { type: "message", content: [{ type: "text", text: "Do it" }] } },
  });
  const created = api.posts.filter((post) => post.path === "/runs");
  assert.equal(created.length, 1);
  assert.deepEqual(
    (created[0].body as { continues?: string }).continues,
    "run-9",
  );
  await connection.close();
});

test("a run saved without a project belongs to the chat's saved project after a project switch", async () => {
  const api = new FakeApi();
  api.projects = [
    { name: "demo", repository: "r", profile: "default" },
    { name: "other", repository: "o", profile: "default" },
  ];
  const events: ProviderEvent[] = [];
  const provider = createEpochvaneProvider({
    api: api as unknown as EpochvaneApi,
    namespace: async () => "epochvane",
    origin: async () => undefined,
  });
  const connection = await provider.connect({
    versions: [1],
    capabilities: ["prompt.message", "session.configure"],
  });
  connection.onEvent((event) => void events.push(event));
  const send = async (input: ProviderInput) => {
    await connection.send(input);
    await settle();
  };
  await send({
    type: "session.open",
    requestId: "open",
    sessionId: "s1",
    history: "skip",
    persistence: {
      version: 1,
      data: { runs: [{ namespace: "epochvane", uid: "run-9" }], project: "demo" },
    },
    config: { cwd: "/repo", env: {}, mcpServers: {}, settings: {}, providerOptions: { project: "other" }, persist: true },
  });
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: { clientMessageId: "m1", delivery: "auto", input: { type: "message", content: [{ type: "text", text: "Do it" }] } },
  });
  const created = api.posts.filter((post) => post.path === "/runs");
  assert.equal(created.length, 1);
  assert.deepEqual(
    (created[0].body as { project: string; continues?: string }),
    { project: "other", objective: "Do it", namespace: "epochvane" },
  );
  await connection.close();
});

test("a new chat starts fresh and a project switch starts fresh there too", async () => {
  const api = new FakeApi();
  api.projects = [
    { name: "demo", repository: "r", profile: "default" },
    { name: "other", repository: "o", profile: "default" },
  ];
  const events: ProviderEvent[] = [];
  const provider = createEpochvaneProvider({
    api: api as unknown as EpochvaneApi,
    namespace: async () => "epochvane",
    origin: async () => undefined,
  });
  const connection = await provider.connect({
    versions: [1],
    capabilities: ["prompt.message", "session.configure"],
  });
  connection.onEvent((event) => void events.push(event));
  const send = async (input: ProviderInput) => {
    await connection.send(input);
    await settle();
  };
  const open = (id: string, project: string) =>
    send({
      type: "session.open",
      requestId: `open-${id}`,
      sessionId: id,
      history: "skip",
      config: { cwd: "/repo", env: {}, mcpServers: {}, settings: {}, providerOptions: { project }, persist: true },
    });
  const prompt = (id: string, messageId: string) =>
    send({
      type: "session.prompt",
      sessionId: id,
      prompt: { clientMessageId: messageId, delivery: "auto", input: { type: "message", content: [{ type: "text", text: "Do it" }] } },
    });

  const complete = async () => {
    api.push("phase", "Completed");
    await settle();
  };
  await open("s1", "demo");
  await prompt("s1", "m1");
  await complete();
  await open("s2", "demo");
  await prompt("s2", "n1");
  const created = () =>
    api.posts.filter((post) => post.path === "/runs");
  assert.deepEqual(
    created().map((post) => (post.body as { continues?: string }).continues),
    [undefined, undefined],
  );

  await complete();
  await send({
    type: "session.configure",
    requestId: "c1",
    sessionId: "s1",
    changes: { providerOptions: { project: "other" } },
  });
  await prompt("s1", "m2");
  assert.equal(
    (created()[2].body as { project: string; continues?: string }).project,
    "other",
  );
  assert.equal(
    (created()[2].body as { continues?: string }).continues,
    undefined,
  );
  await complete();
  await send({
    type: "session.configure",
    requestId: "c2",
    sessionId: "s1",
    changes: { providerOptions: { project: "demo" } },
  });
  await prompt("s1", "m3");
  assert.equal(
    (created()[3].body as { project: string; continues?: string }).project,
    "demo",
  );
  assert.equal(
    (created()[3].body as { continues?: string }).continues,
    "run-1",
  );
  await connection.close();
});

test("a follow-up skips a run whose workspace setup failed and builds on the one before", async () => {
  const api = new FakeApi();
  const events: ProviderEvent[] = [];
  const provider = createEpochvaneProvider({
    api: api as unknown as EpochvaneApi,
    namespace: async () => "epochvane",
    origin: async () => undefined,
    stopGraceMs: 50,
    git: async (_cwd, args) => (args[0] === "rev-parse" && args[1] === "HEAD" ? "b".repeat(40) : ""),
  });
  const connection = await provider.connect({ versions: [1], capabilities: ["prompt.message"] });
  connection.onEvent((event) => void events.push(event));
  const send = async (input: ProviderInput) => {
    await connection.send(input);
    await settle();
  };
  await send({
    type: "session.open",
    requestId: "open",
    sessionId: "s1",
    history: "skip",
    config: { cwd: "/repo", env: {}, mcpServers: {}, settings: {}, providerOptions: { project: "demo" }, persist: true },
  });
  const prompt = (id: string) =>
    send({
      type: "session.prompt",
      sessionId: "s1",
      prompt: { clientMessageId: id, delivery: "auto", input: { type: "message", content: [{ type: "text", text: "Do it" }] } },
    });

  await prompt("m1"); // run-1
  api.push("phase", "Completed");
  await settle();
  await prompt("m2"); // run-2, its workspace setup fails
  api.usable["run-2"] = true;
  api.push("agent.failed", "continuing the parent run failed: refuse to build on it", "continue_workspace");
  api.push("phase", "Failed");
  await settle();
  await prompt("m3"); // run-3 must build on run-1
  const created = () => api.posts.filter((post) => post.path === "/runs");
  assert.equal(created().length, 3);
  assert.deepEqual(
    created().map((post) => (post.body as { continues?: string }).continues),
    [undefined, "run-1", "run-1"],
  );

  // the setup failure survives a reopen: run-2 is still skipped even when it is not the latest run
  const savedEvent = [...events].reverse().find((e) => e.type === "session.persistence");
  assert.ok(savedEvent?.type === "session.persistence");
  await connection.close();

  const api2 = new FakeApi();
  for (const uid of ["run-1", "run-2", "run-3"]) {
    api2.statuses[uid] = { phase: "Failed", pendingDecision: null, publication: null };
    if (uid === "run-1")
      api2.history[uid] = [
        { run: uid, seq: 1, at: new Date(0).toISOString(), kind: "phase", message: "Completed", role: null, step: null, data: {} },
      ];
    if (uid === "run-2")
      api2.history[uid] = [
        { run: uid, seq: 1, at: new Date(0).toISOString(), kind: "agent.failed", message: "continuing the parent run failed: refuse to build on it", role: null, step: "continue_workspace", data: {} },
        { run: uid, seq: 2, at: new Date(0).toISOString(), kind: "phase", message: "Failed", role: null, step: null, data: {} },
      ];
  }
  const events2: ProviderEvent[] = [];
  const provider2 = createEpochvaneProvider({
    api: api2 as unknown as EpochvaneApi,
    namespace: async () => "epochvane",
    origin: async () => undefined,
    stopGraceMs: 50,
    git: async (_cwd, args) => (args[0] === "rev-parse" && args[1] === "HEAD" ? "b".repeat(40) : ""),
  });
  const connection2 = await provider2.connect({ versions: [1], capabilities: ["prompt.message"] });
  connection2.onEvent((event) => void events2.push(event));
  const send2 = async (input: ProviderInput) => {
    await connection2.send(input);
    await settle();
  };
  await send2({
    type: "session.open",
    requestId: "open-2",
    sessionId: "s1",
    history: "skip",
    persistence: savedEvent.persistence,
    config: { cwd: "/repo", env: {}, mcpServers: {}, settings: {}, providerOptions: { project: "demo" }, persist: true },
  });
  await send2({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m4",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "Do it again" }] },
    },
  });
  const created2 = api2.posts.filter((post) => post.path === "/runs");
  assert.equal(created2.length, 1);
  assert.deepEqual(
    (created2[0].body as { continues?: string }).continues,
    "run-3",
  );

  // and when the setup-failed run is the latest one, the follow-up builds on the run before it
  const savedEvent2 = [...events2].reverse().find((e) => e.type === "session.persistence");
  assert.ok(savedEvent2?.type === "session.persistence");
  await connection2.close();

  const api3 = new FakeApi();
  for (const uid of ["run-1", "run-2"]) {
    api3.statuses[uid] = { phase: "Failed", pendingDecision: null, publication: null };
    if (uid === "run-1")
      api3.history[uid] = [
        { run: uid, seq: 1, at: new Date(0).toISOString(), kind: "phase", message: "Completed", role: null, step: null, data: {} },
      ];
    if (uid === "run-2")
      api3.history[uid] = [
        { run: uid, seq: 1, at: new Date(0).toISOString(), kind: "agent.failed", message: "continuing the parent run failed: refuse to build on it", role: null, step: "continue_workspace", data: {} },
        { run: uid, seq: 2, at: new Date(0).toISOString(), kind: "phase", message: "Failed", role: null, step: null, data: {} },
      ];
  }
  const events3: ProviderEvent[] = [];
  const provider3 = createEpochvaneProvider({
    api: api3 as unknown as EpochvaneApi,
    namespace: async () => "epochvane",
    origin: async () => undefined,
    stopGraceMs: 50,
    git: async (_cwd, args) => (args[0] === "rev-parse" && args[1] === "HEAD" ? "b".repeat(40) : ""),
  });
  const connection3 = await provider3.connect({ versions: [1], capabilities: ["prompt.message"] });
  connection3.onEvent((event) => void events3.push(event));
  const send3 = async (input: ProviderInput) => {
    await connection3.send(input);
    await settle();
  };
  await send3({
    type: "session.open",
    requestId: "open-3",
    sessionId: "s1",
    history: "skip",
    persistence: savedEvent2.persistence,
    config: { cwd: "/repo", env: {}, mcpServers: {}, settings: {}, providerOptions: { project: "demo" }, persist: true },
  });
  await send3({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m5",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "Do it again" }] },
    },
  });
  const created3 = api3.posts.filter((post) => post.path === "/runs");
  assert.equal(created3.length, 1);
  assert.deepEqual(
    (created3[0].body as { continues?: string }).continues,
    "run-1",
  );
  await connection3.close();
});

test("a continuing run retries a 409 from a still-closing parent", async () => {
  const api = new FakeApi();
  let attempts = 0;
  api.reject = (path) => {
    if (path !== "/runs") return undefined;
    attempts += 1;
    return attempts < 2 ? new ApiError("run run-1 is still running", 409) : undefined;
  };
  const chat = await startedWithPersistence(
    {
      version: 1,
      data: { runs: [{ namespace: "epochvane", uid: "run-1", project: "demo" }], project: "demo" },
    },
    { project: "demo" },
    { api, continueRetryMs: 10 },
  );
  await chat.prompt("m1");
  await settle();
  const created = api.posts.filter((post) => post.path === "/runs");
  assert.equal(created.length, 1);
  assert.equal(attempts, 2);
  assert.deepEqual(
    (created[0].body as { continues?: string }).continues,
    "run-1",
  );
  await chat.connection.close();
});

test("a refused continuing run reports the engine's message and records no run", async () => {
  const refuse = (error: Error) => {
    const api = new FakeApi();
    api.reject = () => error;
    return startedWithPersistence(
      {
        version: 1,
        data: { runs: [{ namespace: "epochvane", uid: "run-1", project: "demo" }], project: "demo" },
      },
      { project: "demo" },
      { api, continueRetryMs: 10 },
    ).then(async (chat) => {
      await chat.prompt("m1");
      await new Promise((resolve) => setTimeout(resolve, 60));
      const result = chat.events.find(
        (e) => e.type === "session.turn" && e.turnId === "turn-m1" && e.state === "failed",
      );
      assert.ok(result?.type === "session.turn" && result.state === "failed");
      assert.equal(result.error?.message, error.message);
      assert.equal(api.posts.filter((post) => post.path === "/runs").length, 0);
      for (const event of chat.events) {
        if (event.type !== "session.persistence") continue;
        const runs = (event.persistence.data as { runs?: unknown[] }).runs;
        assert.deepEqual(runs, [
          { namespace: "epochvane", uid: "run-1", project: "demo" },
        ]);
      }
      await chat.connection.close();
    });
  };
  await refuse(new ApiError("run run-1 is still running", 409));
  await refuse(new ApiError("unknown run", 422));
});

test("a message during an active run steers it and creates no run", async () => {
  const { api, send, connection } = await started();
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "Be brief" }] },
    },
  });
  const created = api.posts.filter((post) => post.path === "/runs");
  assert.equal(created.length, 1);
  assert.deepEqual(api.posts.at(-1), {
    path: `${PATH}/messages`,
    body: { text: "Be brief", interrupt: true, clientMessageId: "m2" },
  });
  await connection.close();
});

test("a model the profile does not permit is refused, and a profile change drops stale choices", async () => {
  const { choose, configure, events } = await opened(undefined, { reviewerModel: "fast" });
  assert.equal(lastConfig(events)?.providerOptions?.reviewerModel, "fast");

  await choose("r1", { plannerModel: "small" });
  const failed = events.find((e) => e.type === "request.failed" && e.requestId === "r1");
  assert.ok(failed?.type === "request.failed");
  assert.match(failed.error.message, /small is not a permitted planner model/);

  await configure("r2", "small");
  const config = lastConfig(events);
  assert.equal(config?.model, "small");
  assert.equal(config?.providerOptions?.reviewerModel, "default");
  const reviewer = config?.controls?.find((c) => c.key === "reviewerModel");
  assert.ok(reviewer?.type === "select");
  assert.deepEqual(
    reviewer.choices.map((c) => c.value),
    ["default", "small"],
  );
});

test("the overview shows the plan accepted and the lines changed while the run works", async () => {
  const { api, events } = await started(50, ["prompt.message", "permission", "session.metrics"]);
  const latest = () => events.filter((e) => e.type === "session.metrics").at(-1);
  const shown = () => {
    const last = latest();
    return Object.fromEntries(
      last?.type === "session.metrics" ? last.metrics.map((m) => [m.label, m.value]) : [],
    );
  };
  api.push("phase", "Planning");
  api.push("decision.requested", "1. Do it", "plan-1");
  await settle();
  assert.equal(shown().Plan, "Awaiting approval");

  api.push("decision.answered", "approved", "plan-1");
  api.push("phase", "Implementing");
  const files = [
    { path: "a.ts", added: 10, removed: 2 },
    { path: "b.ts", added: 5, removed: 0 },
  ];
  const data = { commit: "c".repeat(40), ref: "refs/epochvane/checkpoint", gitDir: "/g", files };
  api.push("checkpoint", "2 files changed (+15 -2)", "task-01", data);
  api.push("validation", "npm test → exit 0");
  api.push("validation", "npm run lint → exit 1");
  api.push("review", "changes requested: lint fails");
  await settle();
  assert.deepEqual(shown(), {
    Status: "Implementing",
    Plan: "Accepted",
    Lines: "+15 −2",
    Files: "2",
    Validation: "1 of 2 failed",
    Review: "Changes requested",
  });
  const plan = latest()?.type === "session.metrics" ? latest() : undefined;
  assert.equal(
    plan?.type === "session.metrics" && plan.metrics.find((m) => m.label === "Plan")?.tone,
    "ok",
  );

  api.push("validation", "npm test → exit 0");
  api.push("validation", "npm run lint → exit 0");
  api.push("review", "approved: good");
  api.push("decision.requested", "ready", "publish-1");
  api.push("decision.answered", "approved", "publish-1");
  api.status = {
    phase: "Completed",
    pendingDecision: null,
    publication: { branch: "epochvane/x", pushed: true, url: "https://example.test/pr/1" },
  };
  api.push("phase", "Completed");
  await settle();
  assert.equal(shown().Validation, "2 passed");
  assert.equal(shown().Review, "Approved (round 2)");
  assert.equal(shown().Publish, "Accepted");
  assert.equal(shown()["Change request"], "https://example.test/pr/1");
  const done = turns(events).at(-1);
  assert.equal(done?.state, "completed");
  assert.ok(done?.state === "completed" && done.metrics?.some((m) => m.label === "Lines"));
});

test("without the session metrics capability nothing is published as session metrics", async () => {
  const { api, events } = await started();
  api.push("decision.requested", "1. Do it", "plan-1");
  api.push("decision.answered", "approved", "plan-1");
  await settle();
  assert.equal(events.filter((e) => e.type === "session.metrics").length, 0);
});

test("tool calls show what they did: an edit's diff and a command's output", () => {
  const event = (message: string, data: Record<string, unknown>): RunEvent => ({
    run: "r",
    seq: 1,
    at: new Date(0).toISOString(),
    kind: "agent.tool",
    message,
    role: "implementer",
    step: "task-01",
    data,
  });
  const diff = "--- calc.go\n+++ calc.go\n@@ -1 +1,2 @@\n x\n+y\n";
  const edit = timelineItem(event("edit calc.go", { tool: "edit", path: "calc.go", diff, added: 1, removed: 0 }));
  assert.ok(edit?.type === "tool_call" && edit.detail.type === "edit");
  assert.equal(edit.detail.unifiedDiff, diff);
  assert.equal(edit.detail.filePath, "calc.go");

  const shell = timelineItem(event("bash go test", { tool: "bash", command: "go test ./...", output: "FAIL", exitCode: 1 }));
  assert.ok(shell?.type === "tool_call" && shell.detail.type === "shell");
  assert.equal(shell.detail.output, "FAIL");
  assert.equal(shell.detail.exitCode, 1);
  assert.equal(shell.status, "failed");

  const old = timelineItem(event("edit calc.go", {}));
  assert.ok(old?.type === "tool_call" && old.detail.type === "edit");
  assert.equal(old.detail.filePath, "calc.go");
  assert.equal(old.status, "completed");
});

test("the plan becomes a task list that advances as the run works", async () => {
  const { api, events } = await started();
  const lists = () =>
    events.flatMap((e) => (e.type === "timeline.item" && e.item.type === "todo" ? [e.item] : []));
  const statuses = () => lists().at(-1)?.items.map((i) => `${i.text}:${i.status}`);
  const data = { commit: "c".repeat(40), ref: "refs/epochvane/checkpoint", gitDir: "/g", files: [] };
  api.push("plan", "Add Mod", "plan-1", {
    revision: 1,
    tasks: [
      { id: "task-01", title: "Implement Mod" },
      { id: "task-02", title: "Add tests" },
    ],
  });
  await settle();
  assert.deepEqual(statuses(), [
    "Implement Mod:pending",
    "Add tests:pending",
    "Validate and review:pending",
  ]);
  api.push("phase", "Implementing");
  api.push("agent.tool", "edit calc.go", "task-01");
  await settle();
  assert.deepEqual(statuses()?.slice(0, 2), ["Implement Mod:in_progress", "Add tests:pending"]);
  api.push("checkpoint", "1 file changed", "task-01", data);
  api.push("agent.tool", "edit calc_test.go", "task-02");
  api.push("phase", "Reviewing");
  api.push("phase", "Implementing");
  api.push("agent.text", "fixing", "repair-01");
  await settle();
  assert.deepEqual(statuses(), [
    "Implement Mod:completed",
    "Add tests:completed",
    "Fix review findings (round 1):in_progress",
    "Validate and review:pending",
  ]);
  api.push("phase", "Completed");
  await settle();
  assert.ok(lists().at(-1)?.items.every((i) => i.completed));
  assert.equal(new Set(lists().map((l) => l.id)).size, 1);
});

test("a finished task lists its files with lines added and removed", () => {
  const item = timelineItem({
    run: "r",
    seq: 3,
    at: new Date(0).toISOString(),
    kind: "checkpoint",
    message: "2 files changed (+12 -0)",
    role: "implementer",
    step: "task-01",
    data: { files: [{ path: "calc.go", added: 3, removed: 0 }, { path: "calc_test.go", added: 9, removed: 0 }] },
  });
  assert.ok(item?.type === "notification");
  assert.equal(item.message, "task-01 done: 2 files changed (+12 -0): calc.go +3 −0, calc_test.go +9 −0");
});

test("a new run from a worktree publishes to the worktree's branch", async () => {
  const chat = await inWorktree("architect-step-3", {
    origin: "https://github.com/acme/app",
  });
  await chat.prompt("m1");
  assert.equal(runBody(chat.api).branch, "architect-step-3");
  await chat.connection.close();
});

test("no branch is sent from the default branch, a detached checkout, another repository, or an older engine", async () => {
  for (const chat of [
    await inWorktree("main"),
    await inWorktree(""),
    await inWorktree("architect-step-3", { origin: "https://github.com/acme/other" }),
    await inWorktree("architect-step-3", { defaultBranch: undefined }),
  ]) {
    await chat.prompt("m1");
    assert.ok(!("branch" in runBody(chat.api)));
    await chat.connection.close();
  }
});

test("a follow-up continues its parent without sending a branch", async () => {
  const chat = await inWorktree("architect-step-3");
  await chat.prompt("m1");
  assert.equal(runBody(chat.api).branch, "architect-step-3");
  chat.api.push("phase", "Completed");
  await settle();
  await chat.prompt("m2");
  assert.equal(runBody(chat.api, 1).continues, "run-1");
  assert.ok(!("branch" in runBody(chat.api, 1)));
  await chat.connection.close();
});

test("a refused branch shows the engine's sentence", async () => {
  const chat = await inWorktree("architect-step-3");
  chat.api.reject = () =>
    new ApiError('POST /runs: {"detail":"branch x already has commits"}', 422);
  await chat.prompt("m1");
  const result = chat.events.find(
    (e) => e.type === "session.prompt_result" && e.clientMessageId === "m1",
  );
  assert.ok(result?.type === "session.prompt_result" && result.result.type === "failed");
  assert.equal(result.result.error?.message, "branch x already has commits");
  await chat.connection.close();
});

async function startedOnWorktreeBranch() {
  const api = new FakeApi();
  const events: ProviderEvent[] = [];
  const calls: string[][] = [];
  let dirty = false;
  const provider = createEpochvaneProvider({
    api: api as unknown as EpochvaneApi,
    namespace: async () => "epochvane",
    origin: async () => undefined,
    stopGraceMs: 50,
    git: async (cwd, args) => {
      calls.push([cwd, ...args]);
      if (args[0] === "branch" && args[1] === "--show-current") return "architect-step-3\n";
      if (args[0] === "status") return dirty ? " M mine.txt\n" : "";
      if (args[0] === "rev-parse" && args[1] === "HEAD") return "b".repeat(40);
      return "";
    },
  });
  const connection = await provider.connect({ versions: [1], capabilities: ["prompt.message"] });
  connection.onEvent((event) => void events.push(event));
  const send = async (input: ProviderInput) => {
    await connection.send(input);
    await settle();
  };
  await send({
    type: "session.open",
    requestId: "open",
    sessionId: "s1",
    history: "skip",
    config: { cwd: "/repo", env: {}, mcpServers: {}, settings: {}, providerOptions: { project: "demo" }, persist: true },
  });
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: { clientMessageId: "m1", delivery: "auto", input: { type: "message", content: [{ type: "text", text: "Do it" }] } },
  });
  const notifications = () =>
    events.flatMap((e) =>
      e.type === "timeline.item" && e.item.type === "notification" ? [e.item.message] : [],
    );
  const fetchIndex = () =>
    calls.findIndex((c) => c[1] === "fetch" && c.includes("+refs/heads/architect-step-3:refs/remotes/origin/architect-step-3"));
  const mergeIndex = () => calls.findIndex((c) => c[1] === "merge" && c.includes("--ff-only"));
  return {
    api,
    events,
    connection,
    send,
    calls,
    notifications,
    fetchIndex,
    mergeIndex,
    setDirty: (value: boolean) => {
      dirty = value;
    },
  };
}

test("a finished run fast-forwards a clean worktree on the pushed branch", async () => {
  const { api, connection, notifications, fetchIndex, mergeIndex } = await startedOnWorktreeBranch();
  api.status = {
    phase: "Completed",
    pendingDecision: null,
    publication: { branch: "architect-step-3", pushed: true, url: "https://example.test/pull/1" },
  };
  api.push("phase", "Completed");
  await settle();
  assert.ok(fetchIndex() !== -1, "expected a fetch of the pushed branch");
  assert.ok(mergeIndex() > fetchIndex(), "expected a fast-forward merge after the fetch");
  assert.ok(!notifications().some((n) => n.includes("was not updated")));
  await connection.close();
});

test("a finished run leaves a dirty worktree alone and says why", async () => {
  const { api, connection, notifications, fetchIndex, mergeIndex, setDirty } =
    await startedOnWorktreeBranch();
  setDirty(true);
  api.status = {
    phase: "Completed",
    pendingDecision: null,
    publication: { branch: "architect-step-3", pushed: true, url: "https://example.test/pull/1" },
  };
  api.push("phase", "Completed");
  await settle();
  assert.equal(fetchIndex(), -1);
  assert.equal(mergeIndex(), -1);
  const explained = notifications().filter((n) => n.includes("was not updated"));
  assert.equal(explained.length, 1);
  assert.match(explained[0], /uncommitted changes/);
  await connection.close();
});

test("a routed publish fast-forwards the worktree and completes the turn", async () => {
  const { api, events, connection, send, fetchIndex, mergeIndex } =
    await startedOnWorktreeBranch();
  api.push("phase", "Completed");
  await settle();
  api.routes = [
    { kind: "publish", reply: "Pushing the branch and opening a PR.", pullRequest: true },
  ];
  api.publication = {
    branch: "architect-step-3",
    pushed: true,
    url: "https://example.test/pull/1",
    error: null,
  };
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "create a PR" }] },
    },
  });
  assert.ok(fetchIndex() !== -1, "expected a fetch of the pushed branch");
  assert.ok(mergeIndex() > fetchIndex(), "expected a fast-forward merge after the fetch");
  assert.equal(turns(events).at(-1)?.state, "completed");
  await connection.close();
});

test("a publication that was not pushed neither fetches nor merges", async () => {
  const { api, connection, fetchIndex, mergeIndex } = await startedOnWorktreeBranch();
  api.status = {
    phase: "Completed",
    pendingDecision: null,
    publication: { branch: "architect-step-3", pushed: false, url: null },
  };
  api.push("phase", "Completed");
  await settle();
  assert.equal(fetchIndex(), -1);
  assert.equal(mergeIndex(), -1);
  await connection.close();
});

test("a message while the run works steers the step even when Paseo thinks the chat is idle", async () => {
  // after a plugin reload Paseo can show a working run's chat as idle, so a message arrives as a
  // plain prompt with no interrupt first; it must still reach the step in progress
  const { api, send, connection } = await started();
  api.push("phase", "Implementing");
  await settle();
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "Wrap up this task" }] },
    },
  });
  assert.deepEqual(api.posts.at(-1), {
    path: `${PATH}/messages`,
    body: { text: "Wrap up this task", interrupt: true, clientMessageId: "m2" },
  });
  assert.equal(api.posts.filter((post) => post.path === "/runs").length, 1);
  await connection.close();
});

test("a message at a decision is feedback for it, not an interrupt", async () => {
  const { api, send, connection } = await started();
  api.push("phase", "AwaitingDecision");
  api.push("decision.requested", "Publish?", "publish-1");
  await settle();
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "auto",
      input: { type: "message", content: [{ type: "text", text: "Add a changelog entry" }] },
    },
  });
  assert.deepEqual(api.posts.at(-1), {
    path: `${PATH}/messages`,
    body: { text: "Add a changelog entry", interrupt: false, clientMessageId: "m2" },
  });
  await connection.close();
});

const PNG = "UE5HREJJTi1QQkN";

test("the connection offers prompt.image when asked for it", async () => {
  const { connection } = await started(50, ["prompt.message", "prompt.image", "prompt.steer"]);
  assert.ok(connection.capabilities.includes("prompt.image"));
  await connection.close();
});

test("a first message with an image posts attachments and shows the count, not the data", async () => {
  const { api, events, send, connection } = await startedWithPersistence(undefined, { project: "demo" });
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m1",
      delivery: "auto",
      input: {
        type: "message",
        content: [
          { type: "text", text: "Match this screenshot" },
          { type: "image", data: PNG, mimeType: "image/png" },
        ],
      },
    },
  });
  assert.deepEqual(runBody(api).attachments, [
    { name: "image-1.png", mimeType: "image/png", data: PNG },
  ]);
  assert.equal(runBody(api).objective, "Match this screenshot");
  const items = timelineItems(events);
  const first = items.find((item) => item.id === "request-run-1");
  assert.equal(
    first?.type === "user_message" ? first.text : undefined,
    "Match this screenshot\n\n_1 image attached_",
  );
  assert.ok(!JSON.stringify(items).includes(PNG));
  await connection.close();
});

test("a steering message posts its image as an attachment", async () => {
  const { api, events, send, connection } = await started();
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "steer",
      input: {
        type: "message",
        content: [
          { type: "text", text: "Use this design instead" },
          { type: "image", data: PNG, mimeType: "image/png" },
        ],
      },
    },
  });
  assert.deepEqual(api.posts.at(-1), {
    path: `${PATH}/messages`,
    body: {
      text: "Use this design instead",
      interrupt: true,
      clientMessageId: "m2",
      attachments: [{ name: "image-1.png", mimeType: "image/png", data: PNG }],
    },
  });
  const item = timelineItems(events).find((entry) => entry.id === "guidance-m2");
  assert.equal(
    item?.type === "user_message" && item.text,
    "Use this design instead\n\n_1 image attached_",
  );
  await connection.close();
});

function assertRefused(events: ProviderEvent[], clientMessageId: string, sentence: string) {
  const items = timelineItems(events);
  const kept = items.find((item) => item.id === `guidance-${clientMessageId}`);
  assert.equal(kept?.type === "user_message" ? kept.text : undefined, "Keep this text");
  const note = items.find((item) => item.id === `refused-${clientMessageId}`);
  assert.equal(
    note?.type === "notification" ? note.message : undefined,
    `${sentence} The message was not sent; send it again without that image or with another one.`,
  );
  const result = events.find(
    (event) =>
      event.type === "session.prompt_result" && event.clientMessageId === clientMessageId,
  );
  assert.equal(
    result?.type === "session.prompt_result" && result.result.type === "failed" && result.result.error?.message,
    sentence,
  );
}

test("an SVG image posts nothing but keeps the text and says why", async () => {
  const { api, events, send, connection } = await started();
  const before = api.posts.length;
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "steer",
      input: {
        type: "message",
        content: [
          { type: "text", text: "Keep this text" },
          { type: "image", data: "c3Zn", mimeType: "image/svg+xml" },
        ],
      },
    },
  });
  assert.equal(api.posts.length, before);
  assertRefused(
    events,
    "m2",
    "image-1 is image/svg+xml; only PNG, JPEG, WebP and GIF images can be attached.",
  );
  await connection.close();
});

test("an engine 422 for an image is handled as a refusal", async () => {
  const { api, events, send, connection } = await startedWithPersistence(undefined, { project: "demo" });
  api.reject = (path) =>
    path === "/runs"
      ? new ApiError('POST /runs: {"detail":"image-1.png is not a PNG, JPEG, WebP or GIF image."}', 422)
      : undefined;
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m1",
      delivery: "auto",
      input: {
        type: "message",
        content: [
          { type: "text", text: "Keep this text" },
          { type: "image", data: PNG, mimeType: "image/png" },
        ],
      },
    },
  });
  assert.deepEqual(api.posts, []);
  assertRefused(events, "m1", "image-1.png is not a PNG, JPEG, WebP or GIF image.");
  await connection.close();
});

test("a refused image after an interrupt does not stop the run", async () => {
  const { api, events, send, connection } = await started();
  await send({ type: "session.interrupt", requestId: "i1", sessionId: "s1" });
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "auto",
      input: {
        type: "message",
        content: [
          { type: "text", text: "Keep this text" },
          { type: "image", data: "c3Zn", mimeType: "image/svg+xml" },
        ],
      },
    },
  });
  await new Promise((resolve) => setTimeout(resolve, 100));
  assert.ok(!api.posts.some((post) => post.path === `${PATH}/stop`));
  assert.deepEqual(
    turns(events).map((turn) => turn.state),
    ["started", "canceled", "started"],
  );
  assertRefused(
    events,
    "m2",
    "image-1 is image/svg+xml; only PNG, JPEG, WebP and GIF images can be attached.",
  );
  await connection.close();
});

test("an image-only message after an interrupt does not stop the run", async () => {
  const { api, events, send, connection } = await started();
  await send({ type: "session.interrupt", requestId: "i1", sessionId: "s1" });
  await send({
    type: "session.prompt",
    sessionId: "s1",
    prompt: {
      clientMessageId: "m2",
      delivery: "auto",
      input: {
        type: "message",
        content: [{ type: "image", data: PNG, mimeType: "image/png" }],
      },
    },
  });
  await new Promise((resolve) => setTimeout(resolve, 100));
  assert.ok(!api.posts.some((post) => post.path === `${PATH}/stop`));
  assert.deepEqual(
    turns(events).map((turn) => turn.state),
    ["started", "canceled", "started"],
  );
  const note = timelineItems(events).find((item) => item.id === "refused-m2");
  assert.equal(
    note?.type === "notification" ? note.message : undefined,
    "Say in the message what to do with the attached image The message was not sent; send it again without that image or with another one.",
  );
  const result = events.find(
    (event) =>
      event.type === "session.prompt_result" && event.clientMessageId === "m2",
  );
  assert.equal(
    result?.type === "session.prompt_result" && result.result.type === "failed" && result.result.error?.message,
    "Say in the message what to do with the attached image",
  );
  await connection.close();
});
