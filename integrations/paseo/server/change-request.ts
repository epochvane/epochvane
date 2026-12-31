import type { ProviderMetric } from "@getpaseo/plugin/server/provider";
import { type ChangeRequest, type RunRef, changeRequest } from "../shared/epochvane";
import { ApiError, type EpochvaneApi, runPath } from "./api";

export interface Intervals {
  busy: number;
  idle: number;
}
export const INTERVALS: Intervals = { busy: 60_000, idle: 300_000 };

const STATES = { draft: "Draft", open: "Open", merged: "Merged", closed: "Closed without merging" };
const CHECKS = {
  passing: "checks passing",
  failing: "checks failing",
  pending: "checks running",
  none: "no checks",
  unknown: "checks not visible",
};
const REVIEWS = {
  approved: "approved",
  changes_requested: "changes requested",
  required: "needs a review",
};

export function isOver(request: ChangeRequest): boolean {
  return request.state === "merged" || request.state === "closed";
}

export function changeRequestMetrics(request: ChangeRequest): ProviderMetric[] {
  const { state, checks, conflicts, review } = request;
  const parts = [STATES[state]];
  if (!isOver(request)) {
    parts.push(CHECKS[checks]);
    if (conflicts) parts.push("has conflicts");
    if (review) parts.push(REVIEWS[review]);
  }
  const tone =
    state === "merged"
      ? "ok"
      : state === "closed" || conflicts || review === "changes_requested"
        ? "warning"
        : checks === "failing"
          ? "danger"
          : checks === "passing"
            ? "ok"
            : undefined;
  return [
    { label: "Change request", value: request.url },
    { label: "Merge status", value: parts.join(", "), ...(tone ? { tone } : {}) },
  ];
}

/** What to say in the chat when a change request moves on; nothing for what was already so. */
export function changeRequestNews(
  before: ChangeRequest | undefined,
  now: ChangeRequest,
): { level: "info" | "warning"; message: string } | undefined {
  if (!before) return undefined;
  const name = `[#${now.number}](${now.url})`;
  if (now.state !== before.state && now.state === "merged") {
    const commit = now.mergeCommit ? ` as \`${now.mergeCommit.slice(0, 8)}\`` : "";
    return { level: "info", message: `${name} was merged${commit}.` };
  }
  if (now.state !== before.state && now.state === "closed")
    return { level: "warning", message: `${name} was closed without merging.` };
  if (now.checks !== before.checks && now.checks === "failing")
    return { level: "warning", message: `Checks failed on ${name}.` };
  if (now.conflicts && !before.conflicts)
    return { level: "warning", message: `${name} now conflicts with its base branch.` };
  return undefined;
}

export type Lookup = { request?: ChangeRequest; problem?: string };

/**
 * Asks Epochvane about a run's change request until it is merged or closed. Epochvane looks it
 * up with the project's own access, so this works when Paseo's own login cannot see the
 * repository.
 */
export async function watchChangeRequest(
  api: EpochvaneApi,
  run: RunRef,
  signal: AbortSignal,
  onLookup: (lookup: Lookup) => void,
  every: Intervals = INTERVALS,
): Promise<void> {
  while (!signal.aborted) {
    let lookup: Lookup;
    try {
      const reply = await api.get<unknown>(`${runPath(run)}/change-request`);
      const parsed = changeRequest.nullable().safeParse(reply);
      if (!parsed.success) return;
      lookup = parsed.data ? { request: parsed.data } : {};
    } catch (error) {
      // an engine from before this endpoint, or a run or project that is gone
      if (error instanceof ApiError && error.status === 404) return;
      lookup = { problem: problemOf(error) };
    }
    if (signal.aborted) return;
    onLookup(lookup);
    const { request } = lookup;
    if (request && isOver(request)) return;
    await pause(request?.checks === "pending" ? every.busy : every.idle, signal);
  }
}

function problemOf(error: unknown): string {
  const text = error instanceof Error ? error.message : String(error);
  const body = /\{"detail":"((?:[^"\\]|\\.)*)"\}$/.exec(text);
  return body ? (JSON.parse(`"${body[1]}"`) as string) : text;
}

function pause(ms: number, signal: AbortSignal): Promise<void> {
  if (signal.aborted) return Promise.resolve();
  return new Promise((resolve) => {
    const done = () => {
      clearTimeout(timer);
      signal.removeEventListener("abort", done);
      resolve();
    };
    const timer = setTimeout(done, ms);
    timer.unref?.();
    signal.addEventListener("abort", done, { once: true });
  });
}
