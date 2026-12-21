/**
 * Unit test: the tester harness files its own attestation record
 * (src/tester-attestation.ts).
 *
 * Why this file exists: on 2026-12-13 the tester job for PR #1211 verified the
 * PR and printed "Verdict: APPROVED", but no record reached nebula, so a
 * SECOND tester run was started only to call post-agent-record.py. These tests
 * pin the two halves of the fix:
 *
 *   1. the verdict comes from the run, while the PR comes from the checkout's
 *      branch and the head / rollup / CI run come from GitHub (a fake gh
 *      here), never from the model's prose. A prompt that names another PR is
 *      refused, and so is a run whose PR head is no longer the commit the
 *      checkout held at run start, so a record can bind neither to the wrong
 *      PR nor to code the run never saw;
 *   2. the record the harness builds is the shape bin/merge_pr.py accepts —
 *      policy line, verdict, head SHA, one "<n> checks" figure, one
 *      "CI run <id>" line, and status:done + type:approval + head:<sha> tags.
 *
 * The last group re-implements merge_pr.py's regexes rather than importing
 * them (Python → TS), so a change to that contract fails HERE, next to the
 * producer, instead of at merge time on a real PR.
 *
 * Usage: npx tsx tests/tester-attestation.test.ts
 */

import {
  buildAttestation,
  extractPrNumber,
  extractVerdict,
  fileTesterAttestation,
  pollTesterAttestations,
  PENDING_TESTER_SQL,
  testerAnswer,
  retryTesterAttestation,
  gatherCiEvidence,
  readCheckoutBranch,
  readCheckoutHead,
  resolveBranchPr,
  type AttestationRecord,
  type CiEvidence,
  type GhRunner,
  type GitRunner,
  type PendingAttestation,
} from "../src/tester-attestation";

let passed = 0;
let failed = 0;

function assert(cond: boolean, label: string): void {
  if (cond) {
    passed++;
    console.log(`  ✓ ${label}`);
  } else {
    failed++;
    console.error(`  ✗ ${label}`);
  }
}

