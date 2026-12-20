import { InventoryEntry, ProbeResult } from "./types.js";

export type FetchLike = (input: string, init?: any) => Promise<any>;

export interface ProbeOptions {
  fetchImpl?: FetchLike;
  timeoutMs?: number;
  now?: () => string;
}

export async function probeEntry(
  entry: InventoryEntry,
  options: ProbeOptions = {}
): Promise<ProbeResult> {
  const now = options.now ?? (() => new Date().toISOString());
  const checkedAt = now();
  const base = {
    name: entry.name,
    registryName: entry.registryName,
    kind: entry.kind,
    probeScope: entry.probeScope,
    checkedAt,
    healthUrl: entry.healthUrl || undefined,
  };

  if (entry.probeScope === "host") {
    return {
      ...base,
      status: "unsupported_from_host",
      error: "host-scoped probe (systemd/docker) is not run from mesh-registry",
    };
  }
  if (!entry.healthUrl) {
    return { ...base, status: "offline", error: "no healthUrl configured" };
  }

  const fetchImpl = options.fetchImpl ?? (globalThis.fetch as unknown as FetchLike);
  const timeoutMs = options.timeoutMs ?? 3000;
  const controller = new AbortController();
  let timer: NodeJS.Timeout | undefined;
  let timedOut = false;

  const timeoutPromise = new Promise<never>((_, reject) => {
    timer = setTimeout(() => {
      timedOut = true;
      controller.abort();
      reject(new Error(`timeout after ${timeoutMs}ms`));
    }, timeoutMs);
  });

  try {
    const res = await Promise.race([
      fetchImpl(entry.healthUrl, { method: "GET", signal: controller.signal }),
      timeoutPromise,
    ]);
    const httpStatus = Number(res?.status ?? 0);
    if (res?.ok) {
      return { ...base, status: "online", httpStatus };
    }
    return {
      ...base,
      status: "offline",
      httpStatus,
      error: `HTTP ${httpStatus || "error"}`,
    };
  } catch (err: any) {
    return {
      ...base,
      status: "offline",
      error: timedOut ? `timeout after ${timeoutMs}ms` : String(err?.message ?? err),
    };
  } finally {
    if (timer) {
      clearTimeout(timer);
    }
  }
}

export async function probeInventory(
  entries: InventoryEntry[],
  options: ProbeOptions = {}
): Promise<{ checkedAt: string; results: ProbeResult[] }> {
  const now = options.now ?? (() => new Date().toISOString());
  const results = await Promise.all(
    entries.map((entry) =>
      probeEntry(entry, {
        ...options,
        now: () => now(),
      })
    )
  );
  return { checkedAt: now(), results };
}

export interface ProbeTransitions {
  online: ProbeResult[];
  offline: ProbeResult[];
  nextState: Map<string, ProbeResult>;
}

/**
 * Return only state changes. The first observation establishes a baseline and
 * emits nothing. Repeating the same state emits nothing.
 */
export function diffTransitions(
  previous: Map<string, ProbeResult>,
  next: ProbeResult[]
): ProbeTransitions {
  const nextState = new Map<string, ProbeResult>();
  const online: ProbeResult[] = [];
  const offline: ProbeResult[] = [];

  for (const result of next) {
    nextState.set(result.name, result);
    const prev = previous.get(result.name);
    if (!prev || prev.status === result.status) {
      continue;
    }
    if (result.status === "online") {
      online.push(result);
    } else {
      offline.push(result);
    }
  }
  return { online, offline, nextState };
}
