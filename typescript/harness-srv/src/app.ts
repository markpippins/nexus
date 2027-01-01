// harness-srv — the Express app and its route surface.
//
// Extracted verbatim from index.ts (PR #575, tester review ecfe5977 GAP 1)
// so the global rate limiter and the containment guards are testable
// without binding a port. index.ts keeps the process lifecycle (listen,
// watchdog, signal handlers). Middleware order and every handler are
// unchanged — this is a move, not a rewrite.

/**
 * index.ts — Harness SRV: Generic execution harness.
 *
 * Merges Tackle role context (prompt + tool ACL + procedure cards)
 * with Wind task context (inputs + acceptance criteria) and
 * invokes an agent via the configured harness.
 *
 * Port: 3420
 *
 * Routes:
 *   POST /run              — resolve context + execute agent
 *   POST /resolve-context  — resolve context only (dry run)
 *   GET  /health           — health check
 */

import express from "express";
import rateLimit from "express-rate-limit";
import { resolveContext, resolveRoleModel, emitEvent, pool, redis, checkConfigAdmission, incrementConsumedUnits, emitGovernanceReceipt } from "./db";
import { cooldownMsFromEnv, noteStall, orderAttempts, type StallMap } from "./rung-cooldown";
import { buildChildEnv } from "./child-env";
import { CATALOG_HARNESS_ID, catalogFromEnv, maxRungsFromEnv, mergeLadder } from "./ladder";
import {
  noteRefusal,
  refusalAbandonMessage,
  refusalGraceMsFromEnv,
  refusalIsTerminal,
  type RefusalWatch,
} from "./provider-refusal";
import {
  attemptTimeoutMs,
  firstTokenAllowanceMs,
  firstTokenFloorMsFromEnv,
  remainingBudgetMs,
  runDeadlineMs,
  shouldStartAttempt,
  sliceAllowsFirstToken,
} from "./run-budget";
import {
  classifyLadder,
  classifyTerminal,
  agyErrorMessages,
  codexRefusalMessage,
  codexErrorMessages,
  errorMessageFromEvent,
  errorMessagesOf,
  harnessEndedAttempt,
  lastStepReason,
  scanAgyStream,
  scanCodexStream,
  scanHarnessStream,
  detectHarness,
  scanOpencodeStream,
} from "./terminal";
import { agyArgs, agyModelFromEnv, buildAgySpawnEnv } from "./agy-cli";
import { opencodeArgs } from "./opencode-cli";
import { codexArgs, codexModelFromEnv } from "./codex-cli";
import { runSupervisedChild } from "./child-process";
import type { AttemptOutcome } from "./terminal";
import { ADMISSION_OUTCOME } from "./admission";
import {
  fileTesterAttestation,
  pollTesterAttestations,
  testerAnswer,
  readCheckoutHead,
  type FileAttestationResult,
} from "./tester-attestation";
// Runaway watchdog rule + constants (T16 guardrail, 1285 remediation slice 2).
// The decision lives in watchdog.ts so it is testable without timers
// (tests/watchdog.test.ts); this module keeps the session registry and kill.
import {
  RUNAWAY_THRESHOLD_MS,
  WATCHDOG_INTERVAL_MS,
  isRunaway,
} from "./watchdog";
export { RUNAWAY_THRESHOLD_MS, WATCHDOG_INTERVAL_MS };
import { execFile, spawn } from "child_process";
import { promisify } from "util";
import { createHash } from "crypto";
import type { ServerResponse } from "http";
import { writeFile, readFile, unlink, mkdir, appendFile } from "fs/promises";
import { join, resolve } from "path";
import { v4 as uuidv4 } from "uuid";
import {
  clampLimit,
  listJobs,
  safeRecordJobFinish,
  safeRecordJobStart,
} from "./job-registry";
import { bindWorkRequestClaim } from "./workrequest-claims";
import { reserveScoped, validLaunch } from "./gs09";
import { checkCapacityAdmission } from "./capacity-admission";

const execFileAsync = promisify(execFile);

// Local model-server default for harness-srv; override per deployment unit via OLLAMA_URL.
const HARNESS_OLLAMA_DEFAULT = process.env.OLLAMA_URL || "http://127.0.0.1:11434";

export const app = express();
app.disable("x-powered-by");
app.use(express.json());

// Global request limiter — CodeQL js/missing-rate-limiting remediation
// (alerts #389/#607/#390). Same posture as nebula-srv's limiter.ts:
// 300 req/min/IP keeps normal operator/agent polling well clear of the
// ceiling while capping resource-exhaustion floods. Deliberately generous
// relative to job cost — execute routes are gated by admission + watchdog.
app.use(
  rateLimit({
    windowMs: 60 * 1000,
    max: 300,
    standardHeaders: "draft-7",
    legacyHeaders: false,
    message: { error: "harness-srv rate limit exceeded" },
  }),
);

export const PORT = parseInt(process.env.HARNESS_PORT || "3420");
export const WORK_DIR = process.env.HARNESS_WORK_DIR || "/home/codex/dev";
// Resolved absolute form — prompt files are written and read exclusively
// under this directory, so spawn/pass-through sites resolve against it and
// verify containment (CodeQL js/path-injection remediation, alert #590).
export const PROMPT_DIR = resolve(WORK_DIR, ".harness", "prompts");

// ── First-token failover guard ────────────────────────────────────
// A model that never emits a text/reasoning token within this window is
// abandoned (exit 124 + marker) so the failover ladder can roll to the next
// model instead of waiting out the full run timeout on a hung provider.
const FIRST_TOKEN_TIMEOUT_MS = Number(process.env.FIRST_TOKEN_TIMEOUT_MS || 120_000);

// Silence allowance AFTER the first token. A provider stream that stops
// mid-answer is dead, not slow: without this, a job kept the whole run budget
// (runs 352e6c0a / ac87bba1 on 2026-12-13 sat 15+ min with no output). 0
// disables the guard.
const STALL_GUARD_MS = Number(process.env.HARNESS_STALL_GUARD_MS ?? 120_000);

// ── Silence floor per rung ────────────────────────────────────────
// A rung may stay silent for the full allowance above only when the run's
// remaining budget can still leave every rung BEHIND it this floor. Without
// the reservation a caller whose timeout_ms equals the guard (job 78aaf0d2:
// 120000ms) hands the whole run to a primary that says nothing at all, and
// the ladder never reaches rung two. FIRST_TOKEN_FLOOR_MS=0 restores the old
// behaviour. See run-budget.ts.
const FIRST_TOKEN_FLOOR_MS = firstTokenFloorMsFromEnv(process.env.FIRST_TOKEN_FLOOR_MS);

// ── Rung cooldown ─────────────────────────────────────────────────
// A rung abandoned for producing no first token is tried LAST for
// RUNG_COOLDOWN_MS, so a burst of jobs does not each re-pay the same dead
// rungs before reaching the one that works. Nothing is dropped: a cooling
// rung is still tried when every other rung fails. Set RUNG_COOLDOWN_MS=0 to
// disable. See rung-cooldown.ts for the measurements behind this.
const RUNG_COOLDOWN_MS = cooldownMsFromEnv(process.env.RUNG_COOLDOWN_MS);
const rungStalls: StallMap = new Map();

// ── Provider refusals ─────────────────────────────────────────────
// opencode can report a refusal (429, auth, usage limit) as an error
// envelope on stdout and then keep retrying, producing no token. Without
// this the run waits out the 120s first-token guard and calls it a stall
// (record b42b7f64). The refusal is final if nothing follows within the
// grace window. Set REFUSAL_GRACE_MS=0 to abandon at the next tick.
const REFUSAL_GRACE_MS = refusalGraceMsFromEnv(process.env.REFUSAL_GRACE_MS);

// ── Ladder catalog ────────────────────────────────────────────────
// Known-good rungs appended to every ladder, ordered by provider
// preference (nvidia → opencode → opencode-go → openrouter → ollama).
// HARNESS_LADDER_CATALOG="" restores config-bundle-only behavior.
// See src/ladder.ts.
const LADDER_CATALOG = catalogFromEnv(process.env.HARNESS_LADDER_CATALOG);
const MAX_LADDER_RUNGS = maxRungsFromEnv(process.env.HARNESS_MAX_LADDER_RUNGS);

// Ceiling for user-supplied timeout_ms on the execute routes — the value
// flows into child-process and abort timers, so it is clamped to 2 hours
// (CodeQL js/resource-exhaustion remediation, alerts #649/#650 family).
const MAX_RUN_TIMEOUT_MS = 2 * 60 * 60 * 1000;

// Allowed roots for user-supplied work_dir overrides — spawn cwd/`--dir`
// must resolve under one of these (default: the service work root; extend
// with HARNESS_EXTRA_WORK_ROOTS="a:b" if an operator needs more).
// CodeQL js/path-injection remediation (alerts #590/#751 family).
const WORK_ROOTS = [
  resolve(WORK_DIR),
  ...(process.env.HARNESS_EXTRA_WORK_ROOTS || "")
    .split(":")
    .filter(Boolean)
    .map((r) => resolve(r)),
];

function workDirAllowed(candidate: string): boolean {
  const abs = resolve(candidate);
  return WORK_ROOTS.some((root) => abs === root || abs.startsWith(root + "/"));
}

interface TrackedSession {
  jobId: string;
  role: string;
  model: string | undefined;
  startedAt: number;
  promptFile: string;
  wind_task_id?: string; // for governance BLOCK receipt on watchdog kill
  pid?: number; // child process PID (set by executeOpencode for direct SIGTERM)
  // Raw stream chunks seen so far, and the count at the previous watchdog tick.
  // Advancing chunks are the only liveness signal (see watchdog.ts); the counter
  // lives on the session so /run and /run-direct share one baseline even though
  // only /run-direct registers a HarnessJob.
  streamChunks: number;
  lastStreamChunks: number;
}

const activeSessions = new Map<string, TrackedSession>();

/** Count one raw stream chunk toward the session's watchdog liveness. */
function noteStreamActivity(jobId: string): void {
  const session = activeSessions.get(jobId);
  if (session) session.streamChunks += 1;
  const job = jobs.get(jobId);
  if (job) job.streamChunks += 1;
}

// ── Async job registry (P1 item 6) ──────────────────────────────────
// POST /run-direct { async: true } → 202 { job_id, state } immediately;
// the job runs in the background and its lifecycle is observable via
// GET /jobs/:jobId (status + partial output) and GET /jobs/:jobId/events
// (replayable SSE). OpenCode's `--format json` event stream is translated
// ONCE here, at the boundary, into typed envelopes (text.delta / thinking)
// so no other consumer needs to know the opencode wire format. Partial
// output and exact exit/timeout/error metadata are preserved on the job.

type HarnessJobState =
  | "accepted" | "running" | "completed" | "failed" | "timed_out" | "cancelled";

interface HarnessJobEvent {
  seq: number;
  type:
    | "job.accepted" | "job.started" | "text.delta" | "thinking"
    | "job.completed" | "job.failed" | "job.timed_out" | "job.cancelled"
    | "job.fallback"
  | "job.budget_exhausted";
  ts: number;
  payload: Record<string, unknown>;
}

interface AttemptRecord {
  model: string;
  source: "primary" | "fallback";
  exit_code: number;
}

interface HarnessJob {
  jobId: string;
  role: string;
  model: string | null;
  modelUsed: string | null; // model that ran the terminal (successful) attempt
  attempts: AttemptRecord[]; // failover attempt log
  harnessId: string;
  state: HarnessJobState;
  startedAt: number;
  finishedAt: number | null;
  exitCode: number | null;
  stdout: string;      // raw accumulated stream (partial while running)
  stderr: string;
  // Raw stream chunks seen so far — the runaway watchdog's liveness signal.
  // Counted live in executeHarness via onActivity; `stdout` only catches up at
  // exit, so it cannot be used to tell a working run from a hung one.
  streamChunks: number;
  durationMs: number | null;
  promptFile: string;
  events: HarnessJobEvent[];
  sseClients: Set<ServerResponse>;
  pid: number | null;  // child pid for interrupt (set by executeOpencode)
  interrupted: boolean; // set by POST /jobs/:id/interrupt — SIGTERM race guard
  plan: Record<string, unknown> | null; // P1 item 7 — versioned execution plan
  // Why the model's final step ended (opencode `step_finish.reason`), when
  // the stream said. `completed` means the process exited 0; this says
  // whether the model stopped on its own terms or was cut off (terminal.ts).
  stopReason: string | null;
  // Tester runs only: what the harness did about the attestation record the
  // merge gate reads (filed, or the reason nothing was filed). Optional so
  // the /run job shape is untouched.
  attestation?: FileAttestationResult | null;
}

const jobs = new Map<string, HarnessJob>();