// ── Regexes copied from bin/merge_pr.py (the consumer's contract) ──────────
const GATE_RUN_RE = /\bCI runs?\s+((?:#?\d{6,}[^,;.)\n]*(?:,\s*)?)+)/i;
const GATE_RUN_ID_RE = /\d{8,}/g;
const GATE_JOB_URL_RE = /\/job\/(\d{6,})\b/;
const GATE_SHA_RE = /\bhead(?:\s+SHA)?\s+([0-9a-f]{7,40})\b/i;
const GATE_CHECK_COUNT_RE = /\b(\d{1,4})\s+checks?\b/i;
const GATE_POLICY_RE = /\bpolicy\b[\s*_`]*[:=][\s_*`]*`?(attestation\/[A-Za-z0-9._-]+)`?/i;
const GATE_VERDICT_RE =
  /\bverdict\b[\s*_`]*[:=\-–—]{1,2}[\s_*`]*`?([A-Za-z][A-Za-z_-]{1,40}(?:\s+requested)?(?:\s+by\s+rule)?)/i;

function gateRunIds(text: string): string[] {
  const ids: string[] = [];
  const m = GATE_RUN_RE.exec(text);
  if (!m) return ids;
  for (const raw of m[1].match(GATE_RUN_ID_RE) ?? []) {
    if (!ids.includes(raw)) ids.push(raw);
  }
  return ids;
}

const HEAD = "2b348635e8cfe00d33f24857b4f2086f6fab7ae3";

const EVIDENCE: CiEvidence = {
  head: HEAD,
  checkCount: 74,
  runId: "49044925262",
  runName: "tests/bin suites",
};

async function checkDeferred(): Promise<void> {
  const answer = "Verdict: rejected";
  assert(testerAnswer([
    "plain diagnostic",
    JSON.stringify({type: "tool_use", part: {text:"Verdict: approved"}}),
  ].join("\n")) === "", "tool evidence cannot declare an approval");
  assert(testerAnswer(answer) === answer, "plain Ollama answer");
  assert(testerAnswer(JSON.stringify({type: "item.completed", item: {type:"reasoning",text:answer}})) === "",
    "Codex reasoning is not an assistant verdict");
  const stream = JSON.stringify({type: "text", part: {text:answer}});
  assert(testerAnswer(stream) === answer, "OpenCode assistant output is the source of the verdict");
  assert(testerAnswer([
    JSON.stringify({type: "item.completed", item:{type:"agent_message",text:answer}}),
    JSON.stringify({type: "turn.completed"}),
  ].join("\n")) === answer, "Codex assistant verdict");
  assert(testerAnswer(JSON.stringify({event:"result",result:{status:"SUCCESS",response:answer}})) === answer,
    "agy assistant verdict");

  const url = "https://github.com/owner/repo/pull/1211";
  const branch = "topic";
  const jobId = "original-job";
  let view: Record<string, unknown> = {
    url, headRefName: branch, state: "OPEN", headRefOid: HEAD,
    statusCheckRollup: [{status:"IN_PROGRESS"}],
  };
  let recovered = false;
  const posted: AttestationRecord[] = [];
  const gh: GhRunner = async (args, cwd) => {
    if (recovered) {
      assert(args.slice(-2).join(" ") === "--repo owner/repo", "all retry reads pin the repository");
      assert(cwd !== "/gone", "recovery does not require the original checkout");
    }
    if (args[1] === "view") return JSON.stringify(view);
    if (args[0] === "run") {
      assert(args.includes(HEAD), "successful workflow lookup pins the original commit");
      return JSON.stringify([{ status:"completed", conclusion:"success", databaseId:123456 }]);
    }
    return JSON.stringify([{number:1211,headRefName:branch}]);
  };
  const context = { gh, nebulaUrl:"mock", model:"original-model",
    post: async (_:string, body:AttestationRecord) => {
      posted.push(body);
      return {id:"record-1"};
    },
  };
  const params = {
    ...context, role:"tester", verifiedHead:HEAD, cwd:"/gone", jobId, output:answer,
    prompt:"Verify PR #1211", git:async () => branch,
  };
  const original = await fileTesterAttestation(params);
  if (original.filed || !original.pending) throw new Error("missing pending evidence");
  const ticket: PendingAttestation = JSON.parse(JSON.stringify(original.pending));
  assert(posted.length === 0 && ticket.verdict === "rejected" && ticket.jobId === jobId,
    "pending verdict retained without submitting a premature record");
  assert(!JSON.stringify(ticket).includes("/gone"), "the durable ticket omits working directory");
  view.url = "https://github.com/owner/repo/pull/1212";
  const wrong = await fileTesterAttestation(params);
  assert(!wrong.filed && !wrong.pending, "inconsistent PR URL never queues a ticket");
  view.url = url;
  recovered = true;
  const retry = () => retryTesterAttestation(ticket,jobId,context);
  view.statusCheckRollup = [];
  const empty = await retry();
  assert(!empty.filed && !!empty.pending, "empty rollup must wait for actual CI");
  view.statusCheckRollup = [{status:"IN_PROGRESS"}];
  const waiting = await retry();
  assert(!waiting.filed && !!waiting.pending, "still pending after restart");
  for (const change of [{jobId:"other"}, {verdict:"unreadable"}, {head:"a123456"}, {repository:"unscoped"}]) {
    const result = await retryTesterAttestation({...ticket,...change} as PendingAttestation,jobId,context);
    assert(!result.filed && !result.pending, "invalid binding cannot become an attestation");
  }
  for (const change of [
    {url:"https://github.com/other/repo/pull/1211"}, {state:"CLOSED"},
    {headRefName:"another"}, {headRefOid: "a".repeat(40)},
    {statusCheckRollup:[{status:"COMPLETED",conclusion:"FAILURE"}]},
  ]) {
    const before = view;
    view = {...view,...change};
    const result = await retry();
    assert(!result.filed && !result.pending, "drift, closure or red CI stops retries without filing");
    view = before;
  }
  assert(posted.length === 0, "no post for invalid, pending or failed work");

  let locked = false;
  let releaseCount = 0;
  let settled = false;
  let superseded = false;
  const poll = async () => pollTesterAttestations({
    ...context,
    gh: async (args, cwd) => {
      if (superseded && args[0] === "run") settled = true;
      return gh(args, cwd);
    },
    connect: async () => ({
      query: async (sql:string) => {
        if (sql.includes("pg_try_advisory_lock")) return {rows:[{acquired:!locked}]};
        assert(sql === PENDING_TESTER_SQL && sql.includes("j.exit_code = 0") &&
          sql.includes("j.state = 'completed'") && sql.includes("j.role = 'tester'") &&
          sql.includes("r.harness_job_id = t.job_id"), "durable successful job and idempotency guards");
        return {rows:settled ? [] : [{ticket,job_id:jobId,model:context.model,event_id:"completion"}]};
      },
      release: (destroy?: boolean) => { if (destroy) releaseCount++; },
    }),
    resolved: async (id, event, result) => {
      assert(id === jobId && event === "completion" && result.filed && result.recordId === "record-1",
        "acknowledge the exact job and completion event");
      settled = true;
    },
  });
  await poll();
  assert(!settled, "pending CI remains eligible");
  view.statusCheckRollup = [{status:"COMPLETED", conclusion:"SUCCESS"},{state:"SUCCESS"}];
  locked = true;
  await poll();
  assert(!settled, "another worker owns the advisory lock");
  locked = false;
  superseded = true;
  await poll();
  assert(settled && posted.length === 0, "a newer decision during CI lookup prevents stale POST");
  superseded = false;
  settled = false;
  await poll();
  await poll();
  assert(releaseCount === 5 && settled && posted.length === 1, "all sessions released, settled verdict posted once");
  assert(posted[0].harnessJobId === jobId && posted[0].model === context.model &&
    posted[0].content.includes("verdict: rejected") && posted[0].content.includes(HEAD),
    "the preserved model, job, full SHA and original rejection reach Nebula");
}

async function main(): Promise<void> {
  await checkDeferred();
  // ── verdict parsing ──────────────────────────────────────────────────────
  console.log("== verdict parsing ==");
  {
    assert(extractVerdict("**Verdict:** APPROVED") === "approved", "bold markdown verdict");
    // A real OpenCode reply in PR #1316 used a heading immediately before
    // the declaration. Exercise the decoded text, not just an escaped stream.
    const message = (text: string) => JSON.stringify({ type: "text", part: { text } });
    const headed = (text: string) => extractVerdict(testerAnswer(message(text)));
    assert(headed("Independent verdict:\n\nVerdict: APPROVED") === "approved",
      "standalone heading leaves the next label readable");
    assert(headed("Verdict: approved\nIndependent verdict:\nVerdict: REJECTED") === "rejected",
      "a final rejection after a heading supersedes earlier approval");
    assert(headed("Verdict:\r\n**Verdict:** HOLD") === "hold", "headed hold with CRLF");
    assert(headed("Independent verdict:\n\nVerdict:") === null, "headings alone cannot approve");
    assert(headed("Verdict:\nAPPROVED") === "approved", "a value may still start on a new line");
    assert(extractVerdict("VERDICT: PASS") === "approved", "PASS reads as approval");
    assert(
      extractVerdict("TESTER VERDICT: REJECTED — the new gate is vacuous") === "rejected",
      "labelled rejection"
    );
    assert(extractVerdict("verdict: changes requested") === "rejected", "changes requested refuses");
    assert(extractVerdict("verdict: hold") === "hold", "hold is its own answer");
    assert(extractVerdict("no verdict was declared") === null, "prose is not a declaration");
    assert(
      extractVerdict("we checked the run verdict: classifyLadder") === null,
      "an unreadable token is no verdict, not a guess"
    );
    assert(
      extractVerdict("Earlier I wrote verdict: rejected. Final verdict: approved") === "approved",
      "the last declaration wins"
    );
    assert(
      extractVerdict("prose verdict: something odd\nFinal Verdict: REJECTED") === "rejected",
      "a recognized verdict outranks prose with the same label"
    );
    assert(extractVerdict("") === null, "empty output declares nothing");

    // The run's stream is JSON: a label on its own line follows the two
    // characters `\` and `n`, and the `n` blocks a word boundary. Measured
    // 2026-12-13 on job 7bff454e, which printed this text and filed nothing.
    assert(
      extractVerdict('{"type":"text","text":"All checks pass.\\n\\nVerdict: APPROVED"}') ===
        "approved",
      "a verdict right after a JSON-escaped newline is read"
    );
    assert(
      extractVerdict("notes\\n\\tVerdict: rejected") === "rejected",
      "a JSON-escaped tab before the label is read too"
    );
    assert(
      extractVerdict("Verdict: approved") === "approved",
      "a verdict at the very start of the text is read"
    );
    assert(
      extractVerdict("done\\rVerdict: rejected") === "rejected",
      "a carriage-return escape before the label is read too"
    );
    assert(
      extractVerdict("early.\\nVerdict: rejected\\n\\nlater Verdict: approved") === "approved",
      "the last declaration wins when both are at line starts"
    );
    assert(
      extractVerdict("the word verdict: is here, but this is no declaration") === null,
      "a label in the middle of prose stays prose"
    );
  }

  // ── PR reference ─────────────────────────────────────────────────────────
  console.log("== PR reference ==");
  {
    assert(extractPrNumber("Verify PR #1211 in markpippins/nexus") === 1211, "PR #1211");
    assert(extractPrNumber("pull request #7 is ready") === 7, "pull request #7");
    assert(extractPrNumber("https://github.com/o/r/pull/1205") === 1205, "pull/<n> URL");
    assert(extractPrNumber("tags type:approval gate:1211 pr:1211") === 1211, "gate:<n> tag");
    assert(extractPrNumber("no number here") === null, "no PR named");
  }

  // ── CI evidence from GitHub, not from the run ────────────────────────────
  console.log("== CI evidence ==");
  {
    const calls: string[][] = [];
    const gh = (view: unknown, runs: unknown): GhRunner => async (args) => {
      calls.push(args);
      return JSON.stringify(args[0] === "pr" ? view : runs);
    };

    const green = await gatherCiEvidence(
      1211,
      "/tmp/wt",
      gh(
        {
          headRefOid: HEAD,
          statusCheckRollup: [
            { status: "COMPLETED", conclusion: "SUCCESS" },
            { status: "COMPLETED", conclusion: "SKIPPED" },
          ],
        },
        [
          { databaseId: 1, name: "sonar", status: "completed", conclusion: "success" },
          {
            databaseId: 3,
            name: "WR Conf 026 — Capability Grant v0.1 (tester) via Corrected Template",
            status: "completed",
            conclusion: "success",
          },
          { databaseId: 49044925262, name: "tests/bin suites", status: "completed", conclusion: "success" },
          { databaseId: 2, name: "queued", status: "queued", conclusion: "" },
        ]
      )
    );
    assert(green !== null && green.head === HEAD, "reads the head from gh pr view");
    assert(green?.checkCount === 2, "counts the whole rollup");
    assert(
      green?.runId === "49044925262",
      "prefers the test-suite run, and a name that merely says 'tester' does not win"
    );
    assert(
      calls.some((a) => a[0] === "pr" && a.some((arg) => arg.includes("statusCheckRollup"))),
      "asks for the rollup"
    );

    const pending = await gatherCiEvidence(
      1211,
      "/tmp/wt",
      gh(
        { headRefOid: HEAD, statusCheckRollup: [{ status: "IN_PROGRESS", conclusion: null }] },
        [{ databaseId: 1, name: "CI", status: "completed", conclusion: "success" }]
      )
    );
    assert(pending === null, "a pending check means nothing is filed yet");

    const red = await gatherCiEvidence(
      1211,
      "/tmp/wt",
      gh(
        { headRefOid: HEAD, statusCheckRollup: [{ status: "COMPLETED", conclusion: "FAILURE" }] },
        [{ databaseId: 1, name: "CI", status: "completed", conclusion: "success" }]
      )
    );
    assert(red === null, "a failed check means nothing is filed");

    const empty = await gatherCiEvidence(
      1211,
      "/tmp/wt",
      gh({ headRefOid: HEAD, statusCheckRollup: [] }, [])
    );
    assert(empty === null, "an empty rollup proves no checks ran");

    const noRuns = await gatherCiEvidence(
      1211,
      "/tmp/wt",
      gh(
        { headRefOid: HEAD, statusCheckRollup: [{ status: "COMPLETED", conclusion: "SUCCESS" }] },
        [{ databaseId: 1, name: "CI", status: "completed", conclusion: "cancelled" }]
      )
    );
    assert(noRuns === null, "a head with no successful run proves nothing");
  }

  // ── the record the merge gate accepts ────────────────────────────────────
  console.log("== record shape ==");
  {
    const record: AttestationRecord = buildAttestation(EVIDENCE, "approved", 1211, "job-abc", "m/1");
    const text = `${record.title}\n${record.content}`;

    assert(record.recordType === "assessment", "canonical recordType=assessment");
    assert(record.role === "tester", "role is tester");
    assert(record.tags.includes("type:approval"), "tag type:approval");
    assert(record.tags.includes("status:done"), "tag status:done");
    assert(record.tags.includes("gate:1211") && record.tags.includes("pr:1211"), "PR-bound tags");
    assert(record.tags.includes("head:2b348635"), "head:<sha> binding tag");
    assert(record.tags.includes("policy:attestation/v2"), "policy tag");
    assert(record.model === "m/1" && record.harnessJobId === "job-abc", "provenance kept");

    assert(GATE_POLICY_RE.exec(text)?.[1] === "attestation/v2", "gate reads the policy line");
    assert(
      GATE_VERDICT_RE.exec(text)?.[1].toLowerCase() === "approved",
      "gate reads the verdict"
    );
    assert(
      (GATE_SHA_RE.exec(text)?.[1] ?? "").toLowerCase() === HEAD,
      "gate reads the head SHA"
    );
    assert(gateRunIds(text).includes(EVIDENCE.runId), "gate finds the CI run id");
    assert(
      GATE_JOB_URL_RE.test(text) === false,
      "no /job/<id> URL — a job id would 404 the runs API"
    );
    const counts = text.match(/\b(\d{1,4})\s+checks?\b/gi) ?? [];
    assert(counts.length === 1, "exactly one '<n> checks' phrase");
    assert(
      Number(GATE_CHECK_COUNT_RE.exec(text)?.[1]) === EVIDENCE.checkCount,
      "that phrase states the rollup size the gate will compare"
    );

    const rejected = buildAttestation(EVIDENCE, "rejected", 1211, "job-abc", null);
    assert(/verdict: rejected/.test(rejected.content), "a rejection is filed as a rejection");
    assert(
      /REJECTED/.test(rejected.title) && rejected.tags.includes("type:approval"),
      "a rejection keeps the attestation shape so the gate reads it"
    );
  }

  // ── the PR comes from the checkout's branch ──────────────────────────────
  console.log("== branch PR ==");
  {
    const branchOf = (value: string): GitRunner => async (args) => {
      assert(args[0] === "rev-parse", "asks git for the current branch");
      return `${value}\n`;
    };
    assert(
      (await readCheckoutBranch("/tmp/wt", branchOf("attestation-branch"))) === "attestation-branch",
      "reads the branch the checkout is on"
    );
    assert(
      (await readCheckoutBranch("/tmp/wt", branchOf("HEAD"))) === null,
      "a detached head names no branch"
    );
    const gitDown: GitRunner = async () => {
      throw new Error("not a git repository");
    };
    assert((await readCheckoutBranch("/tmp/wt", gitDown)) === null, "an unreadable checkout names no branch");

    const headOf = (value: string): GitRunner => async (args) => {
      assert(args[0] === "rev-parse" && args[1] === "HEAD", "asks git for the commit at HEAD");
      return `${value}\n`;
    };
    assert(
      (await readCheckoutHead("/tmp/wt", headOf(HEAD.toUpperCase()))) === HEAD,
      "records the commit the checkout holds, and normalizes it"
    );
    assert(
      (await readCheckoutHead("/tmp/wt", headOf("not-a-sha"))) === null,
      "an unreadable commit records no head"
    );
    assert((await readCheckoutHead("/tmp/wt", gitDown)) === null, "an unreadable checkout records no head");

    const list = (rows: unknown): GhRunner => async (args) => {
      assert(args[0] === "pr" && args[1] === "list", "resolves the PR with gh pr list");
      assert(args.includes("--head") && args.includes("attestation-branch"), "filters by the branch");
      return JSON.stringify(rows);
    };
    assert(
      (await resolveBranchPr("attestation-branch", "/tmp/wt", list([
        { number: 1211, headRefName: "attestation-branch" },
        { number: 1200, headRefName: "attestation-branch-old" },
      ]))) === 1211,
      "the branch's open PR is the one filed"
    );
    assert(
      (await resolveBranchPr("attestation-branch", "/tmp/wt", list([]))) === null,
      "a branch with no open PR yields no PR"
    );
    let ambiguous = "";
    try {
      await resolveBranchPr("attestation-branch", "/tmp/wt", list([
        { number: 1211, headRefName: "attestation-branch" },
        { number: 1213, headRefName: "attestation-branch" },
      ]));
    } catch (error: any) {
      ambiguous = String(error?.message ?? error);
    }
    assert(/2 open PRs/.test(ambiguous), "two open PRs for one branch is refused, not guessed");
  }

  // ── end to end: file or explain ──────────────────────────────────────────
  console.log("== fileTesterAttestation ==");
  {
    const posted: AttestationRecord[] = [];
    const BRANCH = "attestation-branch";
    const git: GitRunner = async () => `${BRANCH}\n`;
    const ghFor = (rows: Array<{ number: number; headRefName: string }>): GhRunner => async (args) => {
      if (args[0] === "pr" && args[1] === "list") return JSON.stringify(rows);
      if (args[0] === "pr") {
        return JSON.stringify({
          url: "https://github.com/owner/project/pull/1211", state: "OPEN", headRefName: BRANCH,
          headRefOid: HEAD,
          statusCheckRollup: [{ status: "COMPLETED", conclusion: "SUCCESS" }],
        });
      }
      return JSON.stringify([
        { databaseId: 49044925262, name: "CI", status: "completed", conclusion: "success" },
      ]);
    };
    const gh = ghFor([{ number: 1211, headRefName: BRANCH }]);
    const post = async (_url: string, body: AttestationRecord) => {
      posted.push(body);
      return { id: `record-${posted.length}` };
    };

    const ok = await fileTesterAttestation({
      role: "tester",
      prompt: "Verify PR #1211 and give a merge attestation.",
      output: "All checks pass.\n\n**Verdict: APPROVED**",
      verifiedHead: HEAD,
      cwd: "/tmp/wt",
      jobId: "job-1",
      nebulaUrl: "http://localhost:3101",
      model: "nvidia/x",
      gh,
      git,
      post,
    });
    assert(ok.filed === true && ok.recordId === "record-1", "a verdict with green CI files a record");
    assert(
      ok.filed === true && ok.verdict === "approved" && ok.pr === 1211 && ok.head === HEAD,
      "the result names what was filed"
    );
    assert(posted.length === 1 && posted[0].role === "tester", "exactly one record, by the tester");
    assert(
      posted[0].tags.includes("head:2b348635") && posted[0].content.includes("CI run 49044925262"),
      "head and run id are in the filed row"
    );

    // The failure this guard exists for: the prompt names one PR, the checkout
    // is another. Filing either one would bind evidence to the wrong PR.
    const mismatch = await fileTesterAttestation({
      role: "tester",
      prompt: "Verify PR #1212 and give a merge attestation.",
      output: "Verdict: approved",
      verifiedHead: HEAD,
      cwd: "/tmp/wt",
      jobId: "job-mismatch",
      nebulaUrl: "http://localhost:3101",
      gh,
      git,
      post,
    });
    assert(mismatch.filed === false, "a prompt naming another PR files nothing");
    assert(
      mismatch.filed === false && /#1212/.test(mismatch.reason) && /#1211/.test(mismatch.reason),
      "the refusal names both PRs"
    );

    const detached = await fileTesterAttestation({
      role: "tester",
      prompt: "Verify PR #1211",
      output: "Verdict: approved",
      verifiedHead: HEAD,
      cwd: "/tmp/wt",
      jobId: "job-detached",
      nebulaUrl: "http://localhost:3101",
      gh,
      git: async () => "HEAD\n",
      post,
    });
    assert(detached.filed === false, "a detached checkout files nothing");

    const noBranchPr = await fileTesterAttestation({
      role: "tester",
      prompt: "Verify PR #1211",
      output: "Verdict: approved",
      verifiedHead: HEAD,
      cwd: "/tmp/wt",
      jobId: "job-no-branch-pr",
      nebulaUrl: "http://localhost:3101",
      gh: ghFor([]),
      git,
      post,
    });
    assert(noBranchPr.filed === false, "a branch with no open PR files nothing");

    const noPromptPr = await fileTesterAttestation({
      role: "tester",
      prompt: "Check the drift timer by hand.",
      output: "Verdict: approved",
      verifiedHead: HEAD,
      cwd: "/tmp/wt",
      jobId: "job-4",
      nebulaUrl: "http://localhost:3101",
      gh,
      git,
      post,
    });
    assert(
      noPromptPr.filed === true && noPromptPr.pr === 1211,
      "a prompt with no PR binds to the branch's PR"
    );

    const engineer = await fileTesterAttestation({
      role: "engineer",
      prompt: "Verify PR #1211",
      output: "Verdict: approved",
      verifiedHead: HEAD,
      cwd: "/tmp/wt",
      jobId: "job-2",
      nebulaUrl: "http://localhost:3101",
      gh,
      git,
      post,
    });
    assert(engineer.filed === false, "an engineer run never files a tester attestation");

    const noVerdict = await fileTesterAttestation({
      role: "tester",
      prompt: "Verify PR #1211",
      output: "All good, no issues found.",
      verifiedHead: HEAD,
      cwd: "/tmp/wt",
      jobId: "job-3",
      nebulaUrl: "http://localhost:3101",
      gh,
      git,
      post,
    });
    assert(noVerdict.filed === false, "no declared verdict means no record");

    const ghDown: GhRunner = async () => {
      throw new Error("gh: not authenticated");
    };
    const lookupFailed = await fileTesterAttestation({
      role: "tester",
      prompt: "Verify PR #1211",
      output: "Verdict: approved",
      verifiedHead: HEAD,
      cwd: "/tmp/wt",
      jobId: "job-5",
      nebulaUrl: "http://localhost:3101",
      gh: ghDown,
      git,
      post,
    });
    assert(lookupFailed.filed === false, "an unreadable head is reported, not guessed");

    const postFails = async () => {
      throw new Error("HTTP 500");
    };
    const postError = await fileTesterAttestation({
      role: "tester",
      prompt: "Verify PR #1211",
      output: "Verdict: approved",
      verifiedHead: HEAD,
      cwd: "/tmp/wt",
      jobId: "job-6",
      nebulaUrl: "http://localhost:3101",
      gh,
      git,
      post: postFails,
    });
    assert(postError.filed === false, "a failed post is returned, never thrown");

    // A push during the run: the PR head is no longer the commit the checkout
    // held when the run started, so the verdict would bind to code the run
    // never saw. Filing it is the failure this guard exists to stop.
    const moved = await fileTesterAttestation({
      role: "tester",
      prompt: "Verify PR #1211",
      output: "Verdict: approved",
      verifiedHead: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      cwd: "/tmp/wt",
      jobId: "job-moved",
      nebulaUrl: "http://localhost:3101",
      gh,
      git,
      post,
    });
    assert(moved.filed === false, "a PR head that moved during the run files nothing");
    assert(
      moved.filed === false &&
        /moved/.test(moved.reason) &&
        /aaaaaaaa/.test(moved.reason) &&
        /2b348635/.test(moved.reason),
      "the refusal names the commit the run started on and the head now"
    );

    const unpinned = await fileTesterAttestation({
      role: "tester",
      prompt: "Verify PR #1211",
      output: "Verdict: approved",
      cwd: "/tmp/wt",
      jobId: "job-unpinned",
      nebulaUrl: "http://localhost:3101",
      gh,
      git,
      post,
    });
    assert(unpinned.filed === false, "a run with no recorded start head files nothing");
    assert(
      unpinned.filed === false && /run started/.test(unpinned.reason),
      "the refusal says the start head was not recorded"
    );

    assert(posted.length === 2, "the two filing paths posted one record each; refused paths posted none");
  }
}

main()
  .catch((error) => {
    failed++;
    console.error(`  ✗ run failed: ${error?.message ?? error}`);
  })
  .finally(() => {
    console.log(`\n${passed} passed, ${failed} failed`);
    if (failed > 0) process.exitCode = 1;
  });
