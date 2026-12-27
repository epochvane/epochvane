import assert from "node:assert/strict";
import { test } from "node:test";
import type { Publication, RunEvent, RunRef } from "../shared/epochvane";
import { ApiError } from "../server/api";
import {
  FALLBACK,
  publicationReply,
  refusalText,
  routeMessage,
} from "../server/conversation";
import { RunSummary } from "../server/summary";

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

const RUN: RunRef = { namespace: "epochvane", uid: "run-1" };
const CONTEXT = { summary: "Changed git.py.", plan: "Fix git", files: ["git.py"] };

test("context is empty before any relevant event", () => {
  assert.deepEqual(new RunSummary().context(), { summary: "", plan: "", files: [] });
});

test("context records the plan message and one line per task", () => {
  const summary = new RunSummary();
  summary.observe(
    event("plan", "Add Mod", {
      data: {
        tasks: [
          { id: "task-01", title: "Implement Mod" },
          { id: "task-02", title: "Add tests" },
        ],
      },
    }),
  );
  assert.deepEqual(summary.context(), {
    summary: "",
    plan: "Add Mod\n- Implement Mod\n- Add tests",
    files: [],
  });
});

test("context plan without tasks is just the message", () => {
  const summary = new RunSummary();
  summary.observe(event("plan", "Just do it"));
  assert.equal(summary.context().plan, "Just do it");
});

test("context summary strips an approved review prefix", () => {
  const summary = new RunSummary();
  summary.observe(event("review", "approved: looks good"));
  assert.equal(summary.context().summary, "looks good");
});

test("context summary strips a changes requested review prefix", () => {
  const summary = new RunSummary();
  summary.observe(event("review", "changes requested: fix the tests"));
  assert.equal(summary.context().summary, "fix the tests");
});

test("context summary keeps a review without a known prefix", () => {
  const summary = new RunSummary();
  summary.observe(event("review", "Looks fine"));
  assert.equal(summary.context().summary, "Looks fine");
});

test("context summary prefers closing over an earlier review", () => {
  const summary = new RunSummary();
  summary.observe(event("review", "approved: looks good"));
  summary.observe(event("closing", "Done. Changed git.py."));
  assert.equal(summary.context().summary, "Done. Changed git.py.");
});

test("context summary keeps closing over a later review", () => {
  const summary = new RunSummary();
  summary.observe(event("closing", "Done. Changed git.py."));
  summary.observe(event("review", "approved: looks good"));
  assert.equal(summary.context().summary, "Done. Changed git.py.");
});

test("context summary keeps closing alongside a recorded publication", () => {
  const summary = new RunSummary();
  summary.observe(event("closing", "Done. Changed git.py. Ask me to push or open a PR."));
  summary.recordPublication(pub({ url: "https://github.com/o/r/pull/1" }));
  assert.equal(
    summary.context().summary,
    "Done. Changed git.py. Pushed `epochvane/x` and opened the change request: https://github.com/o/r/pull/1.",
  );
});

test("context summary keeps closing alongside a recorded plain push", () => {
  const summary = new RunSummary();
  summary.observe(event("closing", "Done. Ask me to push or open a PR."));
  summary.recordPublication(pub());
  assert.equal(summary.context().summary, "Done. Pushed `epochvane/x`.");
});

test("context summary keeps closing alongside a recorded push whose change request failed", () => {
  const summary = new RunSummary();
  summary.observe(event("closing", "Done. Ask me to push or open a PR."));
  summary.recordPublication(pub({ error: "provider rejected it" }));
  assert.equal(
    summary.context().summary,
    "Done. Pushed `epochvane/x`, but the change request was not opened: provider rejected it",
  );
});

test("context summary drops a closing sentence that nothing has been pushed once published", () => {
  const summary = new RunSummary();
  summary.observe(
    event(
      "closing",
      "Added hello.txt.\n\n1 file changed (+6 -0) on branch `epochvane/run-1`: hello.txt. Nothing has been pushed; ask me to push the branch or open a pull request when you want it.",
    ),
  );
  summary.recordPublication(pub());
  assert.equal(
    summary.context().summary,
    "Added hello.txt. 1 file changed (+6 -0) on branch `epochvane/run-1`: hello.txt. Pushed `epochvane/x`.",
  );
});

test("context summary keeps closing when a recorded publication pushed nothing", () => {
  const summary = new RunSummary();
  summary.observe(event("closing", "Done. Changed git.py."));
  summary.recordPublication(pub({ pushed: false }));
  assert.equal(summary.context().summary, "Done. Changed git.py.");
});

