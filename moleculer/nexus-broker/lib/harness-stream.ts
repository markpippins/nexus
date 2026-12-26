/**
 * harness-stream.ts — stream parsing, refusal detection, and child supervision
 * for opencode, codex, and agy harness binaries.
 *
 * Ported from typescript/harness-srv/src/provider-refusal.ts and terminal.ts
 * so moleculer/nexus-broker detects provider refusals and stream errors across
 * all three CLIs and fails over cleanly to the next rung in the ladder.
 */

import { spawn, type ChildProcess } from "child_process";

// ── Provider refusal watch ───────────────────────────────────────────

/** How long a refusal may stand unanswered before it is treated as final. */
export const DEFAULT_REFUSAL_GRACE_MS = 5_000;

/** Give a child this long to exit on SIGTERM before SIGKILL. */
export const KILL_GRACE_MS = 5_000;

/** A refusal seen on the stream, waiting to see whether the run recovers. */
export interface RefusalWatch {
  /** The provider's message, as the CLI reported it. */
  message: string;
  /** When it was first seen (epoch ms). */
  firstSeenAt: number;
}

/**
 * Grace from the environment. `0` makes a refusal terminal at the next check;
 * unset, empty, or unparseable values use DEFAULT_REFUSAL_GRACE_MS.
 */
export function refusalGraceMsFromEnv(value: string | undefined): number {
  if (value === undefined || value.trim() === "") return DEFAULT_REFUSAL_GRACE_MS;
  const parsed = Number(value);
  if (!Number.isFinite(parsed) || parsed < 0) return DEFAULT_REFUSAL_GRACE_MS;
  return parsed;
}

/**
 * Record a refusal. The FIRST message and timestamp are kept so repeated
 * retries of the same 429 do not push the grace deadline out forever.
 */
export function noteRefusal(
  watch: RefusalWatch | null,
  message: string,
  now: number,
): RefusalWatch {
  if (watch) return watch;
  return { message, firstSeenAt: now };
}

/** Has the grace window elapsed with no output since the refusal? */
export function refusalIsTerminal(
  watch: RefusalWatch | null,
  now: number,
  graceMs: number,
): boolean {
  if (!watch) return false;
  return now - watch.firstSeenAt >= Math.max(0, graceMs);
}

/** Abandonment text for a refusal that never recovered. */
export function refusalAbandonMessage(
  watch: RefusalWatch,
  now: number,
  label: "opencode" | "codex" | "agy" = "opencode",
): string {
  const waited = Math.max(0, now - watch.firstSeenAt);
  return `${label} was refused by the provider after ${waited}ms without producing any output — ${watch.message}`;
}

// ── Shared stream mark vocabulary ────────────────────────────────────

/** One decision-relevant marker from a harness stream, in arrival order. */
export interface StreamMark {
  kind: "error" | "step_finish";
  /** step_finish only: stop | length | tool-calls. */
  reason?: string;
  /** error only: the human-readable message, prefixed with its source. */
  message?: string;
}

// ── opencode stream ──────────────────────────────────────────────────

/**
 * The message carried by one opencode `{"type":"error",...}` envelope, or null.
 */
export function errorMessageFromEvent(ev: any): string | null {
  if (ev?.type !== "error") return null;
  const err = ev.error ?? {};
  const data = err.data ?? err;
  const msg =
    typeof data?.message === "string"
      ? data.message
      : typeof err?.message === "string"
        ? err.message
        : null;
  if (!msg) return null;
  const status = data?.statusCode ?? err?.statusCode ?? err?.status;
  return status ? `opencode error (${status}): ${msg}` : `opencode error: ${msg}`;
}

/** Parse opencode's JSON-lines stream into decision-relevant markers. */
export function scanOpencodeStream(stdout: string): StreamMark[] {
  const marks: StreamMark[] = [];
  if (!stdout) return marks;
  for (const line of stdout.split("\n")) {
    const trimmed = line.trim();
    if (!trimmed.startsWith("{")) continue;
    let ev: any;
    try {
      ev = JSON.parse(trimmed);
    } catch {
      continue;
    }
    if (ev?.type === "error") {
      const message = errorMessageFromEvent(ev);
      if (message) marks.push({ kind: "error", message });
      continue;
    }
    if (ev?.type === "step_finish") {
      const reason = typeof ev.part?.reason === "string" ? ev.part.reason : null;
      marks.push(reason ? { kind: "step_finish", reason } : { kind: "step_finish" });
    }
  }
  return marks;
}

