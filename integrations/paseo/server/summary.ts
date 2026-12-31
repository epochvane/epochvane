import type { ProviderMetric } from "@getpaseo/plugin/server/provider";
import type { ChangeRequest, Publication, RunEvent, RunStatus } from "../shared/epochvane";
import { type Lookup, changeRequestMetrics } from "./change-request";

type Tone = ProviderMetric["tone"];
interface Shown {
  value: string;
  tone?: Tone;
}

const PHASES: Record<string, Shown> = {
  Planning: { value: "Planning" },
  AwaitingDecision: { value: "Waiting for you", tone: "warning" },
  Implementing: { value: "Implementing" },
  Reviewing: { value: "Validating and reviewing" },
  Publishing: { value: "Publishing" },
  Completed: { value: "Completed", tone: "ok" },
  Rejected: { value: "Rejected", tone: "warning" },
  Failed: { value: "Failed", tone: "danger" },
  Stopped: { value: "Stopped", tone: "warning" },
};

const ANSWERS: Record<string, Shown> = {
  approved: { value: "Accepted", tone: "ok" },
  rejected: { value: "Rejected", tone: "danger" },
  revised: { value: "Revising", tone: "warning" },
  stopped: { value: "Stopped", tone: "warning" },
};
const AWAITING: Shown = { value: "Awaiting approval", tone: "warning" };

/**
 * What a run has done so far, folded from its events, for Paseo's overview: the session's
 * metrics while it runs and the turn's footer when it ends.
 */
export class RunSummary {
  private phase?: string;
  private plan?: Shown;
  private publish?: Shown;
  private attention?: Shown;
  private changes?: { files: number; added: number; removed: number };
  private checks?: { passed: number; failed: number };
  private validating = false;
  private review?: Shown;
  private reviews = 0;
  private published?: string;
  private publication?: Publication;
  private request?: ChangeRequest;
  private requestProblem?: string;
  private planText?: string;
  private closing?: string;
  private reviewText?: string;
  private files: string[] = [];

  /** Folds one event in; true when what the summary shows changed. */
  observe(event: RunEvent): boolean {
    const before = JSON.stringify(this.metrics());
    if (event.kind !== "validation" && event.kind !== "agent.thinking") this.validating = false;
    switch (event.kind) {
      case "phase":
        this.phase = event.message;
        break;
      case "decision.requested":
        this.requested(event);
        break;
      case "decision.answered":
        this.answered(event);
        break;
      case "plan":
        this.planText = planText(event);
        break;
      case "closing":
        this.closing = event.message;
        break;
      case "checkpoint":
        this.changes = changesOf(event.data) ?? this.changes;
        this.files = filePaths(event.data);
        break;
      case "validation":
        if (event.step?.startsWith("task-")) break;
        if (!this.validating) this.checks = { passed: 0, failed: 0 };
        this.validating = true;
        if (/→ exit 0$/.test(event.message)) this.checks!.passed += 1;
        else this.checks!.failed += 1;
        break;
      case "review":
        this.reviews += 1;
        this.reviewText = reviewText(event.message);
        this.review = event.message.startsWith("approved")
          ? { value: "Approved", tone: "ok" }
          : { value: "Changes requested", tone: "warning" };
        break;
      case "publication":
        this.published = event.message;
        this.publication = publicationOf(event.message);
        break;
    }
    return JSON.stringify(this.metrics()) !== before;
  }

  get outcome(): string | undefined {
    return this.phase;
  }

  get pushed(): boolean {
    return this.publication?.pushed || this.published?.startsWith("pushed ") || false;
  }

  /** Keeps the last known state through a failed lookup; returns what was known before. */
  recordLookup({ request, problem }: Lookup): ChangeRequest | undefined {
    const before = this.request;
    this.request = request ?? this.request;
    this.requestProblem = problem;
    return before;
  }

  recordPublication(publication: Publication): void {
    if (!publication.pushed) return;
    this.publication = publication;
    this.published = publication.url ?? publication.branch;
  }

  context(): { summary: string; plan: string; files: string[] } {
    const base = this.closing ?? this.reviewText ?? "";
    const publication = this.publicationText();
    if (!publication) return { summary: base, plan: this.planText ?? "", files: [...this.files] };
    const kept = sentences(base).filter((sentence) => !outdatedPushAsk(sentence));
    if (!kept.length) return { summary: publication, plan: this.planText ?? "", files: [...this.files] };
    const cleaned = kept.join(" ");
    const summary = /[.!?]$/.test(cleaned) ? `${cleaned} ${publication}` : `${cleaned}. ${publication}`;
    return { summary, plan: this.planText ?? "", files: [...this.files] };
  }

  private publicationText(): string | undefined {
    const publication = this.publication;
    if (publication) {
      if (publication.url) {
        return publication.branch
          ? `Pushed \`${publication.branch}\` and opened the change request: ${publication.url}.`
          : `The change request is open: ${publication.url}.`;
      }
      if (publication.error) {
        return publication.branch
          ? `Pushed \`${publication.branch}\`, but the change request was not opened: ${publication.error}`
          : "The change was pushed, but the change request was not opened.";
      }
      return publication.branch ? `Pushed \`${publication.branch}\`.` : undefined;
    }
    return this.published && this.published.includes(" ") ? this.published : undefined;
  }