async function registerJob(opts: {
  jobId: string;
  role: string;
  model: string | null;
  harnessId: string;
  promptFile: string;
  plan?: Record<string, unknown> | null;
}): Promise<HarnessJob> {
  const job: HarnessJob = {
    jobId: opts.jobId,
    role: opts.role,
    model: opts.model,
    modelUsed: null,
    attempts: [],
    harnessId: opts.harnessId,
    state: "accepted",
    startedAt: Date.now(),
    finishedAt: null,
    exitCode: null,
    stdout: "",
    stderr: "",
    streamChunks: 0,
    durationMs: null,
    promptFile: opts.promptFile,
    events: [],
    sseClients: new Set(),
    pid: null,
    interrupted: false,
    plan: opts.plan ?? null,
    stopReason: null,
  };
  // Evict oldest TERMINAL jobs beyond the cap so the in-memory registry
  // (status/events replay) does not grow unbounded.
  if (jobs.size >= 300) {
    const terminal = Array.from(jobs.values())
      .filter((j) => j.state !== "accepted" && j.state !== "running")
      .sort((a, b) => a.finishedAt! - b.finishedAt!);
    while (jobs.size >= 300 && terminal.length > 0) {
      const oldest = terminal.shift();
      if (oldest) jobs.delete(oldest.jobId);
    }
  }
  jobs.set(opts.jobId, job);
  pushJobEvent(opts.jobId, "job.accepted", {
    role: opts.role,
    model: opts.model,
    harness_id: opts.harnessId,
  });
  // Durable half of the registry (nebula.harness_jobs, migration 075). The in-memory
  // job above dies with the process; this row is what lets a campaign cite the
  // run after a restart. Order this write before any terminal update.
  await safeRecordJobStart({
    job_id: job.jobId,
    role: job.role,
    model: job.model,
    harness_id: job.harnessId,
    prompt_file: job.promptFile,
    started_at: new Date(job.startedAt).toISOString(),
  });
  return job;
}

function pushJobEvent(
  jobId: string,
  type: HarnessJobEvent["type"],
  payload: Record<string, unknown>
): void {
  const job = jobs.get(jobId);
  if (!job) return;
  const ev: HarnessJobEvent = {
    seq: job.events.length + 1,
    type,
    ts: Date.now(),
    payload,
  };
  job.events.push(ev);
  const frame = `event: ${type}\ndata: ${JSON.stringify({
    seq: ev.seq,
    type,
    jobId,
    payload,
    ts: new Date(ev.ts).toISOString(),
  })}\n\n`;
  for (const client of job.sseClients) {
    try { client.write(frame); } catch { /* socket gone */ }
  }
}

async function setJobState(
  jobId: string,
  state: HarnessJobState,
  extra: Partial<Pick<HarnessJob, "exitCode" | "stderr">> = {}
): Promise<void> {
  const job = jobs.get(jobId);
  if (!job) return;
  // Forward transitions only: a terminal job is never rewritten (a late
  // runner callback cannot regress an already-cancelled/interrupted job).
  if (state !== "accepted" && state !== "running" && job.state !== "accepted" && job.state !== "running") {
    return;
  }
  job.state = state;
  if (extra.exitCode !== undefined) job.exitCode = extra.exitCode;
  if (extra.stderr !== undefined) job.stderr = extra.stderr;
  if (state !== "accepted" && state !== "running") {
    job.finishedAt = Date.now();
    job.durationMs = job.finishedAt - job.startedAt;
    // Terminal — drop SSE subscribers.
    for (const client of job.sseClients) {
      try { client.end(); } catch { /* noop */ }
    }
    job.sseClients.clear();
    // Terminal state is the point a campaign cares about: record it durably.
    await safeRecordJobFinish({
      job_id: job.jobId,
      state: job.state,
      model_used: job.modelUsed,
      exit_code: job.exitCode,
      duration_ms: job.durationMs,
      finished_at: new Date(job.finishedAt).toISOString(),
    });
  }
  pushJobEvent(jobId, `job.${state}` as HarnessJobEvent["type"], {
    exit_code: job.exitCode,
    duration_ms: job.durationMs,
    stdout_preview: job.stdout.slice(-500),
    stderr_preview: job.stderr.slice(0, 500),
  });
}

// Run once at boot, then at most once per minute. A retry reads the
// durable completion even after in-memory job eviction or service restart.
export async function resumeTesterAttestations(): Promise<void> {
  try {
    await pollTesterAttestations({
      connect: () => pool.connect(),
      nebulaUrl: process.env.NEBULA_URL || "http://localhost:3101",
      resolved: async (jobId, eventId, attestation) => {
        await emitEvent({
          event_type: "harness.attestation.resolved",
          source: "harness-srv.tester-attestation",
          aggregate_type: "harness_job",
          aggregate_id: jobId,
          causation_id: eventId,
          caused_by_event_type: "harness.completed",
          payload: { attestation },
        });
        const job = jobs.get(jobId);
        if (job) job.attestation = attestation;
        await log("info", `tester retry job=${jobId} result=${JSON.stringify(attestation)}`);
      },
    });
  } catch (err) {
    console.warn("[tester] attestation poll failed", err);
  } finally {
    setTimeout(resumeTesterAttestations, 60_000).unref();
  }
}

// ── Role-memory readiness (P1 item 8) ──────────────────────────────
// The role-memory Redis cache must not silently resolve to zero procedure
// cards. This probe makes cache freshness/count part of the execution-plan
// admission: an empty/stale cache or a missing role index marks the plan
// degraded (visible in the plan + warn-logged) rather than silently
// proceeding. POST /refresh on role-memory-srv is the repair action.

const ROLE_MEMORY_URL = process.env.ROLE_MEMORY_URL || "http://localhost:3500";

interface RoleMemoryReadiness {
  status: "ok" | "degraded" | "unavailable";
  last_updated: string | null;
  procedure_count: number;
  role_index_count: number;
  role_index_present: boolean;
  stale: boolean;
  reason?: string;
}

async function checkRoleMemoryReadiness(role: string): Promise<RoleMemoryReadiness> {
  try {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 3000);
    let resp: Response;
    try {
      resp = await fetch(`${ROLE_MEMORY_URL}/health`, { signal: controller.signal });
    } finally {
      clearTimeout(timer);
    }
    if (!resp.ok) {
      return {
        status: "unavailable", last_updated: null, procedure_count: 0,
        role_index_count: 0, role_index_present: false, stale: true,
        reason: `role-memory /health HTTP ${resp.status}`,
      };
    }
    const health = await resp.json() as any;

    let role_index_present = false;
    try {
      const idxResp = await fetch(
        `${ROLE_MEMORY_URL}/procedures/${encodeURIComponent(role)}`
      );
      if (idxResp.ok) {
        const idx = await idxResp.json();
        role_index_present = Array.isArray(idx) && idx.length > 0;
      }
    } catch { /* index probe best-effort */ }

    const stale = Boolean(health.stale);
    const degraded = stale || health.status === "degraded" || !role_index_present;
    return {
      status: degraded ? "degraded" : "ok",
      last_updated: health.lastUpdated ?? health.last_updated ?? null,
      procedure_count: health.procedureCount ?? health.procedure_count ?? 0,
      role_index_count: health.roleIndexCount ?? health.role_index_count ?? 0,
      role_index_present,
      stale,
      reason: degraded
        ? (!role_index_present ? `role index for '${role}' missing/empty` : "role-memory cache stale/degraded")
        : undefined,
    };
  } catch {
    return {
      status: "unavailable", last_updated: null, procedure_count: 0,
      role_index_count: 0, role_index_present: false, stale: true,
      reason: "role-memory unreachable",
    };
  }
}

function jobEnvelope(job: HarnessJob): Record<string, unknown> {
  return {
    job_id: job.jobId,
    state: job.state,
    role: job.role,
    model: job.model,
    model_used: job.modelUsed,
    attempts: job.attempts,
    harness_id: job.harnessId,
    plan: job.plan,
    exit_code: job.exitCode,
    stop_reason: job.stopReason,
    attestation: job.attestation ?? null,
    stdout: job.stdout,
    stderr: job.stderr,
    partial: job.state === "accepted" || job.state === "running",
    duration_ms: job.durationMs,
    started_at: new Date(job.startedAt).toISOString(),
    finished_at: job.finishedAt ? new Date(job.finishedAt).toISOString() : null,
    event_count: job.events.length,
  };
}

export function startWatchdog(): void {
  setInterval(async () => {
    const now = Date.now();
    for (const [jobId, session] of activeSessions) {
      const elapsed = now - session.startedAt;
      if (elapsed < RUNAWAY_THRESHOLD_MS) continue;

      // The only signal — is the job's stream still producing anything? Raw
      // chunks, not translated text: a model inside a 4-minute test run emits
      // no text to translate but is still working, and a hung child emits
      // nothing at all. Agent-record existence is not consulted: a record
      // written earlier in the run says nothing about whether the process is
      // still moving, and treating it as liveness let one early record mask a
      // stalled stream indefinitely.
      const chunks = session.streamChunks;
      if (chunks > session.lastStreamChunks) {
        session.lastStreamChunks = chunks;
        continue; // still working
      }

      if (!isRunaway({
        elapsedMs: elapsed,
        thresholdMs: RUNAWAY_THRESHOLD_MS,
        progress: chunks,
        lastProgress: session.lastStreamChunks,
      })) continue;

      // ── Runaway detected — kill + unload ──────────────────────
      await log("warn", `runaway detected: job=${jobId} role=${session.role} elapsed=${Math.round(elapsed/1000)}s — killing`);

      // Kill the child process directly by PID (set by executeOpencode spawn)
      if (session.pid) {
        try {
          process.kill(session.pid, 'SIGTERM');
          await log("info", `runaway kill: SIGTERM sent to pid=${session.pid} job=${jobId.slice(0, 8)}`);
        } catch {
          // Process already dead — that's fine
        }
      }

      // Unload Ollama model if one was in use
      if (session.model) {
        try {
          const ollamaUrl = HARNESS_OLLAMA_DEFAULT;
          await fetch(`${ollamaUrl}/api/generate`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ model: session.model, keep_alive: 0 }),
          });
        } catch {
          // best-effort unload
        }
      }

      // Emit runaway detection record
      const exhaustId = uuidv4();
      const isoNow = new Date().toISOString();
      try {
        await pool.query(
          `INSERT INTO nebula.agent_records_history (id, record_type, role, title, content, tags, created_at, recorded_on_dt)
           VALUES ($1::uuid, 'report', 'architect', $2, $3, $4, $5, $5)`,
          [
            exhaustId,
            `Runaway agent killed: ${session.role} (job ${jobId.slice(0, 8)})`,
            `## Runaway agent detected + killed

- **Job:** ${jobId}
- **Role:** ${session.role}
- **Model:** ${session.model || 'unknown'}
- **Elapsed:** ${Math.round(elapsed / 1000)}s
- **Threshold:** ${RUNAWAY_THRESHOLD_MS / 1000}s

No stream progress for the whole threshold: the job's stream produced no new
raw chunks between watchdog ticks. The process was killed and the model
unloaded.`,
            ['type:runaway-detected', 'to:architect', 'to:engineer', 'to:engineer-ii', 'to:devops', 'to:topologist', `role:${session.role}`],
            isoNow
          ]
        );
      } catch {
        // best-effort record
      }

      // Governance BLOCK receipt — the killed run is an abnormal
      // completion; BLOCK is the always-valid override receipt type
      // (watchdog is whitelisted as a receipt-issuing executor in
      // tackle.vision_bridge._PASS_THROUGH_EXECUTORS).
      if (session.wind_task_id) {
        emitGovernanceReceipt({
          planId: session.wind_task_id,
          type: "BLOCK",
          agentRole: "watchdog",
          sessionId: jobId,
          summary: `runaway watchdog kill: ${session.role} (job ${jobId.slice(0, 8)})`,
          metadata: {
            stage: "watchdog_kill",
            role: session.role,
            model: session.model || "unknown",
            elapsed_ms: elapsed,
          },
        });
      }

      activeSessions.delete(jobId);
    }
  }, WATCHDOG_INTERVAL_MS);
  log("info", `watchdog started (threshold=${RUNAWAY_THRESHOLD_MS}ms, interval=${WATCHDOG_INTERVAL_MS}ms)`);
}

// ── File logging (nexus/logs/harness-srv.log) ─────────────────────
const LOG_DIR = process.env.NEXUS_LOG_DIR || "/home/codex/dev/nexus/logs";
export const LOG_FILE = join(LOG_DIR, "harness-srv.log");
mkdir(LOG_DIR, { recursive: true }).catch(() => {});

export async function log(level: "info" | "warn" | "error", message: string): Promise<void> {
  const line = `[harness-srv] ${new Date().toISOString()} [${level.toUpperCase()}] ${message}`;
  console.log(line);
  try {
    await appendFile(LOG_FILE, line + "\n", "utf-8");
  } catch {
    // Log dir/file unavailable — journald/stdout still captured
  }
}

// ── Process-level safety net ─────────────────────────────────────
process.on('uncaughtException', (err: Error & { code?: string }) => {
  if (err.code === 'EADDRINUSE') {
    console.error(`harness-srv: port ${PORT} already in use, exiting (code EADDRINUSE)`);
    process.exit(1);
  }
  if (err.code === 'EPIPE' || err.code === 'ECONNRESET' || err.code === 'ETIMEDOUT') {
    console.warn('[harness-srv] uncaughtException (connection noise):', err.code, err.message);
    return;
  }
  console.error('[harness-srv] uncaughtException:', err.message, err.stack?.split('\n').slice(0, 3).join('\n'));
});