/** Error-envelope messages in arrival order (for stderr surfacing). */
export function errorMessagesOf(marks: StreamMark[]): string[] {
  return marks
    .filter((m) => m.kind === "error" && m.message)
    .map((m) => m.message as string);
}

// ── codex stream ─────────────────────────────────────────────────────

export interface CodexMark {
  kind: "error" | "warning" | "message" | "turn_completed";
  /** error/warning only: the human-readable message. */
  message?: string;
  /** message only: assistant text from an `agent_message` or `reasoning` item. */
  text?: string;
}

/**
 * The message carried by one codex FAILURE envelope, or null.
 *
 * Only top-level `error` and `turn.failed` count. `item.completed` with
 * `item.type === "error"` carries advisory config warnings and must NEVER be
 * treated as a refusal.
 */
export function codexRefusalMessage(ev: any): string | null {
  if (!ev || typeof ev !== "object") return null;
  if (ev.type === "turn.failed") {
    const msg = ev.error?.message ?? ev.message;
    return typeof msg === "string" && msg.trim() ? msg.trim() : null;
  }
  if (ev.type === "error") {
    const msg = typeof ev.message === "string" ? ev.message : ev.error?.message;
    return typeof msg === "string" && msg.trim() ? msg.trim() : null;
  }
  return null;
}

/** An `item.completed` / `item.started` advisory (e.g. ignored config keys), or null. */
export function codexWarningMessage(ev: any): string | null {
  if (ev?.type !== "item.completed" && ev?.type !== "item.started") return null;
  const item = ev.item ?? {};
  if (item.type !== "error") return null;
  return typeof item.message === "string" && item.message.trim()
    ? item.message.trim()
    : null;
}

/** Parse codex's `--json` JSON-lines stream into marks. */
export function scanCodexStream(stdout: string): CodexMark[] {
  const marks: CodexMark[] = [];
  if (!stdout) return marks;
  for (const line of stdout.split("\n")) {
    const trimmed = line.trim();
    if (!trimmed.startsWith("{")) continue;
    let ev: any;
    try {
      ev = JSON.parse(trimmed);
    } catch {
      continue;
    }
    if (ev?.type === "turn.completed") {
      marks.push({ kind: "turn_completed" });
      continue;
    }
    const message = codexRefusalMessage(ev);
    if (message) {
      marks.push({ kind: "error", message: `codex error: ${message}` });
      continue;
    }
    const warning = codexWarningMessage(ev);
    if (warning) {
      marks.push({ kind: "warning", message: warning });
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
        marks.push({ kind: "message", text });
      }
    }
  }
  return marks;
}

/** Error-envelope messages in arrival order with exact repeats collapsed. */
export function codexErrorMessages(marks: CodexMark[]): string[] {
  const out: string[] = [];
  for (const m of marks) {
    if (m.kind !== "error" || !m.message) continue;
    if (!out.includes(m.message)) out.push(m.message);
  }
  return out;
}

/** The assistant's last non-empty message, or "" when it never spoke. */
export function codexFinalText(marks: CodexMark[]): string {
  for (let i = marks.length - 1; i >= 0; i--) {
    const m = marks[i];
    if (m.kind === "message" && m.text) return m.text;
  }
  return "";
}

/** Did codex report the turn complete? */
export function codexTurnCompleted(marks: CodexMark[]): boolean {
  for (let i = marks.length - 1; i >= 0; i--) {
    if (marks[i].kind === "turn_completed") return true;
  }
  return false;
}

/** Project codex marks onto the shared terminal vocabulary. */
export function codexMarksToStreamMarks(marks: CodexMark[]): StreamMark[] {
  const out: StreamMark[] = [];
  for (const m of marks) {
    if (m.kind === "error" && m.message) out.push({ kind: "error", message: m.message });
    else if (m.kind === "turn_completed") out.push({ kind: "step_finish", reason: "stop" });
  }
  return out;
}

// ── agy stream ───────────────────────────────────────────────────────

export interface AgyMark {
  kind: "delta" | "result" | "error";
  /** delta only: one incremental assistant-text fragment. */
  text?: string;
  /** result only: the full response on SUCCESS, or "" when it never spoke. */
  response?: string;
  /** error only: the human-readable message, prefixed with its source. */
  message?: string;
}

