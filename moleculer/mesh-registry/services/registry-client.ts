import { FetchLike } from "./probe.js";

export interface RegistryResult {
  ok: boolean;
  skipped?: boolean;
  status?: number;
  serviceId?: number;
  error?: string;
}

export interface RegistryClientOptions {
  baseUrl?: string;
  fetchImpl?: FetchLike;
  timeoutMs?: number;
  retries?: number;
  retryDelayMs?: number;
}

export interface RegistrationPayload {
  serviceName: string;
  port?: number;
  endpoint?: string;
  healthCheck?: string;
  framework: string;
  version: string;
  metadata?: Record<string, unknown>;
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function readJsonBody(res: any): Promise<any> {
  if (!res) {
    return null;
  }
  try {
    if (typeof res.text === "function") {
      const text = await res.text();
      return text ? JSON.parse(text) : null;
    }
    if (typeof res.json === "function") {
      return await res.json();
    }
  } catch {
    return null;
  }
  return null;
}

/** HTTP-only Registry client. Never writes SQL; all calls fail soft. */
export class RegistryClient {
  readonly baseUrl: string;
  private readonly fetchImpl: FetchLike;
  private readonly timeoutMs: number;
  private readonly retries: number;
  private readonly retryDelayMs: number;

  constructor(options: RegistryClientOptions = {}) {
    this.baseUrl = (options.baseUrl || "http://localhost:8085").replace(/\/+$/, "");
    this.fetchImpl = options.fetchImpl ?? (globalThis.fetch as unknown as FetchLike);
    this.timeoutMs = options.timeoutMs ?? 3000;
    this.retries = options.retries ?? 1;
    this.retryDelayMs = options.retryDelayMs ?? 0;
  }

  private async post(
    path: string,
    payload?: unknown
  ): Promise<{ ok: boolean; status: number; body: any; error?: string }> {
    const controller = new AbortController();
    let timer: NodeJS.Timeout | undefined;
    let timedOut = false;
    const timeout = new Promise<never>((_, reject) => {
      timer = setTimeout(() => {
        timedOut = true;
        controller.abort();
        reject(new Error(`timeout after ${this.timeoutMs}ms`));
      }, this.timeoutMs);
    });
    try {
      const res = await Promise.race([
        this.fetchImpl(`${this.baseUrl}${path}`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: payload === undefined ? "{}" : JSON.stringify(payload),
          signal: controller.signal,
        }),
        timeout,
      ]);
      const body = await readJsonBody(res);
      const status = Number(res?.status ?? 0);
      if (!res?.ok) {
        return {
          ok: false,
          status,
          body,
          error: body?.message || body?.error || `HTTP ${status || "error"}`,
        };
      }
      return { ok: true, status, body };
    } catch (err: any) {
      return {
        ok: false,
        status: 0,
        body: null,
        error: timedOut ? `timeout after ${this.timeoutMs}ms` : String(err?.message ?? err),
      };
    } finally {
      if (timer) {
        clearTimeout(timer);
      }
    }
  }

  async register(payload: RegistrationPayload): Promise<RegistryResult> {
    const res = await this.post("/api/v1/registry/register", payload);
    return {
      ok: res.ok,
      status: res.status,
      serviceId:
        res.body && typeof res.body.serviceId === "number" ? res.body.serviceId : undefined,
      error: res.error,
    };
  }

  async heartbeat(name: string): Promise<RegistryResult> {
    const path = `/api/v1/registry/heartbeat/${encodeURIComponent(name)}`;
    let last: RegistryResult = { ok: false, error: "heartbeat not attempted" };
    for (let attempt = 0; attempt <= this.retries; attempt += 1) {
      const res = await this.post(path, {});
      last = { ok: res.ok, status: res.status, error: res.error };
      if (res.ok) {
        return last;
      }
      if (attempt < this.retries && this.retryDelayMs > 0) {
        await sleep(this.retryDelayMs);
      }
    }
    return last;
  }

  async deregister(name: string): Promise<RegistryResult> {
    const res = await this.post(
      `/api/v1/registry/deregister/${encodeURIComponent(name)}/graceful`,
      {}
    );
    return { ok: res.ok, status: res.status, error: res.error };
  }
}
