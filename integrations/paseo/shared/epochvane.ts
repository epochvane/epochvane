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

export const runRef = z.object({ namespace: z.string(), uid: z.string() });
export type RunRef = z.infer<typeof runRef>;

export const project = z.object({ name: z.string(), repository: z.string() });
export type Project = z.infer<typeof project>;

export const runStatus = z.object({
  phase: z.string(),
  pendingDecision: z.object({ id: z.string(), summary: z.string() }).nullable(),
  publication: z
    .object({
      branch: z.string(),
      pushed: z.boolean(),
      url: z.string().nullable(),
      error: z.string().nullish(),
    })
    .nullable(),
});
export type RunStatus = z.infer<typeof runStatus>;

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