// ── POST /run ───────────────────────────────────────────────────────

/**
 * Run an agent job.
 *
 * Body:
 *   wind_task_id: string    — wind.tasks.id to execute
 *   context?: object        — additional context to merge into input_spec
 *   work_dir?: string       — working directory override
 *   harness_id?: string     — harness override (default: harn-opencode)
 *   agent?: string          — agent name override (for opencode)
 *   timeout_ms?: number     — execution timeout (default: 300000 = 5 min)
 *
 * Returns:
 *   { job_id, role, task, prompt_preview, exit_code, stdout, stderr, events }
 */
app.post("/run", async (req, res) => {
  const jobId = uuidv4();
  const startTime = Date.now();
  let reserved = false;

  try {
    const {
      wind_task_id,
      context: contextOverrides,
      work_dir,
      harness_id,
      agent,
      timeout_ms: raw_timeout_ms = 300_000,
    } = req.body;
    // Clamp the user-controlled duration before it reaches any timer
    // (CodeQL js/resource-exhaustion remediation; lower bound per tester
    // review 269a6ca5 — a near-zero timeout would spin the supervisor).
    const timeoutMs = Math.min(Math.max(Number(raw_timeout_ms) || 300_000, 1_000), MAX_RUN_TIMEOUT_MS);
    const resolveOnly = req.body.resolve_only === true;

    if (!wind_task_id) {
      return res.status(400).json({ error: "wind_task_id is required" });
    }

    // 1. Resolve context
    const resolved = await resolveContext(wind_task_id, contextOverrides);

    // ── Interactive-hosted guard (Freebuff roles, plan 1286 follow-up) ─
    // Roles whose config_bundle resolves to invocation_mode=INTERACTIVE
    // (harness harn-freebuff) run INSIDE Freebuff — they are never
    // launched by harness-srv. Refuse before any spawn happens.
    if (resolved.model?.invocation_mode === "INTERACTIVE") {
      await log(
        "warn",
        `run job=${jobId} role=${resolved.role} — INTERACTIVE-hosted role (Freebuff); refusing harness launch`
      );
      return res.status(400).json({
        job_id: jobId,
        error: `role ${resolved.role} is INTERACTIVE-hosted (Freebuff) — cannot be launched via harness-srv; run it in the Freebuff interactive session instead`,
      });
    }

    // ── Admission gate (T20 two-tier): config validity, uniform across paths ──
    const configAdmission = await checkConfigAdmission(resolved.role);
    if (!configAdmission.valid) {
      await log(
        "warn",
        `run job=${jobId} role=${resolved.role} — admission denied: ${configAdmission.outcome}`
      );
      await emitEvent({
        event_type: "admission.denied",
        source: "harness-srv.run",
        aggregate_type: "harness_job",
        aggregate_id: jobId,
        payload: {
          wind_task_id,
          role: resolved.role,
          outcome: ADMISSION_OUTCOME.ADMISSION_DENIED,
          reason: configAdmission.outcome,
        },
        actor_type: "system",
      });
      // BLOCK is the always-valid terminal receipt and a valid first receipt
      // for a fresh plan_id — durable "admission denied" audit trail.
      await emitGovernanceReceipt({
        planId: wind_task_id,
        type: "BLOCK",
        agentRole: resolved.role,
        sessionId: jobId,
        summary: `harness-srv ${jobId.slice(0, 8)}: admission denied (${configAdmission.outcome})`,
        metadata: {
          stage: "admission_denied",
          wind_task_id,
          outcome: ADMISSION_OUTCOME.ADMISSION_DENIED,
          reason: configAdmission.outcome,
        },
      });
      return res.status(403).json({
        job_id: jobId,
        error: configAdmission.message,
        admission: {
          outcome: ADMISSION_OUTCOME.ADMISSION_DENIED,
          reason: configAdmission.outcome,
        },
      });
    }

    // 2. Merge overrides
    const effectiveHarnessId = harness_id || resolved.harness_id;
    // Resolve + boundary-check the user-supplied override before it can
    // reach spawn cwd/--dir (CodeQL js/path-injection remediation).
    const effectiveWorkDir = work_dir ? String(work_dir) : WORK_DIR;
    if (!workDirAllowed(effectiveWorkDir)) {
      return res.status(400).json({
        job_id: jobId,
        error: `work_dir must resolve under an allowed work root (${WORK_ROOTS.join(":")})`,
      });
    }
    const resolvedWorkDir = resolve(effectiveWorkDir);
    const effectiveAgent = agent || resolved.role;
    const effectiveModel = resolved.model?.opencode_model_id;

    if (!resolveOnly) {
      const decision = await checkCapacityAdmission({
        role: resolved.role, providerModel: effectiveModel ?? null,
        reservation: { jobId, harnessId: effectiveHarnessId, promptFile: join(PROMPT_DIR, jobId + ".md") },
      });
      if (!decision.ok) {
        return res.status(decision.status).json({
          job_id: jobId, error: decision.code, outcome: decision.outcome, admission: decision,
        });
      }
      reserved = true;
    }

    await log(
      "info",
      `run job=${jobId} role=${resolved.role} task=${resolved.task.task_slug} model=${effectiveModel ?? "(harness default)"} wind_task=${wind_task_id}`
    );

    // 3. Emit harness.started event
    const startedEventId = await emitEvent({
      event_type: "harness.started",
      source: "harness-srv.run",
      aggregate_type: "harness_job",
      aggregate_id: jobId,
      payload: {
        wind_task_id,
        role: resolved.role,
        task_slug: resolved.task.task_slug,
        harness_id: effectiveHarnessId,
      },
      actor_type: "system",
    });

    // Governance PLAN_CREATE — bootstrap the receipt lifecycle for the
    // wind_task_id (fresh plan id → PLAN_CREATE is the only valid first
    // receipt). Skipped for resolve_only dry-runs: no work unit runs.
    if (!resolveOnly) {
      await emitGovernanceReceipt({
        planId: wind_task_id,
        type: "PLAN_CREATE",
        agentRole: resolved.role,
        sessionId: jobId,
        summary: `harness-srv ${jobId.slice(0, 8)}: run started (${resolved.task.task_slug})`,
        metadata: {
          stage: "run_start",
          wind_task_id,
          task_slug: resolved.task.task_slug,
          harness_id: effectiveHarnessId,
        },
      });
    }

    // 4. Append outcome instruction to prompt and write to temp file
    const outcomeInstruction = buildOutcomeInstruction(resolved.outcomes || []);
    const fullPrompt = resolved.prompt + "\n\n" + outcomeInstruction;
    await mkdir(PROMPT_DIR, { recursive: true });
    const promptFile = join(PROMPT_DIR, `${jobId}.md`);
    await writeFile(promptFile, fullPrompt, "utf-8");

    // 5. Execute via harness (or resolve-only mode)
    let exitCode = 0;
    let stdout = "";
    let stderr = "";
    let modelUsed: string | null = null;

    if (resolveOnly) {
      // Skip execution — return resolved context only
      stdout = JSON.stringify({
        role: resolved.role,
        prompt_length: resolved.prompt.length,
        task: resolved.task,
        procedure_cards: resolved.prompt.match(/^- \*\*/gm)?.length || 0,
      });
    } else {
      // ── Register session for runaway watchdog ──────────────────
      activeSessions.set(jobId, {
        jobId,
        role: resolved.role,
        model: effectiveModel,
        startedAt: startTime,
        promptFile,
        wind_task_id,
        streamChunks: 0,
        lastStreamChunks: 0,
      });

      // ── Failover ladder (mirrors /run-direct) — primary first, then
      // fallbacks in priority order. Each fallback carries its own opencode
      // wire id + harness so a failed/rate-limited primary rolls to the next
      // provider/binary instead of failing the whole workflow node.
      const configuredAttempts: Array<{
        model: string | undefined;
        model_identifier: string | undefined;
        harness_id: string;
        priority?: number;
        source: "primary" | "fallback";
      }> = [
        {
          model: effectiveModel,
          model_identifier: resolved.model?.model_identifier,
          harness_id: effectiveHarnessId,
          source: "primary",
        },
        ...(resolved.model?.fallback_models ?? []).map((f) => ({
          model: f.opencode_model_id,
          model_identifier: f.model_identifier,
          harness_id: f.harness_id,
          priority: f.priority,
          source: "fallback" as const,
        })),
      ];

      // Widen beyond the role's bundles (src/ladder.ts): configured rungs keep
      // their explicit database priority order, and unconfigured opencode
      // catalog rungs are appended after them in preference order.
      const attempts = mergeLadder(
        configuredAttempts,
        LADDER_CATALOG,
        (model) => ({
          model,
          model_identifier: model,
          harness_id: CATALOG_HARNESS_ID,
          source: "fallback" as const,
        }),
        MAX_LADDER_RUNGS
      );
      await log(
        "info",
        `run job=${jobId} role=${resolved.role} ladder (${attempts.length} rung(s)): ${attempts.map((a) => a.model ?? "(unset)").join(" → ")}`
      );

      // Order the ladder for this run: a rung that recently stalled goes to
      // the back, everything else keeps its configured priority.
      const orderedAttempts = orderAttempts(attempts, rungStalls, Date.now(), RUNG_COOLDOWN_MS);
      if (orderedAttempts[0] !== attempts[0]) {
        await log(
          "info",
          `run job=${jobId} role=${resolved.role} rung cooldown: trying ${orderedAttempts[0].model ?? "(unset)"} first (${attempts[0].model ?? "(unset)"} stalled within ${RUNG_COOLDOWN_MS}ms)`
        );
      }

      // One deadline for the WHOLE ladder, not one per rung. `timeout_ms` is
      // the caller's wall-clock ceiling for the run; handing every rung its
      // own copy is how job 07469dca ran 60 minutes on a 30-minute request
      // (see src/run-budget.ts).
      const runDeadline = runDeadlineMs(Date.now(), timeoutMs);

      try {
        for (let i = 0; i < orderedAttempts.length; i++) {
          const attempt = orderedAttempts[i];
          const remaining = remainingBudgetMs(runDeadline, Date.now());
          if (!shouldStartAttempt(remaining)) {
            await log(
              "warn",
              `run job=${jobId} role=${resolved.role} run budget of ${timeoutMs}ms exhausted (${remaining}ms left) — not starting ${attempt.source} ${attempt.model ?? "(unset)"}`
            );
            break;
          }
          // The slice this attempt actually gets. Needed after the run so a
          // "no first token" outcome can be attributed to the budget or to the
          // provider (see sliceAllowsFirstToken).
          const attemptSliceMs = attemptTimeoutMs(remaining);
          // The slice above bounds the attempt's WORK; this bounds its
          // SILENCE. Reserving the floor for each rung still to come is what
          // stops one dead provider from consuming the whole ladder when the
          // caller's timeout is close to the guard (see run-budget.ts).
          const attemptAllowanceMs = firstTokenAllowanceMs(
            remaining,
            orderedAttempts.length - i,
            FIRST_TOKEN_TIMEOUT_MS,
            FIRST_TOKEN_FLOOR_MS
          );
          let attemptExit = 1;
          let attemptStdout = "";
          let attemptStderr = "";
          try {
            const result = await executeHarness({
              harness_id: attempt.harness_id,
              prompt_file: promptFile,
              work_dir: resolvedWorkDir,
              agent: effectiveAgent,
              role: resolved.role,
              model: attempt.model,
              model_identifier: attempt.model_identifier,
              // Only what is left of the RUN's budget, never a fresh copy.
              timeout_ms: attemptSliceMs,
              first_token_ms: attemptAllowanceMs,
              // Liveness for the runaway watchdog — same counter as the
              // /run-direct path. Without this a /run session's stream count
              // never advances and every long task looks hung.
              onActivity: () => noteStreamActivity(jobId),
            });
            attemptExit = result.exitCode;
            attemptStdout = result.stdout;
            attemptStderr = result.stderr;
          } catch (execError: any) {
            attemptExit = execError.exitCode || 1;
            attemptStdout = execError.stdout || "";
            attemptStderr = execError.stderr || execError.message;
          }

          stdout = attemptStdout;
          // Accumulate stderr across attempts so a failed primary's real
          // cause survives into the terminal result even when a later
          // fallback also fails.
          stderr = stderr
            ? `${stderr}\n--- ${attempt.source} (${attempt.model ?? "unset"}) exit=${attemptExit} ---\n${attemptStderr}`
            : attemptStderr;
          exitCode = attemptExit;

          if (attemptExit === 0) {
            modelUsed = attempt.model ?? null;
            break;
          }

          if (/no first token/i.test(attemptStderr || "")) {
            // A stall is evidence about the model only when the attempt was
            // given at least the harness's first-token allowance. With a
            // shorter slice the guard fires first by construction, so blaming
            // the rung would also cost it its priority slot for
            // RUNG_COOLDOWN_MS — the run's own budget, punished twice.
            if (sliceAllowsFirstToken(attemptAllowanceMs, FIRST_TOKEN_TIMEOUT_MS)) {
              noteStall(rungStalls, attempt.model, Date.now());
            } else {
              await log(
                "info",
                `run job=${jobId} role=${resolved.role} ${attempt.source} ${attempt.model ?? "(unset)"} produced no first token in ${attemptAllowanceMs}ms — below the ${FIRST_TOKEN_TIMEOUT_MS}ms guard because the ${remaining}ms budget is shared with ${orderedAttempts.length - i} rung(s), not marked stalled`
              );
            }
          }

          const next = orderedAttempts[i + 1] ?? null;
          await log(
            "warn",
            `run job=${jobId} role=${resolved.role} ${attempt.source} model=${attempt.model ?? "(unset)"} exit=${attemptExit} — failing over to ${next ? `${next.source} ${next.model ?? "unset"}` : "none"}`
          );
        }
      } finally {
        activeSessions.delete(jobId);
      }
    }

    // Clean up prompt file
    await unlink(promptFile).catch(() => {});

    if (reserved) {
      await safeRecordJobFinish({
        job_id: jobId, state: exitCode === 0 ? "completed" : "failed",
        model_used: modelUsed || null, exit_code: exitCode,
        duration_ms: Date.now() - startTime, finished_at: new Date().toISOString(),
      });
      reserved = false;
    }
    // 6. Emit harness.completed event
    await emitEvent({
      event_type: exitCode === 0 ? "harness.completed" : "harness.failed",
      source: "harness-srv.run",
      aggregate_type: "harness_job",
      aggregate_id: jobId,
      payload: {
        wind_task_id,
        role: resolved.role,
        task_slug: resolved.task.task_slug,
        model_used: modelUsed,
        exit_code: exitCode,
        duration_ms: Date.now() - startTime,
        stdout_preview: stdout.slice(0, 500),
        stderr_preview: stderr.slice(0, 500),
      },
      actor_type: "system",
      causation_id: startedEventId,
      caused_by_event_type: "harness.started",
    });

    await log(
      exitCode === 0 ? "info" : "warn",
      `run job=${jobId} role=${resolved.role} exit=${exitCode} duration_ms=${Date.now() - startTime} model=${modelUsed ?? effectiveModel ?? "(harness default)"}`
    );

    // 6b. Governance completion receipts — IMPLEMENTATION then
    // REVIEW_PASS (exit 0) / REVIEW_REJECT (exit != 0), walked in the
    // order validateReceipt requires. Best-effort + sequential so the
    // chain lands in peb.governance_events like every other channel.
    if (!resolveOnly) {
      const durationMs = Date.now() - startTime;
      const completedMetadata = {
        stage: "run_complete",
        wind_task_id,
        task_slug: resolved.task.task_slug,
        harness_id: effectiveHarnessId,
        model_used: modelUsed,
        exit_code: exitCode,
        duration_ms: durationMs,
        stdout_preview: stdout.slice(0, 300),
        stderr_preview: stderr.slice(0, 300),
      };
      await emitGovernanceReceipt({
        planId: wind_task_id,
        type: "IMPLEMENTATION",
        agentRole: resolved.role,
        sessionId: jobId,
        summary: `harness-srv ${jobId.slice(0, 8)}: implementation ${exitCode === 0 ? "ok" : "failed"} (${resolved.task.task_slug})`,
        metadata: completedMetadata,
      });
      await emitGovernanceReceipt({
        planId: wind_task_id,
        type: exitCode === 0 ? "REVIEW_PASS" : "REVIEW_REJECT",
        agentRole: resolved.role,
        sessionId: jobId,
        summary: `harness-srv ${jobId.slice(0, 8)}: ${exitCode === 0 ? "completed" : "failed"} exit=${exitCode} (${resolved.task.task_slug})`,
        metadata: completedMetadata,
      });
    }

    // 7. Parse outcome from agent output
    const parsedOutcome = parseOutcome(stdout, resolved.outcomes || []);

    // 8. Return result
    res.json({
      job_id: jobId,
      role: resolved.role,
      task: {
        wind_task_id: resolved.task.wind_task_id,
        wind_task_name: resolved.task.wind_task_name,
        task_slug: resolved.task.task_slug,
        scope: resolved.task.scope,
      },
      outcomes: (resolved.outcomes || []).map((o) => ({ code: o.code, description: o.description })),
      outcome: parsedOutcome, // { code, id, confidence } or null
      prompt_preview: resolved.prompt.slice(0, 300) + "...",
      harness_id: effectiveHarnessId,
      model_used: modelUsed,
      exit_code: exitCode,
      stdout,
      stderr,
      duration_ms: Date.now() - startTime,
      events: { started: startedEventId },
    });
  } catch (error: any) {
    if (reserved) {
      activeSessions.delete(jobId);
      await safeRecordJobFinish({
        job_id: jobId, state: "failed", model_used: null, exit_code: 1,
        duration_ms: Date.now() - startTime, finished_at: new Date().toISOString(),
      });
    }
    // Emit harness.error event
    await emitEvent({
      event_type: "harness.error",
      source: "harness-srv.run",
      aggregate_type: "harness_job",
      aggregate_id: jobId,
      payload: { error: error.message },
      actor_type: "system",
    }).catch(() => {});

    res.status(500).json({
      job_id: jobId,
      error: error.message,
      duration_ms: Date.now() - startTime,
    });
  }
});

