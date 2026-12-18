import type { PluginServerContext } from "@getpaseo/plugin/server";
import { settingsDefinition } from "./shared/epochvane";
import { EpochvaneApi } from "./server/api";
import { originOf } from "./server/projects";
import { createEpochvaneProvider } from "./server/provider";

export default function contribute(server: PluginServerContext) {
  const settings = server.registerSettings(settingsDefinition);
  const current = async () => {
    const state = await settings.read();
    return state.status === "ready" ? state.values : settingsDefinition.schema.parse({});
  };
  server.registerProvider(
    createEpochvaneProvider({
      api: new EpochvaneApi(async () => (await current()).apiUrl),
      namespace: async () => (await current()).namespace,
      origin: originOf,
    }),
  );
  return () => {};
}
