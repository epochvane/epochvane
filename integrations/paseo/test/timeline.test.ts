import assert from "node:assert/strict";
import { test } from "node:test";
import type { RunEvent } from "../shared/epochvane";
import { FOLLOW_UP, timelineItem, withImageNote } from "../server/timeline";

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

test("a closing message shows as a plain assistant message", () => {
  assert.deepEqual(
    timelineItem(
      event("closing", "Done. Changed git.py. Ask me to push or open a PR.", {
        data: { files: [{ path: "git.py", added: 3, removed: 0 }] },
      }),
    ),
    {
      type: "assistant_message",
      id: "r-1",
      text: "Done. Changed git.py. Ask me to push or open a PR.",
    },
  );
});

test("a chat reply shows as a plain assistant message", () => {
  assert.deepEqual(
    timelineItem(
      event("chat.reply", "Pushing the branch and opening a PR.", { step: "route" }),
    ),
    {
      type: "assistant_message",
      id: "r-1",
      text: "Pushing the branch and opening a PR.",
    },
  );
});

test("a chat message shows as a user message keyed by its client message id", () => {
  assert.deepEqual(
    timelineItem(
      event("chat.message", "create a PR", {
        step: "route",
        data: { clientMessageId: "m2" },
      }),
    ),
    { type: "user_message", id: "guidance-m2", text: "create a PR" },
  );
});

test("a chat message without a client message id falls back to the event id", () => {
  assert.deepEqual(timelineItem(event("chat.message", "what changed?", { step: "route" })), {
    type: "user_message",
    id: "guidance-r-1",
    text: "what changed?",
  });
  assert.deepEqual(
    timelineItem(
      event("chat.message", "what changed?", {
        step: "route",
        data: { clientMessageId: 42 },
      }),
    ),
    { type: "user_message", id: "guidance-r-1", text: "what changed?" },
  );
});

test("guidance still shows as a user message keyed by its client message id", () => {
  assert.deepEqual(
    timelineItem(event("guidance", "Be brief", { data: { clientMessageId: "m2" } })),
    { type: "user_message", id: "guidance-m2", text: "Be brief" },
  );
});

function attachments(count: number): Record<string, unknown> {
  const names = ["image-1.png", "image-2.jpg", "image-3.webp", "image-4.gif"];
  return {
    attachments: Array.from({ length: count }, (_, index) => ({
      name: names[index],
      mimeType: ["image/png", "image/jpeg", "image/webp", "image/gif"][index],
      size: 100 + index,
    })),
  };
}

test("withImageNote leaves text alone for no images and notes the count otherwise", () => {
  assert.equal(withImageNote("Fix it", 0), "Fix it");
  assert.equal(withImageNote("Fix it", 1), "Fix it\n\n_1 image attached_");
  assert.equal(withImageNote("Fix it", 2), "Fix it\n\n_2 images attached_");
});

test("a request shows how many images were attached", () => {
  assert.deepEqual(timelineItem(event("request", "Improve this page", { data: attachments(1) })), {
    type: "user_message",
    id: "request-r",
    text: "Improve this page\n\n_1 image attached_",
  });
  assert.deepEqual(timelineItem(event("request", "Improve this page", { data: attachments(2) })), {
    type: "user_message",
    id: "request-r",
    text: "Improve this page\n\n_2 images attached_",
  });
  assert.deepEqual(timelineItem(event("request", "Improve this page")), {
    type: "user_message",
    id: "request-r",
    text: "Improve this page",
  });
});

test("a request with a follow-up notes images after the split", () => {
  assert.deepEqual(
    timelineItem(
      event("request", `Improve this page${FOLLOW_UP}the earlier request`, {
        data: attachments(1),
      }),
    ),
    {
      type: "user_message",
      id: "request-r",
      text: "Improve this page\n\n_1 image attached_",
    },
  );
});

test("guidance shows how many images were attached", () => {
  assert.deepEqual(
    timelineItem(event("guidance", "Use this layout", { data: attachments(1) })),
    { type: "user_message", id: "guidance-r-1", text: "Use this layout\n\n_1 image attached_" },
  );
  assert.deepEqual(
    timelineItem(event("guidance", "Use this layout", { data: attachments(2) })),
    { type: "user_message", id: "guidance-r-1", text: "Use this layout\n\n_2 images attached_" },
  );
  assert.deepEqual(timelineItem(event("guidance", "Use this layout")), {
    type: "user_message",
    id: "guidance-r-1",
    text: "Use this layout",
  });
});