// ── POST /resolve-context ───────────────────────────────────────────

/**
 * Resolve context without executing. Useful for debugging.
 *
 * Body:
 *   wind_task_id: string
 */
app.post("/resolve-context", async (req, res) => {
  try {
    const { wind_task_id } = req.body;
    if (!wind_task_id) {
      return res.status(400).json({ error: "wind_task_id is required" });
    }

    const resolved = await resolveContext(wind_task_id);

    res.json({
      role: resolved.role,
      task: resolved.task,
      prompt_length: resolved.prompt.length,
      prompt_preview: resolved.prompt.slice(0, 500) + "...",
      procedure_cards: resolved.prompt.includes("(no procedure cards")
        ? 0
        : (resolved.prompt.match(/^- \*\*/gm) || []).length,
      harness_id: resolved.harness_id,
      tool_acl: resolved.task,
    });
  } catch (error: any) {
    res.status(500).json({ error: error.message });
  }
});

// ── POST /run-direct ────────────────────────────────────────────────

/**
 * Run an agent with raw context — no wind task resolution required.
 *
 * For interactive conversation turns (Duality/Plurality) where the
 * subscriber already assembled the full prompt from Assembly thread
 * context. Bypasses wind.task lookup entirely.
 *
 * Body:
 *   role: string           — agent role (maps to tackle config_bundle)
 *   prompt: string         — full prompt text (already assembled)
 *   model?: string         — model override (from tackle config_bundle)
 *   work_dir?: string      — working directory override
 *   agent?: string         — agent name override (for opencode)
 *   timeout_ms?: number    — execution timeout (default: 300000 = 5 min)
 *   channel?: string       — invocation channel (default: "duality")
 *   async?: boolean        — async contract: return 202 {job_id, state}
 *                            immediately and run in the background
 *                            (P1 item 6). Observable via GET /jobs/:jobId
 *                            (status + partial output), GET /jobs/:jobId/events
 *                            (replayable SSE), POST /jobs/:jobId/interrupt.
 *
 * Sync returns:
 *   { job_id, role, exit_code, stdout, stderr, duration_ms, prompt_preview }
 * Async returns 202:
 *   { job_id, state: "accepted", role, model, harness_id, events }
 */
