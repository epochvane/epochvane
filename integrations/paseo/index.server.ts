import type { PluginServerContext } from "@getpaseo/plugin/server";
import { EpochvaneApi, runPath } from "./server/api";
import { watchDecisions } from "./server/watcher";
import {
  type RunStatus,
  type RunSummary,
  decide,
  getRun,
  listProjects,
  listRuns,
  runEvents,
  settingsDefinition,
  startRun,
} from "./shared/epochvane";

export default function contribute(server: PluginServerContext) {
  const settings = server.registerSettings(settingsDefinition);
  const current = async () => {
    const state = await settings.read();
    return state.status === "ready" ? state.values : settingsDefinition.schema.parse({});
  };
  const api = new EpochvaneApi(async () => (await current()).apiUrl);

  server.handle(listProjects, () => api.get<string[]>("/projects"));
  server.handle(listRuns, () => api.get<RunSummary[]>("/runs"));
  server.handle(getRun, (run) => api.get<RunStatus>(runPath(run)));
  server.handle(startRun, (input) => api.post<RunSummary>("/runs", input));
  server.handle(decide, async ({ decisionId, approved, comment, ...run }) => {
    await api.post(`${runPath(run)}/decisions/${encodeURIComponent(decisionId)}`, {
      approved,
      comment,
    });
    return { ok: true };
  });
  server.handle(runEvents, (run, { push, signal }) => {
    api.follow(run, async (event) => void (await push(event)), signal).catch((error) => {
      if (!signal.aborted) console.error("epochvane events", error);
    });
    return () => {};
  });

  return watchDecisions(server, api, async () => (await current()).notify);
}
