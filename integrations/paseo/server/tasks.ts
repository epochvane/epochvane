import type { ProviderTimelineItem } from "@getpaseo/plugin/server/provider";
import type { RunEvent } from "../shared/epochvane";

type Status = "pending" | "in_progress" | "completed";
interface Row {
  id: string;
  text: string;
  status: Status;
  note?: string;
}

const REVIEW = "review";
const EXTRA: Array<[RegExp, (n: number) => string]> = [
  [/^repair-(\d+)$/, (n) => `Fix review findings (round ${n})`],
  [/^feedback-(\d+)$/, () => "Apply your feedback"],
  [/^steer-(\d+)$/, () => "Apply your feedback"],
  [/^takeover$/, () => "Architect finishes the work"],
];

/**
 * The run's plan as Paseo's task list: one todo item per run, replaced in place as tasks
 * start and finish, with validation and review as the last row and repairs added before it.
 */
export class RunTasks {
  private rows: Row[] = [];

  constructor(private readonly run: string) {}

  /** The updated todo item when the event changed the list, otherwise null. */
  observe(event: RunEvent): ProviderTimelineItem | null {
    const before = JSON.stringify(this.rows);
    if (event.kind === "plan") this.planned(event);
    else if (event.kind === "phase") this.phase(event.message);
    else if (event.step && event.kind === "checkpoint") this.finish(event.step);
    else if (event.step && event.kind === "task.check") this.checked(event.step, event.data.state);
    else if (event.step && event.kind.startsWith("agent.")) this.start(event.step);
    return JSON.stringify(this.rows) === before ? null : this.item();
  }

  item(): ProviderTimelineItem {
    return {
      type: "todo",
      id: `tasks-${this.run}`,
      items: this.rows.map((row) => ({
        id: row.id,
        text: row.note ? `${row.text} (${row.note})` : row.text,
        status: row.status,
        completed: row.status === "completed",
      })),
    };
  }

  private planned(event: RunEvent): void {
    const tasks = Array.isArray(event.data.tasks) ? event.data.tasks : [];
    const previous = this.rows;
    this.rows = tasks.flatMap((task: unknown) => {
      const { id, title, done } = (task ?? {}) as Record<string, unknown>;
      if (typeof id !== "string" || typeof title !== "string") return [];
      if (done === true) {
        const note = previous.find((row) => row.id === id)?.note;
        return [{ id, text: title, status: "completed" as Status, ...(note ? { note } : {}) }];
      }
      return [{ id, text: title, status: "pending" as Status }];
    });
    if (this.rows.length) this.rows.push({ id: REVIEW, text: "Validate and review", status: "pending" });
  }

  private start(step: string): void {
    let row = this.rows.find((r) => r.id === step);
    if (!row) {
      const extra = EXTRA.find(([pattern]) => pattern.test(step));
      if (!extra || !this.rows.length) return;
      row = { id: step, text: extra[1](Number(extra[0].exec(step)?.[1])), status: "pending" };
      const at = this.rows.findIndex((r) => r.id === REVIEW);
      this.rows.splice(at < 0 ? this.rows.length : at, 0, row);
    }
    if (row.status !== "pending") return;
    for (const other of this.rows) if (other.status === "in_progress") other.status = "completed";
    row.status = "in_progress";
  }

  private finish(step: string): void {
    const row = this.rows.find((r) => r.id === step);
    if (row) row.status = "completed";
  }

  private checked(step: string, state: unknown): void {
    const notes: Record<string, string> = {
      looping: "looping: checking",
      accepted: "accepted",
      fixing: "fixing",
      revised: "revised",
      taken_over: "taken over",
      asked: "needs your decision",
    };
    const note = typeof state === "string" ? notes[state] : undefined;
    if (!note) return;
    const row = this.rows.find((r) => r.id === step);
    if (!row) return;
    row.note = note;
    row.status = state === "accepted" || state === "revised" ? "completed" : "in_progress";
  }

  private phase(phase: string): void {
    const review = this.rows.find((r) => r.id === REVIEW);
    if (!review) return;
    if (phase === "Reviewing") {
      for (const row of this.rows) if (row !== review) row.status = "completed";
      review.status = "in_progress";
    } else if (phase === "Implementing" && review.status === "in_progress") {
      review.status = "pending";
    } else if (phase === "Publishing" || phase === "Completed") {
      for (const row of this.rows) row.status = "completed";
    }
  }
}
