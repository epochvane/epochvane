import type { PluginTheme } from "@getpaseo/plugin";

export function makeStyles(theme: PluginTheme, compact: boolean) {
  const size = theme.fontSize;
  const { colors } = theme;
  return {
    screen: { flex: 1, padding: compact ? 16 : 24, gap: 16, backgroundColor: colors.surface0 },
    card: {
      padding: 12,
      gap: 8,
      borderRadius: 8,
      borderWidth: 1,
      borderColor: colors.border,
      backgroundColor: colors.surface1,
    },
    row: { flexDirection: "row" as const, gap: 8, alignItems: "center" as const, flexWrap: "wrap" as const },
    title: { color: colors.foreground, fontSize: size?.xl ?? 20, fontWeight: "600" as const },
    heading: { color: colors.foreground, fontSize: size?.lg ?? 16, fontWeight: "600" as const },
    text: { color: colors.foreground, fontSize: size?.base ?? 14 },
    muted: { color: colors.foregroundMuted, fontSize: size?.sm ?? 12 },
    mono: { color: colors.foreground, fontSize: size?.code ?? 12, fontFamily: "monospace" },
    danger: { color: colors.statusDanger, fontSize: size?.sm ?? 12 },
    input: {
      minHeight: 72,
      padding: 8,
      borderRadius: 6,
      borderWidth: 1,
      borderColor: colors.border,
      color: colors.foreground,
      backgroundColor: colors.surface0,
    },
    button: { paddingVertical: 8, paddingHorizontal: 12, borderRadius: 6, backgroundColor: colors.accent },
    buttonText: { color: colors.accentForeground, fontWeight: "600" as const },
    secondary: { paddingVertical: 8, paddingHorizontal: 12, borderRadius: 6, backgroundColor: colors.surface2 },
    chip: { paddingVertical: 4, paddingHorizontal: 8, borderRadius: 999, backgroundColor: colors.surface2 },
    chipActive: { paddingVertical: 4, paddingHorizontal: 8, borderRadius: 999, backgroundColor: colors.accent },
  };
}

export type Styles = ReturnType<typeof makeStyles>;

export function phaseColor(theme: PluginTheme, phase: string | undefined): string {
  switch (phase) {
    case "Completed":
      return theme.colors.statusSuccess;
    case "AwaitingDecision":
      return theme.colors.statusWarning;
    case "Failed":
    case "Rejected":
      return theme.colors.statusDanger;
    default:
      return theme.colors.foregroundMuted;
  }
}
