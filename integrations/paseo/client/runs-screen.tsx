import { type PluginScreenProps, useRpc } from "@getpaseo/plugin/client";
import { ScrollView, TextInput } from "@getpaseo/plugin/client/ui";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useState } from "react";
import { Pressable, Text, View } from "react-native";
import { type RunSummary, listProjects, listRuns, startRun } from "../shared/epochvane";
import { type Styles, makeStyles, phaseColor } from "./styles";

export function RunsScreen({ theme, layout, openScreen }: PluginScreenProps) {
  const styles = useMemo(() => makeStyles(theme, layout.compact), [theme, layout.compact]);
  const fetchRuns = useRpc(listRuns);
  const runs = useQuery({
    queryKey: ["epochvane", "runs"],
    queryFn: () => fetchRuns({}),
    refetchInterval: 5000,
  });
  const open = (run: RunSummary) =>
    openScreen({ screenId: "run", params: { namespace: run.namespace, uid: run.uid } });

  return (
    <ScrollView style={{ flex: 1 }} contentContainerStyle={styles.screen}>
      <Text style={styles.title}>Epochvane</Text>
      <StartRun styles={styles} onStarted={open} />
      <Text style={styles.heading}>Runs</Text>
      {runs.error ? <Text style={styles.danger}>{String(runs.error)}</Text> : null}
      {runs.data?.length === 0 ? <Text style={styles.muted}>No runs yet.</Text> : null}
      {runs.data?.map((run) => (
        <Pressable key={run.uid} accessibilityRole="button" style={styles.card} onPress={() => open(run)}>
          <View style={styles.row}>
            <Text style={styles.text}>{run.name}</Text>
            <Text style={[styles.muted, { color: phaseColor(theme, run.status?.phase) }]}>
              {run.status?.phase ?? run.execution}
            </Text>
          </View>
          <Text style={styles.muted}>
            {run.project}
            {run.status ? ` · ${run.status.completedTasks}/${run.status.totalTasks} tasks` : ""}
            {run.status?.pendingDecision ? " · decision pending" : ""}
          </Text>
        </Pressable>
      ))}
    </ScrollView>
  );
}

function StartRun({ styles, onStarted }: { styles: Styles; onStarted(run: RunSummary): void }) {
  const queryClient = useQueryClient();
  const fetchProjects = useRpc(listProjects);
  const startRunRpc = useRpc(startRun);
  const projects = useQuery({ queryKey: ["epochvane", "projects"], queryFn: () => fetchProjects({}) });
  const [project, setProject] = useState<string>();
  const [objective, setObjective] = useState("");
  const start = useMutation({
    mutationFn: (input: { project: string; objective: string }) => startRunRpc(input),
    onSuccess: (run: RunSummary) => {
      setObjective("");
      void queryClient.invalidateQueries({ queryKey: ["epochvane", "runs"] });
      onStarted(run);
    },
  });

  useEffect(() => {
    if (!project && projects.data?.length) setProject(projects.data[0]);
  }, [project, projects.data]);

  const canStart = Boolean(project && objective.trim()) && !start.isPending;
  return (
    <View style={styles.card}>
      <Text style={styles.heading}>Start a run</Text>
      <View style={styles.row}>
        {projects.data?.map((name) => (
          <Pressable
            key={name}
            accessibilityRole="button"
            accessibilityState={{ selected: name === project }}
            style={name === project ? styles.chipActive : styles.chip}
            onPress={() => setProject(name)}
          >
            <Text style={name === project ? styles.buttonText : styles.text}>{name}</Text>
          </Pressable>
        ))}
      </View>
      <TextInput
        multiline
        accessibilityLabel="Objective"
        placeholder="What should the agents do?"
        value={objective}
        onChangeText={setObjective}
        style={styles.input}
      />
      {start.error ? <Text style={styles.danger}>{String(start.error)}</Text> : null}
      {projects.error ? <Text style={styles.danger}>{String(projects.error)}</Text> : null}
      <View style={styles.row}>
        <Pressable
          accessibilityRole="button"
          disabled={!canStart}
          style={[styles.button, { opacity: canStart ? 1 : 0.5 }]}
          onPress={() => project && start.mutate({ project, objective: objective.trim() })}
        >
          <Text style={styles.buttonText}>{start.isPending ? "Starting…" : "Start run"}</Text>
        </Pressable>
      </View>
    </View>
  );
}