test("context summary keeps closing alongside a publication event", () => {
  const summary = new RunSummary();
  summary.observe(event("closing", "Done. Changed git.py. Ask me to push or open a PR."));
  summary.observe(event("publication", "https://github.com/o/r/pull/1"));
  assert.equal(
    summary.context().summary,
    "Done. Changed git.py. The change request is open: https://github.com/o/r/pull/1.",
  );
});

test("context summary keeps closing alongside a branch-only publication event", () => {
  const summary = new RunSummary();
  summary.observe(event("closing", "Done. Ask me to push or open a PR."));
  summary.observe(event("publication", "epochvane/run-1"));
  assert.equal(summary.context().summary, "Done. Pushed `epochvane/run-1`.");
});

test("context summary keeps a review alongside a publication when there is no closing", () => {
  const summary = new RunSummary();
  summary.observe(event("review", "approved: looks good"));
  summary.recordPublication(pub());
  assert.equal(summary.context().summary, "looks good. Pushed `epochvane/x`.");
});

test("context files come from the latest checkpoint", () => {
  const summary = new RunSummary();
  summary.observe(
    event("checkpoint", "1 file changed", {
      data: { files: [{ path: "git.py", added: 3, removed: 0 }] },
    }),
  );
  assert.deepEqual(summary.context().files, ["git.py"]);
  summary.observe(
    event("checkpoint", "2 files changed", {
      data: {
        files: [
          { path: "a.ts", added: 1, removed: 0 },
          { path: "b.ts", added: 2, removed: 1 },
        ],
      },
    }),
  );
  assert.deepEqual(summary.context().files, ["a.ts", "b.ts"]);
});

test("context files are empty for a checkpoint with no files", () => {
  const summary = new RunSummary();
  summary.observe(event("checkpoint", "no files", { data: { files: [] } }));
  assert.deepEqual(summary.context().files, []);
});

test("context combines plan, closing and checkpoint files", () => {
  const summary = new RunSummary();
  summary.observe(event("plan", "Fix git", { data: { tasks: [{ title: "Patch git.py" }] } }));
  summary.observe(
    event("checkpoint", "1 file changed", {
      data: { files: [{ path: "git.py", added: 1, removed: 0 }] },
    }),
  );
  summary.observe(event("closing", "Done."));
  assert.deepEqual(summary.context(), {
    summary: "Done.",
    plan: "Fix git\n- Patch git.py",
    files: ["git.py"],
  });
});

test("routeMessage posts the message and context and returns a valid reply", async () => {
  const calls: Array<[string, unknown]> = [];
  const post = async (path: string, body: unknown) => {
    calls.push([path, body]);
    return { kind: "publish", reply: "Pushing the branch and opening a PR.", pullRequest: true };
  };
  const result = await routeMessage(post, RUN, CONTEXT, "create a PR", "m2");
  assert.deepEqual(calls, [
    [
      "/chats/route",
      {
        namespace: "epochvane",
        run: "run-1",
        message: "create a PR",
        clientMessageId: "m2",
        summary: "Changed git.py.",
        plan: "Fix git",
        files: ["git.py"],
      },
    ],
  ]);
  assert.deepEqual(result, {
    kind: "publish",
    reply: "Pushing the branch and opening a PR.",
    pullRequest: true,
  });
});

test("routeMessage sends attachments when given images", async () => {
  const calls: Array<[string, unknown]> = [];
  const post = async (path: string, body: unknown) => {
    calls.push([path, body]);
    return { kind: "work", reply: "Planning the change." };
  };
  const images = [{ name: "image-1.png", mimeType: "image/png", data: "UE5HREJJTi1QQkN" }];
  const result = await routeMessage(post, RUN, CONTEXT, "Match this screenshot", "m2", images);
  assert.deepEqual(calls, [
    [
      "/chats/route",
      {
        namespace: "epochvane",
        run: "run-1",
        message: "Match this screenshot",
        clientMessageId: "m2",
        summary: "Changed git.py.",
        plan: "Fix git",
        files: ["git.py"],
        attachments: images,
      },
    ],
  ]);
  assert.equal(result.kind, "work");
});

test("routeMessage defaults pullRequest to false", async () => {
  const result = await routeMessage(
    async () => ({ kind: "answer", reply: "It changed git.py." }),
    RUN,
    CONTEXT,
    "what did you change?",
    "m3",
  );
  assert.equal(result.kind, "answer");
  assert.equal(result.pullRequest, false);
});

