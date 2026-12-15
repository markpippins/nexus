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
 * files NOTHING. A record is evidence the gate reads; a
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
const VERDICT_LABEL_RE =
  /(?:\\[nrt]|^|[^A-Za-z0-9_])verdict\b[\s*_`]*[:=\-–—]{1,2}[\s_*`]*`?([A-Za-z][A-Za-z_-]{1,40}(?:\s+requested)?)/gi;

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

/** Two shas name the same commit when they are equal or one is a prefix. */
function sameCommit(a: string, b: string): boolean {
  const left = a.trim().toLowerCase();
  const right = b.trim().toLowerCase();
  if (!/^[0-9a-f]{7,40}$/.test(left) || !/^[0-9a-f]{7,40}$/.test(right)) return false;
  return left.startsWith(right) || right.startsWith(left);
}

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
  const view = JSON.parse(
    await gh(
      ["pr", "view", String(pr), "--json", "headRefOid,statusCheckRollup"],
      cwd
    )
  ) as { headRefOid?: string; statusCheckRollup?: any[] };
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

export type FileAttestationResult =
  | { filed: true; recordId: string; pr: number; head: string; verdict: AttestationVerdict }
  | { filed: false; reason: string };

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

  let evidence: CiEvidence | null;
  try {
    evidence = await gatherCiEvidence(pr, params.cwd, params.gh ?? defaultGhRunner);
  } catch (error: any) {
    return { filed: false, reason: `CI evidence lookup failed: ${error?.message ?? error}` };
  }
  if (evidence === null) {
    return {
      filed: false,
      reason: `no green rollup and successful run at the head of PR #${pr} (nothing filed)`,
    };
  }

  // The record must cite the commit the run actually verified. When the PR
  // head is no longer the commit the checkout held at run start, a push landed
  // mid-run (or the checkout was already behind it), and the verdict is about
  // code the run never saw — so nothing is filed, and the two shas are named.
  const pinned = String(params.verifiedHead ?? "").trim().toLowerCase();
  if (!/^[0-9a-f]{7,40}$/.test(pinned)) {
    return {
      filed: false,
      reason:
        "the checkout head was not recorded when the run started, " +
        "so the record cannot bind to the commit the run saw (nothing filed)",
    };
  }
  if (!sameCommit(pinned, evidence.head)) {
    return {
      filed: false,
      reason:
        `PR #${pr} head moved: the checkout was at ${pinned.slice(0, 8)} when the run ` +
        `started, but the PR head is ${evidence.head.slice(0, 8)} now (nothing filed)`,
    };
  }

  const record = buildAttestation(
    evidence,
    verdict,
    pr,
    params.jobId,
    params.model ?? null
  );
  try {
    const response = await (params.post ?? defaultPostRecord)(params.nebulaUrl, record);
    return {
      filed: true,
      recordId: String(response?.id ?? ""),
      pr,
      head: evidence.head,
      verdict,
    };
  } catch (error: any) {
    return { filed: false, reason: `record post failed: ${error?.message ?? error}` };
  }
}
