import type {
  ProviderEvent,
  ProviderInput,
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
  private listener?: (event: RunEvent) => void;
  private seq = 0;

  async get<T>(path: string): Promise<T> {
    if (path === "/projects")
      return [{ name: "demo", repository: "r", profile: "default" }] as T;
    if (path.startsWith("/profiles")) {
      this.profileQueries.push(path);
      return this.profiles as T;
    }
    return this.status as T;
  }

  async post<T>(path: string, body: unknown = {}): Promise<T> {
    const refused = this.reject?.(path);
    if (refused) throw refused;
    this.posts.push({ path, body });
    return (path === "/runs" ? RUN : {}) as T;
  }

  events(
    _run: unknown,
    options: { signal?: AbortSignal },
    onEvent: (event: RunEvent) => void,
  ): Promise<void> {
    this.listener = onEvent;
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
  ): void {
    this.seq += 1;
    this.listener?.({
      run: RUN.uid,
      seq: this.seq,
      at: new Date(0).toISOString(),
      kind,
      message,
      role: null,
      step,
      data,
    });
  }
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

function settle(): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, 10));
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
