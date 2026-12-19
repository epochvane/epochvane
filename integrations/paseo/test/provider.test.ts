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

class FakeApi {
  posts: Array<{ path: string; body: unknown }> = [];
  status: Record<string, unknown> = {
    phase: "Planning",
    pendingDecision: null,
    publication: null,
  };
  reject?: (path: string) => Error | undefined;
  private listener?: (event: RunEvent) => void;
  private seq = 0;

  async get<T>(path: string): Promise<T> {
    if (path === "/projects") return [{ name: "demo", repository: "r" }] as T;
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

async function started(stopGraceMs = 50) {
  const api = new FakeApi();
  const events: ProviderEvent[] = [];
  const provider = createEpochvaneProvider({
    api: api as unknown as EpochvaneApi,
    namespace: async () => "epochvane",
    origin: async () => undefined,
    stopGraceMs,
  });
  const connection = await provider.connect({
    versions: [1],
    capabilities: ["prompt.message", "prompt.steer", "permission"],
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
    body: { text: "What is the status?", interrupt: false, clientMessageId: "m2" },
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
