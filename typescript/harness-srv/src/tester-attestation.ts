/**
 * tester-attestation.ts — a tester run files its own attestation record.
 *
 * Measured 2026-12-13 (PR #1211): the tester job verified the PR and printed
 * "Verdict: APPROVED", but nothing wrote it to nebula. The merge gate looks
 * for a tester attestation ROW, so a second tester run had to be started just
 * to run `post-agent-record.py` with the right tags. The verification was
 * done twice and the record was still written by a separate process — the
 * exact hand-off this module removes.
 *
 * The harness files the record at the end of the run, and it reads the facts
 * from GitHub itself rather than from the run's prose:
 *
 *   - PR number  — from the checkout's branch (`gh pr list --head <branch>`),
 *                  not from the prompt: the branch is what the run actually
 *                  verified. A prompt that names a DIFFERENT PR is refused,
 *                  so a record can never bind to the wrong PR.
 *   - verdict    — from the run's own output; the LAST declaration wins, so a
 *                  body that quotes an earlier verdict and then states its own
 *                  is read the way a human reads it (same rule as merge_pr.py)
 *   - run head   — the checkout's `git rev-parse HEAD` at run start, recorded
 *                  before the model is spawned. The head `gh pr view <n>
 *                  --json headRefOid` reports at filing time must still be
 *                  that commit: a push during the run means the verdict is
 *                  about code the run never saw, so nothing is filed.
 *   - rollup     — every check completed and passing, or nothing is filed
 *   - CI run id  — `gh run list --commit <head>`, preferring the test suite
 *
 * A run that prints no readable verdict, names no PR, was never pinned to a
 * checkout commit, or ends at a head that moved or whose rollup is not green
 * files NOTHING immediately. On a pending rollup the completion event retains
 * a bound verdict for the retry worker. A record is evidence the gate reads; a
 * guessed one would merge on fiction, which is the failure the gate exists to
 * stop. Failures are returned, never thrown, so a filing problem cannot turn
 * a good verification into a failed job.
 *
 * Duplicate rows for one (pr, head) are retired by nebula-srv at write time
 * (typescript/nebula-srv/src/attestation-idempotency.ts), so retries need no
 * de-duplication here.
 */

import { execFile } from "child_process";
import { promisify } from "util";

/** Only an assistant answer is a verdict. Ignore tool output and echoed prompts. */
function answerText(event: any): string | undefined {
  if (event?.type === "text") return event.part?.text;
  if (event?.type === "item.completed" && event.item?.type === "agent_message") {
    return event.item.text ?? event.text;
  }
  if (event?.event === "result" && event.result?.status === "SUCCESS") return event.result.response;
  return undefined;
}

export function testerAnswer(stdout: string): string {
  let answer = "";
  let structured = false;
  for (const line of stdout.split("\n")) {
    try {
      const event = JSON.parse(line);
      structured = true;
      const text = answerText(event);
      if (typeof text === "string" && text.trim()) answer = text;
    } catch { /* Ignore non-protocol diagnostics. */ }
  }
  // Ollama emits its response as plain text. Never treat raw CLI envelopes
  // as a verdict, even if none of them contained an assistant message.
  return structured ? answer : stdout;
}

const execFileAsync = promisify(execFile) as unknown as (
  file: string,
  args: string[],
  options: Record<string, unknown>
) => Promise<{ stdout: string; stderr: string }>;

/** The verdict words the merge gate can read (bin/merge_pr.py). */
const REJECTING_VERDICTS = new Set([
  "rejected", "reject", "blocked", "failed", "fail",
  "change requested", "changes requested",
]);
const APPROVING_VERDICTS = new Set([
  "approved", "approve", "passed", "pass", "accepted", "accept",
]);
const HOLD_VERDICTS = new Set(["hold", "on hold"]);

export type AttestationVerdict = "approved" | "rejected" | "hold";

