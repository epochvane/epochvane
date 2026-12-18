import type { PluginServerContext } from "@getpaseo/plugin/server";
import type { RunSummary } from "../shared/epochvane";
import type { EpochvaneApi } from "./api";

const INTERVAL_MS = 10_000;

export function watchDecisions(
  server: PluginServerContext,
  api: EpochvaneApi,
  enabled: () => Promise<boolean>,
): () => void {
  const notified = new Set<string>();
  const tick = async () => {
    if (!(await enabled())) return;
    const runs = await api.get<RunSummary[]>("/runs");
    for (const run of runs) {
      const decision = run.status?.pendingDecision;
      if (!decision) continue;
      const key = `${run.uid}:${decision.id}`;
      if (notified.has(key)) continue;
      notified.add(key);
      await server.notifications.send({
        title: `Epochvane: ${run.name} needs a decision`,
        body: decision.summary,
        key: key.slice(0, 128),
        open: { type: "screen", screenId: "run", params: { namespace: run.namespace, uid: run.uid } },
      });
    }
  };
  const timer = setInterval(() => {
    tick().catch((error) => console.error("epochvane watcher", error));
  }, INTERVAL_MS);
  return () => clearInterval(timer);
}