test("a chat message shows how many images were attached", () => {
  assert.deepEqual(
    timelineItem(
      event("chat.message", "Match this design", {
        step: "route",
        data: { ...attachments(1), clientMessageId: "m2" },
      }),
    ),
    { type: "user_message", id: "guidance-m2", text: "Match this design\n\n_1 image attached_" },
  );
  assert.deepEqual(
    timelineItem(
      event("chat.message", "Match this design", {
        step: "route",
        data: { ...attachments(2), clientMessageId: "m2" },
      }),
    ),
    { type: "user_message", id: "guidance-m2", text: "Match this design\n\n_2 images attached_" },
  );
  assert.deepEqual(timelineItem(event("chat.message", "Match this design", { step: "route" })), {
    type: "user_message",
    id: "guidance-r-1",
    text: "Match this design",
  });
});

test("attachments that are not an array do not add a note", () => {
  assert.deepEqual(
    timelineItem(event("guidance", "Be brief", { data: { attachments: "image-1.png" } })),
    { type: "user_message", id: "guidance-r-1", text: "Be brief" },
  );
});

test("routing internals are hidden", () => {
  assert.equal(
    timelineItem(
      event("agent.text", '{"kind":"publish","summary":"push it"}', {
        role: "planner",
        step: "route",
      }),
    ),
    null,
  );
  assert.equal(
    timelineItem(event("agent.tool", "read git.py", { role: "planner", step: "route" })),
    null,
  );
  assert.equal(
    timelineItem(event("agent.thinking", "considering", { role: "planner", step: "route" })),
    null,
  );
  assert.equal(
    timelineItem(event("agent.text", "ordinary prose", { role: "planner", step: "route" })),
    null,
  );
});

test("a planner's structured output is hidden", () => {
  assert.equal(
    timelineItem(
      event("agent.text", '{"summary":"Add Mod","tasks":[]}', { role: "planner", step: "plan" }),
    ),
    null,
  );
  assert.equal(
    timelineItem(
      event("agent.text", '```json\n{"kind":"plan","summary":"Add Mod"}\n```', {
        role: "planner",
        step: "plan",
      }),
    ),
    null,
  );
});

test("a reviewer's fenced JSON is hidden", () => {
  assert.equal(
    timelineItem(
      event(
        "agent.text",
        '```json\n{"kind":"review","summary":"approved: good"}\n```',
        { role: "reviewer", step: "review" },
      ),
    ),
    null,
  );
});

test("a reviewer's prose is shown", () => {
  assert.deepEqual(
    timelineItem(event("agent.text", "The change looks good.", { role: "reviewer" })),
    { type: "assistant_message", id: "r-1", text: "The change looks good." },
  );
});

test("an implementer's text containing JSON is shown", () => {
  const message = 'Updated git.py: {"summary":"done","kind":"edit"}';
  assert.deepEqual(
    timelineItem(event("agent.text", message, { role: "implementer", step: "task-01" })),
    { type: "assistant_message", id: "r-1", text: message },
  );
});

test("structured output without a summary or kind key is shown", () => {
  const message = '{"tasks":[{"id":"task-01"}]}';
  assert.deepEqual(
    timelineItem(event("agent.text", message, { role: "planner" })),
    { type: "assistant_message", id: "r-1", text: message },
  );
});

test("prose with braces that is not JSON is shown", () => {
  const message = "Use {name} for the {thing}.";
  assert.deepEqual(
    timelineItem(event("agent.text", message, { role: "planner" })),
    { type: "assistant_message", id: "r-1", text: message },
  );
});

test("an accepted task check shows as an info notification", () => {
  assert.deepEqual(
    timelineItem(
      event("task.check", "accepted: good", { step: "task-01", data: { state: "accepted" } }),
    ),
    { type: "notification", id: "r-1", level: "info", message: "task-01: accepted: good" },
  );
});

test("a non-accepted task check shows as a warning notification", () => {
  assert.deepEqual(
    timelineItem(
      event("task.check", "fixing: issue", { step: "task-01", data: { state: "fixing" } }),
    ),
    { type: "notification", id: "r-1", level: "warning", message: "task-01: fixing: issue" },
  );
  assert.deepEqual(
    timelineItem(event("task.check", "looping: checking", { data: { state: "looping" } })),
    { type: "notification", id: "r-1", level: "warning", message: "Task: looping: checking" },
  );
});

test("a task check decision shows as a task decision, not a plan approval", () => {
  const item = timelineItem(
    event("decision.requested", "The reviewer could not decide", { step: "check-1" }),
  );
  assert.equal(
    item?.type === "assistant_message" && item.text.startsWith("**Task needs your decision**"),
    true,
  );
});

test("usage has no timeline item", () => {
  assert.equal(timelineItem(event("usage", "1 token", { step: "route" })), null);
});