// Label-anchored, like the gate: only an explicit `verdict: <word>` counts, so
// prose such as "no verdict needed" or a field named `verdictCount` is not
// mistaken for a judgement.
//
// The lead-in is an escape pair, the start of the text, or a non-word
// character — not a bare \b. The run's stream is JSON, so a label at the start
// of a line sits right after the two characters `\` and `n`; the `n` is a word
// character, and a leading \b does not match there (measured 2026-12-13: job
// 7bff454e printed "Verdict: APPROVED" and filed nothing).
//
// No `\s*` between the lead-in and `verdict`: the non-word alternative already
// consumes the space, and a class that matches whitespace next to a `\s*` is a
// super-linear pattern (typescript:S5852), which the quality gate refuses.
// Look ahead for the value without consuming it. In "verdict:\nVerdict: HOLD"
// the apparent first value is itself the label for the actual decision.
const VERDICT_LABEL_RE =
  /(?:\\[nrt]|^|[^A-Za-z0-9_])verdict\b[\s*_`]*[:=\-–—]{1,2}(?=[\s_*`]*([A-Za-z][A-Za-z_-]{1,40}(?:\s+requested)?))/gi;

/**
 * The last verdict the run DECLARED, normalized, or null.
 *
 * A recognized declaration outranks an unrecognized one for the same reason as
 * the gate: prose can put the label in front of any word ("verdict:
 * classifyLadder") and must not shadow the row's own "Verdict: approved".
 */
export function extractVerdict(text: string | null | undefined): AttestationVerdict | null {
  if (!text) return null;
  let lastRecognized: string | null = null;
  let lastAny: string | null = null;
  for (const match of String(text).matchAll(VERDICT_LABEL_RE)) {
    const token = match[1].trim().toLowerCase().replace(/\s+/g, " ");
    lastAny = token;
    if (
      REJECTING_VERDICTS.has(token) ||
      APPROVING_VERDICTS.has(token) ||
      HOLD_VERDICTS.has(token)
    ) {
      lastRecognized = token;
    }
  }
  const chosen = lastRecognized ?? lastAny;
  if (chosen === null) return null;
  if (APPROVING_VERDICTS.has(chosen)) return "approved";
  if (REJECTING_VERDICTS.has(chosen)) return "rejected";
  if (HOLD_VERDICTS.has(chosen)) return "hold";
  return null;
}

// PR references a verification prompt actually carries. `pr:`/`gate:` are the
// tag spellings; the rest are how a person writes it.
const PR_PATTERNS = [
  /\bpull request\s*#(\d{1,6})\b/i,
  /\bPR\s*#(\d{1,6})\b/i,
  /\bpull\/(\d{1,6})\b/i,
  /\b(?:gate|pr):(\d{1,6})\b/i,
  /(?:^|\s)#(\d{1,6})\b/,
];

/** `git <args>` in a directory. Injected so tests need no git. */
export type GitRunner = (args: string[], cwd: string) => Promise<string>;

const defaultGitRunner: GitRunner = async (args, cwd) => {
  const { stdout } = await execFileAsync("git", args, {
    cwd,
    timeout: 15_000,
    maxBuffer: 1024 * 1024,
  });
  return stdout;
};

/**
 * The branch the checkout is on, or null when HEAD is detached.
 *
 * A detached head names no branch, so no PR can be bound from it; the run
 * stays unattested rather than guessing from the prompt.
 */
export async function readCheckoutBranch(
  cwd: string,
  git: GitRunner = defaultGitRunner
): Promise<string | null> {
  try {
    const branch = String(await git(["rev-parse", "--abbrev-ref", "HEAD"], cwd)).trim();
    return branch && branch !== "HEAD" ? branch : null;
  } catch {
    return null;
  }
}

/**
 * The commit the checkout holds, as a lowercase sha, or null.
 *
 * Called when the run starts, before the model is spawned: this is the commit
 * the run's verdict is about. Reading it only at filing time would let a push
 * during the run bind the verdict to code the run never saw.
 */
