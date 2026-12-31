import {
  negotiateProviderCapabilities,
  type ProviderConfigState,
  type ProviderConnection,
  type ProviderContent,
  type ProviderEvent,
  type ProviderInput,
  type ProviderMetric,
  type ProviderPermissionRequest,
  type ProviderPermissionResponse,
  type ProviderPersistence,
  type ProviderRegistration,
} from "@getpaseo/plugin/server/provider";
import { randomUUID } from "node:crypto";
import {
  type ModelChoice,
  type PendingDecision,
  type Profile,
  type Project,
  type Publication,
  type RunEvent,
  type RunRef,
  type RunStatus,
  isTerminal,
  pendingDecision,
  pendingFromEvent,
} from "../shared/epochvane";
import { ApiError, type EpochvaneApi, runPath } from "./api";
import {
  publicationReply,
  refusalText,
  routeMessage,
} from "./conversation";
import { matchProject, repositoryKey } from "./projects";
import { RunSummary } from "./summary";
import { RunTasks } from "./tasks";
import {
  type ImageAttachment,
  imagesOf,
  refusedImages,
} from "./images";
import {
  FOLLOW_UP,
  guidanceId,
  requestId,
  timelineItem,
  withImageNote,
} from "./timeline";
import {
  changeRequestNews,
  type Intervals,
  type Lookup,
  watchChangeRequest,
} from "./change-request";
import {
  checkpointOf,
  currentBranch,
  followBranch,
  type Git,
  runGit,
  type SyncResult,
  syncWorktree,
} from "./worktree";

const CAPABILITIES = [
  "prompt.message",
  "prompt.image",
  "prompt.steer",
  "session.configure",
  "session.persistence",
  "session.metrics",
  "permission",
] as const;
// The default "model" runs with the project's own profile; every other choice is an
// Epochvane profile, applied to the next run the chat starts.
const MODEL = {
  id: "epochvane",
  label: "Project default",
  description: "The profile the Epochvane project names",
  isDefault: true,
};
class ImageRefusal extends Error {
  constructor(readonly sentence: string) {
    super(sentence);
  }
}

type ProviderModel = ProviderConfigState["models"][number];
const RECONNECT_MS = 2000;
const STOP_GRACE_MS = 5000;
const CONTINUE_RETRY_MS = 1000;

export interface ProviderDeps {
  api: EpochvaneApi;
  namespace(): Promise<string>;
  origin(cwd: string): Promise<string | undefined>;
  stopGraceMs?: number;
  continueRetryMs?: number;
  git?: Git;
  changeRequestEvery?: Intervals;
}

interface ActiveRun {
  run: RunRef;
  turnId: string;
  after: number;
  abort: AbortController;
  permission?: PendingDecision;
  announced?: boolean;
}

interface Routing {
  turnId: string;
  canceled: boolean;
  done: Promise<void>;
  release?: () => void;
  interrupted?: boolean;
  restartPending?: boolean;
  gracePromise?: Promise<void>;
  graceResolve?: () => void;
  graceTimer?: ReturnType<typeof setTimeout>;
}

interface Session {
  id: string;
  cwd: string;
  project?: string;
  projects: Project[];
  profile?: string;
  profiles: Profile[];
  models: Record<string, string>;
  runs: RunRef[];
  objective?: string;
  active?: ActiveRun;
  routing?: Routing;
  parked?: ParkedRun;
  syncing?: Promise<void>;
  syncNote?: string;
  watching?: AbortController;
  summaries: Map<string, RunSummary>;
  tasks: Map<string, RunTasks>;
  usable: Set<string>;
  setupFailed: Set<string>;
}

interface ParkedRun {
  run: RunRef;
  after: number;
  timer: ReturnType<typeof setTimeout>;
}

type Emit = (event: ProviderEvent) => void;

export function createEpochvaneProvider(
  deps: ProviderDeps,
): ProviderRegistration {
  return {
    id: "epochvane",
    label: "Epochvane",
    description:
      "Durable, governed agent runs: plan, approve, implement, review and publish",
    icon: "icon.svg",
    async status() {
      try {
        await deps.api.get("/projects");
        return { available: true };
      } catch (error) {
        return {
          available: false,
          diagnostic: `Epochvane API unreachable: ${message(error)}`,
        };
      }
    },
    async connect(request) {
      if (!request.versions.includes(1))
        throw new Error("Provider protocol version 1 is required");
      const capabilities = negotiateProviderCapabilities(
        request.capabilities,
        CAPABILITIES,
      );
      return new Connection(deps, capabilities).handle;
    },
  };
}

class Connection {
  private readonly listeners = new Set<Emit>();
  private readonly sessions = new Map<string, Session>();
  private closed = false;
  readonly handle: ProviderConnection;

  constructor(
    private readonly deps: ProviderDeps,
    private readonly capabilities: readonly string[],
  ) {
    this.handle = {
      version: 1,
      capabilities,
      send: async (input) => {
        if (this.closed) throw new Error("Provider connection is closed");
        queueMicrotask(
          () =>
            void this.dispatch(input).catch((error) => this.fail(input, error)),
        );
      },
      onEvent: (listener) => {
        this.listeners.add(listener);
        return () => this.listeners.delete(listener);
      },
      close: async () => {
        this.closed = true;
        for (const session of this.sessions.values()) {
          if (session.routing) this.cancelRouting(session, session.routing);
          session.active?.abort.abort();
          session.watching?.abort();
        }
        this.sessions.clear();
        this.listeners.clear();
      },
    };
  }

  private emit: Emit = (event) => {
    if (!this.closed) for (const listener of this.listeners) listener(event);
  };

  private async dispatch(input: ProviderInput): Promise<void> {
    switch (input.type) {
      case "catalog":
        this.emit({
          type: "catalog",
          requestId: input.requestId,
          catalog: {
            models: models(await this.profiles()),
            modes: [],
            defaultModel: MODEL.id,
          },
        });
        return;
      case "session.open":
        return this.open(input);
      case "session.prompt":
        return this.prompt(this.session(input.sessionId), input.prompt);
      case "session.permission":
        return this.answer(
          this.session(input.sessionId),
          input.permissionId,
          input.response,
        );
      case "session.interrupt": {
        const session = this.session(input.sessionId);
        const routing = session.routing;
        if (routing) this.interruptRouting(session, routing);
        this.park(session);
        this.emit({ type: "request.completed", requestId: input.requestId });
        return;
      }
      case "session.configure":
        return this.configure(this.session(input.sessionId), input);
      case "session.close": {
        const closing = this.sessions.get(input.sessionId);
        if (closing?.routing) this.cancelRouting(closing, closing.routing);
        closing?.active?.abort.abort();
        closing?.watching?.abort();
        this.sessions.delete(input.sessionId);
        this.emit({ type: "session.closed", sessionId: input.sessionId });
        this.emit({ type: "request.completed", requestId: input.requestId });
        return;
      }
      default:
        if ("requestId" in input) {
          const error = {
            message: `${input.type} is not supported by Epochvane`,
          };
          this.emit({
            type: "request.failed",
            requestId: input.requestId,
            error,
          });
        }
    }
  }

