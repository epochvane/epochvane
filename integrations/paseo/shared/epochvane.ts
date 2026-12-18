import { defineRpc, defineSettings, defineSubscription } from "@getpaseo/plugin";
import { z } from "zod";

export const settingsDefinition = defineSettings({
  id: "connection",
  scope: "host",
  version: 1,
  schema: z.object({
    apiUrl: z.string().default("http://127.0.0.1:8787"),
    notify: z.boolean().default(true),
  }),
});

export const runRef = z.object({ namespace: z.string(), uid: z.string() });
export type RunRef = z.infer<typeof runRef>;

export const runStatus = z.object({
  phase: z.string(),
  planRevision: z.number(),
  completedTasks: z.number(),
  totalTasks: z.number(),
  repairRound: z.number(),
  workspace: z.object({ path: z.string(), branch: z.string() }).nullable(),
  pendingDecision: z.object({ id: z.string(), summary: z.string() }).nullable(),
  review: z
    .object({ approved: z.boolean(), summary: z.string(), issues: z.array(z.string()) })
    .nullable(),
  publication: z
    .object({
      branch: z.string(),
      commit: z.string().nullable(),
      pushed: z.boolean(),
      url: z.string().nullable(),
    })
    .nullable(),
});
export type RunStatus = z.infer<typeof runStatus>;

export const runSummary = runRef.extend({
  name: z.string(),
  project: z.string(),
  execution: z.string(),
  status: runStatus.nullable(),
});
export type RunSummary = z.infer<typeof runSummary>;

export const runEvent = z.object({
  seq: z.number(),
  at: z.string(),
  kind: z.string(),
  message: z.string(),
  role: z.string().nullable(),
  step: z.string().nullable(),
});
export type RunEvent = z.infer<typeof runEvent>;

export const listProjects = defineRpc({
  name: "epochvane.projects.list",
  input: z.object({}),
  output: z.array(z.string()),
});

export const listRuns = defineRpc({
  name: "epochvane.runs.list",
  input: z.object({}),
  output: z.array(runSummary),
});

export const getRun = defineRpc({
  name: "epochvane.runs.get",
  input: runRef,
  output: runStatus,
});

export const startRun = defineRpc({
  name: "epochvane.runs.start",
  input: z.object({ project: z.string(), objective: z.string().min(1) }),
  output: runSummary,
});

export const decide = defineRpc({
  name: "epochvane.runs.decide",
  input: runRef.extend({ decisionId: z.string(), approved: z.boolean(), comment: z.string() }),
  output: z.object({ ok: z.boolean() }),
});

export const runEvents = defineSubscription({
  name: "epochvane.runs.events",
  input: runRef,
  event: runEvent,
});