export async function readCheckoutHead(
  cwd: string,
  git: GitRunner = defaultGitRunner
): Promise<string | null> {
  try {
    const head = String(await git(["rev-parse", "HEAD"], cwd)).trim().toLowerCase();
    return /^[0-9a-f]{7,40}$/.test(head) ? head : null;
  } catch {
    return null;
  }
}

/**
 * The one open PR whose head is `branch`, read from GitHub, or null.
 *
 * Throws when the branch has more than one open PR (possible with several
 * base branches): picking one would be a guess about what was verified.
 */
export async function resolveBranchPr(
  branch: string,
  cwd: string,
  gh: GhRunner = defaultGhRunner
): Promise<number | null> {
  const rows = JSON.parse(
    await gh(
      ["pr", "list", "--head", branch, "--state", "open", "--limit", "20", "--json", "number,headRefName"],
      cwd
    )
  ) as Array<{ number?: number; headRefName?: string }>;
  const numbers = [
    ...new Set(
      (Array.isArray(rows) ? rows : [])
        .filter((row) => String(row?.headRefName ?? "") === branch && Number.isInteger(row?.number))
        .map((row) => Number(row.number))
    ),
  ];
  if (numbers.length === 0) return null;
  if (numbers.length > 1) {
    throw new Error(`branch ${branch} has ${numbers.length} open PRs (#${numbers.join(", #")})`);
  }
  return numbers[0];
}

/** The first PR number the text names, or null. */
export function extractPrNumber(text: string | null | undefined): number | null {
  if (!text) return null;
  for (const pattern of PR_PATTERNS) {
    const match = pattern.exec(String(text));
    if (match) return parseInt(match[1], 10);
  }
  return null;
}

/** Facts read from GitHub for one head: the gate verifies each of them. */
export interface CiEvidence {
  head: string;
  checkCount: number;
  runId: string;
  runName: string;
}

/** `gh <args>` in a directory, returning stdout. Injected so tests need no git. */
export type GhRunner = (args: string[], cwd: string) => Promise<string>;

const defaultGhRunner: GhRunner = async (args, cwd) => {
  const { stdout } = await execFileAsync("gh", args, {
    cwd,
    timeout: 30_000,
    maxBuffer: 4 * 1024 * 1024,
  });
  return stdout;
};

function rollupEntryPassed(entry: any): boolean {
  // CheckRun carries status/conclusion; a StatusContext carries state. The
  // gate accepts SUCCESS/SKIPPED/NEUTRAL conclusions, so a path-filtered job
  // that reported `skipping` is not a reason to withhold the record.
  if (entry && typeof entry.status === "string") {
    return (
      entry.status === "COMPLETED" &&
      ["SUCCESS", "SKIPPED", "NEUTRAL"].includes(String(entry.conclusion).toUpperCase())
    );
  }
  return String(entry?.state ?? "").toUpperCase() === "SUCCESS";
}

/**
 * Head, rollup size and a successful workflow run id for the PR head — or
 * null when the head cannot be read or the rollup is not fully green.
 *
 * A pending rollup returns null on purpose: "the checks finished and passed"
 * is one of the claims the record makes, and filing it early would make that
 * claim false at the moment it was written.
 */
export async function gatherCiEvidence(
  pr: number,
  cwd: string,
  gh: GhRunner = defaultGhRunner
): Promise<CiEvidence | null> {
  return successfulRun(await readPr(pr, cwd, gh), cwd, gh);
}

interface PrView {
  headRefOid?: string;
  headRefName?: string;
  statusCheckRollup?: any[];
  url?: string;
  state?: string;
}

async function readPr(pr: number, cwd: string, gh: GhRunner): Promise<PrView> {
  return JSON.parse(await gh([
    "pr", "view", String(pr), "--json", "url,state,headRefName,headRefOid,statusCheckRollup",
  ], cwd));
}