  private async open(
    input: Extract<ProviderInput, { type: "session.open" }>,
  ): Promise<void> {
    const saved = restore(input.persistence);
    const [projects, profiles] = await Promise.all([
      this.deps.api.get<Project[]>("/projects").catch(() => []),
      this.profiles(),
    ]);
    const option = input.config.providerOptions?.project;
    const chosen = typeof option === "string" ? option : saved.project;
    const session: Session = {
      id: input.sessionId,
      cwd: input.config.cwd,
      projects,
      profiles,
      profile:
        input.config.model !== undefined
          ? profileOf(input.config.model)
          : saved.profile,
      models: { ...saved.models },
      runs: saved.runs,
      summaries: new Map(),
      tasks: new Map(),
      usable: new Set(saved.usable),
      setupFailed: new Set(),
      project:
        chosen ??
        matchProject(projects, await this.deps.origin(input.config.cwd)),
    };
    for (const [key, value] of Object.entries(
      input.config.providerOptions ?? {},
    )) {
      const role = roleOf(key);
      if (!role) continue;
      if (typeof value === "string" && value !== DEFAULT_CHOICE)
        session.models[role] = value;
      else delete session.models[role];
    }
    pruneModels(session);
    this.sessions.set(session.id, session);
    this.emit({
      type: "session.opened",
      requestId: input.requestId,
      sessionId: session.id,
      capabilities: this.capabilities,
      restoration: "core",
      persistence: persistence(session),
      title: input.config.title,
      cwd: session.cwd,
    });
    this.emit({
      type: "session.config",
      sessionId: session.id,
      config: config(session),
    });
    const resume = await this.history(session, input.history === "replay");
    this.emit({
      type: "session.ready",
      requestId: input.requestId,
      sessionId: session.id,
    });
    if (resume) await this.resume(session, resume.run, resume.after);
  }

  private async history(
    session: Session,
    replay: boolean,
  ): Promise<{ run: RunRef; after: number } | undefined> {
    let last: { run: RunRef; after: number; terminal: boolean } | undefined;
    // A continuing run's request repeats the message already stored as a
    // chat.message on its parent; replaying both would show it twice.
    const routedIds = new Set<string>();
    const routedTexts = new Set<string>();
    for (const run of session.runs) {
      const events: RunEvent[] = [];
      await this.deps.api
        .events(run, { after: 0, follow: false }, (event) => events.push(event))
        .catch(() => undefined);
      if (this.setupFailedIn(events)) session.setupFailed.add(run.uid);
      if (events.some((e) => e.kind === "phase" && isTerminal(e.message))) {
        this.seen.add(run.uid);
        session.usable.add(run.uid);
      }
      const summary = summaryOf(session, run.uid);
      const tasks = tasksOf(session, run.uid);
      let todo = false;
      for (const [index, event] of events.entries()) {
        summary.observe(event);
        todo = tasks.observe(event) !== null || todo;
        if (event.kind === "chat.message" && event.step === "route") {
          if (typeof event.data.clientMessageId === "string")
            routedIds.add(event.data.clientMessageId);
          routedTexts.add(event.message);
        }
        if (event.kind === "request")
          session.objective = event.message.split(FOLLOW_UP)[0];
        const duplicateRequest =
          replay &&
          index === 0 &&
          event.kind === "request" &&
          ((typeof event.data.clientMessageId === "string" &&
            routedIds.has(event.data.clientMessageId)) ||
            routedTexts.has(event.message.split(FOLLOW_UP)[0]));
        const item = replay && !duplicateRequest ? timelineItem(event) : null;
        if (item)
          this.emit({
            type: "timeline.item",
            sessionId: session.id,
            item,
            timestamp: event.at,
          });
      }
      const terminal = events.some(
        (e) => e.kind === "phase" && isTerminal(e.message),
      );
      if (replay && todo)
        this.emit({ type: "timeline.item", sessionId: session.id, item: tasks.item() });
      // Paseo puts a replayed turn's metrics back on its footer.
      if (replay && (summary.outcome === "Completed" || summary.outcome === "Rejected"))
        this.emit({
          type: "session.turn",
          sessionId: session.id,
          turnId: `turn-${run.uid}`,
          state: "completed",
          metrics: summary.metrics(),
        });
      last = { run, after: events.at(-1)?.seq ?? 0, terminal };
    }
    const latest = session.runs.at(-1);
    if (latest) this.publishMetrics(session, summaryOf(session, latest.uid).metrics());
    const published = session.runs.filter((run) => summaryOf(session, run.uid).pushed).at(-1);
    if (published) this.watchChangeRequest(session, published);
    return last && !last.terminal ? last : undefined;
  }

  private async resume(
    session: Session,
    run: RunRef,
    after: number,
  ): Promise<void> {
    this.startTurn(session, run, `resume-${run.uid}`, after);
    await this.askAgain(session);
  }

  private async askAgain(session: Session): Promise<void> {
    const active = session.active;
    if (!active) return;
    const status = await this.deps.api
      .get<RunStatus>(runPath(active.run))
      .catch(() => undefined);
    const pending = pendingDecision.safeParse(status?.pendingDecision);
    if (pending.success && session.active === active) {
      active.permission = undefined;
      this.requestPermission(session, pending.data);
    }
  }

  private async refuseImages(
    session: Session,
    prompt: Extract<ProviderInput, { type: "session.prompt" }>["prompt"],
    text: string,
    sentence: string,
    advice: string = "send it again without that image or with another one.",
    parked: ParkedRun | undefined = this.unpark(session),
  ): Promise<void> {
    if (text)
      this.emit({
        type: "timeline.item",
        sessionId: session.id,
        item: {
          type: "user_message",
          id: guidanceId(prompt.clientMessageId),
          text,
          clientMessageId: prompt.clientMessageId,
        },
      });
    this.emit({
      type: "timeline.item",
      sessionId: session.id,
      item: {
        type: "notification",
        id: `refused-${prompt.clientMessageId}`,
        level: "error",
        message: `${sentence}${sentence.endsWith(".") ? "" : "."} The message was not sent; ${advice}`,
      },
    });
    this.emit({
      type: "session.prompt_result",
      sessionId: session.id,
      clientMessageId: prompt.clientMessageId,
      result: { type: "failed", error: { message: sentence } },
    });
    if (session.routing?.interrupted && !session.routing.canceled)
      this.unparkRouting(session.routing);
    if (parked) {
      this.startTurn(
        session,
        parked.run,
        `resume-${parked.run.uid}-${prompt.clientMessageId}`,
        parked.after,
      );
      await this.askAgain(session);
    }
  }

