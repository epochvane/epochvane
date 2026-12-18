import { type RunEvent, type RunRef, runEvent } from "../shared/epochvane";

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
  }
}

export class EpochvaneApi {
  constructor(private readonly baseUrl: () => Promise<string>) {}

  get<T>(path: string): Promise<T> {
    return this.request<T>("GET", path);
  }

  post<T>(path: string, body: unknown = {}): Promise<T> {
    return this.request<T>("POST", path, body);
  }

  async events(
    run: RunRef,
    options: { after: number; follow: boolean; signal?: AbortSignal },
    onEvent: (event: RunEvent) => void,
  ): Promise<void> {
    const query = `after=${options.after}&follow=${options.follow}`;
    const url = await this.url(`${runPath(run)}/events?${query}`);
    const response = await fetch(url, { signal: options.signal });
    if (!response.ok || !response.body) throw new ApiError("events", response.status);
    const decoder = new TextDecoder();
    let buffer = "";
    for await (const chunk of response.body) {
      buffer += decoder.decode(chunk, { stream: true });
      const frames = buffer.split("\n\n");
      buffer = frames.pop() ?? "";
      for (const frame of frames) {
        const data = frame.split("\n").find((line) => line.startsWith("data: "));
        if (data) onEvent(runEvent.parse(JSON.parse(data.slice(6))));
      }
    }
  }

  private async request<T>(method: string, path: string, body?: unknown): Promise<T> {
    const response = await fetch(await this.url(path), {
      method,
      headers: body === undefined ? undefined : { "content-type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    if (!response.ok) {
      throw new ApiError(`${method} ${path}: ${await response.text()}`, response.status);
    }
    return (response.status === 202 ? {} : await response.json()) as T;
  }

  private async url(path: string): Promise<string> {
    return `${(await this.baseUrl()).replace(/\/+$/, "")}${path}`;
  }
}

export function runPath({ namespace, uid }: RunRef): string {
  return `/runs/${encodeURIComponent(namespace)}/${encodeURIComponent(uid)}`;
}