/**
 * The message carried by an agy `result` envelope with `status === "ERROR"`,
 * or null for non-error events.
 */
export function agyRefusalMessage(ev: any): string | null {
  if (!ev || typeof ev !== "object") return null;
  if (ev.event !== "result") return null;
  const r = ev.result ?? {};
  if (r.status !== "ERROR") return null;
  const msg = typeof r.error === "string" ? r.error.trim() : "";
  return msg || "run failed";
}

/** Parse agy's `--output-format stream-json` JSON-lines stream into marks. */
export function scanAgyStream(stdout: string): AgyMark[] {
  const marks: AgyMark[] = [];
  if (!stdout) return marks;
  for (const line of stdout.split("\n")) {
    const trimmed = line.trim();
    if (!trimmed.startsWith("{")) continue;
    let ev: any;
    try {
      ev = JSON.parse(trimmed);
    } catch {
      continue;
    }
    if (ev?.event === "result") {
      const r = ev.result ?? {};
      if (r.status === "SUCCESS") {
        marks.push({
          kind: "result",
          response: typeof r.response === "string" ? r.response : "",
        });
      } else if (r.status === "ERROR") {
        const msg = typeof r.error === "string" ? r.error.trim() : "";
        marks.push({ kind: "error", message: `agy error: ${msg || "run failed"}` });
      }
      continue;
    }
    if (ev?.event === "step_update") {
      const su = ev.step_update ?? {};
      if (
        su.step_type === "agent_response" &&
        typeof su.text_delta === "string" &&
        su.text_delta
      ) {
        marks.push({ kind: "delta", text: su.text_delta });
      }
    }
  }
  return marks;
}

/** Error messages in arrival order with exact repeats collapsed. */
export function agyErrorMessages(marks: AgyMark[]): string[] {
  const out: string[] = [];
  for (const m of marks) {
    if (m.kind !== "error" || !m.message) continue;
    if (!out.includes(m.message)) out.push(m.message);
  }
  return out;
}

/** The assistant's full response from the SUCCESS result, or "". */
export function agyFinalText(marks: AgyMark[]): string {
  for (let i = marks.length - 1; i >= 0; i--) {
    const m = marks[i];
    if (m.kind === "result" && m.response) return m.response;
  }
  return "";
}

/** Did agy report SUCCESS? */
export function agyTurnCompleted(marks: AgyMark[]): boolean {
  for (let i = marks.length - 1; i >= 0; i--) {
    if (marks[i].kind === "result") return true;
  }
  return false;
}

/** Project agy marks onto the shared terminal vocabulary. */
export function agyMarksToStreamMarks(marks: AgyMark[]): StreamMark[] {
  const out: StreamMark[] = [];
  for (const m of marks) {
    if (m.kind === "error" && m.message) out.push({ kind: "error", message: m.message });
    else if (m.kind === "result") out.push({ kind: "step_finish", reason: "stop" });
  }
  return out;
}

// ── Shared multi-CLI stream inspection ───────────────────────────────

/** Which CLI wrote this stream. Defaults to opencode. */
export function detectHarness(stdout: string): "opencode" | "codex" | "agy" {
  if (!stdout) return "opencode";
  for (const line of stdout.split("\n")) {
    const trimmed = line.trim();
    if (!trimmed.startsWith("{")) continue;
    let ev: any;
    try {
      ev = JSON.parse(trimmed);
    } catch {
      continue;
    }
    if (
      ev?.type === "thread.started" ||
      ev?.type === "turn.started" ||
      ev?.type === "turn.completed" ||
      ev?.type === "turn.failed"
    ) {
      return "codex";
    }
    if (ev?.event === "init" || ev?.event === "step_update" || ev?.event === "result") {
      return "agy";
    }
    if (ev?.type === "step_finish" || ev?.type === "text" || ev?.type === "reasoning") {
      return "opencode";
    }
  }
  return "opencode";
}