  private async prompt(
    session: Session,
    prompt: Extract<ProviderInput, { type: "session.prompt" }>["prompt"],
  ): Promise<void> {
    const reply = (
      result: Extract<
        ProviderEvent,
        { type: "session.prompt_result" }
      >["result"],
    ) =>
      this.emit({
        type: "session.prompt_result",
        sessionId: session.id,
        clientMessageId: prompt.clientMessageId,
        result,
      });
    const text =
      prompt.input.type === "message" ? contentText(prompt.input.content) : "";
    const images =
      prompt.input.type === "message" ? imagesOf(prompt.input.content) : [];
    const refused = refusedImages(images);
    if (refused) return this.refuseImages(session, prompt, text, refused);
    if (!text) {
      if (!images.length)
        return reply({
          type: "failed",
          error: { message: "Send a message describing the work" },
        });
      return this.refuseImages(
        session,
        prompt,
        text,
        "Say in the message what to do with the attached image",
        "send it again with some text.",
      );
    }

    // A message typed while a routing turn was interrupted is the follow-up
    // Paseo interrupts for; unpark that turn so both messages are handled.
    // Waiting on a routing turn that started no run (answer/publish) means a
    // steer was aimed at that turn, not at a run, so route it conversationally.
    let waitedRouting = false;
    if (session.routing) {
      waitedRouting = true;
      if (session.routing.interrupted && !session.routing.canceled)
        this.unparkRouting(session.routing);
    }
    while (session.routing) {
      waitedRouting = true;
      await session.routing.done;
    }

    const active = session.active;
    // While the run works, a message steers the step in progress (it resumes the same session
    // with the message), as a coding agent would. At a decision it is feedback for that decision.
    const steer = prompt.delivery === "steer" || !active?.permission;
    let parked: ParkedRun | undefined;
    try {
      if (
        active &&
        (await this.guide(session, active.run, text, prompt, steer, images))
      ) {
        return reply({ type: "steer", turnId: active.turnId });
      }
      parked = this.unpark(session);
      if (parked && (await this.guide(session, parked.run, text, prompt, true, images))) {
        const turnId = `turn-${parked.run.uid}-${prompt.clientMessageId}`;
        reply({ type: "turn", turnId });
        this.startTurn(session, parked.run, turnId, parked.after);
        await this.askAgain(session);
        return;
      }
    } catch (error) {
      if (!(error instanceof ImageRefusal)) throw error;
      return this.refuseImages(session, prompt, text, error.sentence, undefined, parked);
    }
    if (prompt.delivery === "steer" && !waitedRouting) {
      return reply({
        type: "failed",
        error: { message: "There is no running Epochvane run to steer" },
      });
    }
    const project = session.project;
    if (!project) {
      const choices =
        session.projects.map((p) => p.name).join(", ") || "none configured";
      const error = {
        message: `Choose an Epochvane project in the composer (${choices})`,
      };
      return reply({ type: "failed", error });
    }
    const parent = this.parent(session);
    if (parent) {
      const turnId = `turn-${prompt.clientMessageId}`;
      let releaseDone!: () => void;
      const routing: Routing = {
        turnId,
        canceled: false,
        done: new Promise<void>((resolve) => {
          releaseDone = resolve;
        }),
        release: () => releaseDone(),
      };
      session.routing = routing;
      reply({ type: "turn", turnId });
      this.converse(session, routing, parent, project, text, prompt.clientMessageId, images)
        .catch((error) => {
          if (!routing.canceled)
            this.emit({
              type: "session.turn",
              sessionId: session.id,
              turnId,
              state: "failed",
              error: { message: message(error) },
            });
        })
        .finally(() => {
          if (session.routing === routing) session.routing = undefined;
          routing.release?.();
        });
      await routing.done;
      return;
    }
    let run: RunRef | undefined;
    try {
      run = await this.createRun(
        project,
        objective(text, session.objective),
        session.profile,
        session.models,
        undefined,
        false,
        undefined,
        await this.publishBranch(session, project),
        false,
        images,
      );
    } catch (error) {
      if (images.length && error instanceof ApiError && error.status === 422)
        return this.refuseImages(session, prompt, text, refusalText(error));
      return reply({ type: "failed", error: { message: refusalText(error) } });
    }
    session.objective = text;
    session.runs.push({ ...run, project });
    this.emit({
      type: "session.persistence",
      sessionId: session.id,
      persistence: persistence(session),
    });
    this.emit({
      type: "timeline.item",
      sessionId: session.id,
      item: {
        type: "user_message",
        id: requestId(run.uid),
        text: withImageNote(text, images.length),
        clientMessageId: prompt.clientMessageId,
      },
    });
    const turnId = `turn-${run.uid}`;
    reply({ type: "turn", turnId });
    this.startTurn(session, run, turnId, 0);
  }

