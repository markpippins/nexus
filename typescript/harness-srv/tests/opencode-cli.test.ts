import assert from "node:assert/strict";
import { opencodeArgs } from "../src/opencode-cli";

const job = {
  role: "tester",
  agent: "review",
  jobId: "476604c1-d88a-41b7-ad64-f4e17669877d",
  workDir: "/workspace/PR with spaces",
};
const model = "provider/project/model";
const title = `Nexus tester ${job.jobId}`;

// Keep the title separate from the selected agent and from stdin-only prompts.
assert.deepEqual(opencodeArgs({ ...job, model }), [
  "run", "--agent", "review", "--model", model,
  "--title", title, "--dir", job.workDir, "--format", "json",
  "--dangerously-skip-permissions",
]);

const defaults = opencodeArgs(job);
assert.ok(!defaults.includes("--model"));
assert.equal(defaults[defaults.indexOf("--title") + 1], title);
const retry = opencodeArgs({ ...job, model: "another/provider" });
assert.equal(retry[retry.indexOf("--title") + 1], title);
const other = opencodeArgs({ ...job, jobId: "another-job", role: "engineer" });
assert.equal(other[other.indexOf("--title") + 1], "Nexus engineer another-job");
console.log("OpenCode one-shot title and model arguments passed");
