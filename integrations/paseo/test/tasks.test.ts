import assert from "node:assert/strict";
import { test } from "node:test";
import type { RunEvent } from "../shared/epochvane";
import { RunTasks } from "../server/tasks";

function event(
  kind: string,
  message: string,
  overrides: Partial<RunEvent> = {},
): RunEvent {
  return {
    run: "r",
    seq: 1,
    at: new Date(0).toISOString(),
    kind,
    message,
    role: null,
    step: null,
    data: {},
    ...overrides,
  };
}

function plan(tasks: Array<Record<string, unknown>>): RunEvent {
  return event("plan", "Plan", { data: { tasks } });
}

function items(tasks: RunTasks) {
  const item = tasks.item();
  assert.equal(item.type, "todo");
  if (item.type !== "todo") throw new Error("expected todo");
  return item.items;
}

test("fixing after a checkpoint puts the row back in progress with its note", () => {
  const tasks = new RunTasks("r");
  tasks.observe(plan([{ id: "task-01", title: "First" }, { id: "task-02", title: "Second" }]));
  tasks.observe(event("agent.text", "working", { role: "implementer", step: "task-01" }));
  tasks.observe(event("checkpoint", "done", { step: "task-01" }));
  const updated = tasks.observe(
    event("task.check", "fixing: issue", { step: "task-01", data: { state: "fixing" } }),
  );
  assert.equal(updated?.type, "todo");
  assert.deepEqual(items(tasks)[0], {
    id: "task-01",
    text: "First (fixing)",
    status: "in_progress",
    completed: false,
  });
});

test("accepted completes the row", () => {
  const tasks = new RunTasks("r");
  tasks.observe(plan([{ id: "task-01", title: "First" }]));
  tasks.observe(event("agent.text", "working", { role: "implementer", step: "task-01" }));
  tasks.observe(event("checkpoint", "done", { step: "task-01" }));
  tasks.observe(
    event("task.check", "accepted: good", { step: "task-01", data: { state: "accepted" } }),
  );
  assert.deepEqual(items(tasks)[0], {
    id: "task-01",
    text: "First (accepted)",
    status: "completed",
    completed: true,
  });
});

test("looping shows 'looping: checking' and stays in progress", () => {
  const tasks = new RunTasks("r");
  tasks.observe(plan([{ id: "task-01", title: "First" }]));
  tasks.observe(event("agent.text", "working", { role: "implementer", step: "task-01" }));
  tasks.observe(
    event("task.check", "looping: checking", { step: "task-01", data: { state: "looping" } }),
  );
  assert.deepEqual(items(tasks)[0], {
    id: "task-01",
    text: "First (looping: checking)",
    status: "in_progress",
    completed: false,
  });
});

test("other check states map to their notes and statuses", () => {
  const cases = [
    ["revised", "First (revised)", "completed", true],
    ["taken_over", "First (taken over)", "in_progress", false],
    ["asked", "First (needs your decision)", "in_progress", false],
  ] as const;
  for (const [state, text, status, completed] of cases) {
    const tasks = new RunTasks("r");
    tasks.observe(plan([{ id: "task-01", title: "First" }]));
    tasks.observe(event("task.check", state, { step: "task-01", data: { state } }));
    assert.deepEqual(items(tasks)[0], { id: "task-01", text, status, completed });
  }
});

test("an unknown check state or row is ignored", () => {
  const tasks = new RunTasks("r");
  tasks.observe(plan([{ id: "task-01", title: "First" }]));
  assert.equal(
    tasks.observe(event("task.check", "?", { step: "task-01", data: { state: "bogus" } })),
    null,
  );
  assert.equal(
    tasks.observe(event("task.check", "accepted", { step: "task-99", data: { state: "accepted" } })),
    null,
  );
  assert.deepEqual(items(tasks)[0], {
    id: "task-01",
    text: "First",
    status: "pending",
    completed: false,
  });
});

test("a revised plan keeps the finished row completed with its note and replaces the rest", () => {
  const tasks = new RunTasks("r");
  tasks.observe(
    plan([
      { id: "task-01", title: "First" },
      { id: "task-02", title: "Second" },
      { id: "task-03", title: "Third" },
    ]),
  );
  tasks.observe(event("agent.text", "working", { role: "implementer", step: "task-01" }));
  tasks.observe(event("checkpoint", "done", { step: "task-01" }));
  tasks.observe(
    event("task.check", "accepted: good", { step: "task-01", data: { state: "accepted" } }),
  );
  tasks.observe(
    plan([
      { id: "task-01", title: "First", done: true },
      { id: "task-02", title: "Second, revised" },
      { id: "task-03", title: "Third, revised" },
    ]),
  );
  assert.deepEqual(items(tasks), [
    { id: "task-01", text: "First (accepted)", status: "completed", completed: true },
    { id: "task-02", text: "Second, revised", status: "pending", completed: false },
    { id: "task-03", text: "Third, revised", status: "pending", completed: false },
    { id: "review", text: "Validate and review", status: "pending", completed: false },
  ]);
});