async function successfulRun(view: PrView, cwd: string, gh: GhRunner): Promise<CiEvidence | null> {
  const head = String(view?.headRefOid ?? "").trim().toLowerCase();
  const rollup = Array.isArray(view?.statusCheckRollup) ? view.statusCheckRollup : [];
  if (!/^[0-9a-f]{7,40}$/.test(head) || rollup.length === 0) return null;
  if (!rollup.every(rollupEntryPassed)) return null;

  const runs = JSON.parse(
    await gh(
      [
        "run", "list", "--commit", head, "--limit", "50",
        "--json", "databaseId,name,status,conclusion",
      ],
      cwd
    )
  ) as Array<{ databaseId?: number; name?: string; status?: string; conclusion?: string }>;
  const successes = (Array.isArray(runs) ? runs : []).filter(
    (run) => run.status === "completed" && run.conclusion === "success" && run.databaseId
  );
  if (successes.length === 0) return null;
  // Prefer the run that actually runs tests; a lint or docs run proves less.
  // `\btests?\b` and not `/test/i`: the loose form matched the name of an
  // unrelated workflow that merely contains the word "tester" (drill against
  // PR #1211 on 2026-12-13 picked "… (tester) via Corrected Template").
  const run =
    successes.find((candidate) => /\btests?\b/i.test(String(candidate.name ?? ""))) ??
    successes[0];
  return {
    head,
    checkCount: rollup.length,
    runId: String(run.databaseId),
    runName: String(run.name ?? "workflow"),
  };
}

/** The agent-record payload the gate reads. Shape mirrors post-agent-record.py. */
export interface AttestationRecord {
  recordType: string;
  role: string;
  title: string;
  content: string;
  tags: string[];
  level: number;
  visibilityScope: string;
  model: string | null;
  harnessJobId: string;
}

const VERDICT_WORD: Record<AttestationVerdict, string> = {
  approved: "APPROVED",
  rejected: "REJECTED",
  hold: "HOLD",
};

/**
 * Build the record from verified facts.
 *
 * The body states, once, the four things merge_pr.py checks: the policy line,
 * the verdict, the `head SHA` token, the rollup count ("N checks") and a
 * "CI run <id>" line. The count must be the ONLY `<number> checks` phrase in
 * the text — the gate reads the first one it finds.
 */
export function buildAttestation(
  evidence: CiEvidence,
  verdict: AttestationVerdict,
  pr: number,
  jobId: string,
  model: string | null
): AttestationRecord {
  const short = evidence.head.slice(0, 8);
  return {
    recordType: "assessment",
    role: "tester",
    level: 1,
    visibilityScope: "all",
    model,
    harnessJobId: jobId,
    // The FULL head in the title, not the 8-char short form: the gate's
    // `head <sha>` reader takes the first token it finds, so a short form here
    // would be the one it quotes when a cited run disagrees.
    title: `Tester attestation PR #${pr} (head ${evidence.head}): ${VERDICT_WORD[verdict]}`,
    tags: [
      "type:approval",
      "status:done",
      `gate:${pr}`,
      `pr:${pr}`,
      `head:${short}`,
      "policy:attestation/v2",
    ],
    content: [
      "policy: attestation/v2",
      `verdict: ${verdict}`,
      `head SHA ${evidence.head}`,
      `Rollup at ${short}: ${evidence.checkCount} checks, all completed.`,
      `CI run ${evidence.runId} — ${evidence.runName}, conclusion success at this head.`,
      "",
      `Filed by harness-srv job ${jobId} from the verdict this tester run printed. ` +
        "The head, rollup and CI run were read from GitHub by the harness, not taken from the run's text.",
    ].join("\n"),
  };
}

export type PostRecord = (
  nebulaUrl: string,
  body: AttestationRecord
) => Promise<{ id?: string }>;