/** Read a harness child's stream whichever CLI produced it. */
export function scanHarnessStream(stdout: string): StreamMark[] {
  const marks: StreamMark[] = [];
  if (!stdout) return marks;
  for (const line of stdout.split("\n")) {
    const trimmed = line.trim();
    if (!trimmed.startsWith("{")) continue;
    let ev: any;
    try {
      ev = JSON.parse(trimmed);
    } catch {
      continue;
    }
    if (ev?.type === "turn.completed") {
      marks.push({ kind: "step_finish", reason: "stop" });
      continue;
    }
    if (ev?.type === "turn.failed") {
      const msg = codexRefusalMessage(ev);
      if (msg) marks.push({ kind: "error", message: `codex error: ${msg}` });
      continue;
    }
    if (ev?.type === "error") {
      const opencodeMsg = errorMessageFromEvent(ev);
      if (opencodeMsg && ev?.error) {
        marks.push({ kind: "error", message: opencodeMsg });
        continue;
      }
      const codexMsg = codexRefusalMessage(ev);
      if (codexMsg) marks.push({ kind: "error", message: `codex error: ${codexMsg}` });
      continue;
    }
    if (ev?.type === "step_finish") {
      const reason = typeof ev.part?.reason === "string" ? ev.part.reason : null;
      marks.push(reason ? { kind: "step_finish", reason } : { kind: "step_finish" });
      continue;
    }
    if (ev?.event === "result") {
      const r = ev.result ?? {};
      if (r.status === "SUCCESS") {
        marks.push({ kind: "step_finish", reason: "stop" });
      } else if (r.status === "ERROR") {
        const msg =
          typeof r.error === "string" && r.error.trim() ? r.error.trim() : "run failed";
        marks.push({ kind: "error", message: `agy error: ${msg}` });
      }
    }
  }
  return marks;
}

/**
 * True when the stream's final terminal mark is an error envelope (the
 * "run's LAST word decides" doctrine). A CLI that exits 0 after emitting an
 * error envelope still failed and must trigger failover to the next rung.
 */
export function streamEndedInError(marks: StreamMark[]): StreamMark | null {
  if (marks.length === 0) return null;
  const last = marks[marks.length - 1];
  return last.kind === "error" ? last : null;
}

// ── Supervised child execution ───────────────────────────────────────

function terminateChild(child: ChildProcess): void {
  try {
    child.kill("SIGTERM");
  } catch {
    /* already dead */
  }
  const killTimer = setTimeout(() => {
    try {
      child.kill("SIGKILL");
    } catch {
      /* already dead */
    }
  }, KILL_GRACE_MS);
  killTimer.unref();
}

export interface RunHarnessChildParams {
  bin: string;
  args: string[];
  workDir: string;
  env: NodeJS.ProcessEnv;
  /** When set, prompt is piped on stdin and stdin is immediately closed. */
  stdinContent?: string;
  timeoutMs: number;
  refusalGraceMs?: number;
  /** Interval for checking refusal grace expiry (default 250ms). */
  refusalPollMs?: number;
  label: "opencode" | "codex" | "agy";
  onPid?: (pid: number | undefined) => void;
  /**
   * Inspect each parsed JSON stdout envelope live. Call `markOutput()` when
   * real assistant output arrives (cancels a pending refusal watch), or
   * `markRefusal(msg)` when a provider refusal envelope arrives.
   */
  onJsonLine?: (
    ev: any,
    controls: { markOutput: () => void; markRefusal: (message: string) => void },
  ) => void;
  /** Extract deduped error messages from full stdout at close. */
  streamErrors: (stdout: string) => string[];
  /** Project full stdout into terminal marks so exit-0 error envelopes fail over. */
  streamTerminalMarks: (stdout: string) => StreamMark[];
}

export interface RunHarnessChildResult {
  exitCode: number;
  stdout: string;
  stderr: string;
  refused: boolean;
  timedOut: boolean;
}

/**
 * Spawn and supervise one harness CLI child (`opencode`, `codex`, or `agy`).
 *
 * Handles:
 * - stdin delivery + EOF close (codex) vs ignored stdin (agy/opencode)
 * - live JSONL refusal watching with grace window
 * - timeout termination (exit 124)
 * - close-time stream error surfacing and exit-0 error promotion (exit 1)
 */