  private async converse(
    session: Session,
    routing: Routing,
    parent: RunRef,
    project: string,
    text: string,
    clientMessageId: string,
    images: ImageAttachment[],
  ): Promise<void> {
    this.emit({
      type: "session.turn",
      sessionId: session.id,
      turnId: routing.turnId,
      state: "started",
    });
    this.emit({
      type: "timeline.item",
      sessionId: session.id,
      item: {
        type: "user_message",
        id: guidanceId(clientMessageId),
        text: withImageNote(text, images.length),
        clientMessageId,
      },
    });
    const route = await routeMessage(
      (path, body) =>
        this.whileClosing(() => this.deps.api.post(path, body)),
      parent,
      summaryOf(session, parent.uid).context(),
      text,
      clientMessageId,
      images,
    );
    await this.awaitRoutingGrace(session, routing);
    if (routing.canceled) return;
    this.emit({
      type: "timeline.item",
      sessionId: session.id,
      item: {
        type: "assistant_message",
        id: `reply-${clientMessageId}`,
        text: route.reply,
      },
    });
    if (route.kind === "answer") {
      this.emit({
        type: "session.turn",
        sessionId: session.id,
        turnId: routing.turnId,
        state: "completed",
      });
      return;
    }
    if (route.kind === "publish") {
      let publishedText: string;
      let publication: Publication | undefined;
      try {
        publication = await this.deps.api.post<Publication>(
          `${runPath(parent)}/publish`,
          { pullRequest: route.pullRequest },
        );
        summaryOf(session, parent.uid).recordPublication(publication);
        publishedText = publicationReply(publication, route.pullRequest);
      } catch (error) {
        publishedText = refusalText(error);
      }
      await this.awaitRoutingGrace(session, routing);
      this.emit({
        type: "timeline.item",
        sessionId: session.id,
        item: {
          type: "assistant_message",
          id: `published-${clientMessageId}`,
          text: publishedText,
        },
      });
      await this.followPush(session, parent.uid, publication);
      if (publication?.pushed) this.watchChangeRequest(session, parent);
      if (!routing.canceled)
        this.emit({
          type: "session.turn",
          sessionId: session.id,
          turnId: routing.turnId,
          state: "completed",
        });
      return;
    }
    let run: RunRef;
    try {
      run = await this.createRun(
        project,
        objective(text, session.objective),
        session.profile,
        session.models,
        parent.uid,
        route.kind === "change",
        clientMessageId,
        undefined,
        route.kind === "update",
        images,
      );
    } catch (error) {
      await this.awaitRoutingGrace(session, routing);
      if (!routing.canceled)
        this.emit({
          type: "session.turn",
          sessionId: session.id,
          turnId: routing.turnId,
          state: "failed",
          error: { message: images.length ? refusalText(error) : message(error) },
        });
      return;
    }
    await this.awaitRoutingGrace(session, routing);
    if (routing.canceled) {
      await this.stop(run);
      return;
    }
    session.objective = text;
    session.runs.push({ ...run, project });
    this.emit({
      type: "session.persistence",
      sessionId: session.id,
      persistence: persistence(session),
    });
    this.startTurn(session, run, routing.turnId, 0, true);
  }

  // The run a new run continues: the nearest earlier run of this chat's project that reached a
  // terminal phase, so a follow-up never builds on a run whose workspace setup failed. A run
  // saved by an older version has no recorded project and counts as this chat's own; runs from
  // before the usable set was saved count as usable until their events say otherwise.
  private parent(session: Session): RunRef | undefined {
    if (!session.project) return undefined;
    for (const run of session.runs.toReversed()) {
      if (run.project !== undefined && run.project !== session.project) continue;
      if (session.setupFailed.has(run.uid)) continue;
      if (session.usable.has(run.uid) || !this.seen.has(run.uid)) return run;
    }
    return undefined;
  }

  // uids whose terminal phase has been seen, live or in a replayed history
  private readonly seen = new Set<string>();

  // A run that never got its workspace from the parent's checkpoint cannot be built on: its
  // work would start from the project's default branch, not the parent's. Runs that failed or
  // were stopped after setup keep their workspace and stay continuable.
  private setupFailedIn(events: readonly RunEvent[]): boolean {
    return events.some(
      (event) => event.kind === "agent.failed" && event.step === "continue_workspace",
    );
  }

  // A just-stopped or still-closing parent makes the engine refuse with 409 for a moment, so a
  // continuing run retries briefly. Any other failure, and a continued run that never starts,
  // would lose the parent's unpublished work, so it is reported instead of retried differently.
  // The branch a new run publishes to, so tools that follow the worktree's branch find its pull
  // request. Nothing is sent for the default branch or for a checkout of another repository.
  private async publishBranch(session: Session, name: string): Promise<string | undefined> {
    const project = session.projects.find((p) => p.name === name);
    if (!project?.defaultBranch) return undefined;
    const origin = await this.deps.origin(session.cwd);
    if (!origin || repositoryKey(origin) !== repositoryKey(project.repository)) return undefined;
    const branch = await currentBranch(this.deps.git ?? runGit, session.cwd);
    return branch === project.defaultBranch ? undefined : branch;
  }

  private async createRun(
    project: string,
    objectiveText: string,
    profile: string | undefined,
    models: Record<string, string>,
    continues: string | undefined,
    skipPlanning = false,
    clientMessageId?: string,
    branch?: string,
    updateFromBase = false,
    images: ImageAttachment[] = [],
  ): Promise<RunRef> {
    const body = {
      project,
      objective: objectiveText,
      namespace: await this.deps.namespace(),
      ...(profile ? { profile } : {}),
      ...(Object.keys(models).length ? { models: { ...models } } : {}),
      ...(continues ? { continues } : {}),
      ...(skipPlanning ? { skipPlanning: true } : {}),
      ...(updateFromBase ? { updateFromBase: true } : {}),
      ...(clientMessageId ? { clientMessageId } : {}),
      ...(branch ? { branch } : {}),
      ...(images.length ? { attachments: images } : {}),
    };
    if (!continues) return this.deps.api.post<RunRef>("/runs", body);
    return this.whileClosing(() => this.deps.api.post<RunRef>("/runs", body));
  }

  private async whileClosing<T>(attempt: () => Promise<T>): Promise<T> {
    const delay = this.deps.continueRetryMs ?? CONTINUE_RETRY_MS;
    const deadline = Date.now() + delay;
    for (;;) {
      try {
        return await attempt();
      } catch (error) {
        if (
          !(error instanceof ApiError && error.status === 409) ||
          Date.now() >= deadline
        )
          throw error;
        await sleep(delay);
      }
    }
  }

