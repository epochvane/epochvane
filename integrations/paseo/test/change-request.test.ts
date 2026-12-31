import assert from "node:assert/strict";
import { test } from "node:test";
import type { ProviderEvent, ProviderInput } from "@getpaseo/plugin/server/provider";
import { ApiError, type EpochvaneApi } from "../server/api";
import {
  type Lookup,
  changeRequestMetrics,
  changeRequestNews,
  watchChangeRequest,
} from "../server/change-request";
import { createEpochvaneProvider } from "../server/provider";
import type { ChangeRequest, RunEvent } from "../shared/epochvane";

const OPEN: ChangeRequest = {
  number: 7,
  url: "https://x.test/pull/7",
  title: "Add a basket",
  state: "open",
  checks: "passing",
};
const MERGED: ChangeRequest = { ...OPEN, state: "merged", mergeCommit: "0123456789abcdef" };
const RUN = { namespace: "epochvane", uid: "run-1" };
const FAST = { busy: 1, idle: 1 };
const status = (request: ChangeRequest) => changeRequestMetrics(request)[1];

function api(...replies: unknown[]): { api: EpochvaneApi; asked: string[] } {
  const asked: string[] = [];
  const get = async (path: string) => {
    asked.push(path);
    const reply = replies.length > 1 ? replies.shift() : replies[0];
    if (reply instanceof Error) throw reply;
    return reply;
  };
  return { api: { get } as unknown as EpochvaneApi, asked };
}

test("the overview shows the state, checks, conflicts and review", () => {
  assert.deepEqual(changeRequestMetrics(OPEN), [
    { label: "Change request", value: OPEN.url },
    { label: "Merge status", value: "Open, checks passing", tone: "ok" },
  ]);
  assert.deepEqual(status({ ...OPEN, checks: "failing" }), {
    label: "Merge status",
    value: "Open, checks failing",
    tone: "danger",
  });
  assert.deepEqual(status({ ...OPEN, conflicts: true, review: "required" }), {
    label: "Merge status",
    value: "Open, checks passing, has conflicts, needs a review",
    tone: "warning",
  });
  assert.equal(status({ ...OPEN, checks: "unknown" }).value, "Open, checks not visible");
  assert.deepEqual(status(MERGED), { label: "Merge status", value: "Merged", tone: "ok" });
  assert.equal(status({ ...OPEN, state: "closed" }).value, "Closed without merging");
});

test("only what changed is news", () => {
  assert.equal(changeRequestNews(undefined, MERGED), undefined);
  assert.equal(changeRequestNews(OPEN, OPEN), undefined);
  assert.equal(changeRequestNews(MERGED, MERGED), undefined);
  assert.match(changeRequestNews(OPEN, MERGED)!.message, /#7.*was merged as `01234567`/);
  assert.match(changeRequestNews(OPEN, { ...OPEN, state: "closed" })!.message, /closed without/);
  assert.match(changeRequestNews(OPEN, { ...OPEN, checks: "failing" })!.message, /Checks failed/);
  assert.match(changeRequestNews(OPEN, { ...OPEN, conflicts: true })!.message, /conflicts/);
});

test("watching goes on through none and failures, and ends at the merge", async () => {
  const refusal = new ApiError('GET /x: {"detail":"gh failed: no \\"access\\""}', 502);
  const { api: fake, asked } = api(null, refusal, OPEN, MERGED);
  const seen: Lookup[] = [];
  await watchChangeRequest(fake, RUN, new AbortController().signal, (l) => seen.push(l), FAST);
  assert.deepEqual(seen, [
    {},
    { problem: 'gh failed: no "access"' },
    { request: OPEN },
    { request: MERGED },
  ]);
  assert.equal(asked[0], "/runs/epochvane/run-1/change-request");
});

test("watching ends quietly with an engine that has no such endpoint, and when stopped", async () => {
  const seen: Lookup[] = [];
  const signal = new AbortController().signal;
  await watchChangeRequest(api(new ApiError("x", 404)).api, RUN, signal, (l) => seen.push(l), FAST);
  await watchChangeRequest(api({ phase: "x" }).api, RUN, signal, (l) => seen.push(l), FAST);
  assert.equal(seen.length, 0);
  const stop = new AbortController();
  const stopped = (lookup: Lookup) => {
    seen.push(lookup);
    stop.abort();
  };
  await watchChangeRequest(api(OPEN).api, RUN, stop.signal, stopped, { busy: 1e6, idle: 1e6 });
  assert.equal(seen.length, 1);
});

test("a reopened chat shows the state and announces the merge", async () => {
  const lookups: unknown[] = [OPEN, MERGED];
  let asked = 0;
  const event = (seq: number, kind: string, message: string): RunEvent => ({
    run: "run-1",
    seq,
    at: new Date(0).toISOString(),
    kind,
    message,
    role: null,
    step: null,
    data: {},
  });
  const fake = {
    async get(path: string) {
      if (path === "/projects") return [{ name: "demo", repository: "r" }];
      if (path.startsWith("/profiles")) return [];
      asked += 1;
      return lookups.shift();
    },
    async events(_run: unknown, _options: unknown, onEvent: (event: RunEvent) => void) {
      onEvent(event(1, "publication", OPEN.url));
      onEvent(event(2, "phase", "Completed"));
    },
  };
  const events: ProviderEvent[] = [];
  const provider = createEpochvaneProvider({
    api: fake as unknown as EpochvaneApi,
    namespace: async () => "epochvane",
    origin: async () => undefined,
    changeRequestEvery: { busy: 5, idle: 5 },
  });
  const connection = await provider.connect({ versions: [1], capabilities: ["session.metrics"] });
  connection.onEvent((e) => void events.push(e));
  await connection.send({
    type: "session.open",
    requestId: "open",
    sessionId: "s1",
    history: "skip",
    persistence: { version: 1, data: { project: "demo", runs: [RUN], usable: ["run-1"] } },
    config: { cwd: "/repo", env: {}, mcpServers: {}, settings: {}, providerOptions: {}, persist: true },
  } as unknown as ProviderInput);
  await new Promise((resolve) => setTimeout(resolve, 100));
  const shown = events.flatMap((e) =>
    e.type === "session.metrics" ? e.metrics.filter((m) => m.label === "Merge status") : [],
  );
  assert.deepEqual(shown.map((m) => m.value), ["Open, checks passing", "Merged"]);
  const news = events.flatMap((e) =>
    e.type === "timeline.item" && e.item.type === "notification" ? [e.item.message] : [],
  );
  assert.equal(news.length, 1);
  assert.match(news[0], /was merged/);
  assert.equal(asked, 2);
  await connection.close();
});
