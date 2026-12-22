import type { ProviderMetric } from "@getpaseo/plugin/server/provider";
import type { RunEvent, RunStatus } from "../shared/epochvane";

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
      case "checkpoint":
        this.changes = changesOf(event.data) ?? this.changes;
        break;
      case "validation":
        if (!this.validating) this.checks = { passed: 0, failed: 0 };
        this.validating = true;
        if (/→ exit 0$/.test(event.message)) this.checks!.passed += 1;
        else this.checks!.failed += 1;
        break;
      case "review":
        this.reviews += 1;
        this.review = event.message.startsWith("approved")
          ? { value: "Approved", tone: "ok" }
          : { value: "Changes requested", tone: "warning" };
        break;
      case "publication":
        this.published = event.message;
        break;
    }
    return JSON.stringify(this.metrics()) !== before;
  }

  get outcome(): string | undefined {
    return this.phase;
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
    if (publication) {
      add("Branch", { value: publication.branch });
      if (publication.url) add("Change request", { value: publication.url });
      else if (publication.error) add("Change request", { value: "not opened", tone: "warning" });
    } else if (this.published) {
      add("Published", { value: this.published });
    }
    return rows;
  }

  private requested(event: RunEvent): void {
    const kind = String(event.data.kind ?? "");
    if (kind === "failure") this.attention = { value: `${event.step}: step failed`, tone: "danger" };
    else if (kind === "budget") this.attention = { value: "run budget used up", tone: "warning" };
    else if (event.step?.startsWith("publish")) this.publish = AWAITING;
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