  private async guide(
    session: Session,
    run: RunRef,
    text: string,
    prompt: Extract<ProviderInput, { type: "session.prompt" }>["prompt"],
    interrupt = prompt.delivery === "steer",
    images: ImageAttachment[] = [],
  ): Promise<boolean> {
    try {
      await this.deps.api.post(`${runPath(run)}/messages`, {
        text,
        interrupt,
        clientMessageId: prompt.clientMessageId,
        ...(images.length ? { attachments: images } : {}),
      });
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) return false;
      if (error instanceof ApiError && error.status === 422 && images.length)
        throw new ImageRefusal(refusalText(error));
      throw error;
    }
    this.emit({
      type: "timeline.item",
      sessionId: session.id,
      item: {
        type: "user_message",
        id: guidanceId(prompt.clientMessageId),
        text: withImageNote(text, images.length),
        clientMessageId: prompt.clientMessageId,
      },
    });
    return true;
  }

  private startTurn(
    session: Session,
    run: RunRef,
    turnId: string,
    after: number,
    announced = false,
  ): void {
    session.active?.abort.abort();
    const active: ActiveRun = {
      run,
      turnId,
      after,
      abort: new AbortController(),
      announced,
    };
    session.active = active;
    if (!announced)
      this.emit({
        type: "session.turn",
        sessionId: session.id,
        turnId,
        state: "started",
      });
    void this.follow(session, active);
  }

  private async follow(session: Session, active: ActiveRun): Promise<void> {
    while (!active.abort.signal.aborted && !this.closed) {
      try {
        await this.deps.api.events(
          active.run,
          { after: active.after, follow: true, signal: active.abort.signal },
          (event) => void this.observe(session, active, event),
        );
      } catch (error) {
        if (active.abort.signal.aborted) return;
        console.error("epochvane: event stream", message(error));
      }
      await sleep(RECONNECT_MS, active.abort.signal);
    }
  }

  private async observe(
    session: Session,
    active: ActiveRun,
    event: RunEvent,
  ): Promise<void> {
    if (event.seq <= active.after || session.active !== active) return;
    active.after = event.seq;
    const item = timelineItem(event);
    if (item && !(active.announced && event.kind === "request"))
      this.emit({
        type: "timeline.item",
        sessionId: session.id,
        item,
        timestamp: event.at,
      });
    if (event.kind === "checkpoint") this.syncCheckpoint(session, event);
    const summary = summaryOf(session, event.run);
    if (summary.observe(event)) this.publishMetrics(session, summary.metrics());
    const todo = tasksOf(session, event.run).observe(event);
    if (todo)
      this.emit({ type: "timeline.item", sessionId: session.id, item: todo, timestamp: event.at });
    const pending = pendingFromEvent(event);
    if (pending) {
      this.requestPermission(session, pending);
    } else if (
      event.kind === "decision.answered" &&
      event.step === active.permission?.id
    ) {
      this.resolvePermission(session, active);
    } else if (event.kind === "decision.refused") {
      await this.askAgain(session);
    } else if (event.kind === "agent.failed" && event.step === "continue_workspace") {
      session.setupFailed.add(active.run.uid);
      this.emit({
        type: "session.persistence",
        sessionId: session.id,
        persistence: persistence(session),
      });
    } else if (event.kind === "phase" && isTerminal(event.message)) {
      this.seen.add(active.run.uid);
      session.usable.add(active.run.uid);
      await this.finish(session, active, event.message);
    }
  }

  // Runs work in their own clone, so Paseo's change counts and diff would show nothing; bring
  // each checkpoint into the chat's worktree when that can be done without overwriting anything.
  private syncCheckpoint(session: Session, event: RunEvent): void {
    const checkpoint = checkpointOf(event.data);
    if (!checkpoint) return;
    const git = this.deps.git ?? runGit;
    session.syncing = (session.syncing ?? Promise.resolve()).then(async () => {
      const result: SyncResult = await syncWorktree(
        git,
        session.cwd,
        checkpoint,
      ).catch((error) => ({ synced: false, reason: message(error) }));
      const refresh = () =>
        this.publishMetrics(session, summaryOf(session, event.run).metrics());
      if (result.synced) {
        const hadNote = session.syncNote !== undefined;
        session.syncNote = undefined;
        if (hadNote) refresh();
        return;
      }
      if (session.syncNote === result.reason) return;
      session.syncNote = result.reason;
      refresh();
      this.emit({
        type: "timeline.item",
        sessionId: session.id,
        item: {
          type: "notification",
          id: `sync-${event.run}-${event.seq}`,
          level: "warning",
          message: `The run's changes are not shown in this workspace: ${result.reason}. They are at ${checkpoint.ref} in ${checkpoint.gitDir}.`,
        },
      });
    });
  }

  // The run pushed from its own clone; bring the pushed branch into the chat's worktree so tools
  // that follow the worktree show it.
  private followPush(session: Session, run: string, publication?: Publication | null): Promise<void> {
    if (!publication?.pushed || !publication.branch) return Promise.resolve();
    const { branch } = publication;
    const git = this.deps.git ?? runGit;
    const following = (session.syncing ?? Promise.resolve()).then(async () => {
      const result: SyncResult = await followBranch(git, session.cwd, branch).catch(
        (error) => ({ synced: false, reason: message(error) }),
      );
      if (result.synced) {
        const hadNote = session.syncNote !== undefined;
        session.syncNote = undefined;
        if (hadNote) this.publishMetrics(session, summaryOf(session, run).metrics());
        return;
      }
      this.emit({
        type: "timeline.item",
        sessionId: session.id,
        item: {
          type: "notification",
          id: `follow-${run}-${randomUUID()}`,
          level: "warning",
          message: `This workspace was not updated to the pushed branch \`${branch}\`: ${result.reason}.`,
        },
      });
    });
    session.syncing = following;
    return following;
  }

  private requestPermission(session: Session, pending: PendingDecision): void {
    const active = session.active;
    if (!active || active.permission?.id === pending.id) return;
    active.permission = pending;
    this.emit({
      type: "session.permission",
      sessionId: session.id,
      request: permissionRequest(pending),
    });
  }

  private resolvePermission(session: Session, active: ActiveRun): void {
    if (!active.permission) return;
    this.emit({
      type: "session.permission_resolved",
      sessionId: session.id,
      permissionId: active.permission.id,
    });
    active.permission = undefined;
  }

  private async answer(
    session: Session,
    permissionId: string,
    response: ProviderPermissionResponse,
  ): Promise<void> {
    const active = session.active;
    const pending = active?.permission;
    if (!active || pending?.id !== permissionId) return;
    const recovery = pending.kind !== "approval";
    const feedback =
      response.behavior === "deny" && !recovery
        ? response.message?.trim()
        : undefined;
    if (feedback) {
      await this.deps.api.post(`${runPath(active.run)}/messages`, {
        text: feedback,
        clientMessageId: randomUUID(),
      });
    } else {
      const path = `${runPath(active.run)}/decisions/${encodeURIComponent(permissionId)}`;
      try {
        await this.deps.api.post(path, decisionFor(response));
      } catch (error) {
        if (!(error instanceof ApiError && error.status === 422)) throw error;
        this.notify(session.id, message(error));
        active.permission = undefined;
        this.requestPermission(session, pending);
        return;
      }
    }
    this.resolvePermission(session, active);
  }

  private notify(sessionId: string, description: string): void {
    this.emit({
      type: "session.notice",
      sessionId,
      notice: {
        id: randomUUID(),
        severity: "error",
        title: "Epochvane",
        description,
      },
    });
  }

  // Paseo interrupts the turn both for its Stop button and before delivering a message
  // typed mid-turn. Stopping at once would throw away a durable run because someone
  // typed, so the run keeps going and is only stopped if no message follows.
  private park(session: Session): void {
    const active = session.active;
    if (!active) return;
    active.abort.abort();
    this.resolvePermission(session, active);
    session.active = undefined;
    this.emit({
      type: "session.turn",
      sessionId: session.id,
      turnId: active.turnId,
      state: "canceled",
    });
    this.unpark(session);
    const timer = setTimeout(() => {
      if (session.parked?.timer !== timer) return;
      session.parked = undefined;
      void this.stop(active.run).catch((error) =>
        this.notify(session.id, message(error)),
      );
    }, this.deps.stopGraceMs ?? STOP_GRACE_MS);
    session.parked = { run: active.run, after: active.after, timer };
  }

  private unpark(session: Session): ParkedRun | undefined {
    const parked = session.parked;
    if (parked) clearTimeout(parked.timer);
    session.parked = undefined;
    return parked;
  }

  // Routing gets the same grace as a parked run: an interrupt may just be
  // Paseo delivering a message typed mid-turn, so the routed message is held
  // and only discarded as a real stop if no message follows within the grace.
  private interruptRouting(session: Session, routing: Routing): void {
    if (!routing.interrupted) {
      routing.interrupted = true;
      routing.gracePromise = new Promise((resolve) => {
        routing.graceResolve = resolve;
      });
      routing.graceTimer = setTimeout(() => {
        routing.canceled = true;
        routing.graceResolve?.();
        this.releaseRouting(session, routing);
      }, this.deps.stopGraceMs ?? STOP_GRACE_MS);
    }
    this.emit({
      type: "session.turn",
      sessionId: session.id,
      turnId: routing.turnId,
      state: "canceled",
    });
  }

  private unparkRouting(routing: Routing): void {
    const resolve = routing.graceResolve;
    if (routing.graceTimer) clearTimeout(routing.graceTimer);
    routing.graceTimer = undefined;
    routing.interrupted = false;
    routing.gracePromise = undefined;
    routing.graceResolve = undefined;
    routing.restartPending = true;
    resolve?.();
  }

  private cancelRouting(session: Session, routing: Routing): void {
    if (routing.graceTimer) clearTimeout(routing.graceTimer);
    routing.graceTimer = undefined;
    routing.canceled = true;
    routing.graceResolve?.();
    this.releaseRouting(session, routing);
  }

  private releaseRouting(session: Session, routing: Routing): void {
    if (session.routing !== routing) return;
    session.routing = undefined;
    routing.release?.();
  }

  private async awaitRoutingGrace(
    session: Session,
    routing: Routing,
  ): Promise<void> {
    const gracePromise = routing.gracePromise;
    if (routing.interrupted && gracePromise) await gracePromise;
    if (!routing.canceled && routing.restartPending) {
      routing.restartPending = false;
      this.emit({
        type: "session.turn",
        sessionId: session.id,
        turnId: routing.turnId,
        state: "started",
      });
    }
  }

  private async stop(run: RunRef): Promise<void> {
    await this.deps.api.post(`${runPath(run)}/stop`).catch((error) => {
      if (!(error instanceof ApiError && error.status === 409)) throw error;
    });
  }

  private async finish(
    session: Session,
    active: ActiveRun,
    phase: string,
  ): Promise<void> {
    active.abort.abort();
    this.resolvePermission(session, active);
    session.active = undefined;
    const status = await this.deps.api
      .get<RunStatus>(runPath(active.run))
      .catch(() => undefined);
    const metrics = summaryOf(session, active.run.uid).metrics(status);
    const base = {
      type: "session.turn" as const,
      sessionId: session.id,
      turnId: active.turnId,
    };
    if (phase === "Failed") {
      const failure = status?.failure;
      const reason = failure
        ? `${failure.step} failed (${failure.kind}): ${failure.message}`
        : "The run failed";
      this.emit({ ...base, state: "failed", error: { message: reason } });
    } else if (phase === "Stopped") {
      this.emit({ ...base, state: "canceled" });
    } else {
      this.emit({ ...base, state: "completed", metrics });
    }
    this.publishMetrics(session, metrics);
    void this.followPush(session, active.run.uid, status?.publication);
    if (status?.publication?.pushed) this.watchChangeRequest(session, active.run);
  }

  private watchChangeRequest(session: Session, run: RunRef): void {
    session.watching?.abort();
    const watching = new AbortController();
    session.watching = watching;
    const onLookup = (lookup: Lookup) => {
      const summary = summaryOf(session, run.uid);
      const before = summary.recordLookup(lookup);
      // while a run works, the overview shows that run
      if (!session.active) this.publishMetrics(session, summary.metrics());
      const news = lookup.request && changeRequestNews(before, lookup.request);
      if (news)
        this.emit({
          type: "timeline.item",
          sessionId: session.id,
          item: { type: "notification", id: `change-request-${randomUUID()}`, ...news },
        });
    };
    void watchChangeRequest(
      this.deps.api,
      run,
      watching.signal,
      onLookup,
      this.deps.changeRequestEvery,
    );
  }

  private publishMetrics(session: Session, metrics: ProviderMetric[]): void {
    if (!this.capabilities.includes("session.metrics") || !metrics.length) return;
    const shown = session.syncNote
      ? [...metrics, { label: "Workspace", value: `changes not shown: ${session.syncNote}`, tone: "warning" as const }]
      : metrics;
    this.emit({ type: "session.metrics", sessionId: session.id, metrics: shown });
  }

  private async configure(
    session: Session,
    input: Extract<ProviderInput, { type: "session.configure" }>,
  ): Promise<void> {
    const options = input.changes.providerOptions ?? {};
    const project = options.project;
    const model = input.changes.model;
    const profile = model === undefined ? undefined : profileOf(model);
    const roleKeys = Object.keys(options).filter((key) => roleOf(key));
    const refuse = (message: string) =>
      this.emit({
        type: "request.failed",
        requestId: input.requestId,
        error: { message },
      });
    if (
      project !== undefined &&
      project !== null &&
      !session.projects.some((p) => p.name === project)
    ) {
      return refuse(`Unknown Epochvane project: ${String(project)}`);
    }
    if (profile && !session.profiles.some((p) => p.name === profile)) {
      session.profiles = await this.profiles();
      if (!session.profiles.some((p) => p.name === profile))
        return refuse(`Unknown Epochvane profile: ${profile}`);
    }
    const next: Session = { ...session, models: { ...session.models } };
    if (project !== undefined)
      next.project = project === null ? undefined : String(project);
    if (model !== undefined) next.profile = profile;
    for (const key of roleKeys) {
      const role = roleOf(key) as string;
      const value = options[key];
      if (value === null || value === DEFAULT_CHOICE) {
        delete next.models[role];
      } else if (
        typeof value === "string" &&
        roleChoices(next, role).some((c) => c.name === value)
      ) {
        next.models[role] = value;
      } else {
        return refuse(
          `${String(value)} is not a permitted ${role} model for this profile`,
        );
      }
    }
    pruneModels(next);
    session.project = next.project;
    session.profile = next.profile;
    session.models = next.models;
    if (project !== undefined || model !== undefined || roleKeys.length) {
      this.emit({
        type: "session.persistence",
        sessionId: session.id,
        persistence: persistence(session),
      });
    }
    this.emit({
      type: "session.config",
      sessionId: session.id,
      config: config(session),
    });
    this.emit({ type: "request.completed", requestId: input.requestId });
  }

  private async profiles(): Promise<Profile[]> {
    const namespace = await this.deps.namespace();
    return this.deps.api
      .get<Profile[]>(`/profiles?namespace=${encodeURIComponent(namespace)}`)
      .catch(() => []);
  }

  private session(id: string): Session {
    const session = this.sessions.get(id);
    if (!session) throw new Error(`Unknown session: ${id}`);
    return session;
  }

  private fail(input: ProviderInput, error: unknown): void {
    const details = { message: message(error) };
    if ("requestId" in input) {
      this.emit({
        type: "request.failed",
        requestId: input.requestId,
        error: details,
      });
    } else if (input.type === "session.prompt") {
      this.emit({
        type: "session.prompt_result",
        sessionId: input.sessionId,
        clientMessageId: input.prompt.clientMessageId,
        result: { type: "failed", error: details },
      });
    } else if ("sessionId" in input) {
      this.notify(input.sessionId, details.message);
    }
  }
}