// Strip trailing slashes by slicing, not with /\/+$/: Sonar flags that regex
// as super-linear (typescript:S5852) and the gate fails on an unreviewed
// hotspot, so a bounded loop is both the simpler and the passing form.
function apiBase(nebulaUrl: string): string {
  let base = nebulaUrl;
  while (base.endsWith("/")) base = base.slice(0, -1);
  return base;
}

const defaultPostRecord: PostRecord = async (nebulaUrl, body) => {
  const response = await fetch(`${apiBase(nebulaUrl)}/api/agent-records`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(20_000),
  });
  if (!response.ok) {
    const text = await response.text().catch(() => "");
    throw new Error(`POST /api/agent-records failed: HTTP ${response.status} ${text.slice(0, 300)}`);
  }
  return (await response.json()) as { id?: string };
};

export interface FileAttestationParams {
  role: string;
  /** The caller's prompt: checked against the branch's PR, never trusted. */
  prompt: string;
  /** The run's output: where the verdict comes from. */
  output: string;
  /** `git rev-parse HEAD` taken when the run started, before the spawn. */
  verifiedHead?: string | null;
  /** Directory the run used; `gh` runs here. */
  cwd: string;
  jobId: string;
  nebulaUrl: string;
  model?: string | null;
  gh?: GhRunner;
  git?: GitRunner;
  post?: PostRecord;
}

/** Minimal replay evidence. No prompt, raw stream, worktree or user command. */
export interface PendingAttestation {
  jobId: string;
  pr: number;
  repository: string;
  branch: string;
  head: string;
  verdict: AttestationVerdict;
}

export type FileAttestationResult =
  | { filed: true; recordId: string; pr: number; head: string; verdict: AttestationVerdict }
  | { filed: false; reason: string; pending?: PendingAttestation };

/**
 * File the tester run's attestation, or explain why nothing was filed.
 *
 * Never throws: the caller logs the result and the job keeps its own verdict.
 */
export async function fileTesterAttestation(
  params: FileAttestationParams
): Promise<FileAttestationResult> {
  if (String(params.role ?? "").toLowerCase() !== "tester") {
    return { filed: false, reason: "role is not tester" };
  }
  const verdict = extractVerdict(params.output);
  if (verdict === null) {
    return { filed: false, reason: "the run printed no readable verdict" };
  }

  // The PR comes from the checkout, because the checkout is what the run
  // verified. The prompt only gets a veto: if it names another PR, the run is
  // not evidence for either one, so nothing is filed.
  const branch = await readCheckoutBranch(params.cwd, params.git ?? defaultGitRunner);
  if (branch === null) {
    return {
      filed: false,
      reason: "the checkout is not on a branch (detached HEAD), so no PR can be bound",
    };
  }
  let pr: number | null;
  try {
    pr = await resolveBranchPr(branch, params.cwd, params.gh ?? defaultGhRunner);
  } catch (error: any) {
    return {
      filed: false,
      reason: `cannot resolve the PR of branch ${branch}: ${error?.message ?? error}`,
    };
  }
  if (pr === null) {
    return { filed: false, reason: `branch ${branch} has no open PR` };
  }
  const namedPr = extractPrNumber(params.prompt);
  if (namedPr !== null && namedPr !== pr) {
    return {
      filed: false,
      reason:
        `refusing to file: the prompt names PR #${namedPr} but the checkout is on ` +
        `branch ${branch}, which is PR #${pr}`,
    };
  }

  const pinned = String(params.verifiedHead ?? "").trim().toLowerCase();
  if (!/^[0-9a-f]{40}$/.test(pinned)) {
    return { filed: false, reason: "the full checkout head was not recorded when the run started" };
  }
  const gh = params.gh ?? defaultGhRunner;
  try {
    const view = await readPr(pr, params.cwd, gh);
    const repository = /^https:\/\/github\.com\/([\w.-]+\/[\w.-]+)\/pull\/(\d+)$/.exec(view.url ?? "");
    if (!repository || Number(repository[2]) !== pr) {
      return { filed: false, reason: "missing or inconsistent PR repository" };
    }
    return await checkAndFile({
      jobId: params.jobId, pr, repository: repository[1], branch, head: pinned, verdict,
    }, view, { ...params, gh });
  } catch (error: any) {
    return { filed: false, reason: `CI evidence lookup failed: ${error?.message ?? error}` };
  }
}

