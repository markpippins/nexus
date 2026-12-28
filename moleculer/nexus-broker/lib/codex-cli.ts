/**
 * codex-cli.ts — the `codex exec` invocation, built as data.
 *
 * Ported from typescript/harness-srv/src/codex-cli.ts for moleculer/nexus-broker.
 *
 *   codex exec --json --skip-git-repo-check --cd D --model M --sandbox S [--ephemeral] -
 *
 *   - No `--agent`/`--format`: the agent identity travels in the PROMPT, and
 *     JSONL comes from `--json`.
 *   - The prompt is piped on stdin via the trailing `-` sentinel (and stdin is
 *     closed immediately so codex does not wait on additional input).
 *   - `--skip-git-repo-check` allows running in non-git scratch/work dirs.
 *   - `--ephemeral` is the default so server-side runs do not accumulate
 *     session files under $CODEX_HOME/sessions.
 */

export const CODEX_SANDBOX_MODES = [
  "read-only",
  "workspace-write",
  "danger-full-access",
] as const;
export type CodexSandboxMode = (typeof CODEX_SANDBOX_MODES)[number];

/** Matches the autonomy the opencode path already grants a harness child. */
export const CODEX_DEFAULT_SANDBOX: CodexSandboxMode = "danger-full-access";

/**
 * Luna 5.6: the default bare codex-CLI model id when no role model or
 * CODEX_MODEL is supplied.
 */
export const CODEX_DEFAULT_MODEL = "gpt-5.6-luna";

export interface CodexArgParams {
  workDir: string;
  /** Resolved bare model identifier; absent/blank means Luna 5.6. */
  model?: string | null;
  sandbox?: string | null;
  /** Persist a session under $CODEX_HOME/sessions. Off by default. */
  persistSession?: boolean;
}

/**
 * Strip any leading provider prefix from a model id (e.g.
 * `codex/gpt-5.6-luna` → `gpt-5.6-luna`, `openai/gpt-5.6-luna` → `gpt-5.6-luna`).
 * `codex exec --model` only accepts bare model ids and rejects opencode-qualified ids.
 */
export function stripCodexModelPrefix(value: string): string {
  const trimmed = value.trim();
  const slash = trimmed.lastIndexOf("/");
  return slash >= 0 ? trimmed.slice(slash + 1).trim() : trimmed;
}

/** CODEX_MODEL (or resolved model), trimmed and stripped of any provider prefix; blank keeps CODEX_DEFAULT_MODEL. */
export function codexModelFromEnv(value: string | undefined | null): string {
  const m = stripCodexModelPrefix(value ?? "");
  return m ? m : CODEX_DEFAULT_MODEL;
}

/** CODEX_SANDBOX, validated; anything unrecognized keeps CODEX_DEFAULT_SANDBOX. */
export function codexSandboxFromEnv(value: string | undefined | null): CodexSandboxMode {
  const mode = (value ?? "").trim();
  return (CODEX_SANDBOX_MODES as readonly string[]).includes(mode)
    ? (mode as CodexSandboxMode)
    : CODEX_DEFAULT_SANDBOX;
}

/**
 * argv for one `codex exec` run. The trailing `-` is the prompt-from-stdin
 * sentinel.
 */
export function codexArgs({
  workDir,
  model,
  sandbox,
  persistSession = false,
}: CodexArgParams): string[] {
  const args = ["exec", "--json", "--skip-git-repo-check", "--cd", workDir];
  args.push("--model", codexModelFromEnv(model));
  args.push("--sandbox", codexSandboxFromEnv(sandbox));
  if (!persistSession) args.push("--ephemeral");
  args.push("-");
  return args;
}
