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

export function withImageNote(text: string, count: number): string {
  if (count <= 0) return text;
  return `${text}\n\n_${count} ${count === 1 ? "image" : "images"} attached_`;
}

function attachmentCount(event: RunEvent): number {
  return Array.isArray(event.data.attachments) ? event.data.attachments.length : 0;
}

export function timelineItem(event: RunEvent): ProviderTimelineItem | null {
  if (event.step === "route" && event.kind.startsWith("agent.")) return null;
  const id = `${event.run}-${event.seq}`;
  switch (event.kind) {
    case "request":
      return {
        type: "user_message",
        id: requestId(event.run),
        text: withImageNote(event.message.split(FOLLOW_UP)[0], attachmentCount(event)),
      };
    case "guidance":
    case "chat.message": {
      const clientMessageId = event.data.clientMessageId;
      const key = typeof clientMessageId === "string" ? clientMessageId : id;
      return {
        type: "user_message",
        id: guidanceId(key),
        text: withImageNote(event.message, attachmentCount(event)),
      };
    }
    case "closing":
    case "chat.reply":
      return { type: "assistant_message", id, text: event.message };
    case "agent.text":
      if ((event.role === "planner" || event.role === "reviewer") && structured(event.message))
        return null;
      return { type: "assistant_message", id, text: event.message };
    case "agent.tool":
      return toolCall(id, event);
    case "validation":
      return validation(id, event.message);
    case "review":
      return { type: "assistant_message", id, text: `**Review:** ${event.message}` };
    case "plan":
      return { type: "assistant_message", id, text: `**Plan**\n\n${event.message}` };
    case "decision.requested":
      return { type: "assistant_message", id, text: decisionText(event) };
    case "decision.answered":
      return { type: "notification", id, level: "info", message: answerText(event) };
    case "interrupted":
    case "decision.refused":
      return { type: "notification", id, level: "warning", message: event.message };
    case "agent.thinking":
      return { type: "notification", id, level: "info", message: event.message };
    case "agent.retrying":
      return { type: "notification", id, level: "warning", message: retrying(event) };
    case "agent.failed":
      return { type: "notification", id, level: "error", message: retrying(event) };
    case "task.check":
      return {
        type: "notification",
        id,
        level: event.data.state === "accepted" ? "info" : "warning",
        message: `${event.step ?? "Task"}: ${event.message}`,
      };
    case "checkpoint":
      return {
        type: "notification",
        id,
        level: "info",
        message: `${event.step ?? "Task"} done: ${event.message}${fileList(event.data)}`,
      };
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

function structured(text: string): boolean {
  const start = text.indexOf("{");
  const end = text.lastIndexOf("}");
  if (start === -1 || end <= start) return false;
  try {
    const parsed: unknown = JSON.parse(text.slice(start, end + 1));
    return (
      typeof parsed === "object" &&
      parsed !== null &&
      !Array.isArray(parsed) &&
      ("summary" in parsed || "kind" in parsed)
    );
  } catch {
    return false;
  }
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
  const subjects: Record<string, string> = { failure: "Step failed", budget: "Run budget used up" };
  const headings: Record<string, string> = {
    repairs: "Repair rounds used up",
    repeated: "The review repeats an issue",
    blocked: "A run cannot do this",
    conflicts: "Conflicts left to resolve",
  };
  const heading = Object.entries(headings).find(
    ([prefix]) => event.step === prefix || event.step?.startsWith(`${prefix}-`),
  )?.[1];
  const fallback =
    heading ??
    (event.step?.startsWith("publish")
      ? "Ready to publish"
      : event.step?.startsWith("check")
        ? "Task needs your decision"
        : "Proposed plan");
  const subject = subjects[String(event.data.kind)] ?? fallback;
  return `**${subject}** (${event.step})\n\n${event.message}`;
}

function retrying(event: RunEvent): string {
  const who = [event.role, event.step].filter(Boolean).join("/");
  return who ? `${who}: ${event.message}` : event.message;
}

function answerText(event: RunEvent): string {
  const verdict = event.message.split(" ")[0];
  const labels: Record<string, string> = {
    approved: "Approved",
    rejected: "Rejected",
    revised: "Revising with your feedback",
    stopped: "Stopped",
    retry: "Retrying",
    continue: "Continuing",
    abandoned: "Abandoned",
  };
  const model = /^retry with (\S+)/.exec(event.message)?.[1];
  if (model) return `${event.step}: Retrying with ${model}`;
  return `${event.step}: ${labels[verdict] ?? event.message}`;
}

function toolCall(id: string, event: RunEvent): ProviderTimelineItem {
  const [tool = "tool", ...rest] = event.message.split(" ");
  const argument = rest.join(" ");
  const data = event.data;
  const failed = data.status === "error" || (typeof data.exitCode === "number" && data.exitCode !== 0);
  const base = {
    type: "tool_call" as const,
    id,
    callId: id,
    name: tool,
    detail: toolDetail(tool, argument, data),
    metadata: { role: event.role ?? "", step: event.step ?? "" },
  };
  return failed
    ? { ...base, status: "failed", error: text(data.error) ?? `exit ${String(data.exitCode)}` }
    : { ...base, status: "completed", error: null };
}

// `data` is the engine's tool detail when it has one (path, diff, command, output, exitCode);
// older events carry only the message, so every field falls back to it.
function toolDetail(
  tool: string,
  argument: string,
  data: Record<string, unknown>,
): ProviderToolCallDetail {
  const path = text(data.path) ?? argument;
  switch (tool) {
    case "read":
      return { type: "read", filePath: path };
    case "grep":
    case "glob":
      return { type: "search", query: argument, toolName: tool };
    case "bash": {
      const exitCode = typeof data.exitCode === "number" ? data.exitCode : undefined;
      return {
        type: "shell",
        command: text(data.command) ?? argument,
        ...(text(data.output) !== undefined ? { output: text(data.output) } : {}),
        ...(exitCode !== undefined ? { exitCode } : {}),
      };
    }
    case "edit":
    case "patch":
    case "multiedit": {
      const unifiedDiff = text(data.diff);
      return { type: "edit", filePath: path, ...(unifiedDiff ? { unifiedDiff } : {}) };
    }
    case "write": {
      const content = text(data.content);
      return { type: "write", filePath: path, ...(content !== undefined ? { content } : {}) };
    }
    default:
      return { type: "plain_text", label: tool, text: argument, icon: "wrench" };
  }
}

function text(value: unknown): string | undefined {
  return typeof value === "string" ? value : undefined;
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

function fileList(data: Record<string, unknown>): string {
  if (!Array.isArray(data.files) || !data.files.length) return "";
  const shown = (data.files as Array<Record<string, unknown>>).slice(0, 12).map((file) => {
    const added = typeof file.added === "number" ? file.added : "?";
    const removed = typeof file.removed === "number" ? file.removed : "?";
    return `${String(file.path)} +${added} −${removed}`;
  });
  const more = data.files.length > shown.length ? `, and ${data.files.length - shown.length} more` : "";
  return `: ${shown.join(", ")}${more}`;
}