function config(session: Session): ProviderConfigState {
  return {
    model: session.profile ?? MODEL.id,
    models: models(session.profiles, session.profile),
    modes: [],
    thinkingOptions: [],
    controls: [
      {
        type: "select",
        key: "project",
        label: "Project",
        icon: "FolderGit2",
        choices: session.projects.map((p) => ({
          value: p.name,
          label: p.name,
          description: p.repository,
        })),
      },
      ...roleControls(session),
    ],
    providerOptions: {
      ...(session.project ? { project: session.project } : {}),
      ...Object.fromEntries(
        Object.keys(activeProfile(session)?.choices ?? {}).map((role) => [
          roleKey(role),
          session.models[role] ?? DEFAULT_CHOICE,
        ]),
      ),
    },
  };
}

const DEFAULT_CHOICE = "default";
const ROLE_ICONS: Record<string, string> = {
  planner: "ListChecks",
  implementer: "Hammer",
  reviewer: "SearchCheck",
};

function roleKey(role: string): string {
  return `${role}Model`;
}

function roleOf(key: string): string | undefined {
  return /^([a-z][A-Za-z0-9]*)Model$/.exec(key)?.[1];
}

// The chat's profile, or the project's default profile when the chat uses "Project default".
function activeProfile(session: Session): Profile | undefined {
  const name =
    session.profile ??
    session.projects.find((p) => p.name === session.project)?.profile;
  return session.profiles.find((p) => p.name === name);
}

