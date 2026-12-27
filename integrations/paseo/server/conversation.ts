import {
  type Publication,
  type RouteReply,
  type RunRef,
  routeReply,
} from "../shared/epochvane";
import type { ImageAttachment } from "./images";

export const FALLBACK =
  "I could not work out what kind of request this is, so I am treating it as new work and planning it.";

export async function routeMessage(
  post: (path: string, body: unknown) => Promise<unknown>,
  run: RunRef,
  context: { summary: string; plan: string; files: string[] },
  message: string,
  clientMessageId: string,
  images: readonly ImageAttachment[] = [],
): Promise<RouteReply> {
  try {
    const result = await post("/chats/route", {
      namespace: run.namespace,
      run: run.uid,
      message,
      clientMessageId,
      ...context,
      ...(images.length ? { attachments: images } : {}),
    });
    return routeReply.parse(result);
  } catch (error) {
    return {
      kind: "work",
      reply: FALLBACK,
      pullRequest: false,
      error: error instanceof Error ? error.message : String(error),
    };
  }
}

export function publicationReply(publication: Publication, pullRequest: boolean): string {
  if (!publication.pushed) return "There is nothing to push: the run changed no files.";
  if (publication.url) {
    const kind = publication.url.includes("/merge_requests/") ? "merge request" : "pull request";
    return `The ${kind} is open: ${publication.url}`;
  }
  if (publication.error)
    return `Pushed \`${publication.branch}\`, but the change request was not opened: ${publication.error}`;
  if (pullRequest)
    return `Pushed \`${publication.branch}\`. This project's repository provider cannot open change requests, so none was opened.`;
  return `Pushed \`${publication.branch}\`.`;
}

export function refusalText(error: unknown): string {
  const message = typeof (error as { message?: unknown } | null)?.message === "string"
    ? ((error as { message: string }).message)
    : String(error);
  const start = message.indexOf("{");
  if (start !== -1) {
    try {
      const parsed: unknown = JSON.parse(message.slice(start));
      if (typeof parsed === "object" && parsed !== null && !Array.isArray(parsed)) {
        const detail = (parsed as { detail?: unknown }).detail;
        if (typeof detail === "string") return detail;
      }
    } catch {}
  }
  return message;
}
