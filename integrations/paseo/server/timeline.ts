import type {
  ProviderTimelineItem,
  ProviderToolCallDetail,
} from "@getpaseo/plugin/server/provider";
import type { RunEvent } from "../shared/epochvane";

const PHASE_NOTES: Record<string, string> = {
  Planning: "Planning",
  Implementing: "Implementing",
  Reviewing: "Validating and reviewing",
  Publishing: "Publishing",
};

export const FOLLOW_UP = "\n\nContext: this follows an earlier request in the same conversation:\n";

export function timelineItem(event: RunEvent): ProviderTimelineItem | null {
  const id = `${event.run}-${event.seq}`;
  switch (event.kind) {
    case "request":
      return {
        type: "user_message",
        id: requestId(event.run),
        text: event.message.split(FOLLOW_UP)[0],
      };
    case "guidance": {
      const clientMessageId = event.data.clientMessageId;
      const key = typeof clientMessageId === "string" ? clientMessageId : id;
      return { type: "user_message", id: guidanceId(key), text: event.message };
    }
    case "agent.text":
      return { type: "assistant_message", id, text: event.message };
    case "agent.tool":
      return toolCall(id, event);
    case "validation":
      return validation(id, event.message);
    case "review":
      return { type: "assistant_message", id, text: `**Review:** ${event.message}` };
    case "decision.requested":
      return { type: "assistant_message", id, text: decisionText(event) };
    case "decision.answered":
      return { type: "notification", id, level: "info", message: answerText(event) };
    case "interrupted":
      return { type: "notification", id, level: "warning", message: event.message };
    case "publication":
      return { type: "assistant_message", id, text: `**Published:** ${event.message}` };
    case "phase":
      return phase(id, event.message);
    default:
      return null;
  }
}

export function requestId(run: string): string {
  return `request-${run}`;
}

export function guidanceId(clientMessageId: string): string {
  return `guidance-${clientMessageId}`;
}

function phase(id: string, value: string): ProviderTimelineItem | null {
  if (value === "Failed") return { type: "error", id, message: "The run failed" };
  if (value === "Stopped")
    return { type: "notification", id, level: "warning", message: "Stopped" };
  if (value === "Rejected") return { type: "notification", id, level: "info", message: "Rejected" };
  const note = PHASE_NOTES[value];
  return note ? { type: "notification", id, level: "info", message: note } : null;
}

function decisionText(event: RunEvent): string {
  const subject = event.step?.startsWith("publish") ? "Ready to publish" : "Proposed plan";
  return `**${subject}** (${event.step})\n\n${event.message}`;
}

function answerText(event: RunEvent): string {
  const verdict = event.message.split(" ")[0];
  const labels: Record<string, string> = {
    approved: "Approved",
    rejected: "Rejected",
    revised: "Revising with your feedback",
    stopped: "Stopped",
  };
  return `${event.step}: ${labels[verdict] ?? event.message}`;
}

function toolCall(id: string, event: RunEvent): ProviderTimelineItem {
  const [tool = "tool", ...rest] = event.message.split(" ");
  const argument = rest.join(" ");
  return {
    type: "tool_call",
    id,
    callId: id,
    name: tool,
    status: "completed",
    error: null,
    detail: toolDetail(tool, argument),
    metadata: { role: event.role ?? "", step: event.step ?? "" },
  };
}

function toolDetail(tool: string, argument: string): ProviderToolCallDetail {
  switch (tool) {
    case "read":
      return { type: "read", filePath: argument };
    case "grep":
    case "glob":
      return { type: "search", query: argument, toolName: tool };
    case "bash":
      return { type: "shell", command: argument };
    case "edit":
    case "patch":
      return { type: "edit", filePath: argument };
    case "write":
      return { type: "write", filePath: argument };
    default:
      return { type: "plain_text", label: tool, text: argument, icon: "wrench" };
  }
}

function validation(id: string, message: string): ProviderTimelineItem {
  const match = /^(.*) → exit (-?\d+)$/.exec(message);
  const command = match?.[1] ?? message;
  const exitCode = match ? Number(match[2]) : null;
  const base = { type: "tool_call" as const, id, callId: id, name: "validate" };
  const detail = { type: "shell" as const, command, exitCode };
  return exitCode === 0
    ? { ...base, detail, status: "completed", error: null }
    : { ...base, detail, status: "failed", error: `exit ${exitCode}` };
}