function roleChoices(session: Session, role: string): ModelChoice[] {
  return activeProfile(session)?.choices?.[role] ?? [];
}

function pruneModels(session: Session): void {
  if (!activeProfile(session)) return;
  for (const [role, name] of Object.entries(session.models)) {
    if (!roleChoices(session, role).some((c) => c.name === name))
      delete session.models[role];
  }
}

function roleControls(
  session: Session,
): NonNullable<ProviderConfigState["controls"]> {
  return Object.entries(activeProfile(session)?.choices ?? {})
    .filter(([, choices]) => choices.length > 0)
    .map(([role, choices]) => ({
      type: "select" as const,
      key: roleKey(role),
      label: role.charAt(0).toUpperCase() + role.slice(1),
      icon: ROLE_ICONS[role] ?? "Bot",
      defaultValue: DEFAULT_CHOICE,
      choices: [
        {
          value: DEFAULT_CHOICE,
          label: "Profile default",
          description: `${choices[0].name} (${choices[0].model})`,
        },
        ...choices.map((c) => ({
          value: c.name,
          label: c.name,
          description: c.model,
        })),
      ],
    }));
}

function persistence(session: Session): ProviderPersistence {
  const runs = session.runs.map(({ namespace, uid, project }) => ({
    namespace,
    uid,
    ...(project ? { project } : {}),
  }));
  const usable = [...session.usable].filter((uid) =>
    session.runs.some((run) => run.uid === uid),
  );
  return {
    version: 1,
    data: {
      runs,
      ...(usable.length ? { usable } : {}),
      ...(session.project ? { project: session.project } : {}),
      ...(session.profile ? { profile: session.profile } : {}),
      ...(Object.keys(session.models).length
        ? { models: { ...session.models } }
        : {}),
    },
  };
}

function profileOf(model: string | null): string | undefined {
  return model && model !== MODEL.id ? model : undefined;
}

function models(profiles: Profile[], current?: string): ProviderModel[] {
  const listed: ProviderModel[] = profiles
    .filter((p) => p.name !== MODEL.id)
    .map((p) => ({ id: p.name, label: p.name, description: describe(p) }));
  // a chat keeps showing a profile that has since been removed from the configuration
  if (current && !listed.some((m) => m.id === current))
    listed.push({ id: current, label: current, description: "Not configured" });
  return [MODEL, ...listed];
}

function describe(profile: Profile): string {
  const models = [...new Set(Object.values(profile.roles))];
  if (models.length === 1) return `Every role on ${models[0]}`;
  return Object.entries(profile.roles)
    .map(([role, model]) => `${role}: ${model}`)
    .join(" · ");
}

function restore(saved?: ProviderPersistence): {
  runs: RunRef[];
  usable: Set<string>;
  project?: string;
  profile?: string;
  models: Record<string, string>;
} {
  const data = saved?.data;
  if (!data || typeof data !== "object" || Array.isArray(data))
    return { runs: [], usable: new Set<string>(), models: {} };
  const usable = Array.isArray(data.usable)
    ? new Set(
        data.usable.filter((uid): uid is string => typeof uid === "string"),
      )
    : new Set<string>();
  const models =
    data.models && typeof data.models === "object" && !Array.isArray(data.models)
      ? Object.fromEntries(
          Object.entries(data.models).filter(
            (entry): entry is [string, string] => typeof entry[1] === "string",
          ),
        )
      : {};
  const runs = Array.isArray(data.runs)
    ? data.runs.flatMap((run) =>
        run &&
        typeof run === "object" &&
        !Array.isArray(run) &&
        typeof run.namespace === "string" &&
        typeof run.uid === "string"
          ? [
              {
                namespace: run.namespace,
                uid: run.uid,
                // runs saved before per-run projects belonged to the chat's project
                ...(typeof run.project === "string"
                  ? { project: run.project }
                  : typeof data.project === "string"
                    ? { project: data.project }
                    : {}),
              },
            ]
          : [],
      )
    : [];
  return {
    runs,
    models,
    usable,
    ...(typeof data.project === "string" ? { project: data.project } : {}),
    ...(typeof data.profile === "string" ? { profile: data.profile } : {}),
  };
}