interface FilingContext {
  cwd: string;
  gh: GhRunner;
  model?: string | null;
  nebulaUrl: string;
  post?: PostRecord;
}

/** A stale binding or a red rollup retires the retry. A transport error can wait. */
async function checkAndFile(
  ticket: PendingAttestation, view: PrView, context: FilingContext,
): Promise<FileAttestationResult> {
  const { pr, repository, branch, head, verdict, jobId } = ticket;
  if (view.state !== "OPEN" || view.headRefName !== branch ||
      view.url !== `https://github.com/${repository}/pull/${pr}`) {
    return { filed: false, reason: "PR closed or repository/branch binding changed" };
  }
  if (head !== view.headRefOid) {
    return { filed: false, reason: `PR #${pr} head moved from ${head} to ${view.headRefOid}` };
  }
  const evidence = await successfulRun(view, context.cwd, context.gh);
  if (!evidence) {
    const checks = view.statusCheckRollup;
    const waiting = Array.isArray(checks) &&
      checks.every(entry => rollupEntryPassed(entry) ||
        ["PENDING", "QUEUED", "WAITING", "REQUESTED", "IN_PROGRESS"].includes(entry?.status ?? entry?.state));
    return {
      filed: false, reason: `no green rollup and successful run at the head of PR #${pr} (nothing filed)`,
      ...(waiting ? { pending: ticket } : {}),
    };
  }
  const record = buildAttestation(evidence, verdict, pr, jobId, context.model ?? null);
  try {
    const response = await (context.post ?? defaultPostRecord)(context.nebulaUrl, record);
    return { filed: true, recordId: String(response?.id ?? ""), pr, head, verdict };
  } catch (error: any) {
    return { filed: false, reason: `record post failed: ${error?.message ?? error}`, pending: ticket };
  }
}

/** Recover using only the bound repository. The original checkout may have gone. */
export async function retryTesterAttestation(
  ticket: PendingAttestation, jobId: string, context: Omit<FilingContext, "cwd" | "gh"> & { gh?: GhRunner },
): Promise<FileAttestationResult> {
  if (!ticket || ticket.jobId !== jobId || !Number.isSafeInteger(ticket.pr) || ticket.pr < 1 ||
      !/^[\w.-]+\/[\w.-]+$/.test(ticket.repository) || !ticket.branch ||
      !/^[a-f0-9]{40}$/.test(ticket.head) || !Object.hasOwn(VERDICT_WORD, ticket.verdict)) {
    return { filed: false, reason: "invalid pending Tester evidence" };
  }
  const gh: GhRunner = (args, cwd) =>
    (context.gh ?? defaultGhRunner)([...args, "--repo", ticket.repository], cwd);
  const cwd = process.cwd();
  return checkAndFile(ticket, await readPr(ticket.pr, cwd, gh), { ...context, cwd, gh });
}

/**
 * The completion event doubles as the outbox. Only a real terminal Tester
 * job with its matching start and completion can authorize a retry. Select
 * the latest verdict before excluding settled work, so an older approval
 * cannot reappear after a newer hold. A record already committed by Nebula
 * also closes the item if our process died between POST and acknowledgement.
 */