app.post("/run-direct", async (req, res) => {
  let jobId = uuidv4();
  const startTime = Date.now();
  let reserved = false;

  try {
    const {
      role,
      prompt,
      model: modelOverride,
      work_dir,
      agent,
      timeout_ms: raw_timeout_ms = 600_000,
      channel = "duality",
      async: asyncMode = false,
      gs09,
      work_request_claim_id,
    } = req.body;
    // Clamp the user-controlled duration into [1s, 2h] before it reaches any
    // timer (CodeQL js/resource-exhaustion remediation; lower bound per
    // tester review 269a6ca5 — a near-zero timeout would spin the supervisor).
    const timeoutMs = Math.min(Math.max(Number(raw_timeout_ms) || 600_000, 1_000), MAX_RUN_TIMEOUT_MS);

    if (!role) {
      return res.status(400).json({ error: "role is required" });
    }
    if (!prompt) {
      return res.status(400).json({ error: "prompt is required" });
    }

    // ── Admission gate (T20 two-tier): config validity, uniform across paths ──
    const configAdmission = await checkConfigAdmission(role);
    if (!configAdmission.valid) {
      await log(
        "warn",
        `run-direct job=${jobId} role=${role} — admission denied: ${configAdmission.outcome}`
      );
      await emitEvent({
        event_type: "admission.denied",
        source: `harness-srv.run-direct.${channel}`,
        aggregate_type: "harness_job",
        aggregate_id: jobId,
        payload: {
          role,
          channel,
          outcome: ADMISSION_OUTCOME.ADMISSION_DENIED,
          reason: configAdmission.outcome,
        },
        actor_type: "system",
      });
      return res.status(403).json({
        job_id: jobId,
        error: configAdmission.message,
        admission: {
          outcome: ADMISSION_OUTCOME.ADMISSION_DENIED,
          reason: configAdmission.outcome,
        },
      });
    }

    // ── Resolve the role's model/harness config from tackle ──────
    // Reuse resolveRoleModel — the same resolver as the /run workflow path —
    // so both paths agree on the SAME primary bundle, model wire id, and
    // harness. (Previously this ran its own SQL with `ORDER BY priority DESC`,
    // which inverted the primary-bundle selection vs resolveRoleModel's
    // ascending priority sort — picking the fallback model instead of the
    // primary. One role reference must resolve deterministically, T20.)
    const modelConfig = await resolveRoleModel(role);

    if (!modelConfig) {
      await log("warn", `run-direct job=${jobId} role=${role} — no active config_bundle found`);
      return res.status(400).json({
        job_id: jobId,
        error: `No active config_bundle found for role ${role}`,
      });
    }

    const harnessId = modelConfig.harness_id;
    // ── P1 item 7: Tackle is the single model/execution-plan authority ──
    // An explicit override must be provider-qualified (<provider>/<model>) —
    // a bare or stale value (e.g. a lease `model` column) must NOT bypass the
    // canonical Tackle-resolved wire id. Otherwise the canonical
    // opencode_model_id from resolveRoleModel is used.
    if (modelOverride && !String(modelOverride).includes("/")) {
      await log(
        "warn",
        `run-direct job=${jobId} role=${role} — rejecting unqualified model override '${modelOverride}'`
      );
      return res.status(400).json({
        job_id: jobId,
        error: `unqualified model override '${modelOverride}' — must be provider-qualified (<provider>/<model>)`,
      });
    }
    const effectiveModel = modelOverride || modelConfig.opencode_model_id;
    const invocationMode = modelConfig.invocation_mode;
    const scoped = gs09 !== undefined;
    if (scoped && (modelOverride || agent || work_request_claim_id || asyncMode !== true ||
        invocationMode !== "CLI" || !validLaunch(gs09, role, effectiveModel, harnessId))) {
      return res.status(400).json({ error: "invalid_gs09_launch" });
    }
    const fallbacks = scoped ? [] : modelConfig.fallback_models;

    // ── P1 item 8 — role-memory readiness is part of admission ─────
    // Probe the role-memory cache; a stale/empty cache or a missing role
    // index marks the plan degraded (visible + warn-logged) instead of
    // silently resolving to zero procedure cards.
    const roleMemory = await checkRoleMemoryReadiness(role);
    if (roleMemory.status !== "ok") {
      await log(
        "warn",
        `run-direct job=${jobId} role=${role} — role-memory ${roleMemory.status}: ${roleMemory.reason ?? ""}`
      );
    }

    // Versioned execution plan — a stable fingerprint of the resolved plan
    // (provider-qualified model, harness, invocation mode, fallback ladder,
    // prompt, and role-memory readiness). Consumers record plan_version so a
    // stale/unqualified override or a plan change is detectable.
    const planVersion = createHash("sha256")
      .update(JSON.stringify({
        model: effectiveModel,
        harness_id: harnessId,
        invocation_mode: invocationMode,
        fallbacks: fallbacks.map((f: any) => ({
          priority: f.priority,
          model: f.model_identifier,
          provider: f.provider_id,
        })),
        prompt_sha: createHash("sha256").update(prompt).digest("hex"),
        role_memory: {
          status: roleMemory.status,
          last_updated: roleMemory.last_updated,
          role_index_present: roleMemory.role_index_present,
        },
      }))
      .digest("hex")
      .slice(0, 16);
    const plan = {
      plan_version: planVersion,
      model: effectiveModel,
      harness_id: harnessId,
      invocation_mode: invocationMode,
      fallback_policy: fallbacks.map((f: any) => ({
        priority: f.priority,
        model: f.model_identifier,
        provider_type: f.provider_type,
      })),
      role_memory: {
        status: roleMemory.status,
        last_updated: roleMemory.last_updated,
        procedure_count: roleMemory.procedure_count,
        role_index_count: roleMemory.role_index_count,
        role_index_present: roleMemory.role_index_present,
        stale: roleMemory.stale,
        reason: roleMemory.reason ?? null,
      },
      resolved_by: "tackle",
    };

    // ── Interactive-hosted guard ─────────────────────────────────
    // invocation_mode is a column on tackle.config_bundle (not on
    // harnesses.invocation_semantics). It's set when a role is
    // configured to run inside Freebuff rather than via harness-srv.
    if (invocationMode === "INTERACTIVE") {
      await log("warn", `run-direct job=${jobId} role=${role} — INTERACTIVE-hosted; refusing harness launch`);
      return res.status(400).json({
        job_id: jobId,
        error: `role ${role} is INTERACTIVE-hosted (Freebuff) — use freebuff backend instead`,
      });
    }

    // Resolve + boundary-check the user-supplied override before it can
    // reach spawn cwd/--dir (CodeQL js/path-injection remediation).
    const effectiveWorkDir = work_dir ? String(work_dir) : WORK_DIR;
    if (!workDirAllowed(effectiveWorkDir)) {
      return res.status(400).json({
        job_id: jobId,
        error: `work_dir must resolve under an allowed work root (${WORK_ROOTS.join(":")})`,
      });
    }
    // ── Shared concurrency admission governor (V238) ─────────────
    // One SQL authority across every harness path; /run-direct must not
    // bypass the limits enforced at WorkRequest claim time. A denial is a
    // queue outcome distinct from a failed attempt: return 429 capacity_denied
    // before the claim binds, registers a job, or spawns a child.
    const subjectClaimId = (
      work_request_claim_id !== undefined &&
      work_request_claim_id !== null &&
      String(work_request_claim_id).trim() !== ""
    ) ? String(work_request_claim_id).trim() : null;
    const candidateId = scoped ? String(gs09.job_id) : jobId;
    const admissionParams = {
      role,
      providerModel: effectiveModel ?? null,
      claimId: subjectClaimId,
      // A lane claim already occupies its slot. Other launches need one now.
      ...(!subjectClaimId && {
        reservation: { jobId: candidateId, harnessId, promptFile: join(PROMPT_DIR, candidateId + ".md") },
      }),
    };
    const capacityAdmission = scoped
      ? await reserveScoped(pool, gs09, admissionParams)
      : await checkCapacityAdmission(admissionParams);
    if (!capacityAdmission) return res.status(409).json({ error: "gs09_lease_refused" });
    if (!capacityAdmission.ok) {
      await log(
        "warn",
        `run-direct job=${jobId} role=${role} — capacity denied: ${capacityAdmission.dimension ?? "unknown"} (${capacityAdmission.reason})`
      );
      await emitEvent({
        event_type: "admission.denied",
        source: `harness-srv.run-direct.${channel}`,
        aggregate_type: "harness_job",
        aggregate_id: jobId,
        payload: {
          role,
          channel,
          outcome: ADMISSION_OUTCOME.CAPACITY_DENIED,
          reason: capacityAdmission.reason,
          dimension: capacityAdmission.dimension,
          dimension_key: capacityAdmission.dimension_key,
        },
        actor_type: "system",
      });
      return res.status(capacityAdmission.status).json({
        job_id: jobId,
        error: capacityAdmission.code,
        outcome: capacityAdmission.outcome,
        admission: {
          outcome: ADMISSION_OUTCOME.CAPACITY_DENIED,
          reason: capacityAdmission.reason,
          dimension: capacityAdmission.dimension,
          dimension_key: capacityAdmission.dimension_key,
          limit: capacityAdmission.limit,
          active: capacityAdmission.active,
        },
      });
    }

    // Only take ownership of the submitted ID after a successful, unique
    // reservation. A conflicting caller cannot cancel a prior job.
    jobId = candidateId;
    reserved = !subjectClaimId;
    const expires = "expires" in capacityAdmission ? Number(capacityAdmission.expires) : undefined;
    const resolvedWorkDir = resolve(effectiveWorkDir);
    const effectiveAgent = agent || role;

    // Optional WorkRequest claim binding. Validate and bind the durable claim
    // to this job BEFORE writing a prompt file, registering a job, or spawning
    // a child. A rejected claim returns 409 and nothing is launched; the lane
    // then releases the claim as launch_failed.
    if (
      work_request_claim_id !== undefined &&
      work_request_claim_id !== null &&
      String(work_request_claim_id).trim() !== ""
    ) {
      const binding = await bindWorkRequestClaim({
        claimId: String(work_request_claim_id).trim(),
        jobId,
        role,
      });
      if (!binding.ok) {
        await log(
          "warn",
          `run-direct job=${jobId} role=${role} — WorkRequest claim rejected: ${binding.code}: ${binding.error}`
        );
        return res.status(binding.status).json({
          job_id: jobId,
          error: "claim_validation_failed",
          code: binding.code,
          detail: binding.error,
        });
      }
      await log(
        "info",
        `run-direct job=${jobId} role=${role} — WorkRequest claim ${String(work_request_claim_id).trim()} bound to job`
      );
    }

    await log("info", `run-direct job=${jobId} role=${role} model=${effectiveModel ?? "(harness default)"} channel=${channel}`);

    // Write prompt to temp file (shared by sync + async paths)
    await mkdir(PROMPT_DIR, { recursive: true });
    const promptFile = join(PROMPT_DIR, `${jobId}.md`);
    await writeFile(promptFile, prompt, "utf-8");

    // Register for watchdog + async job registry (status/events/interrupt)
    activeSessions.set(jobId, {
      jobId,
      role,
      model: effectiveModel,
      startedAt: startTime,
      promptFile,
      streamChunks: 0,
      lastStreamChunks: 0,
    });
    await registerJob({
      jobId,
      role,
      model: effectiveModel ?? null,
      harnessId,
      promptFile,
      plan,
    });

    // 1. Emit harness.started event
    const startedEventId = await emitEvent({
      event_type: "harness.started",
      source: `harness-srv.run-direct.${channel}`,
      aggregate_type: "harness_job",
      aggregate_id: jobId,
      payload: { role, channel, prompt_length: prompt.length },
      actor_type: "system",
    });

    const execParams: HarnessExecParams = {
      scopedExpiry: expires,
      harness_id: harnessId,
      prompt_file: promptFile,
      work_dir: resolvedWorkDir,
      agent: effectiveAgent,
      role,
      model: effectiveModel,
      model_identifier: modelConfig.model_identifier,
      timeout_ms: timeoutMs,
      onEvent: (type, payload) => {
        // P1 item 6 — translate the opencode JSON stream ONCE here into the
        // same typed envelopes the duality SSE stream carries: reasoning →
        // thinking, text → text.delta. Consumers of /jobs/:id/events never
        // parse the opencode wire format.
        pushJobEvent(
          jobId,
          type === "reasoning" ? "thinking" : "text.delta",
          { text: payload.text }
        );
      },
      // Liveness for the runaway watchdog: every raw stream chunk counts,
      // including the tool-call traffic onEvent deliberately ignores.
      onActivity: () => noteStreamActivity(jobId),
    };

    // ── Failover ladder — primary first, then fallbacks in priority order.
    // resolveRoleModel sorts bundles ascending; each fallback now carries its
    // own opencode_model_id + harness so a failed/rate-limited primary rolls
    // to the next provider or binary instead of leaving the role dead.
    const configuredAttempts: Array<{
      model: string;
      model_identifier: string;
      harness_id: string;
      priority?: number;
      source: "primary" | "fallback";
    }> = [
      {
        model: effectiveModel,
        model_identifier: modelConfig.model_identifier,
        harness_id: harnessId,
        source: "primary",
      },
      ...fallbacks.map((f) => ({
        model: f.opencode_model_id,
        model_identifier: f.model_identifier,
        harness_id: f.harness_id,
        priority: f.priority,
        source: "fallback" as const,
      })),
    ];

    // Same widening as /run: configured rungs preserve their explicit database
    // priority order, and opencode catalog rungs append after them.
    const attempts = scoped ? configuredAttempts.slice(0, 1) : mergeLadder(
      configuredAttempts,
      LADDER_CATALOG,
      (model) => ({
        model,
        model_identifier: model,
        harness_id: CATALOG_HARNESS_ID,
        source: "fallback" as const,
      }),
      MAX_LADDER_RUNGS
    );
    await log(
      "info",
      `run-direct job=${jobId} role=${role} ladder (${attempts.length} rung(s)): ${attempts.map((a) => a.model).join(" → ")}`
    );

    // Same cooldown as the /run ladder: a rung that just stalled is tried
    // last for RUNG_COOLDOWN_MS instead of first on every job.
    const orderedAttempts = orderAttempts(attempts, rungStalls, Date.now(), RUNG_COOLDOWN_MS);
    if (orderedAttempts[0] !== attempts[0]) {
      await log(
        "info",
        `run-direct job=${jobId} role=${role} rung cooldown: trying ${orderedAttempts[0].model} first (${attempts[0].model} stalled within ${RUNG_COOLDOWN_MS}ms)`
      );
    }

    // Tester runs only: the attestation record this run files, so the async
    // reader (GET /jobs/:id) and the sync response both report it.
    let testerAttestation: FileAttestationResult | null = null;

    const runJob = async (): Promise<void> => {
      // Pin the commit the checkout holds before the spawn. The attestation
      // demands this commit again at filing time: a push during the run must
      // not let the verdict bind to a head the run never tested.
      const verifiedHead = await readCheckoutHead(effectiveWorkDir);
      await setJobState(jobId, "running");
      const interruptedBeforeStart = jobs.get(jobId)?.interrupted;
      if (interruptedBeforeStart) return; // cancelled by interrupt before spawn
      let exitCode = 0;
      let stdout = "";
      let stderr = "";
      let modelUsed: string | null = null;
      const attemptLog: AttemptRecord[] = [];
      // Each attempt's end, judged on ITS OWN evidence. The run's state is
      // derived from these (classifyLadder) rather than from the final exit
      // code plus a regex over stderr accumulated from every attempt: that
      // combination reported a two-model exhaustion as "run exceeded its
      // timeout" (jobs 7e2f58e4 / 87ae9ae3, 2026-11-05) when nothing had
      // timed out at the run level at all.
      const outcomes: AttemptOutcome[] = [];
      // Set when the ladder is cut short by the run's own deadline rather
      // than by an attempt's verdict — the two are different statements and
      // the terminal envelope must say which one happened.
      let budgetExhausted = false;
      const runDeadline = Math.min(runDeadlineMs(Date.now(), timeoutMs), expires ?? Infinity);

      try {
        for (const attempt of orderedAttempts) {
          // Honour an interrupt that landed between attempts.
          if (jobs.get(jobId)?.interrupted) break;

          // The caller's timeout bounds the RUN. Once the budget is spent
          // (e.g. the primary consumed all of it before being abandoned),
          // there is nothing left to give the next rung.
          const remaining = remainingBudgetMs(runDeadline, Date.now());
          if (!shouldStartAttempt(remaining)) {
            budgetExhausted = true;
            await log(
              "warn",
              `run-direct job=${jobId} role=${role} run budget of ${timeoutMs}ms exhausted (${remaining}ms left) — not starting ${attempt.source} ${attempt.model}`
            );
            pushJobEvent(jobId, "job.budget_exhausted", {
              timeout_ms: timeoutMs,
              remaining_ms: remaining,
              skipped: { model: attempt.model, source: attempt.source },
            });
            break;
          }

          execParams.harness_id = attempt.harness_id;
          execParams.model = attempt.model;
          execParams.model_identifier = attempt.model_identifier;
          // Only what is left of the RUN's budget, never a fresh copy.
          const attemptSliceMs = attemptTimeoutMs(remaining);
          execParams.timeout_ms = attemptSliceMs;
          // Bound this rung's SILENCE, so the rungs behind it keep their
          // floor even when the primary produces nothing at all.
          const attemptAllowanceMs = firstTokenAllowanceMs(
            remaining,
            orderedAttempts.length - attemptLog.length,
            FIRST_TOKEN_TIMEOUT_MS,
            FIRST_TOKEN_FLOOR_MS
          );
          execParams.first_token_ms = attemptAllowanceMs;

          let attemptExit = 1;
          let attemptStdout = "";
          let attemptStderr = "";
          try {
            const result = await executeHarness(execParams);
            attemptExit = result.exitCode;
            attemptStdout = result.stdout;
            attemptStderr = result.stderr;
          } catch (execError: any) {
            attemptExit = execError.exitCode || 1;
            attemptStdout = execError.stdout || "";
            attemptStderr = execError.stderr || execError.message;
          }

          attemptLog.push({
            model: attempt.model,
            source: attempt.source,
            exit_code: attemptExit,
          });
          stdout = attemptStdout;
          // Accumulate stderr across attempts so a failed primary's real
          // cause (e.g. a 429 envelope) survives into the terminal envelope
          // even when a later fallback also fails.
          stderr = stderr
            ? `${stderr}\n--- ${attempt.source} (${attempt.model}) exit=${attemptExit} ---\n${attemptStderr}`
            : attemptStderr;
          exitCode = attemptExit;

          // Judge the attempt on its own stream AND its own stderr. A zero
          // exit is not a success on its own (opencode can emit a
          // provider-error envelope and still exit 0), and an abandonment is
          // only a timeout for the attempt it happened to — read from that
          // attempt's stderr, never from the accumulated one.
          const abandonedForNoFirstToken = /no first token/i.test(attemptStderr || "");
          if (abandonedForNoFirstToken) {
            // See /run: a slice below the allowance makes "no first token"
            // inevitable, so it says nothing about the provider.
            if (sliceAllowsFirstToken(attemptAllowanceMs, FIRST_TOKEN_TIMEOUT_MS)) {
              noteStall(rungStalls, attempt.model, Date.now());
            } else {
              await log(
                "info",
                `run-direct job=${jobId} role=${role} ${attempt.source} ${attempt.model} produced no first token in ${attemptAllowanceMs}ms — below the ${FIRST_TOKEN_TIMEOUT_MS}ms guard because the ${remaining}ms budget is shared with ${orderedAttempts.length - attemptLog.length} rung(s), not marked stalled`
              );
            }
          }
          const attemptVerdict = classifyTerminal({
            exitCode: attemptExit,
            // Format-agnostic: the attempt's own stream says which CLI wrote
            // it, so a ladder may mix codex and opencode rungs.
            marks: scanHarnessStream(attemptStdout),
            timedOut: harnessEndedAttempt(attemptExit, attemptStderr),
            noFirstToken: abandonedForNoFirstToken,
            interrupted: false,
            harness: detectHarness(attemptStdout),
          });
          outcomes.push({
            source: attempt.source,
            model: attempt.model ?? null,
            verdict: attemptVerdict,
          });

          if (attemptVerdict.state === "completed") {
            modelUsed = attempt.model ?? null;
            break;
          }
          if (attemptExit === 0) {
            await log(
              "warn",
              `run-direct job=${jobId} role=${role} ${attempt.source} model=${attempt.model} exit=0 but ${attemptVerdict.detail}`
            );
          }

          // Don't fail over if the user interrupted mid-attempt.
          if (jobs.get(jobId)?.interrupted) break;

          const next = orderedAttempts[attemptLog.length] ?? null;
          await log(
            "warn",
            `run-direct job=${jobId} role=${role} ${attempt.source} model=${attempt.model} exit=${attemptExit} — failing over to ${next ? `${next.source} ${next.model}` : "none"}`
          );
          pushJobEvent(jobId, "job.fallback", {
            from: attempt.model,
            source: attempt.source,
            exit_code: attemptExit,
            next: next ? { model: next.model, source: next.source } : null,
          });
        }
      } finally {
        activeSessions.delete(jobId);
      }

      // Preserve partial output + exact exit/timeout metadata on the job.
      // Exit metadata is only written while the job is still pre-terminal:
      // a lost interrupt race (cancelled while the executor was in flight)
      // must keep its cancellation exit code (137), not the executor's.
      // The run's own stream is the evidence for HOW it ended; the exit
      // status alone is not (see terminal.ts — job 2b5c34ae exited 0 with a
      // transcript that stopped mid-task).
      const marks = scanHarnessStream(stdout);
      const stopReason = lastStepReason(marks);
      const job = jobs.get(jobId);
      if (job) {
        job.stdout = stdout;
        job.stderr = stderr;
        job.modelUsed = modelUsed;
        job.attempts = attemptLog;
        job.stopReason = stopReason;
        if (job.state === "accepted" || job.state === "running") {
          job.exitCode = exitCode;
        }
      }

      await unlink(promptFile).catch(() => {});

      // Terminal state — an interrupted job is cancelled; otherwise the
      // ladder decides from the attempts' own verdicts, so an exhausted
      // ladder is `failed` (and says which attempts failed) instead of
      // borrowing the last attempt's exit code to claim a timeout.
      if (jobs.get(jobId)?.interrupted) {
        await setJobState(jobId, "cancelled", {
          exitCode: 137,
          stderr: "interrupted by user request",
        });
        return;
      }
      // A ladder cut short by the run's own budget ends on the budget, not on
      // whichever rung happened to fail last: the caller asked for N minutes
      // and got N minutes, and the envelope says so.
      const ladderVerdict = classifyLadder(outcomes);
      const verdict = budgetExhausted
        ? {
            state: "timed_out" as const,
            detail: `run budget of ${timeoutMs}ms was exhausted after ${outcomes.length} of ${orderedAttempts.length} attempt(s); ${ladderVerdict.detail}`,
          }
        : ladderVerdict;
      const state: HarnessJobState = verdict.state;
      await setJobState(jobId, state, { exitCode, stderr });

      // A tester run's product is its verdict, and the merge gate reads that
      // verdict as a RECORD. File it here, from facts the harness checks
      // itself (head, rollup, CI run), so writing the record is not a second
      // run: measured 2026-12-13, PR #1211 needed one. Nothing is filed when
      // the run printed no readable verdict or the head has no green rollup.
      if (state === "completed" && exitCode === 0 && job?.state === "completed" &&
          String(role).toLowerCase() === "tester") {
        testerAttestation = await fileTesterAttestation({
          role,
          prompt,
          output: testerAnswer(stdout),
          verifiedHead,
          cwd: effectiveWorkDir,
          jobId,
          nebulaUrl: process.env.NEBULA_URL || "http://localhost:3101",
          model: modelUsed ?? effectiveModel ?? null,
        });
        const filedJob = jobs.get(jobId);
        if (filedJob) filedJob.attestation = testerAttestation;
        await log(
          testerAttestation.filed ? "info" : "warn",
          testerAttestation.filed
            ? `run-direct job=${jobId} tester attestation filed record=${testerAttestation.recordId || "(no id)"} pr=${testerAttestation.pr} head=${testerAttestation.head.slice(0, 8)} verdict=${testerAttestation.verdict}`
            : `run-direct job=${jobId} tester attestation not filed: ${testerAttestation.reason}`
        );
      }

      // 5. Emit harness.completed/failed event — completed only when the run
      // is a success, so a cut-off or erroring run is never logged as one.
      await emitEvent({
        event_type: state === "completed" ? "harness.completed" : "harness.failed",
        source: `harness-srv.run-direct.${channel}`,
        aggregate_type: "harness_job",
        aggregate_id: jobId,
        payload: {
          role,
          channel,
          exit_code: exitCode,
          state,
          stop_reason: stopReason,
          attestation: testerAttestation,
          detail: verdict.detail,
          duration_ms: Date.now() - startTime,
          // Keep the TAIL as well as the head: the terminal envelope that says
          // how the run ended lives at the end of the stream, and a durable
          // event that only keeps the first 500 chars cannot answer "did it
          // finish?" once the in-memory job is evicted.
          stdout_preview: stdout.slice(0, 500),
          stdout_tail: stdout.slice(-500),
          stderr_preview: stderr.slice(0, 500),
        },
        actor_type: "system",
        causation_id: startedEventId,
        caused_by_event_type: "harness.started",
      });

      await log(
        state === "completed" ? "info" : "warn",
        `run-direct job=${jobId} role=${role} exit=${exitCode} state=${state} stop_reason=${stopReason ?? "unknown"} (${verdict.detail}) duration_ms=${Date.now() - startTime}`
      );
    };

    // ── Async contract (P1 item 6): 202 { job_id, state } immediately ──
    if (asyncMode) {
      void runJob().catch(async (err: any) => {
        await log("error", `run-direct async job=${jobId} failed: ${err.message}`);
        await setJobState(jobId, "failed", {
          exitCode: 1,
          stderr: err.message,
        });
      });
      return res.status(202).json({
        job_id: jobId,
        state: "accepted",
        role,
        model: effectiveModel || null,
        harness_id: harnessId,
        plan,
        events: { started: startedEventId },
      });
    }

    // ── Sync contract (default, backward compatible) ──
    await runJob();
    const job = jobs.get(jobId);
    res.json({
      job_id: jobId,
      role,
      exit_code: job?.exitCode ?? 1,
      stdout: job?.stdout ?? "",
      stderr: job?.stderr ?? "",
      duration_ms: job?.durationMs ?? Date.now() - startTime,
      prompt_preview: prompt.slice(0, 300) + (prompt.length > 300 ? "..." : ""),
      harness_id: harnessId,
      model: effectiveModel || null,
      model_used: job?.modelUsed ?? null,
      attempts: job?.attempts ?? [],
      attestation: testerAttestation,
      plan,
      events: { started: startedEventId },
    });
  } catch (error: any) {
    if (jobs.has(jobId)) {
      activeSessions.delete(jobId);
      await setJobState(jobId, "failed", { exitCode: 1, stderr: error.message });
    } else if (reserved) {
      activeSessions.delete(jobId);
      await safeRecordJobFinish({
        job_id: jobId, state: "failed", model_used: null, exit_code: 1,
        duration_ms: Date.now() - startTime, finished_at: new Date().toISOString(),
      });
    }
    await emitEvent({
      event_type: "harness.error",
      source: "harness-srv.run-direct",
      aggregate_type: "harness_job",
      aggregate_id: jobId,
      payload: { error: error.message },
      actor_type: "system",
    }).catch(() => {});

    res.status(500).json({
      job_id: jobId,
      error: error.message,
      duration_ms: Date.now() - startTime,
    });
  }
});