function contentText(content: readonly ProviderContent[]): string {
  return content
    .map((part) => {
      switch (part.type) {
        case "text":
          return part.text;
        case "github_issue":
        case "forge_issue":
          return `Issue #${part.number}: ${part.title}\n${part.url}\n\n${part.body ?? ""}`;
        case "github_pr":
        case "forge_change_request":
          return `Change request #${part.number}: ${part.title}\n${part.url}\n\n${part.body ?? ""}`;
        default:
          return "";
      }
    })
    .filter((text) => text.trim())
    .join("\n\n")
    .trim();
}

function objective(text: string, previous?: string): string {
  if (!previous) return text;
  return `${text}${FOLLOW_UP}${previous.split(FOLLOW_UP)[0]}`;
}

export const RETRY_WITH = "retry:";

export function permissionRequest(
  pending: PendingDecision,
): ProviderPermissionRequest {
  const detail = { type: "plan" as const, text: pending.summary };
  if (pending.kind === "failure") {
    const failure = pending.failure;
    const what = failure
      ? `${failure.step} failed (${failure.kind})`
      : "A step failed";
    return {
      id: pending.id,
      name: "failure",
      kind: "other",
      title: `${what}. Retry?`,
      description:
        "Retry the step, retry it with another permitted model, or abandon the run. Messages you send now reach the retried step.",
      detail,
      metadata: { failure: failure?.kind ?? "unknown" },
      actions: [
        { id: "retry", label: "Retry", behavior: "allow", variant: "primary" },
        ...pending.models.map((model) => ({
          id: `${RETRY_WITH}${model}`,
          label: `Retry with ${model}`,
          behavior: "allow" as const,
          variant: "secondary" as const,
        })),
        {
          id: "abandon",
          label: "Abandon run",
          behavior: "deny",
          variant: "danger",
        },
      ],
    };
  }
  if (pending.kind === "budget") {
    return {
      id: pending.id,
      name: "budget",
      kind: "other",
      title: "Run budget used up. Continue?",
      description: "Continue for another budget period, or abandon the run.",
      detail,
      actions: [
        {
          id: "continue",
          label: "Continue",
          behavior: "allow",
          variant: "primary",
        },
        {
          id: "abandon",
          label: "Abandon run",
          behavior: "deny",
          variant: "danger",
        },
      ],
    };
  }
  if (pending.id.startsWith("check")) {
    return {
      id: pending.id,
      name: "check",
      kind: "other",
      title: "This task needs your decision. Go on?",
      description:
        "Go on with the task as it is, or end the run. Reply in the chat to have the task fixed instead.",
      detail,
      actions: [
        { id: "approve", label: "Go on", behavior: "allow", variant: "primary" },
        { id: "reject", label: "End run", behavior: "deny", variant: "danger" },
      ],
    };
  }
  const decisions: Record<
    string,
    { title: string; description: string; approveLabel: string; rejectLabel: string }
  > = {
    repairs: {
      title: "Repair rounds used up. Run more?",
      description:
        "Approving runs more repair rounds. Reply in the chat to steer the next one, or end the run.",
      approveLabel: "Run more rounds",
      rejectLabel: "End run",
    },
    repeated: {
      title: "The review keeps asking for the same thing. Accept it as it is?",
      description:
        "Accept the change as it is, or stop the run. Reply in the chat with guidance to have it changed.",
      approveLabel: "Accept as is",
      rejectLabel: "Stop run",
    },
    blocked: {
      title: "A run cannot do this request. Plan again?",
      description:
        "Reply in the chat to plan again with your guidance, plan again as it is, or end the run.",
      approveLabel: "Plan again",
      rejectLabel: "End run",
    },
    conflicts: {
      title: "Conflicts are still unresolved. Try again?",
      description:
        "Try again, or end the run. Reply in the chat to steer the resolution.",
      approveLabel: "Try again",
      rejectLabel: "End run",
    },
  };
  for (const [subject, decision] of Object.entries(decisions)) {
    if (!pending.id.startsWith(`${subject}-`)) continue;
    return {
      id: pending.id,
      name: subject,
      kind: "other",
      title: decision.title,
      description: decision.description,
      detail,
      actions: [
        {
          id: "approve",
          label: decision.approveLabel,
          behavior: "allow",
          variant: "primary",
        },
        {
          id: "reject",
          label: decision.rejectLabel,
          behavior: "deny",
          variant: "danger",
        },
      ],
    };
  }
  const publish = pending.id.startsWith("publish");
  return {
    id: pending.id,
    name: publish ? "publish" : "plan",
    kind: publish ? "other" : "plan",
    title: publish ? "Publish this change?" : "Approve this plan?",
    description: publish
      ? "Approve to commit, push and open the change request. Reply in the chat to request changes instead."
      : "Approve to start implementing. Reply in the chat to revise the plan instead.",
    detail,
    actions: [
      {
        id: "approve",
        label: publish ? "Publish" : "Approve plan",
        behavior: "allow",
        variant: "primary",
      },
      { id: "reject", label: "Reject", behavior: "deny", variant: "danger" },
    ],
  };
}

export function decisionFor(response: ProviderPermissionResponse): {
  approved: boolean;
  comment: string;
  model?: string;
} {
  const action = response.selectedActionId ?? "";
  if (response.behavior === "allow" && action.startsWith(RETRY_WITH)) {
    return {
      approved: true,
      comment: "",
      model: action.slice(RETRY_WITH.length),
    };
  }
  return { approved: response.behavior === "allow", comment: "" };
}

function tasksOf(session: Session, run: string): RunTasks {
  let tasks = session.tasks.get(run);
  if (!tasks) session.tasks.set(run, (tasks = new RunTasks(run)));
  return tasks;
}

function summaryOf(session: Session, run: string): RunSummary {
  let summary = session.summaries.get(run);
  if (!summary) session.summaries.set(run, (summary = new RunSummary()));
  return summary;
}

function message(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function sleep(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    const timer = setTimeout(resolve, ms);
    if (!signal) return;
    signal.addEventListener("abort", () => (clearTimeout(timer), resolve()), {
      once: true,
    });
  });
}