export const PENDING_TESTER_SQL = `
WITH eligible AS (
  SELECT j.job_id, COALESCE(j.model_used, j.model) AS model, j.finished_at,
         e.event_id, e.payload #> '{attestation,pending}' AS ticket
  FROM nebula.harness_jobs j
  JOIN cascade.events e ON e.aggregate_type = 'harness_job' AND e.aggregate_id = j.job_id
  JOIN cascade.events s ON s.event_id = e.causation_id AND s.aggregate_id = j.job_id
  WHERE j.role = 'tester' AND j.state = 'completed' AND j.exit_code = 0
    AND j.finished_at >= now() - interval '24 hours'
    AND s.event_type = 'harness.started' AND s.actor_id = 'harness-srv'
    AND s.aggregate_type = 'harness_job' AND s.payload->>'role' = 'tester'
    AND s.source = e.source AND e.source LIKE 'harness-srv.run-direct.%'
    AND e.event_type = 'harness.completed' AND e.actor_id = 'harness-srv'
    AND e.payload @> '{"role":"tester","exit_code":0,"state":"completed","attestation":{"filed":false}}'
    AND e.payload #>> '{attestation,pending,jobId}' = j.job_id
), latest AS (
  SELECT DISTINCT ON (ticket->>'repository', ticket->>'pr', ticket->>'head') *
  FROM eligible
  ORDER BY ticket->>'repository', ticket->>'pr', ticket->>'head', finished_at DESC, job_id
)
SELECT job_id, model, event_id, ticket FROM latest t
WHERE NOT EXISTS (
    SELECT 1 FROM cascade.events a
    WHERE a.aggregate_type = 'harness_job' AND a.aggregate_id = t.job_id
      AND a.event_type = 'harness.attestation.resolved' AND a.causation_id = t.event_id
  )
  AND NOT EXISTS (
    SELECT 1 FROM nebula.agent_records r
    WHERE r.role = 'tester' AND r.tags @> ARRAY['pr:' || (t.ticket->>'pr'),
      'head:' || left(t.ticket->>'head', 8), 'type:approval']
      AND (r.harness_job_id = t.job_id OR r.created_at >= t.finished_at)
  )
ORDER BY finished_at
`;

interface RetryClient {
  query(sql: string): Promise<{ rows: any[] }>;
  release(destroy?: boolean): void;
}

interface RetryContext {
  connect(): Promise<RetryClient>;
  resolved(jobId: string, eventId: string, outcome: FileAttestationResult): Promise<void>;
  nebulaUrl: string;
  gh?: GhRunner;
  post?: PostRecord;
}

// A new Tester run may have finished while a prior item waited on GitHub.
// Re-read the eligible set before posting, through the session that owns the
// lock. A lost session or missing ticket must never result in a stale POST.
function postIfCurrent(client: RetryClient, eventId: string, post: PostRecord): PostRecord {
  return async (url, record) => {
    const { rows } = await client.query(PENDING_TESTER_SQL);
    if (!rows.some(row => row.event_id === eventId && row.job_id === record.harnessJobId)) {
      throw new Error("attestation no longer pending");
    }
    return post(url, record);
  };
}

// A session lock spans the check and POST, without holding a SQL transaction
// open on GitHub latency. Discard the locked session even on a worker error.
export async function pollTesterAttestations(context: RetryContext): Promise<void> {
  const client = await context.connect();
  try {
    const lock = await client.query(
      "SELECT pg_try_advisory_lock(hashtext('harness-srv.tester-attestation')) AS acquired"
    );
    if (!lock.rows[0]?.acquired) return;
    const { rows } = await client.query(PENDING_TESTER_SQL);
    for (const row of rows) {
      try {
        const outcome = await retryTesterAttestation(row.ticket, row.job_id, {
          model: row.model, nebulaUrl: context.nebulaUrl, gh: context.gh,
          post: postIfCurrent(client, row.event_id, context.post ?? defaultPostRecord),
        });
        if (outcome.filed || !outcome.pending) {
          await context.resolved(row.job_id, row.event_id, outcome);
        }
      } catch (error) {
        console.warn(`[tester] retry deferred for ${row.job_id}: ${String(error)}`);
      }
    }
  } finally {
    client.release(true);
  }
}