// ── GET /jobs — durable job list (nebula.harness_jobs, migration 075) ─
// The in-memory registry has no listing endpoint and forgets everything on
// restart. This reads the durable table instead, newest first, optionally
// filtered by role. 503 when the table is unreachable, so a caller can tell
// "no runs" from "registry down" — the campaign failure mode was silence.
app.get("/jobs", async (req, res) => {
  const role = typeof req.query.role === "string" ? req.query.role : null;
  const limit = clampLimit(req.query.limit);
  try {
    const rows = await listJobs({ limit, role });
    res.json({ jobs: rows, count: rows.length, limit, role, source: "nebula.harness_jobs" });
  } catch (err) {
    res.status(503).json({
      error: "job registry unavailable",
      detail: String(err),
      source: "nebula.harness_jobs",
    });
  }
});

// ── GET /jobs/:jobId — job status + partial output (P1 item 6) ─────
// The async contract's read path: state envelope with the RAW accumulated
// stdout (partial while running — preserved on timeout/failure), stderr,
// and exact exit/timeout metadata. 404 for unknown jobs.
app.get("/jobs/:jobId", (req, res) => {
  const job = jobs.get(req.params.jobId);
  if (!job) {
    return res.status(404).json({ error: "job not found", job_id: req.params.jobId });
  }
  res.json({ job: jobEnvelope(job) });
});

