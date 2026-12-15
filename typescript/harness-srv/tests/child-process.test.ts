/**
 * Unit test: the shared child supervision (src/child-process.ts).
 *
 * This module is what the opencode and codex executors both rely on for their
 * deadline, first-token guard and kill path, so its contract is pinned here
 * once rather than only exercised end-to-end through a CLI:
 *
 *   - a run that never produces a first token is abandoned (noFirstToken) and
 *     the child is terminated;
 *   - once a first token is seen the guard stands down, and a short timeout
 *     still marks timedOut;
 *   - an unanswered refusal outranks the guard's own deadline;
 *   - stop() clears every interval so the event loop is not kept armed.
 *
 * Usage: npx tsx tests/child-process.test.ts
 */

import { EventEmitter } from "events";
import { armSupervision, runSupervisedChild } from "../src/child-process";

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

/** Minimal ChildProcess stand-in: records kills, does not really die. */
function stubChild() {
  const emitter = new EventEmitter() as any;
  emitter.killed = [] as string[];
  emitter.pid = 12345;
  emitter.kill = (sig: string) => {
    emitter.killed.push(sig);
    return true;
  };
  return emitter;
}

function wait(ms: number): Promise<void> {
  return new Promise((r) => setTimeout(r, ms));
}

async function main(): Promise<void> {
  console.log("== first-token guard ==");
  {
    const child = stubChild();
    const seen = false;
    const { state, stop } = armSupervision({
      child,
      timeoutMs: 60_000,
      firstTokenGuardMs: 50,
      firstTokenSeen: () => seen,
    });
    await wait(1_300); // one supervision tick past the 50ms guard
    stop();
    assert(state.noFirstToken === true, "a silent attempt is abandoned");
    assert(state.timedOut === false, "…and is not reported as a whole-run timeout");
    assert(child.killed.includes("SIGTERM"), "the abandoned child gets SIGTERM");
  }

  console.log("== first token seen ==");
  {
    const child = stubChild();
    const { state, stop } = armSupervision({
      child,
      timeoutMs: 60_000,
      firstTokenGuardMs: 50,
      firstTokenSeen: () => true,
    });
    await wait(1_300);
    stop();
    assert(state.noFirstToken === false, "a speaking attempt is never abandoned");
    assert(child.killed.length === 0, "…and is not killed");
  }

  console.log("== refusal outranks the guard ==");
  {
    const child = stubChild();
    const { state, stop } = armSupervision({
      child,
      timeoutMs: 60_000,
      firstTokenGuardMs: 50,
      firstTokenSeen: () => false,
      refusalIsTerminal: () => true,
    });
    await wait(1_300);
    stop();
    assert(state.refusedAbandon === true, "an unanswered refusal ends the attempt as a refusal");
    assert(state.noFirstToken === false, "…instead of as a first-token stall");
    assert(child.killed.includes("SIGTERM"), "the refused child is terminated");
  }

  console.log("== whole-run deadline ==");
  {
    const child = stubChild();
    const { state, stop } = armSupervision({
      child,
      timeoutMs: 100,
      firstTokenGuardMs: 60_000,
      firstTokenSeen: () => true, // guard disarmed; only the deadline can fire
    });
    await wait(1_300);
    stop();
    assert(state.timedOut === true, "an over-budget attempt is marked timedOut");
    assert(state.noFirstToken === false, "the first-token guard did not fire");
    assert(child.killed.includes("SIGTERM"), "an over-budget child gets SIGTERM");
  }

  console.log("== post-first-token stall guard ==");
  {
    const child = stubChild();
    const started = Date.now();
    // First token arrived at t=0, then the stream went silent.
    const { state, stop } = armSupervision({
      child,
      timeoutMs: 60_000, // budget far larger than the stall window
      firstTokenGuardMs: 60_000,
      firstTokenSeen: () => true,
      stallGuardMs: 700,
      lastActivityAt: () => started,
    });
    await wait(2_400);
    stop();
    assert(state.stalled === true, "a silent stream after the first token is marked stalled");
    assert(state.timedOut === false, "…and not as an exhausted budget");
    assert(state.noFirstToken === false, "…and not as a missing first token");
    assert(child.killed.includes("SIGTERM"), "the stalled child is terminated");
  }

  console.log("== stall guard is disarmed before the first token ==");
  {
    const child = stubChild();
    const { state, stop } = armSupervision({
      child,
      timeoutMs: 60_000,
      firstTokenGuardMs: 60_000,
      firstTokenSeen: () => false,
      stallGuardMs: 300,
      lastActivityAt: () => Date.now() - 10_000,
    });
    await wait(1_400);
    stop();
    assert(state.stalled === false, "no first token yet, so the stall guard stays out of the way");
    assert(child.killed.length === 0, "…and the child is left to the first-token guard");
  }

  // ── runSupervisedChild: the spawn + supervision assembly ───────────────
  //
  // armSupervision is pinned above against a stub; these run the real assembly
  // with a real (short-lived) child, because the mapping from how a child
  // ended to the exit code the executors key on lives here, not in the guard:
  // 0 normal, 1 refusal, 124 timeout / no-first-token, 137 signalled.
  const node = process.execPath;
  const sleepChild = ["-e", "setTimeout(() => {}, 8000)"];

  console.log("== supervised child: normal run ==");
  {
    const run = await runSupervisedChild({
      bin: node,
      args: ["-e", "process.stdout.write('hello'); process.stderr.write('warn')"],
      workDir: process.cwd(),
      env: process.env,
      promptContent: "ignored",
      timeoutMs: 30_000,
      firstTokenGuardMs: 30_000,
      label: "fake",
      attachStreams: (child, markFirstToken) => {
        child.stdout?.on("data", () => markFirstToken());
      },
      streamErrors: () => [],
    });
    assert(run.exitCode === 0, "a clean child exits 0");
    assert(run.stdout.includes("hello"), "stdout is captured for the caller");
    assert(run.stderr.includes("warn"), "stderr is captured for the caller");
    assert(run.state.noFirstToken === false && run.state.timedOut === false,
      "a completed run is neither abandoned nor timed out");
  }

  console.log("== supervised child: stream errors are appended ==");
  {
    const run = await runSupervisedChild({
      bin: node,
      args: ["-e", "process.stdout.write('ERR: boom'); process.stderr.write('warn')"],
      workDir: process.cwd(),
      env: process.env,
      promptContent: "ignored",
      timeoutMs: 30_000,
      firstTokenGuardMs: 30_000,
      label: "fake",
      attachStreams: (child, markFirstToken) => {
        child.stdout?.on("data", () => markFirstToken());
      },
      streamErrors: (stdout) => (stdout.includes("ERR: boom") ? ["ERR: boom"] : []),
    });
    assert(run.exitCode === 0, "the exit code stays the child's real one");
    assert(run.stderr === "warn\nERR: boom",
      "parsed stream errors are appended to the child's stderr");
  }

  console.log("== supervised child: no first token ==");
  {
    const run = await runSupervisedChild({
      bin: node,
      args: sleepChild,
      workDir: process.cwd(),
      env: process.env,
      promptContent: "ignored",
      timeoutMs: 60_000,
      firstTokenGuardMs: 100,
      label: "fake",
      attachStreams: () => {},
      streamErrors: () => [],
    });
    assert(run.exitCode === 124, "a silent attempt exits 124");
    assert(run.state.noFirstToken === true, "…and is marked noFirstToken");
    assert(run.stderr.includes("produced no first token within 100ms"),
      "the abandonment reason names the guard that fired");
  }

  console.log("== supervised child: whole-run deadline ==");
  {
    const run = await runSupervisedChild({
      bin: node,
      args: sleepChild,
      workDir: process.cwd(),
      env: process.env,
      promptContent: "ignored",
      timeoutMs: 100,
      firstTokenGuardMs: 60_000,
      label: "fake",
      attachStreams: (_child, markFirstToken) => markFirstToken(),
      streamErrors: () => [],
    });
    assert(run.exitCode === 124, "an over-budget attempt exits 124");
    assert(run.state.timedOut === true, "…and is marked timedOut");
    assert(run.stderr.includes("timeout after 100ms"),
      "the timeout reason names the deadline");
  }

  console.log("== supervised child: refusal outranks the deadline ==");
  {
    const run = await runSupervisedChild({
      bin: node,
      args: sleepChild,
      workDir: process.cwd(),
      env: process.env,
      promptContent: "ignored",
      timeoutMs: 60_000,
      firstTokenGuardMs: 100,
      label: "fake",
      attachStreams: () => {},
      refusalIsTerminal: () => true,
      streamErrors: () => [],
    });
    assert(run.exitCode === 1, "a refusal exits 1, not 124");
    assert(run.state.refusedAbandon === true, "…and is marked refusedAbandon");
    assert(run.state.noFirstToken === false, "…not as a first-token stall");
  }

  console.log("== supervised child: spawn failure ==");
  {
    const run = await runSupervisedChild({
      bin: "/nonexistent/harness-cli",
      args: [],
      workDir: process.cwd(),
      env: process.env,
      promptContent: "ignored",
      timeoutMs: 5_000,
      firstTokenGuardMs: 5_000,
      label: "fake",
      attachStreams: () => {},
      streamErrors: () => [],
    });
    assert(run.exitCode === 1, "a missing binary exits 1");
    assert(run.stderr.length > 0, "the spawn error message is surfaced");
  }

  console.log(`\n${passed} passed, ${failed} failed`);
  if (failed > 0) process.exit(1);
}

main();
