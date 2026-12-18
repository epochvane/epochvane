import { type PluginScreenProps, useRpc, useSubscription } from "@getpaseo/plugin/client";
import { Markdown, ScrollView, TextInput } from "@getpaseo/plugin/client/ui";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { Pressable, Text, View } from "react-native";
import { type RunEvent, type RunRef, type RunStatus, decide, getRun, runEvents } from "../shared/epochvane";
import { type Styles, makeStyles, phaseColor } from "./styles";

const MAX_EVENTS = 500;

export function RunScreen({ theme, layout, params }: PluginScreenProps) {
  const styles = useMemo(() => makeStyles(theme, layout.compact), [theme, layout.compact]);
  const run = useMemo(() => ({ namespace: params.namespace ?? "epochvane", uid: params.uid ?? "" }), [params]);
  const fetchRun = useRpc(getRun);
  const status = useQuery({
    queryKey: ["epochvane", "run", run.uid],
    queryFn: () => fetchRun(run),
    refetchInterval: 3000,
    enabled: Boolean(run.uid),
  });
  const data = status.data;

  return (
    <ScrollView style={{ flex: 1 }} contentContainerStyle={styles.screen}>
      <View style={styles.row}>
        <Text style={styles.title}>Run {run.uid.slice(0, 8)}</Text>
        <Text style={[styles.heading, { color: phaseColor(theme, data?.phase) }]}>{data?.phase ?? "…"}</Text>
      </View>
      {status.error ? <Text style={styles.danger}>{String(status.error)}</Text> : null}
      {data ? <Overview styles={styles} status={data} /> : null}
      {data?.pendingDecision ? <DecisionCard styles={styles} run={run} status={data} /> : null}
      {data?.review ? (
        <View style={styles.card}>
          <Text style={styles.heading}>Review · {data.review.approved ? "approved" : "changes requested"}</Text>
          <Markdown>{data.review.summary}</Markdown>
          {data.review.issues.map((issue) => (
            <Text key={issue} style={styles.text}>• {issue}</Text>
          ))}
        </View>
      ) : null}
      <EventLog styles={styles} run={run} />
    </ScrollView>
  );
}

function Overview({ styles, status }: { styles: Styles; status: RunStatus }) {
  return (
    <View style={styles.card}>
      <Text style={styles.text}>
        Tasks {status.completedTasks}/{status.totalTasks} · plan rev {status.planRevision} · repair round{" "}
        {status.repairRound}
      </Text>
      {status.workspace ? <Text style={styles.muted}>Branch {status.workspace.branch}</Text> : null}
      {status.publication ? (
        <Text style={styles.muted}>
          {status.publication.pushed ? "Pushed" : "Committed"} {status.publication.commit?.slice(0, 8) ?? ""}
          {status.publication.url ? ` · ${status.publication.url}` : ""}
        </Text>
      ) : null}
    </View>
  );
}

function DecisionCard({ styles, run, status }: { styles: Styles; run: RunRef; status: RunStatus }) {
  const decision = status.pendingDecision!;
  const queryClient = useQueryClient();
  const [comment, setComment] = useState("");
  const answer = useMutation({
    mutationFn: useRpc(decide),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["epochvane", "run", run.uid] }),
  });
  const send = (approved: boolean) =>
    answer.mutate({ ...run, decisionId: decision.id, approved, comment: comment.trim() });

  return (
    <View style={styles.card}>
      <Text style={styles.heading}>Decision needed · {decision.id}</Text>
      <Markdown>{decision.summary}</Markdown>
      <TextInput
        accessibilityLabel="Comment"
        placeholder="Optional comment"
        value={comment}
        onChangeText={setComment}
        style={[styles.input, { minHeight: 40 }]}
      />
      {answer.error ? <Text style={styles.danger}>{String(answer.error)}</Text> : null}
      <View style={styles.row}>
        <Pressable accessibilityRole="button" disabled={answer.isPending} style={styles.button} onPress={() => send(true)}>
          <Text style={styles.buttonText}>Approve</Text>
        </Pressable>
        <Pressable accessibilityRole="button" disabled={answer.isPending} style={styles.secondary} onPress={() => send(false)}>
          <Text style={styles.text}>Reject</Text>
        </Pressable>
      </View>
    </View>
  );
}

function EventLog({ styles, run }: { styles: Styles; run: RunRef }) {
  const [events, setEvents] = useState<RunEvent[]>([]);
  const subscription = useSubscription(runEvents, run, (event) => {
    setEvents((current) =>
      current.some((e) => e.seq === event.seq) ? current : [...current, event].slice(-MAX_EVENTS),
    );
  });

  return (
    <View style={styles.card}>
      <Text style={styles.heading}>Activity</Text>
      {subscription.status === "error" ? <Text style={styles.danger}>{subscription.error.message}</Text> : null}
      {events.length === 0 ? <Text style={styles.muted}>Waiting for events…</Text> : null}
      {events.map((event) => (
        <View key={event.seq} style={{ gap: 2 }}>
          <Text style={styles.muted}>
            {new Date(event.at).toLocaleTimeString()} · {event.kind}
            {event.role ? ` · ${event.role}` : ""}
            {event.step ? `/${event.step}` : ""}
          </Text>
          <Text style={event.kind.startsWith("agent") ? styles.mono : styles.text}>{event.message}</Text>
        </View>
      ))}
    </View>
  );
}
