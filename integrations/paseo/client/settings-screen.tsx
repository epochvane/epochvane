import { type PluginSurfaceProps, useSettings } from "@getpaseo/plugin/client";
import { SettingsCard, SettingsInput, SettingsSection } from "@getpaseo/plugin/client/ui";
import { Text } from "react-native";
import { settingsDefinition } from "../shared/epochvane";

export function SettingsScreen({ theme }: PluginSurfaceProps) {
  const settings = useSettings(settingsDefinition);
  if (settings.status !== "ready") {
    return <Text style={{ color: theme.colors.foregroundMuted }}>{settings.status}</Text>;
  }
  const save = (changes: Partial<typeof settings.values>) =>
    settings.save({ ...settings.values, ...changes }, settings.revision);
  return (
    <SettingsSection title="Epochvane API">
      <SettingsCard>
        <SettingsInput
          label="API URL"
          hint="Where `epochvane serve` listens"
          initialValue={settings.values.apiUrl}
          onChangeText={(apiUrl) => void save({ apiUrl: apiUrl.trim() })}
          error={settings.saveError ? String(settings.saveError) : undefined}
        />
        <SettingsInput
          label="Namespace"
          hint="Namespace new runs are created in"
          initialValue={settings.values.namespace}
          onChangeText={(namespace) => void save({ namespace: namespace.trim() })}
        />
      </SettingsCard>
    </SettingsSection>
  );
}