export function runHarnessChild({
  bin,
  args,
  workDir,
  env,
  stdinContent,
  timeoutMs,
  refusalGraceMs = refusalGraceMsFromEnv(process.env.REFUSAL_GRACE_MS),
  refusalPollMs = 250,
  label,
  onPid,
  onJsonLine,
  streamErrors,
  streamTerminalMarks,
}: RunHarnessChildParams): Promise<RunHarnessChildResult> {
  return new Promise((resolve) => {
    const useStdin = stdinContent !== undefined;
    const child = spawn(bin, args, {
      cwd: workDir,
      env,
      stdio: [useStdin ? "pipe" : "ignore", "pipe", "pipe"],
    });
    onPid?.(child.pid);

    if (useStdin && child.stdin) {
      child.stdin.on("error", () => {
        /* EPIPE when child exits early is normal */
      });
      child.stdin.write(stdinContent);
      child.stdin.end();
    }

    let stdout = "";
    let stderr = "";
    let lineBuf = "";
    let timedOut = false;
    let refusedAbandon = false;
    let outputSeen = false;
    let refusal: RefusalWatch | null = null;
    let settled = false;

    const controls = {
      markOutput: () => {
        outputSeen = true;
        refusal = null;
      },
      markRefusal: (message: string) => {
        if (!outputSeen) {
          refusal = noteRefusal(refusal, message, Date.now());
        }
      },
    };

    const parseLines = () => {
      if (!onJsonLine) return;
      const lines = lineBuf.split("\n");
      lineBuf = lines.pop() ?? "";
      for (const line of lines) {
        const trimmed = line.trim();
        if (!trimmed.startsWith("{")) continue;
        try {
          const ev = JSON.parse(trimmed);
          onJsonLine(ev, controls);
        } catch {
          /* non-JSON line */
        }
      }
    };

    const timeoutTimer = setTimeout(() => {
      if (settled || refusedAbandon) return;
      timedOut = true;
      terminateChild(child);
    }, timeoutMs);

    const refusalTimer = onJsonLine
      ? setInterval(() => {
          if (settled || timedOut || refusedAbandon || outputSeen) return;
          if (refusalIsTerminal(refusal, Date.now(), refusalGraceMs)) {
            refusedAbandon = true;
            terminateChild(child);
          }
        }, Math.max(25, refusalPollMs))
      : null;

    const cleanup = () => {
      clearTimeout(timeoutTimer);
      if (refusalTimer) clearInterval(refusalTimer);
    };

    child.stdout?.on("data", (d: Buffer) => {
      const chunk = d.toString();
      stdout += chunk;
      if (onJsonLine) {
        lineBuf += chunk;
        parseLines();
      }
    });

    child.stderr?.on("data", (d: Buffer) => {
      stderr += d.toString();
    });

    child.on("close", (code) => {
      if (settled) return;
      settled = true;
      cleanup();

      let exitCode = code ?? 1;
      let stderrOut = stderr;

      if (refusedAbandon && refusal) {
        exitCode = 1;
        stderrOut = refusalAbandonMessage(refusal, Date.now(), label);
      } else if (timedOut) {
        exitCode = 124;
        stderrOut = stderrOut
          ? `${stderrOut}\n[${label} timeout after ${timeoutMs}ms]`
          : `[${label} timeout after ${timeoutMs}ms]`;
      } else if (code === null) {
        exitCode = 137;
      }

      const errors = streamErrors(stdout);
      if (errors.length > 0) {
        const missing = errors.filter((e) => !stderrOut.includes(e));
        if (missing.length > 0) {
          const errText = missing.join("\n");
          stderrOut = stderrOut ? `${stderrOut}\n${errText}` : errText;
        }
      }

      // A CLI that exits 0 whose last stream word is an error still failed and
      // must fail over to the next rung in the ladder.
      if (exitCode === 0) {
        const terminalErr = streamEndedInError(streamTerminalMarks(stdout));
        if (terminalErr) {
          exitCode = 1;
          if (terminalErr.message && !stderrOut.includes(terminalErr.message)) {
            stderrOut = stderrOut
              ? `${stderrOut}\n${terminalErr.message}`
              : terminalErr.message;
          }
        }
      }

      resolve({
        exitCode,
        stdout,
        stderr: stderrOut,
        refused: refusedAbandon,
        timedOut,
      });
    });

    child.on("error", (err) => {
      if (settled) return;
      settled = true;
      cleanup();
      resolve({
        exitCode: 1,
        stdout,
        stderr: err.message,
        refused: false,
        timedOut: false,
      });
    });
  });
}