  metrics(status?: RunStatus): ProviderMetric[] {
    const rows: ProviderMetric[] = [];
    const add = (label: string, shown?: Shown) => {
      if (shown) rows.push({ label, value: shown.value, ...(shown.tone ? { tone: shown.tone } : {}) });
    };
    const phase = status?.phase ?? this.phase;
    add("Status", phase ? (PHASES[phase] ?? { value: phase }) : undefined);
    add("Needs you", this.attention);
    add("Plan", this.plan);
    if (this.changes) {
      const { added, removed, files } = this.changes;
      add("Lines", { value: `+${added} −${removed}` });
      add("Files", { value: String(files) });
    }
    if (this.checks) {
      const { passed, failed } = this.checks;
      const total = passed + failed;
      add(
        "Validation",
        failed
          ? { value: `${failed} of ${total} failed`, tone: "danger" }
          : { value: `${passed} passed`, tone: "ok" },
      );
    }
    if (this.review) {
      const rounds = this.reviews > 1 ? ` (round ${this.reviews})` : "";
      add("Review", { value: `${this.review.value}${rounds}`, tone: this.review.tone });
    }
    add("Publish", this.publish);
    const publication = status?.publication;
    if (this.request) {
      if (publication) add("Branch", { value: publication.branch });
      rows.push(...changeRequestMetrics(this.request));
    } else if (publication) {
      add("Branch", { value: publication.branch });
      if (publication.url) add("Change request", { value: publication.url });
      else if (publication.error) add("Change request", { value: "not opened", tone: "warning" });
    } else if (this.published) {
      add("Published", { value: this.published });
    }
    if (this.requestProblem)
      add("Merge status check", { value: this.requestProblem, tone: "warning" });
    return rows;
  }

  private requested(event: RunEvent): void {
    const kind = String(event.data.kind ?? "");
    if (kind === "failure") this.attention = { value: `${event.step}: step failed`, tone: "danger" };
    else if (kind === "budget") this.attention = { value: "run budget used up", tone: "warning" };
    else if (event.step?.startsWith("publish")) this.publish = AWAITING;
    else if (event.step?.startsWith("check"))
      this.attention = { value: "a task needs your decision", tone: "warning" };
    else this.plan = AWAITING;
  }

  private answered(event: RunEvent): void {
    const step = event.step ?? "";
    const shown = ANSWERS[event.message.split(" ")[0]];
    if (step.startsWith("plan")) this.plan = shown ?? this.plan;
    else if (step.startsWith("publish")) this.publish = shown ?? this.publish;
    else this.attention = undefined;
  }
}

function publicationOf(message: string): Publication | undefined {
  if (message.startsWith("http")) {
    return { branch: "", pushed: true, url: message, error: null };
  }
  if (!message.includes(" ")) {
    return { branch: message, pushed: true, url: null, error: null };
  }
  return undefined;
}

function changesOf(data: Record<string, unknown>) {
  if (!Array.isArray(data.files)) return undefined;
  let added = 0;
  let removed = 0;
  for (const file of data.files as Array<Record<string, unknown>>) {
    added += typeof file.added === "number" ? file.added : 0;
    removed += typeof file.removed === "number" ? file.removed : 0;
  }
  return { files: data.files.length, added, removed };
}

function planText(event: RunEvent): string {
  const tasks = Array.isArray(event.data.tasks) ? event.data.tasks : [];
  const lines = tasks.flatMap((task: unknown) => {
    const title = (task ?? {}) as Record<string, unknown>;
    return typeof title.title === "string" ? [`- ${title.title}`] : [];
  });
  return [event.message, ...lines].join("\n");
}

function sentences(text: string): string[] {
  const out: string[] = [];
  let start = 0;
  for (let i = 0; i < text.length; i++) {
    if (".!?".includes(text[i]) && i + 1 < text.length && /\s/.test(text[i + 1])) {
      out.push(text.slice(start, i + 1));
      while (i + 1 < text.length && /\s/.test(text[i + 1])) i++;
      start = i + 1;
    }
  }
  if (start < text.length) out.push(text.slice(start));
  return out.filter((sentence) => sentence.trim());
}

function outdatedPushAsk(sentence: string): boolean {
  return /nothing has been pushed|not been pushed|nothing to push|ask me to push|ask me to open/i.test(
    sentence,
  );
}

function reviewText(message: string): string {
  if (message.startsWith("approved: ")) return message.slice("approved: ".length);
  if (message.startsWith("changes requested: ")) return message.slice("changes requested: ".length);
  return message;
}

function filePaths(data: Record<string, unknown>): string[] {
  if (!Array.isArray(data.files)) return [];
  return data.files.flatMap((file: unknown) => {
    const entry = (file ?? {}) as Record<string, unknown>;
    return typeof entry.path === "string" ? [entry.path] : [];
  });
}
