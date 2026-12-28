/**
 * agy-cli.ts — the `agy` invocation, built as data.
 *
 * Why this is its own module: agy looks opencode-like at a glance
 * (`--agent`, `--print`, `--output-format stream-json`, `--model`,
 * `--dangerously-skip-permissions`), but the surface differs in the three
 * places that matter. Verified against agy 1.5.9 (`agy --help` plus live
 * runs) on 2026-11-15:
 *
 *   agy --output-format stream-json --model M --dangerously-skip-permissions --print PROMPT
 *
 *   - There is no usable `--agent`: `agy agent` exits 0 with empty output
 *     (no agents are configured on this host), so the role charter travels
 *     in the PROMPT, exactly like the codex path. Passing `--agent tester`
 *     is rejected outright ("unknown agent tester").
 *   - Print mode does NOT read stdin. `--print` consumes the next argv token
 *     as the prompt ("--print took X as its prompt"), and only
 *     `--input-format stream-json` reads stdin — as NDJSON turn messages, a
 *     different protocol. The prompt therefore travels on argv via
 *     `--print <prompt>`, placed last so it cannot swallow a flag. E2BIG on
 *     very large prompts is agy's interface limit, not ours.
 *   - agy's bare `--sandbox` flag stays OFF, and `--effort`/`--mode` stay at
 *     their defaults: the harness is the containment layer (PROMPT_DIR and
 *     work-root boundary checks in executeHarness), and the model ids already
 *     encode the effort tier (e.g. gemini-4-carbon-medium/high).
 *
 * The working directory is inherited from the spawn's cwd (agys `init` event
 * echoes it back); agy has `--add-dir` but no `--cd`, so there is nothing to
 * pass — workDir belongs to the spawn call, not the argv.
 */

/**
 * Default agy model — verified present in `agy models` on agy 1.5.14
 * (`gemini-3.8-flash-high` is no longer exposed by agy 1.5.14).
 */
export const AGY_DEFAULT_MODEL = "gemini-4-carbon-medium";

export interface AgyArgParams {
  /** Resolved model (tackle config_bundle); absent means AGY_DEFAULT_MODEL. */
  model?: string | null;
  /** Full prompt text; travels on argv (agy print mode has no stdin). */
  prompt: string;
}

/**
 * Strip any leading provider prefix from a model id (e.g.
 * `google/gemini-4-neon-high` → `gemini-4-neon-high`,
 * `agy/gemini-4-carbon-medium` → `gemini-4-carbon-medium`).
 * `agy --model` only accepts bare model ids and rejects opencode-qualified ids.
 */
export function stripAgyModelPrefix(value: string): string {
  const trimmed = value.trim();
  const slash = trimmed.lastIndexOf("/");
  return slash >= 0 ? trimmed.slice(slash + 1).trim() : trimmed;
}

/** AGY_MODEL, trimmed and stripped of any provider prefix; blank keeps AGY_DEFAULT_MODEL. */
export function agyModelFromEnv(value: string | undefined | null): string {
  const m = stripAgyModelPrefix(value ?? "");
  return m ? m : AGY_DEFAULT_MODEL;
}

/**
 * argv for one `agy` print-mode run. `--print` is last with the prompt as
 * the next token, so a prompt that starts with `-` cannot eat a flag.
 */
export function agyArgs({ model, prompt }: AgyArgParams): string[] {
  const resolvedModel = agyModelFromEnv(model);
  return [
    "--output-format",
    "stream-json",
    "--model",
    resolvedModel,
    "--dangerously-skip-permissions",
    "--print",
    prompt,
  ];
}

export const AGY_HEADLESS_SSH_CONNECTION = "127.0.0.1 0 127.0.0.1 22";

/**
 * Build the child environment for spawning `agy`.
 *
 * Under headless Linux (`systemd --user`) without `SSH_CONNECTION` or `SSH_TTY`,
 * `agy`'s `composite_token_storage` tries to unlock GNOME keyring and fails as
 * `not signed in` instead of reading its file-based OAuth token store. Setting
 * a synthetic loopback `SSH_CONNECTION` steers `agy` to file-based token storage
 * without mutating `baseEnv`.
 */
export function buildAgySpawnEnv(
  baseEnv: NodeJS.ProcessEnv = process.env,
  platform: NodeJS.Platform = process.platform,
): NodeJS.ProcessEnv {
  const env: NodeJS.ProcessEnv = { ...baseEnv };
  if (
    platform === "linux" &&
    !env.SSH_CONNECTION?.trim() &&
    !env.SSH_TTY?.trim()
  ) {
    env.SSH_CONNECTION = AGY_HEADLESS_SSH_CONNECTION;
  }
  return env;
}
