import { defineSettings } from "@getpaseo/plugin";
import { z } from "zod";

export const settingsDefinition = defineSettings({
  id: "connection",
  scope: "host",
  version: 2,
  schema: z.object({
    apiUrl: z.string().default("http://127.0.0.1:8787"),
    namespace: z.string().default("epochvane"),
  }),
});

export const runRef = z.object({
  namespace: z.string(),
  uid: z.string(),
  project: z.string().optional(),
});
export type RunRef = z.infer<typeof runRef>;

export const project = z.object({
  name: z.string(),
  repository: z.string(),
  profile: z.string().optional(),
  defaultBranch: z.string().optional(),
});
export type Project = z.infer<typeof project>;

export const modelChoice = z.object({ name: z.string(), model: z.string() });
export type ModelChoice = z.infer<typeof modelChoice>;

export const profile = z.object({
  name: z.string(),
  roles: z.record(z.string(), z.string()).default({}),
  choices: z.record(z.string(), z.array(modelChoice)).optional(),
});
export type Profile = z.infer<typeof profile>;

export const failure = z.object({
  kind: z.string(),
  step: z.string(),
  role: z.string().nullish(),
  model: z.string().nullish(),
  message: z.string(),
  diagnostic: z.string().default(""),
});
export type Failure = z.infer<typeof failure>;

export const pendingDecision = z.object({
  id: z.string(),
  summary: z.string(),
  kind: z.enum(["approval", "failure", "budget"]).default("approval"),
  failure: failure.nullish(),
  models: z.array(z.string()).default([]),
});
export type PendingDecision = z.infer<typeof pendingDecision>;

export const publication = z.object({
  branch: z.string(),
  pushed: z.boolean(),
  url: z.string().nullable(),
  error: z.string().nullish(),
});
export type Publication = z.infer<typeof publication>;

export const changeRequest = z.object({
  number: z.number(),
  url: z.string(),
  title: z.string(),
  state: z.enum(["draft", "open", "merged", "closed"]),
  checks: z.enum(["passing", "failing", "pending", "none", "unknown"]),
  conflicts: z.boolean().nullish(),
  review: z.enum(["approved", "changes_requested", "required"]).nullish(),
  mergedAt: z.string().nullish(),
  mergeCommit: z.string().nullish(),
});
export type ChangeRequest = z.infer<typeof changeRequest>;

export const runStatus = z.object({
  phase: z.string(),
  pendingDecision: pendingDecision.nullable(),
  failure: failure.nullish(),
  publication: publication.nullable(),
});
export type RunStatus = z.infer<typeof runStatus>;

export const routeReply = z.object({
  kind: z.enum(["answer", "publish", "change", "work", "update"]),
  reply: z.string().min(1),
  pullRequest: z.boolean().default(false),
  error: z.string().nullish(),
});
export type RouteReply = z.infer<typeof routeReply>;

export const runEvent = z.object({
  run: z.string(),
  seq: z.number(),
  at: z.string(),
  kind: z.string(),
  message: z.string(),
  role: z.string().nullable(),
  step: z.string().nullable(),
  data: z.record(z.string(), z.unknown()).default({}),
});
export type RunEvent = z.infer<typeof runEvent>;

export const TERMINAL_PHASES = [
  "Completed",
  "Rejected",
  "Failed",
  "Stopped",
] as const;

export function isTerminal(phase: string): boolean {
  return (TERMINAL_PHASES as readonly string[]).includes(phase);
}

export function pendingFromEvent(event: RunEvent): PendingDecision | undefined {
  if (event.kind !== "decision.requested" || !event.step) return undefined;
  const parsed = pendingDecision.safeParse({
    ...event.data,
    id: event.step,
    summary: event.message,
  });
  return parsed.success
    ? parsed.data
    : { id: event.step, summary: event.message, kind: "approval", models: [] };
}