// ── GET /jobs/:jobId/events?after=<seq> — replayable SSE job stream ──
// Typed envelopes translated once at the boundary from the opencode JSON
// event stream: job.accepted, job.started, text.delta, thinking, and the
// terminal job.completed / job.failed / job.timed_out / job.cancelled.
// Replays seq > after on connect, then follows live (same cursor semantics
// as the duality session stream). 15s heartbeats.
app.get("/jobs/:jobId/events", (req, res) => {
  const job = jobs.get(req.params.jobId);
  if (!job) {
    return res.status(404).json({ error: "job not found", job_id: req.params.jobId });
  }

  let after = 0;
  if (req.query.after !== undefined && req.query.after !== "") {
    after = Number(req.query.after);
    if (!Number.isInteger(after) || after < 0) {
      return res.status(400).json({ error: "after must be a non-negative integer sequence" });
    }
  }

  res.setHeader("Content-Type", "text/event-stream");
  res.setHeader("Cache-Control", "no-cache, no-transform");
  res.setHeader("Connection", "keep-alive");
  res.setHeader("X-Accel-Buffering", "no");
  res.flushHeaders();
  req.socket.setTimeout(0);
  res.setTimeout(0);

  let closed = false;
  const send = (event: string, data: Record<string, unknown>) => {
    if (!closed) {
      try { res.write(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`); } catch { /* noop */ }
    }
  };

  // Replay backlog (seq > after), then mark the client live.
  let replayed = 0;
  let lastSeq = after;
  for (const ev of job.events) {
    if (ev.seq <= after) continue;
    send(ev.type, {
      seq: ev.seq,
      type: ev.type,
      jobId: job.jobId,
      payload: ev.payload,
      ts: new Date(ev.ts).toISOString(),
    });
    lastSeq = Math.max(lastSeq, ev.seq);
    replayed++;
  }
  send("connected", {
    jobId: job.jobId,
    state: job.state,
    after: after || null,
    seq: job.events.length,
    replayed,
  });
  job.sseClients.add(res);

  const heartbeat = setInterval(() => {
    send("heartbeat", { jobId: job.jobId, seq: lastSeq });
  }, 15_000);

  const cleanup = () => {
    if (closed) return;
    closed = true;
    clearInterval(heartbeat);
    job.sseClients.delete(res);
  };
  req.on("close", cleanup);
  res.on("error", cleanup);
});

// ── POST /jobs/:jobId/interrupt — SIGTERM the child, cancel the job ──
// The async contract's cancellation path: kills the opencode child by PID
// (same mechanism as the runaway watchdog) and marks the job cancelled so
// the subscriber can surface the interrupt instead of a timeout.
app.post("/jobs/:jobId/interrupt", async (req, res) => {
  const job = jobs.get(req.params.jobId);
  if (!job) {
    return res.status(404).json({ error: "job not found", job_id: req.params.jobId });
  }
  if (job.state !== "accepted" && job.state !== "running") {
    return res.json({ job: jobEnvelope(job), note: "job already terminal" });
  }
  job.interrupted = true;
  if (job.pid) {
    try {
      process.kill(job.pid, "SIGTERM");
      await log("info", `interrupt: SIGTERM sent to pid=${job.pid} job=${job.jobId.slice(0, 8)}`);
    } catch {
      // Process already dead — the close handler will mark the job.
    }
  } else {
    // No child pid (e.g. still resolving) — mark cancelled directly; the
    // runner's interrupted guard prevents a later running/terminal override.
    await setJobState(job.jobId, "cancelled", {
      exitCode: 137,
      stderr: "interrupted by user request",
    });
  }
  res.json({ job: jobEnvelope(job) });
});

// ── GET /health ─────────────────────────────────────────────────────

app.get("/health", async (_req, res) => {
  try {
    await pool.query("SELECT 1");
    await redis.ping();
    res.json({ status: "ok", port: PORT, uptime: process.uptime(), gs09: "scoped-v1" });
  } catch (error: any) {
    res.status(503).json({ status: "error", error: error.message });
  }
});

// ── GET /sessions — active session list (runaway watchdog visibility)
app.get("/sessions", (_req, res) => {
  const sessions = Array.from(activeSessions.values()).map((s) => ({
    jobId: s.jobId,
    role: s.role,
    model: s.model || null,
    startedAt: new Date(s.startedAt).toISOString(),
    elapsedSeconds: Math.round((Date.now() - s.startedAt) / 1000),
  }));
  res.json({ sessions, count: sessions.length });
});

// ── Harness execution ───────────────────────────────────────────────

interface HarnessExecParams {
  scopedExpiry?: number;
  harness_id: string;
  prompt_file: string;
  work_dir: string;
  agent: string;
  role: string;
  model?: string; // opencode --model value (from tackle config_bundle)
  model_identifier?: string; // bare model_identifier (for binary=ollama)
  timeout_ms: number;
  /** How long THIS attempt may stay silent before it is abandoned.
   *
   *  Defaults to min(timeout_ms, FIRST_TOKEN_TIMEOUT_MS). The ladder passes a
   *  smaller value when the run's remaining budget has to be shared with the
   *  rungs behind this one (see firstTokenAllowanceMs) — a silent rung must
   *  not be able to spend the whole ladder. */
  first_token_ms?: number;
  /** P1 item 6 — translate the executor's stream once, at the boundary,
   *  into typed envelopes ("text" → text.delta, "reasoning" → thinking).
   *  Called for every parsed stream event as it arrives. */
  onEvent?: (type: "text" | "reasoning", payload: { text: string }) => void;
  /** Called for every chunk of the child's stream, parsed or not.
   *
   *  onEvent is filtered to non-empty text/reasoning, so it goes quiet while
   *  the model is inside a long tool call — a 4-minute suite run emits nothing
   *  it would translate. The runaway watchdog needs "is this process still
   *  emitting anything at all", which is a different question, so it counts
   *  raw stream chunks here (see watchdog.ts). */
  onActivity?: () => void;
}

interface HarnessExecResult {
  exitCode: number;
  stdout: string;
  stderr: string;
}

async function executeHarness(params: HarnessExecParams): Promise<HarnessExecResult> {
  const { harness_id, prompt_file, work_dir, agent, role, timeout_ms, onActivity } = params;
  // Containment assert — prompt files are service-generated under PROMPT_DIR
  // and work_dir is boundary-checked at the handlers; this guards the
  // executor invariant regardless of caller (CodeQL js/path-injection
  // remediation, alert #590).
  if (!resolve(prompt_file).startsWith(resolve(PROMPT_DIR) + "/")) {
    throw new Error("prompt_file escaped PROMPT_DIR");
  }
  if (!workDirAllowed(work_dir)) {
    throw new Error("work_dir escaped allowed work roots");
  }

  // Read the prompt content from file
  const promptContent = await readFile(prompt_file, "utf-8");

  // Get harness config from DB
  const result = await pool.query(
    `SELECT invocation_semantics FROM tackle.harnesses WHERE id = $1`,
    [harness_id]
  );

  if (result.rows.length === 0) {
    throw new Error(`Harness ${harness_id} not found in tackle.harnesses`);
  }

  const config =
    typeof result.rows[0].invocation_semantics === "string"
      ? JSON.parse(result.rows[0].invocation_semantics)
      : result.rows[0].invocation_semantics;

  const binary = config.binary;
  if (params.scopedExpiry !== undefined &&
      (binary !== "codex" || Date.now() >= params.scopedExpiry)) {
    throw new Error("GS-09 launch expired, interrupted or changed harness");
  }

  // Route to the right executor. The resolved model (from tackle
  // config_bundle) is honored on both paths — opencode via --model, and
  // ollama via the model_identifier passed to the generate API.
  if (binary === "ollama") {
    // Ollama's /api/generate expects the bare model_identifier (e.g.
    // `qwen2.5-coder`), not the opencode-qualified wire id
    // (`ollama/qwen2.5-coder`) — feeding the latter 404s.
    return executeOllama(
      promptContent,
      role,
      params.model_identifier ?? params.model,
      timeout_ms
    );
  } else if (binary === "opencode") {
    return executeOpencode(params, promptContent);
  } else if (binary === "codex") {
    // codex exposes no --agent/--format flags and takes its prompt on stdin;
    // see codex-cli.ts for the argv differences verified against
    // codex-cli 0.169.0 (2026-11-15).
    return executeCodex(params, promptContent);
  } else if (binary === "agy") {
    // agy prints one turn in stream-json and takes its prompt on argv
    // (--print <prompt>); see agy-cli.ts for the surface verified against
    // agy 1.5.9 (2026-11-15).
    return executeAgy(params, promptContent);
  } else {
    throw new Error(`Harness ${harness_id} binary '${binary}' not yet supported`);
  }
}

/**
 * Execute via ollama HTTP API directly (no opencode, no tool access).
 * This is the fast path for CPU-only environments.
 */
async function executeOllama(
  prompt: string,
  role: string,
  model: string | undefined,
  timeout_ms: number
): Promise<HarnessExecResult> {
  const ollamaUrl = HARNESS_OLLAMA_DEFAULT;
  const effectiveModel = model || process.env.OLLAMA_MODEL || "qwen2.5:0.5b";
  // Defense-in-depth clamp inside the executor too (CodeQL
  // js/resource-exhaustion remediation): even if a future call site
  // forgets the handler-level clamp, the timer duration stays bounded in
  // [1s, 2h] (lower bound per tester review 269a6ca5).
  timeout_ms = Math.min(Math.max(Number(timeout_ms) || 300_000, 1_000), MAX_RUN_TIMEOUT_MS);

  await log("info", `ollama exec role=${role} model=${effectiveModel}`);

  try {
    const controller = new AbortController();
    // Fixed 1s supervisor tick instead of setTimeout(timeout_ms): the
    // user-influenced duration is compared against a deadline rather than
    // handed to the timer API, so no timer with a user-controlled duration
    // is ever armed (CodeQL js/resource-exhaustion remediation, alerts
    // #649/#650 family — same deadline pattern as the child-process
    // supervisor and the runaway watchdog).
    const deadline = Date.now() + timeout_ms;
    const timer = setInterval(() => {
      if (Date.now() < deadline) return;
      clearInterval(timer);
      controller.abort();
    }, 1000);

    // try/finally guarantees the timeout timer is released even when the
    // fetch rejects — an orphaned timer keeps the event loop armed
    // while a large response body streams (CodeQL js/resource-exhaustion
    // remediation, alert #472 family). Aborts still surface as AbortError,
    // so the timeout envelope below is unchanged.
    let resp: Response;
    try {
      resp = await fetch(`${ollamaUrl}/api/generate`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          model: effectiveModel,
          prompt,
          stream: false,
          options: {
            num_predict: 1024,
            temperature: 0.3,
          },
        }),
        signal: controller.signal,
      });
    } finally {
      clearInterval(timer);
    }

    if (!resp.ok) {
      const body = await resp.text();
      return { exitCode: 1, stdout: "", stderr: `Ollama error (${resp.status}): ${body}` };
    }

    const data = await resp.json() as any;
    // ── consumed_units tracking (RoleLeases plan 1286) ──────────
    incrementConsumedUnits(role).catch(() => {});
    return {
      exitCode: 0,
      stdout: data.response || "",
      stderr: "",
    };
  } catch (error: any) {
    if (error.name === "AbortError") {
      return { exitCode: 124, stdout: "", stderr: `Ollama timeout after ${timeout_ms}ms` };
    }
    return { exitCode: 1, stdout: "", stderr: error.message };
  }
}

/**
 * Register a spawned harness child under its job id, for the runaway watchdog
 * (direct SIGTERM instead of `pkill -f`) and for the async job contract's
 * POST /jobs/:id/interrupt.
 */
function registerRunningChild(jobId: string, pid: number | undefined, label: string): void {
  if (!jobId) return;
  const session = activeSessions.get(jobId);
  if (session) {
    session.pid = pid;
    log("info", `${label} pid=${pid} registered for watchdog (job=${jobId.slice(0, 8)})`);
  }
  const job = jobs.get(jobId);
  if (job) {
    job.pid = pid ?? null;
  }
}

/**
 * Execute via the opencode CLI (`opencode run --format json`).
 *
 * The supervision (spawn, deadline, first-token guard, refusal watch, kill) is
 * shared with every other executor in src/child-process.ts; what remains here
 * is opencode's own argv and its JSONL wire format.
 */
async function executeOpencode(
  params: HarnessExecParams,
  promptContent: string
): Promise<HarnessExecResult> {
  const { prompt_file, work_dir, agent, role, model, timeout_ms, first_token_ms, onEvent, onActivity } = params;
  // The silence allowance for this attempt: the ladder's number when it sent
  // one, otherwise the guard clamped to this attempt's own timeout.
  const firstTokenGuardMs = Math.min(
    timeout_ms,
    Number.isFinite(first_token_ms) && (first_token_ms as number) > 0
      ? (first_token_ms as number)
      : FIRST_TOKEN_TIMEOUT_MS
  );
  const opencodeBin = process.env.OPENCODE_BIN || "opencode";
  // Extract jobId from prompt filename (${jobId}.md) for watchdog PID tracking
  const jobId = prompt_file.split("/").pop()?.replace(".md", "") || "";

  const cmdArgs = opencodeArgs({ agent, role, jobId, workDir: work_dir, model });

  await log("info", `opencode exec agent=${agent} model=${model ?? "(unset)"} file=${prompt_file} dir=${work_dir} bin=${opencodeBin} prompt_chars=${promptContent.length}`);

  // The provider's refusal, while it may still be answered by output.
  let refusal: RefusalWatch | null = null;

  const run = await runSupervisedChild({
    bin: opencodeBin,
    args: cmdArgs,
    workDir: work_dir,
    // NEXUS_AGENT_MODEL belongs in the child env, not the parent's: the
    // resolved `--model` is what the child actually runs on, and a long-lived
    // server's inherited value can name a different model entirely
    // (2026-11-06: plan glm-5.3-flash-free, records posted as glm-4.5).
    // See src/child-env.ts.
    env: buildChildEnv({ role, jobId, model }),
    promptContent,
    timeoutMs: timeout_ms,
    firstTokenGuardMs,
    stallGuardMs: STALL_GUARD_MS,
    label: "opencode",
    refusalIsTerminal: () => refusalIsTerminal(refusal, Date.now(), REFUSAL_GRACE_MS),
    onChildPid: (pid) => registerRunningChild(jobId, pid, "opencode"),
    streamErrors: (stdout) => errorMessagesOf(scanOpencodeStream(stdout)),
    // ── Stream translation (P1 item 6) ───────────────────────────
    // opencode --format json emits JSON-lines; translate each envelope ONCE
    // here into typed events (text → text.delta, reasoning → thinking) so
    // downstream consumers never parse opencode's wire format. Lines can span
    // chunks, so a partial line buffer is kept.
    attachStreams: (child, markFirstToken) => {
      let lineBuf = "";
      const emitParsed = () => {
        const lines = (lineBuf + "").split("\n");
        lineBuf = lines.pop() ?? ""; // last element may be incomplete
        for (const line of lines) {
          const trimmed = line.trim();
          if (!trimmed.startsWith("{")) continue;
          try {
            const ev = JSON.parse(trimmed) as any;
            // Provider failures (e.g. 429) arrive as `{"type":"error",...}`
            // envelopes on stdout — NOT on stderr. They are read off the whole
            // stream at close (terminal.ts) so the same parse both surfaces
            // the cause and decides the state. A refusal can arrive and then
            // sit there while opencode retries; watch it now, and the
            // supervisor makes it terminal if nothing follows in the grace
            // window.
            if (ev?.type === "error" && !refusal) {
              const msg = errorMessageFromEvent(ev);
              if (msg) refusal = noteRefusal(refusal, msg, Date.now());
              continue;
            }
            if (ev?.type === "text" || ev?.type === "reasoning") {
              // The supervisor polls this and disarms its own guard.
              markFirstToken();
              if (onEvent) {
                const part = ev.part ?? {};
                const text =
                  typeof part?.text === "string"
                    ? part.text
                    : typeof ev.text === "string"
                      ? ev.text
                      : "";
                if (text.trim()) {
                  onEvent(ev.type, { text });
                }
              }
            }
          } catch { /* non-JSON line — skip */ }
        }
      };
      child.stdout?.on("data", (data: Buffer) => {
        lineBuf += data.toString();
        onActivity?.();
        emitParsed();
      });
    },
  });

  let { exitCode, stderr } = run;
  if (run.state.refusedAbandon && refusal) {
    // Exit 1, not 124: the harness did not run out of time and the model did
    // not hang — the provider refused. Saying so keeps this out of the stall
    // path (no ten-minute cooldown for an honest 429).
    exitCode = 1;
    stderr = refusalAbandonMessage(refusal, Date.now());
  }
  if (exitCode === 0) {
    incrementConsumedUnits(role).catch(() => {});
  }
  return { exitCode, stdout: run.stdout, stderr };
}

/**
 * Execute via the codex CLI (`codex exec --json`).
 *
 * Supervision is shared with every other executor (src/child-process.ts); what
 * remains here is codex's argv and its JSONL wire format. Both were verified
 * against codex-cli 0.169.0 on 2026-11-15:
 *
 *  1. codex has no --agent/--format: the role charter is already in the prompt
 *     file, and JSONL comes from --json. Its prompt is read from stdin, so the
 *     shared spawn closes that pipe — codex waits on an open stdin even when a
 *     prompt was supplied ("Reading additional input from stdin...").
 *  2. codex emits an EMPTY `agent_message` item before it starts working. It
 *     is not a first token: marking it would disarm the first-token guard for
 *     the rest of the run, which is exactly the hang the guard catches.
 *  3. `item.completed` with `item.type: "error"` carries ADVICE (ignored config
 *     keys, on every run). It is never a refusal — treating it as one would
 *     abandon healthy runs after the grace window.
 */
async function executeCodex(
  params: HarnessExecParams,
  promptContent: string
): Promise<HarnessExecResult> {
  const { prompt_file, work_dir, agent, role, model, timeout_ms, first_token_ms, onEvent, onActivity } = params;
  const firstTokenGuardMs = Math.min(
    timeout_ms,
    Number.isFinite(first_token_ms) && (first_token_ms as number) > 0
      ? (first_token_ms as number)
      : FIRST_TOKEN_TIMEOUT_MS
  );
  const codexBin = process.env.CODEX_BIN || "codex";
  const jobId = prompt_file.split("/").pop()?.replace(".md", "") || "";
  const codexModel = codexModelFromEnv(model ?? process.env.CODEX_MODEL);
  const cmdArgs = codexArgs({ workDir: work_dir, model: codexModel, sandbox: process.env.CODEX_SANDBOX });

  await log("info", `codex exec agent=${agent} (prompt-carried: codex has no --agent) model=${codexModel} file=${prompt_file} dir=${work_dir} bin=${codexBin} sandbox=${process.env.CODEX_SANDBOX || "(default)"} prompt_chars=${promptContent.length}`);

  let refusal: RefusalWatch | null = null;

  if (params.scopedExpiry !== undefined &&
      (Date.now() >= params.scopedExpiry || jobs.get(jobId)?.interrupted)) {
    throw new Error("GS-09 launch expired or interrupted before spawn");
  }
  const run = await runSupervisedChild({
    bin: codexBin,
    args: cmdArgs,
    workDir: work_dir,
    // Same env rule as the opencode path: the resolved --model is the child's
    // truthful provenance, never the long-lived server's inherited value —
    // so the Luna default is what gets attributed when no model was sent.
    env: buildChildEnv({ role, jobId, model: codexModel }),
    promptContent,
    timeoutMs: timeout_ms,
    firstTokenGuardMs,
    stallGuardMs: STALL_GUARD_MS,
    label: "codex",
    refusalIsTerminal: () => refusalIsTerminal(refusal, Date.now(), REFUSAL_GRACE_MS),
    onChildPid: (pid) => registerRunningChild(jobId, pid, "codex"),
    streamErrors: (stdout) => codexErrorMessages(scanCodexStream(stdout)),
    // codex --json emits one JSON envelope per line. Assistant text arrives as
    // whole `item.completed` items (no incremental deltas), so each non-empty
    // agent_message/reasoning item is translated once into a text.delta.
    attachStreams: (child, markFirstToken) => {
      let lineBuf = "";
      const emitParsed = () => {
        const lines = (lineBuf + "").split("\n");
        lineBuf = lines.pop() ?? ""; // last element may be incomplete
        for (const line of lines) {
          const trimmed = line.trim();
          if (!trimmed.startsWith("{")) continue;
          try {
            const ev = JSON.parse(trimmed) as any;
            const refusalMsg = codexRefusalMessage(ev);
            if (refusalMsg && !refusal) {
              refusal = noteRefusal(refusal, refusalMsg, Date.now());
              continue;
            }
            if (ev?.type === "item.completed") {
              const item = ev.item ?? {};
              const text =
                typeof item.text === "string"
                  ? item.text
                  : typeof ev.text === "string"
                    ? ev.text
                    : "";
              if ((item.type === "agent_message" || item.type === "reasoning") && text.trim()) {
                markFirstToken();
                if (onEvent) onEvent("text", { text });
              }
            }
          } catch { /* non-JSON line — skip */ }
        }
      };
      child.stdout?.on("data", (data: Buffer) => {
        lineBuf += data.toString();
        onActivity?.();
        emitParsed();
      });
    },
  });

  let { exitCode, stderr } = run;
  if (run.state.refusedAbandon && refusal) {
    exitCode = 1;
    stderr = refusalAbandonMessage(refusal, Date.now());
  }
  if (exitCode === 0 && params.scopedExpiry === undefined) {
    incrementConsumedUnits(role).catch(() => {});
  }
  return { exitCode, stdout: run.stdout, stderr };
}

/**
 * Execute via the agy CLI (`agy --output-format stream-json ... --print`).
 *
 * Supervision is shared with every other executor (src/child-process.ts); what
 * remains here is agy's argv and its `event`-envelope wire format. Both were
 * verified against agy 1.5.9 on 2026-11-15:
 *
 *  1. agy has no usable --agent: `agy agent` exits 0 with empty output (no
 *     agents configured), and `--agent tester` is rejected. The role charter
 *     rides in the prompt, like codex.
 *  2. Print mode does not read stdin — `--print` consumes the next argv token
 *     as the prompt. The prompt travels on argv (last, so it cannot swallow
 *     a flag). The shared spawn still hands the child a closed stdin pipe;
 *     agy never reads it, which is harmless.
 *  3. Assistant text arrives as incremental `text_delta` fragments on
 *     `step_update` events with `step_type: "agent_response"` — opencode's
 *     delta shape, not codex's whole items. Only non-blank fragments mark
 *     the first token (a DONE step still carries its trailing `"\\n"`).
 *  4. The run's last word is one `result` event: SUCCESS carries the full
 *     `response`, ERROR carries `error`. No refusal vocabulary was measured
 *     for agy, so there is no refusal watch here — only the deadline and the
 *     first-token guard. If agy grows a mid-run refusal shape, it gets a
 *     matcher in terminal.ts like codexRefusalMessage, not inline logic.
 */
async function executeAgy(
  params: HarnessExecParams,
  promptContent: string
): Promise<HarnessExecResult> {
  const { prompt_file, work_dir, agent, role, model, timeout_ms, first_token_ms, onEvent, onActivity } = params;
  const firstTokenGuardMs = Math.min(
    timeout_ms,
    Number.isFinite(first_token_ms) && (first_token_ms as number) > 0
      ? (first_token_ms as number)
      : FIRST_TOKEN_TIMEOUT_MS
  );
  const agyBin = process.env.AGY_BIN || "agy";
  const jobId = prompt_file.split("/").pop()?.replace(".md", "") || "";
  // Absent means Gemini Flash, never "whatever this host's agy defaults to".
  const agyModel = agyModelFromEnv(model ?? process.env.AGY_MODEL);
  const cmdArgs = agyArgs({ model: agyModel, prompt: promptContent });

  await log("info", `agy print agent=${agent} (prompt-carried: agy has no configured agents) model=${agyModel} file=${prompt_file} dir=${work_dir} bin=${agyBin} prompt_chars=${promptContent.length}`);

  const run = await runSupervisedChild({
    bin: agyBin,
    args: cmdArgs,
    workDir: work_dir,
    // Same env rule as every other path: the resolved --model is the child's
    // truthful provenance, never the long-lived server's inherited value.
    // On headless Linux (systemd --user), buildAgySpawnEnv also ensures
    // SSH_CONNECTION is present so agy uses file-based OAuth token storage.
    env: buildAgySpawnEnv(buildChildEnv({ role, jobId, model: agyModel })),
    promptContent,
    timeoutMs: timeout_ms,
    firstTokenGuardMs,
    stallGuardMs: STALL_GUARD_MS,
    label: "agy",
    onChildPid: (pid) => registerRunningChild(jobId, pid, "agy"),
    streamErrors: (stdout) => agyErrorMessages(scanAgyStream(stdout)),
    // agy stream-json emits one JSON envelope per line. Deltas arrive on
    // `step_update`; the terminal `result` is read at close (terminal.ts),
    // so the live parse only watches for assistant text.
    attachStreams: (child, markFirstToken) => {
      let lineBuf = "";
      const emitParsed = () => {
        const lines = (lineBuf + "").split("\n");
        lineBuf = lines.pop() ?? ""; // last element may be incomplete
        for (const line of lines) {
          const trimmed = line.trim();
          if (!trimmed.startsWith("{")) continue;
          try {
            const ev = JSON.parse(trimmed) as any;
            if (ev?.event === "step_update") {
              const su = ev.step_update ?? {};
              const text = typeof su.text_delta === "string" ? su.text_delta : "";
              if (su.step_type === "agent_response" && text.trim()) {
                markFirstToken();
                if (onEvent) onEvent("text", { text });
              }
            }
          } catch { /* non-JSON line — skip */ }
        }
      };
      child.stdout?.on("data", (data: Buffer) => {
        lineBuf += data.toString();
        onActivity?.();
        emitParsed();
      });
    },
  });

  const { exitCode, stderr } = run;
  if (exitCode === 0) {
    incrementConsumedUnits(role).catch(() => {});
  }
  return { exitCode, stdout: run.stdout, stderr };
}

// ── Outcome helpers ─────────────────────────────────────────────────

/**
 * Build instruction text telling the agent to emit an OUTCOME line.
 */
function buildOutcomeInstruction(outcomes: { code: string; description: string }[]): string {
  if (outcomes.length === 0) return "";
  const codes = outcomes.map((o) => o.code).join(", ");
  const descriptions = outcomes
    .map((o) => `  - ${o.code}: ${o.description}`)
    .join("\n");
  return `## Outcome Declaration

When you have completed your analysis, you MUST end your response with a line
in exactly this format:

OUTCOME: <code>

Where <code> is one of: ${codes}

Outcome descriptions:
${descriptions}

Choose the outcome that best reflects your conclusion.`;
}

/**
 * Parse the agent's output for an OUTCOME: <code> line.
 * Returns the matched outcome or null.
 */
function parseOutcome(
  output: string,
  outcomes: { id: string; code: string; description: string }[]
): { code: string; id: string; confidence: string } | null {
  // Look for "OUTCOME: <code>" in the last few lines
  const lines = output.trim().split("\n");
  const lastLines = lines.slice(-10); // check last 10 lines

  for (const line of lastLines) {
    const match = line.trim().match(/^OUTCOME:\s*(\w[\w-]*)\s*$/i);
    if (match) {
      const code = match[1].toLowerCase();
      const outcome = outcomes.find((o) => o.code === code);
      if (outcome) {
        return { code: outcome.code, id: outcome.id, confidence: "exact" };
      }
      // Close match (ignore case, underscores)
      const fuzzy = outcomes.find(
        (o) => o.code.replace(/_/g, "-") === code.replace(/_/g, "-")
      );
      if (fuzzy) {
        return { code: fuzzy.code, id: fuzzy.id, confidence: "fuzzy" };
      }
    }
  }

  // Fallback: keyword scan in full output
  for (const outcome of outcomes) {
    // SECURITY: escape regex metacharacters in outcome.code before interpolation
    const escapedCode = outcome.code.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    const pattern = new RegExp(`\\b${escapedCode.replace(/_/g, "[-_]?")}\\b`, "i");
    if (pattern.test(output)) {
      return { code: outcome.code, id: outcome.id, confidence: "keyword" };
    }
  }

  return null;
}

export default app;