test("routeMessage falls back to work on an invalid reply", async () => {
  const result = await routeMessage(
    async () => ({ kind: "bogus", reply: "hello" }),
    RUN,
    CONTEXT,
    "hi",
    "m4",
  );
  assert.equal(result.kind, "work");
  assert.equal(result.reply, FALLBACK);
  assert.equal(result.pullRequest, false);
  assert.equal(typeof result.error, "string");
  assert.ok((result.error as string).length > 0);
});

test("routeMessage falls back to work on an empty reply", async () => {
  const result = await routeMessage(
    async () => ({ kind: "answer", reply: "" }),
    RUN,
    CONTEXT,
    "hi",
    "m5",
  );
  assert.equal(result.kind, "work");
  assert.equal(result.reply, FALLBACK);
});

test("routeMessage falls back to work when post throws", async () => {
  const result = await routeMessage(
    async () => {
      throw new Error("boom");
    },
    RUN,
    CONTEXT,
    "hi",
    "m6",
  );
  assert.deepEqual(result, {
    kind: "work",
    reply: FALLBACK,
    pullRequest: false,
    error: "boom",
  });
});

test("routeMessage never throws on a non-Error rejection", async () => {
  const result = await routeMessage(async () => Promise.reject("oops"), RUN, CONTEXT, "hi", "m7");
  assert.equal(result.kind, "work");
  assert.equal(result.reply, FALLBACK);
  assert.equal(result.error, "oops");
});

test("a task check decision needs you without setting a plan metric", () => {
  const summary = new RunSummary();
  summary.observe(
    event("decision.requested", "The reviewer could not decide", { step: "check-1" }),
  );
  assert.deepEqual(
    summary.metrics().filter((metric) => metric.label === "Needs you"),
    [{ label: "Needs you", value: "a task needs your decision", tone: "warning" }],
  );
  assert.equal(
    summary.metrics().some((metric) => metric.label === "Plan"),
    false,
  );
  summary.observe(event("decision.answered", "approved: go on", { step: "check-1" }));
  assert.equal(
    summary.metrics().some((metric) => metric.label === "Needs you"),
    false,
  );
});

function pub(overrides: Partial<Publication> = {}): Publication {
  return { branch: "epochvane/x", pushed: true, url: null, error: null, ...overrides };
}

test("publicationReply reports nothing to push", () => {
  assert.equal(
    publicationReply(pub({ pushed: false }), true),
    "There is nothing to push: the run changed no files.",
  );
  assert.equal(
    publicationReply(pub({ pushed: false, url: "https://example.test/pull/1" }), false),
    "There is nothing to push: the run changed no files.",
  );
});

test("publicationReply reports a pull request url", () => {
  assert.equal(
    publicationReply(pub({ url: "https://github.com/o/r/pull/1" }), true),
    "The pull request is open: https://github.com/o/r/pull/1",
  );
});

test("publicationReply reports a merge request url", () => {
  assert.equal(
    publicationReply(pub({ url: "https://gitlab.com/o/r/-/merge_requests/2" }), true),
    "The merge request is open: https://gitlab.com/o/r/-/merge_requests/2",
  );
});

test("publicationReply reports a pushed branch whose change request failed", () => {
  assert.equal(
    publicationReply(pub({ error: "provider rejected it" }), true),
    "Pushed `epochvane/x`, but the change request was not opened: provider rejected it",
  );
});

test("publicationReply reports a provider that cannot open change requests", () => {
  assert.equal(
    publicationReply(pub(), true),
    "Pushed `epochvane/x`. This project's repository provider cannot open change requests, so none was opened.",
  );
});

test("publicationReply reports a plain push", () => {
  assert.equal(publicationReply(pub(), false), "Pushed `epochvane/x`.");
});

test("refusalText extracts detail from an ApiError message", () => {
  assert.equal(
    refusalText(new ApiError('POST /runs/epochvane/run-1/publish: {"detail":"run is still running"}', 409)),
    "run is still running",
  );
});

test("refusalText extracts detail from a plain string message", () => {
  assert.equal(refusalText('POST /x: {"detail":"workspace is gone"}'), "workspace is gone");
});

test("refusalText returns the message when there is no JSON detail", () => {
  assert.equal(refusalText(new Error("boom")), "boom");
  assert.equal(refusalText("plain failure"), "plain failure");
});

test("refusalText ignores a non-string detail", () => {
  const message = 'POST /x: {"detail":42}';
  assert.equal(refusalText(new Error(message)), message);
});

test("refusalText ignores malformed JSON after the brace", () => {
  const message = 'POST /x: {"detail":';
  assert.equal(refusalText(new Error(message)), message);
});

test("refusalText stringifies non-Error values without a message", () => {
  assert.equal(refusalText(42), "42");
  assert.equal(refusalText({ message: "with message" }), "with message");
});
