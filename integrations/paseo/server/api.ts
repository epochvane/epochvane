import { type RunEvent, type RunRef, runEvent } from "../shared/epochvane";

export class EpochvaneApi {
  constructor(private readonly baseUrl: () => Promise<string>) {}

  get<T>(path: string): Promise<T> {
    return this.request<T>("GET", path);
  }

  post<T>(path: string, body: unknown): Promise<T> {
    return this.request<T>("POST", path, body);
  }

  async follow(run: RunRef, onEvent: (event: RunEvent) => Promise<void>, signal: AbortSignal) {
    const response = await fetch(await this.url(`${runPath(run)}/events`), { signal });
    if (!response.ok || !response.body) throw new Error(`events: HTTP ${response.status}`);
    const decoder = new TextDecoder();
    let buffer = "";
    for await (const chunk of response.body) {
      buffer += decoder.decode(chunk, { stream: true });
      const frames = buffer.split("\n\n");
      buffer = frames.pop() ?? "";
      for (const frame of frames) {
        const data = frame.split("\n").find((line) => line.startsWith("data: "));
        if (data) await onEvent(runEvent.parse(JSON.parse(data.slice(6))));
      }
    }
  }

  private async request<T>(method: string, path: string, body?: unknown): Promise<T> {
    const response = await fetch(await this.url(path), {
      method,
      headers: body === undefined ? undefined : { "content-type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    if (!response.ok) throw new Error(`${method} ${path}: HTTP ${response.status} ${await response.text()}`);
    return (response.status === 202 ? {} : await response.json()) as T;
  }

  private async url(path: string): Promise<string> {
    return `${(await this.baseUrl()).replace(/\/+$/, "")}${path}`;
  }
}

export function runPath({ namespace, uid }: RunRef): string {
  return `/runs/${encodeURIComponent(namespace)}/${encodeURIComponent(uid)}`;
}
