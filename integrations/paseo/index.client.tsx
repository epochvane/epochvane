import type { PluginClientContext, PluginSidebarItemProps } from "@getpaseo/plugin/client";
import { SidebarRow } from "@getpaseo/plugin/client/ui";
import { RunScreen } from "./client/run-screen";
import { RunsScreen } from "./client/runs-screen";
import { SettingsScreen } from "./client/settings-screen";

function RunsItem({ currentScreen, openScreen }: PluginSidebarItemProps) {
  return (
    <SidebarRow
      icon="Route"
      active={currentScreen?.screenId === "runs" || currentScreen?.screenId === "run"}
      onPress={() => openScreen({ screenId: "runs" })}
    />
  );
}

export default function contribute(client: PluginClientContext) {
  const removers = [
    client.addScreen({ id: "runs", title: "Epochvane", Component: RunsScreen }),
    client.addScreen({ id: "run", title: "Epochvane run", Component: RunScreen }),
    client.addSidebarHeaderItem({ id: "runs", title: "Epochvane", Component: RunsItem }),
    client.addSettingsScreen({ id: "connection", title: "Connection", icon: "Plug", Component: SettingsScreen }),
    client.addCommandCenterItem({
      id: "open-runs",
      title: "Epochvane: open runs",
      icon: "Route",
      context: "global",
      keywords: ["epochvane", "agents", "run"],
      onSelect: ({ openScreen }) => openScreen({ screenId: "runs" }),
    }),
  ];
  return () => removers.forEach((remove) => remove());
}
